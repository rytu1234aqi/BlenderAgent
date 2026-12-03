from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import get_ident
from time import perf_counter
from typing import Any, Literal
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from .errors import BlendGuardError, ContractError, PermissionDenied, PlanningError
from .planning import DEEPSEEK_SYSTEM_PROMPT, PROPOSAL_SCHEMA, Proposal, _planner_user_content
from .workspace import write_json


@dataclass(frozen=True)
class AgentArtsConfig:
    api_key: str | None = field(default=None, repr=False)
    base_url: str | None = field(default=None, repr=False)
    model: str | None = None
    app_id: str | None = None
    project_id: str | None = None
    trace_endpoint: str | None = field(default=None, repr=False)
    timeout_seconds: float = 120.0

    @classmethod
    def from_env(cls) -> AgentArtsConfig:
        def read(name: str) -> str | None:
            return os.environ.get(f"AGENTARTS_{name}", "").strip() or None

        try:
            timeout = float(read("TIMEOUT_SECONDS") or "120")
        except ValueError:
            timeout = 0
        if not math.isfinite(timeout) or timeout <= 0:
            raise PlanningError("AGENTARTS_TIMEOUT_SECONDS must be a positive number")
        return cls(
            api_key=read("API_KEY"), base_url=read("BASE_URL"), model=read("MODEL"),
            app_id=read("APP_ID"), project_id=read("PROJECT_ID"),
            trace_endpoint=read("TRACE_ENDPOINT"), timeout_seconds=timeout,
        )


_SENSITIVE_FIELD = re.compile(
    r"key|token|secret|authorization|password|credential|header|"
    r"response_?body|raw_?response|exception|error_?(?:message|details|text)|^(?:body|response|error|message)$",
    re.IGNORECASE,
)
_BEARER = re.compile(r"\b(?:authorization\s*[:=]|bearer\s+)", re.IGNORECASE)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}")
_SHA256 = re.compile(r"[A-Fa-f0-9]{64}")
SpanStatus = Literal["ok", "error", "blocked"]
_BLOCKED_CODES = {"PERMISSION_DENIED", "TARGET_AMBIGUOUS", "CONFIRMATION_REQUIRED"}


def _secret_values(*values: str | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for value in (os.environ.get("AGENTARTS_API_KEY", "").strip(), *values) if value))


def _redact_string(value: str, secrets: tuple[str, ...]) -> str:
    if _BEARER.search(value) or any(secret in value for secret in secrets):
        return "[redacted]"
    return value


def _identifier(value: Any, secrets: tuple[str, ...]) -> str | None:
    if isinstance(value, str) and _IDENTIFIER.fullmatch(value) and _redact_string(value, secrets) == value:
        return value
    return None


def _sanitize(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _sanitize(item, secrets)
            for key, item in value.items()
            if isinstance(key, str) and not _SENSITIVE_FIELD.search(key) and not _BEARER.search(key)
            and not any(key == secret or len(secret) >= 8 and secret in key for secret in secrets)
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, secrets) for item in value]
    if isinstance(value, str):
        return _redact_string(value, secrets)
    if value is None or isinstance(value, (bool, int)) or isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON property")
    return result


def _schema_value(value: Any, spec: dict[str, Any]) -> bool:
    types = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
    checks = {
        "string": isinstance(value, str),
        "number": type(value) in (int, float) and math.isfinite(value),
        "integer": type(value) is int,
        "null": value is None,
        "array": isinstance(value, list),
    }
    if not any(checks[kind] for kind in types):
        return False
    if "enum" in spec and value not in spec["enum"]:
        return False
    if isinstance(value, list):
        return spec["minItems"] <= len(value) <= spec["maxItems"] and all(
            _schema_value(item, spec["items"]) for item in value
        )
    if value is not None and "minimum" in spec:
        return spec["minimum"] <= value <= spec["maximum"]
    return True


@contextmanager
def _quiet_sdk_logs() -> Iterator[None]:
    # The SDK's debug logs can include response headers and exception text.
    # Filter only this thread during its synchronous call.
    caller = get_ident()

    def unrelated(_: logging.LogRecord) -> bool:
        return get_ident() != caller

    loggers = [
        logger for name, logger in logging.Logger.manager.loggerDict.copy().items()
        if name.split(".", 1)[0] in {"openai", "httpx", "httpcore"} and isinstance(logger, logging.Logger)
    ]
    for logger in loggers:
        logger.addFilter(unrelated)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(unrelated)


class AgentArtsPlanner:
    name = "agentarts_huawei_cloud"

    def __init__(
        self, model: str | None = None, base_url: str | None = None,
        app_id: str | None = None, client: Any = None,
    ) -> None:
        self._model = model
        self._base_url = base_url
        self._app_id = app_id
        self._client = client
        self._config: AgentArtsConfig | None = None

    @property
    def model(self) -> str | None:
        configured = self._config.model if self._config else os.environ.get("AGENTARTS_MODEL", "").strip()
        return self._model or configured or None

    def propose(self, instruction: str, scene: dict, feedback: dict | None = None) -> tuple[dict, dict]:
        config = self._config or AgentArtsConfig.from_env()
        base_url = (self._base_url or config.base_url or "").strip()
        model = self.model
        app_id = (self._app_id or config.app_id or "").strip()
        if self._client is None:
            if not config.api_key:
                raise PlanningError("AgentArts planning requires AGENTARTS_API_KEY")
            if not base_url:
                raise PlanningError("AgentArts planning requires AGENTARTS_BASE_URL")
            if not _allowed_endpoint(base_url):
                raise PlanningError("AGENTARTS_BASE_URL must be HTTPS or loopback HTTP")
            if not model:
                raise PlanningError("AgentArts planning requires AGENTARTS_MODEL or --model")
            try:
                from openai import OpenAI
            except ImportError:
                raise PlanningError("AgentArts planning requires the optional 'openai' package") from None
            except Exception:
                raise PlanningError("AgentArts could not load the planning client") from None
            try:
                with _quiet_sdk_logs():
                    self._client = OpenAI(api_key=config.api_key, base_url=base_url,
                                          timeout=config.timeout_seconds, max_retries=0)
            except Exception:
                raise PlanningError("AgentArts could not initialize the planning client") from None
        self._config = config
        headers = {name: value for name, value in {
            "X-AgentArts-App-Id": app_id, "X-Project-Id": config.project_id,
        }.items() if value}
        try:
            with _quiet_sdk_logs():
                response = self._client.chat.completions.create(
                    model=model,
                    max_tokens=4096,
                    messages=[
                        {"role": "system", "content": DEEPSEEK_SYSTEM_PROMPT},
                        {"role": "user", "content": _planner_user_content(instruction, scene, feedback)},
                    ],
                    response_format={"type": "json_object"},
                    stream=False,
                    **({"extra_headers": headers} if headers else {}),
                )
        except Exception:
            pass
        else:
            try:
                return self._parse_response(response, model, app_id, _secret_values(config.api_key))
            except Exception:
                pass
            raise PlanningError("AgentArts did not return one complete, schema-valid JSON proposal")
        raise PlanningError("AgentArts planning request failed")

    def _parse_response(
        self, response: Any, model: str | None, app_id: str, secrets: tuple[str, ...],
    ) -> tuple[dict, dict]:
        choices = response.choices
        if len(choices) != 1 or choices[0].finish_reason != "stop":
            raise ValueError("Incomplete response")
        message = choices[0].message
        if getattr(message, "tool_calls", None) or getattr(message, "function_call", None):
            raise ValueError("Unexpected tool call")
        proposal = Proposal.from_dict(json.loads(message.content, object_pairs_hook=_unique_object)).to_dict()
        specs = PROPOSAL_SCHEMA["properties"]["parameters"]["properties"]
        if any(not _schema_value(value, specs[name]) for name, value in proposal["parameters"].items()):
            raise ValueError("Invalid parameter value")
        # Reject echoed credentials in the proposal rather than changing its intent.
        if any(_redact_string(text, secrets) != text for text in (
            proposal["rationale"], proposal["target_query"],
            *(value for value in proposal["parameters"].values() if isinstance(value, str)),
        )):
            raise ValueError("Sensitive proposal content")
        metadata: dict[str, Any] = {
            "planner": self.name,
            "model": _identifier(getattr(response, "model", None), secrets) or _identifier(model, secrets),
            "request_id": _identifier(getattr(response, "_request_id", None), secrets)
            or _identifier(getattr(response, "id", None), secrets),
        }
        if safe_app_id := _identifier(app_id, secrets):
            metadata["app_id"] = safe_app_id
        usage = getattr(response, "usage", None)
        metrics = {}
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = getattr(usage, name, None)
            if type(value) is int and value >= 0:
                metrics[name] = value
        if metrics:
            metadata["usage"] = metrics
        return proposal, metadata


def _allowed_endpoint(endpoint: str) -> bool:
    if any(char.isspace() or ord(char) < 32 for char in endpoint) or "\\" in endpoint:
        return False
    try:
        url = urlsplit(endpoint)
        valid_port = url.port is None or url.port > 0
    except ValueError:
        return False
    if not url.hostname or not valid_port or url.username is not None or url.fragment:
        return False
    return url.scheme == "https" or url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost"}


class _NoRedirect(HTTPRedirectHandler):
    # A redirect could deliver the bearer credential to a different host.
    def redirect_request(self, req: Request, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class TraceSpan:
    span_id: str
    attributes: dict[str, Any]
    status: SpanStatus = "ok"
    error_code: str | None = None


class AgentArtsTraceRecorder:
    def __init__(
        self, run_id: str, metadata: Mapping[str, Any] | None = None, *, trace_id: str | None = None,
    ) -> None:
        secrets = self._secrets = _secret_values()
        self.trace_id = _identifier(trace_id, secrets) or uuid4().hex
        self.run_id = _redact_string(run_id, secrets)
        self.metadata: dict[str, Any] = _sanitize(metadata or {}, secrets)
        self.spans: list[dict[str, Any]] = []
        self.upload_result: dict[str, Any] = self._upload_result("local_archive")
        self._current_span: ContextVar[str | None] = ContextVar("agentarts_span", default=None)

    @contextmanager
    def span(
        self, stage: str, attributes: Mapping[str, Any] | None = None, parent_span_id: str | None = None,
    ) -> Iterator[TraceSpan]:
        parent = parent_span_id if parent_span_id is not None else self._current_span.get()
        entry = TraceSpan(uuid4().hex[:16], dict(attributes or {}))
        started_at, start = _utc_now(), perf_counter()
        token = self._current_span.set(entry.span_id)
        # Reserve the index to keep parents before their children in the archive.
        index = len(self.spans)
        self.spans.append({})
        try:
            yield entry
        except BaseException as exc:
            entry.error_code = exc.code if isinstance(exc, BlendGuardError) else "STAGE_FAILED"
            entry.status = "blocked" if entry.error_code in _BLOCKED_CODES else "error"
            raise
        finally:
            self._current_span.reset(token)
            self.spans[index] = self._span_record(
                stage, entry.status, entry.attributes, parent, started_at, _utc_now(),
                (perf_counter() - start) * 1000, entry.error_code, entry.span_id,
            )

    def record_span(
        self, stage: str, status: SpanStatus = "ok", attributes: Mapping[str, Any] | None = None,
        parent_span_id: str | None = None, *, started_at_utc: str | None = None,
        ended_at_utc: str | None = None, duration_ms: float = 0.0, error_code: str | None = None,
    ) -> dict[str, Any]:
        entry = self._span_record(
            stage, status, attributes, parent_span_id if parent_span_id is not None else self._current_span.get(),
            started_at_utc or _utc_now(), ended_at_utc or _utc_now(), duration_ms, error_code, uuid4().hex[:16],
        )
        self.spans.append(entry)
        return entry

    def _span_record(
        self, stage: str, status: SpanStatus, attributes: Mapping[str, Any] | None, parent_span_id: str | None,
        started_at_utc: str, ended_at_utc: str, duration_ms: float, error_code: str | None, span_id: str,
    ) -> dict[str, Any]:
        secrets = _secret_values(*self._secrets)
        return {
            "span_id": _identifier(span_id, secrets), "parent_span_id": _identifier(parent_span_id, secrets),
            "stage": _identifier(stage, secrets) or "redacted",
            "status": status if status in ("ok", "error", "blocked") else "error",
            "started_at_utc": _redact_string(started_at_utc, secrets),
            "ended_at_utc": _redact_string(ended_at_utc, secrets),
            "duration_ms": _duration(duration_ms), "attributes": _sanitize(attributes or {}, secrets),
            "error_code": _identifier(error_code, secrets),
        }

    def save(self, path: Path | str) -> None:
        archive = {
            "schema_version": "1.0", "trace_id": self.trace_id, "run_id": self.run_id,
            "metadata": self.metadata, "spans": self.spans, "upload": self.upload_result,
        }
        write_json(Path(path), _sanitize(archive, _secret_values(*self._secrets)))

    @classmethod
    def load(cls, path: Path | str) -> AgentArtsTraceRecorder:
        try:
            data = _read_object(Path(path))
            if (
                data["schema_version"] != "1.0" or not isinstance(data["spans"], list)
                or not isinstance(data["metadata"], dict) or not _identifier(data["trace_id"], _secret_values())
            ):
                raise ValueError
            trace = cls(data["run_id"], data["metadata"], trace_id=data["trace_id"])
            for span in data["spans"]:
                trace.spans.append(trace._span_record(
                    span["stage"], span["status"], span["attributes"], span["parent_span_id"],
                    span["started_at_utc"], span["ended_at_utc"], span["duration_ms"], span["error_code"],
                    span["span_id"],
                ))
            if isinstance(data.get("upload"), dict):
                trace.upload_result = _sanitize(data["upload"], _secret_values())
            return trace
        except (OSError, KeyError, TypeError, AttributeError, ValueError, RecursionError, ContractError):
            raise ContractError("Cannot load AgentArts Trace archive") from None

    def to_otlp_like_payload(self) -> dict[str, Any]:
        return self._payload(_secret_values(*self._secrets))

    def _payload(self, secrets: tuple[str, ...]) -> dict[str, Any]:
        return _sanitize({
            "resourceSpans": [{
                "resource": {"attributes": {"service.name": "blendguard", "run_id": self.run_id, **self.metadata}},
                "scopeSpans": [{
                    "scope": {"name": "blendguard.agentarts"},
                    "spans": [{"trace_id": self.trace_id, **span} for span in self.spans if span],
                }],
            }],
        }, secrets)

    def _upload_result(
        self, mode: str, *, http_status: int | None = None, error_code: str | None = None,
    ) -> dict[str, Any]:
        return {
            "mode": mode, "uploaded": mode == "uploaded", "upload_status": mode,
            "http_status": http_status, "error_code": error_code, "span_count": len(self.spans),
        }

    def upload(
        self, endpoint: str | None = None, api_key: str | None = None, dry_run: bool = False,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        secrets = _secret_values(*self._secrets, api_key)
        if endpoint and not _allowed_endpoint(endpoint):
            result = self._upload_result("failed", error_code="INVALID_TRACE_ENDPOINT")
        elif dry_run:
            return self._upload_result("dry_run" if endpoint else "local_archive") | {
                "dry_run": True, "payload": self._payload(secrets),
            }
        elif not endpoint:
            result = self._upload_result("local_archive")
        else:
            try:
                body = json.dumps(self._payload(secrets), allow_nan=False).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                request = Request(endpoint, data=body, headers=headers, method="POST")
                handlers = [_NoRedirect()]
                if urlsplit(endpoint).scheme == "http":
                    handlers.append(ProxyHandler({}))
                with build_opener(*handlers).open(request, timeout=timeout) as response:
                    status = response.status
                if 200 <= status < 300:
                    result = self._upload_result("uploaded", http_status=status)
                else:
                    result = self._upload_result("failed", http_status=status, error_code="TRACE_HTTP_ERROR")
            except HTTPError as exc:
                result = self._upload_result("failed", http_status=exc.code, error_code="TRACE_HTTP_ERROR")
                try:
                    exc.close()
                except OSError:
                    pass
            except Exception:
                result = self._upload_result("failed", error_code="TRACE_UPLOAD_FAILED")
        if not dry_run:
            self._secrets = secrets
            self.upload_result = result
        return dict(result)


_TOOLS = {
    "inspect_scene_summary": ("Inspect the source scene read-only.", ("source_file",)),
    "plan_local_edit": ("Plan one typed edit without executing it.", ("source_file", "instruction")),
    "execute_reviewed_plan": (
        "Execute reviewed plan bytes through the host contract and runner.",
        ("plan_path", "expected_plan_sha256", "run_dir"),
    ),
    "verify_delivery": ("Independently verify a committed delivery.", ("run_dir",)),
    "export_eval_record": ("Read one run's evaluation evidence.", ("run_dir",)),
}


def build_agentarts_tool_manifest() -> dict[str, Any]:
    tools = []
    for name, (description, required) in _TOOLS.items():
        properties = {key: {"type": "string", "minLength": 1} for key in required}
        if "expected_plan_sha256" in properties:
            properties["expected_plan_sha256"]["pattern"] = "^[A-Fa-f0-9]{64}$"
        tools.append({
            "name": name, "description": description,
            "inputSchema": {
                "type": "object", "properties": properties,
                "required": list(required), "additionalProperties": False,
            },
        })
    return {
        "schema_version": "1.0", "name": "blendguard", "tools": tools,
        "forbidden_capabilities": [
            "execute_python", "raw_bpy", "direct_source_mutation", "unverified_delivery_publish",
        ],
        "security_policy": {"require_reviewed_plan_sha256": True, "require_independent_verification": True},
    }


class AgentArtsToolGateway:
    """Dispatch to trusted host callbacks. The execution callback consumes reviewed_plan_bytes."""

    def __init__(self, callbacks: Mapping[str, Callable[..., Any]]) -> None:
        self._callbacks = dict(callbacks)

    def invoke(self, tool_name: str, arguments: Mapping[str, Any]) -> Any:
        if tool_name not in _TOOLS:
            raise PermissionDenied("Tool is outside the AgentArts allowlist")
        required = _TOOLS[tool_name][1]
        if not isinstance(arguments, Mapping) or set(arguments) != set(required):
            raise ContractError("Tool arguments do not match the manifest")
        if any(not isinstance(value, str) or not value.strip() for value in arguments.values()):
            raise ContractError("Tool arguments must be non-empty strings")
        callback = self._callbacks.get(tool_name)
        if callback is None:
            raise PermissionDenied("Tool has no authorized host callback")
        if tool_name == "execute_reviewed_plan":
            expected = arguments["expected_plan_sha256"]
            if not _SHA256.fullmatch(expected):
                raise ContractError("expected_plan_sha256 must be a 64-character SHA-256 digest")
            try:
                approved_bytes = Path(arguments["plan_path"]).read_bytes()
            except (OSError, ValueError):
                raise ContractError("Cannot read the reviewed plan file") from None
            actual = hashlib.sha256(approved_bytes).hexdigest()
            if not hmac.compare_digest(expected.lower(), actual):
                raise PermissionDenied("Reviewed plan SHA-256 does not match")
            # The callback must use these exact bytes and apply the core plan/source/contract checks.
            return callback(
                reviewed_plan_bytes=approved_bytes, expected_plan_sha256=actual, run_dir=arguments["run_dir"],
            )
        return callback(**arguments)


def _read_object(path: Path, *, optional: bool = False) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if optional:
            return {}
        raise ContractError(f"Missing evaluation artifact: {path.name}") from None
    except (OSError, ValueError, RecursionError):
        raise ContractError(f"Cannot read evaluation artifact: {path.name}") from None
    if not isinstance(data, dict):
        raise ContractError(f"Evaluation artifact must be a JSON object: {path.name}")
    return data


def _as_object(data: Any) -> dict[str, Any]:
    return data if isinstance(data, dict) else {}


def unauthorized_difference_count(report: dict[str, Any]) -> int | None:
    locality = _as_object(report.get("locality"))
    for values in (locality, report):
        for key in ("unauthorized_changes", "unauthorized_differences"):
            value = values.get(key)
            if isinstance(value, list):
                return len(value)
            if type(value) is int and value >= 0:
                return value
    return None


def _duration(value: Any) -> float | None:
    try:
        return float(value) if type(value) in (int, float) and value >= 0 and math.isfinite(value) else None
    except OverflowError:
        return None


def _run_duration(trace: dict[str, Any], result: dict[str, Any], execution: dict[str, Any]) -> float | None:
    spans = trace.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if isinstance(span, dict) and span.get("stage") == "agent" and span.get("parent_span_id") is None:
                if (duration := _duration(span.get("duration_ms"))) is not None:
                    return duration
    for report in (result, execution):
        if (duration := _duration(report.get("duration_ms"))) is not None:
            return duration
    return None


def build_eval_record(run_dir: Path | str) -> dict[str, Any]:
    run_dir = Path(run_dir)
    reports = run_dir / "reports"
    result = _read_object(run_dir / "result.json")
    verification = _read_object(reports / "independent_verification.json", optional=True)
    contract = _read_object(reports / "contract.json", optional=True)
    trace = _read_object(reports / "agentarts_trace.json", optional=True)
    execution = _as_object(result.get("execution")) or result
    trace_meta = _as_object(trace.get("metadata"))

    def passed(section: str) -> bool:
        measurement = _as_object(verification.get(section)) or _as_object(execution.get(section))
        return measurement.get("status") == "passed"

    status = result.get("status")
    verification_status = verification.get("status")
    known_statuses = ("COMMITTED", "VERIFIED", "ROLLED_BACK", "ABORTED", "FAILED")
    unauthorized = unauthorized_difference_count(verification)
    if unauthorized is None:
        unauthorized = unauthorized_difference_count(execution)
    export_enabled = _as_object(contract.get("export")).get("enabled", trace_meta.get("export_enabled"))
    if type(export_enabled) is not bool:
        export_enabled = bool(verification.get("export") or execution.get("export"))
    secrets = _secret_values()
    source_hash = contract.get("source_sha256") or trace_meta.get("source_sha256")
    return _sanitize({
        "schema_version": "1.0",
        "run_id": _identifier(result.get("run_id"), secrets) or run_dir.name,
        "status": status if status in known_statuses else "UNKNOWN",
        "execution_status": execution["status"] if execution.get("status") in known_statuses else None,
        "verification_status": verification_status if verification_status in ("VERIFIED", "FAILED") else None,
        "committed": status in ("COMMITTED", "VERIFIED"),
        "verified": verification_status == "VERIFIED",
        "target_pass": passed("targets"), "locality_pass": passed("locality"),
        "unauthorized_differences": unauthorized,
        "export_enabled": export_enabled, "export_pass": passed("export"),
        "duration_ms": _run_duration(trace, result, execution),
        "trace_id": _identifier(trace.get("trace_id"), secrets),
        "planner": _identifier(trace_meta.get("planner"), secrets),
        "source_sha256": source_hash if isinstance(source_hash, str) and _SHA256.fullmatch(source_hash) else None,
    }, secrets)


def export_agentarts_eval(
    runs_root: Path | str, output_jsonl: Path | str, summary_path: Path | str | None = None,
) -> dict[str, Any]:
    root, output = Path(runs_root), Path(output_jsonl)
    if not root.is_dir():
        raise ContractError("Evaluation runs directory does not exist")
    if summary_path is not None and Path(summary_path).resolve() == output.resolve():
        raise ContractError("Evaluation JSONL and summary require different output files")
    records = []
    for folder, directories, files in os.walk(root):
        directories[:] = sorted(directory for directory in directories if directory not in {"attempts", "reports"})
        if "result.json" in files:
            records.append(build_eval_record(folder))
            directories.clear()
    total = len(records)
    durations = [item["duration_ms"] for item in records if item["duration_ms"] is not None]
    export_runs = [item for item in records if item["export_enabled"]]
    summary = {
        "total_runs": total,
        "committed_rate": sum(item["committed"] for item in records) / total if total else 0.0,
        "verified_rate": sum(item["verified"] for item in records) / total if total else 0.0,
        "target_pass_rate": sum(item["target_pass"] for item in records) / total if total else 0.0,
        "locality_pass_rate": sum(item["locality_pass"] for item in records) / total if total else 0.0,
        "unauthorized_diff_runs": sum((item["unauthorized_differences"] or 0) > 0 for item in records),
        "export_runs": len(export_runs),
        "export_pass_rate": sum(item["export_pass"] for item in export_runs) / len(export_runs) if export_runs else 0.0,
        "duration_samples": len(durations),
        "avg_duration_ms": sum(durations) / len(durations) if durations else None,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=output.parent, encoding="utf-8", mode="w", delete=False) as stream:
            temporary = Path(stream.name)
            for item in records:
                stream.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")
        temporary.replace(output)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    if summary_path is not None:
        write_json(Path(summary_path), summary)
    return summary
