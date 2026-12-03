from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from blendguard import cli
from blendguard.agentarts import (
    AgentArtsConfig, AgentArtsPlanner, AgentArtsToolGateway, AgentArtsTraceRecorder,
    build_agentarts_tool_manifest, build_eval_record, export_agentarts_eval,
)
from blendguard.errors import ContractError, PermissionDenied, PlanningError
from blendguard.planning import DEEPSEEK_EXAMPLE, DEEPSEEK_SYSTEM_PROMPT
from blendguard.workspace import file_sha256, write_json


SECRET = "test-key-dont-log"
RAW_BODY = "raw cloud response that must never reach a report"


def fake_client(content=None, *, finish_reason="stop", usage=None, **message_fields):
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason=finish_reason,
            message=SimpleNamespace(content=json.dumps(DEEPSEEK_EXAMPLE) if content is None else content, **message_fields),
        )],
        id="chatcmpl-agentarts", model="served-model", usage=usage,
    )
    create = Mock(return_value=response)
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), create


class AgentArtsPlannerTests(unittest.TestCase):
    def test_structured_intent_configuration_and_provider_metadata(self):
        client, create = fake_client(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=9, total_tokens=21))
        with patch.dict(os.environ, {
            "AGENTARTS_MODEL": "env-model", "AGENTARTS_APP_ID": "app-1", "AGENTARTS_PROJECT_ID": "project-1",
        }, clear=True):
            planner = AgentArtsPlanner(model="selected-model", client=client)
            proposal, metadata = planner.propose("move server_03", {"objects": []}, {"code": "TARGET_FAILED"})
        self.assertEqual(proposal, DEEPSEEK_EXAMPLE)
        self.assertEqual(metadata, {
            "planner": "agentarts_huawei_cloud", "model": "served-model", "request_id": "chatcmpl-agentarts",
            "app_id": "app-1", "usage": {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21},
        })
        args = create.call_args.kwargs
        self.assertEqual(args["model"], "selected-model")
        self.assertEqual(args["max_tokens"], 4096)
        self.assertFalse(args["stream"])
        self.assertEqual(args["response_format"], {"type": "json_object"})
        self.assertEqual(args["extra_headers"], {"X-AgentArts-App-Id": "app-1", "X-Project-Id": "project-1"})
        self.assertEqual(args["messages"][0]["content"], DEEPSEEK_SYSTEM_PROMPT)
        self.assertIn("TARGET_FAILED", args["messages"][1]["content"])
        self.assertNotIn("tools", args)

    def test_cloud_client_requires_explicit_key_url_and_model(self):
        configs = [
            ({"AGENTARTS_BASE_URL": "https://example.test/v1", "DEEPSEEK_API_KEY": "other-provider"}, "AGENTARTS_API_KEY"),
            ({"AGENTARTS_API_KEY": SECRET}, "AGENTARTS_BASE_URL"),
            ({"AGENTARTS_API_KEY": SECRET, "AGENTARTS_BASE_URL": "https://example.test/v1"}, "AGENTARTS_MODEL"),
            ({"AGENTARTS_API_KEY": SECRET, "AGENTARTS_BASE_URL": "http://example.test/v1"}, "AGENTARTS_BASE_URL"),
        ]
        for env, field in configs:
            with self.subTest(field=field), patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(PlanningError, field):
                    cli._create_planner("agentarts", None).propose("plan", {})

    def test_optional_sdk_is_initialized_lazily_with_configured_timeout(self):
        client, create = fake_client()
        sdk = Mock(return_value=client)
        with (
            patch.dict(os.environ, {
                "AGENTARTS_API_KEY": SECRET, "AGENTARTS_BASE_URL": "https://example.test/v1",
                "AGENTARTS_TIMEOUT_SECONDS": "27.5", "AGENTARTS_MODEL": "model",
            }, clear=True),
            patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=sdk)}),
        ):
            planner = cli._create_planner("agentarts", None)
            sdk.assert_not_called()
            self.assertNotIn(SECRET, repr(AgentArtsConfig.from_env()))
            planner.propose("plan", {})
            planner.propose("plan", {})
            sdk.assert_called_once_with(api_key=SECRET, base_url="https://example.test/v1", timeout=27.5, max_retries=0)
            self.assertEqual(create.call_count, 2)
            self.assertNotIn("extra_headers", create.call_args.kwargs)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(AgentArtsConfig.from_env().timeout_seconds, 120.0)
        with patch.dict(os.environ, {"AGENTARTS_TIMEOUT_SECONDS": SECRET}, clear=True):
            with self.assertRaisesRegex(PlanningError, "AGENTARTS_TIMEOUT_SECONDS") as error:
                AgentArtsConfig.from_env()
            self.assertNotIn(SECRET, str(error.exception))

    def test_rejects_incomplete_json_extra_fields_invalid_types_and_tool_calls(self):
        proposal = DEEPSEEK_EXAMPLE
        cases = [
            {"finish_reason": SECRET}, {"content": RAW_BODY},
            {"content": json.dumps(proposal | {"extra": "execute_python"})},
            {"content": json.dumps(proposal | {"parameters": proposal["parameters"] | {"delta": True}})},
            {"content": json.dumps(proposal | {"parameters": proposal["parameters"] | {"delta": float("nan")}})},
            {"content": json.dumps(proposal).replace('"delta": -1', '"delta": 1, "delta": -1')},
            {"content": json.dumps(proposal | {"rationale": f"Authorization: Bearer {SECRET}"})},
            {"tool_calls": [{"function": {"name": "execute_python"}}]},
        ]
        with patch.dict(os.environ, {"AGENTARTS_API_KEY": SECRET}, clear=True):
            for index, fields in enumerate(cases):
                with self.subTest(index=index):
                    client, _ = fake_client(**fields)
                    with self.assertRaises(PlanningError) as error:
                        AgentArtsPlanner(client=client).propose("plan", {})
                    self.assert_sanitized(error.exception)

    def assert_sanitized(self, error):
        report = json.dumps(error.to_dict()) + "".join(traceback.format_exception(error))
        for sensitive in (SECRET, RAW_BODY, "Authorization: Bearer"):
            self.assertNotIn(sensitive, report)

    def test_sdk_exception_and_response_metadata_are_sanitized(self):
        client, create = fake_client()
        logger = logging.getLogger("openai._base_client")

        def cloud_failure(**kwargs):
            logger.warning("cloud error: %s Authorization: Bearer %s", RAW_BODY, SECRET)
            raise RuntimeError(f"{RAW_BODY} Authorization: Bearer {SECRET}")

        create.side_effect = cloud_failure
        with patch.dict(os.environ, {"AGENTARTS_API_KEY": SECRET}, clear=True):
            with self.assertNoLogs(logger), self.assertRaises(PlanningError) as error:
                AgentArtsPlanner(client=client).propose("plan", {})
            self.assert_sanitized(error.exception)
            self.assertIsNone(error.exception.__context__)
            create.side_effect = None
            create.return_value.id = SECRET
            create.return_value.model = RAW_BODY
            create.return_value.usage = SimpleNamespace(prompt_tokens=SECRET, total_tokens=True)
            _, metadata = AgentArtsPlanner(model="safe-model", client=client).propose("plan", {})
            self.assertEqual(metadata["model"], "safe-model")
            self.assertIsNone(metadata["request_id"])
            self.assertNotIn("usage", metadata)


class AgentArtsTraceTests(unittest.TestCase):
    def test_nested_span_redaction_archiving_and_append(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"AGENTARTS_API_KEY": SECRET}, clear=True):
            path = Path(directory) / "trace.json"
            trace = AgentArtsTraceRecorder("demo", {"secret_value": SECRET, "planner": "deterministic"})
            with trace.span("agent") as root:
                with self.assertRaisesRegex(PermissionDenied, RAW_BODY):
                    with trace.span("plan_proposal", {
                        "nested": [{"api_key": SECRET, "Authorization": SECRET, "ok": True}],
                        "accessToken": SECRET, "note": f"found {SECRET}", "raw_response": RAW_BODY,
                    }):
                        raise PermissionDenied(RAW_BODY)
            trace.save(path)
            self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))
            self.assertNotIn(RAW_BODY, path.read_text(encoding="utf-8"))
            loaded = AgentArtsTraceRecorder.load(path)
            child = loaded.spans[1]
            self.assertEqual(child["parent_span_id"], root.span_id)
            self.assertEqual((child["status"], child["error_code"]), ("blocked", "PERMISSION_DENIED"))
            self.assertEqual(child["attributes"], {"nested": [{"ok": True}], "note": "[redacted]"})
            self.assertGreaterEqual(child["duration_ms"], 0)
            self.assertTrue(child["started_at_utc"].endswith("+00:00"))
            loaded.record_span("independent_verify", parent_span_id=root.span_id)
            loaded.save(path)
            appended = AgentArtsTraceRecorder.load(path)
            self.assertEqual(appended.trace_id, trace.trace_id)
            self.assertEqual([span["stage"] for span in appended.spans], ["agent", "plan_proposal", "independent_verify"])

    def test_dry_run_no_endpoint_and_plain_http_rejection(self):
        trace = AgentArtsTraceRecorder("demo")
        trace.record_span("inspect_scene", attributes={"note": SECRET, "secret_value": SECRET})
        with patch("blendguard.agentarts.build_opener") as opener:
            preview = trace.upload(endpoint="https://collector.example.test", api_key=SECRET, dry_run=True)
            self.assertEqual(preview["upload_status"], "dry_run")
            self.assertFalse(preview["uploaded"])
            self.assertNotIn(SECRET, json.dumps(preview))
            spans = preview["payload"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
            self.assertEqual(spans[0]["trace_id"], trace.trace_id)
            self.assertEqual(spans[0]["attributes"], {"note": "[redacted]"})
            self.assertEqual(trace.upload()["mode"], "local_archive")
            for endpoint in ("http://example.test", "http://127.0.0.1.example.test", "http://localhost@elsewhere.test"):
                self.assertEqual(trace.upload(endpoint, SECRET)["error_code"], "INVALID_TRACE_ENDPOINT")
            opener.assert_not_called()

    def test_loopback_post_http_error_and_redirect(self):
        requests = []

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((self.path, self.headers["Authorization"], json.loads(
                    self.rfile.read(int(self.headers["Content-Length"])),
                )))
                status = {"/ok": 202, "/fail": 500, "/redirect": 307}[self.path]
                self.send_response(status)
                if status == 307:
                    self.send_header("Location", "/ok")
                self.end_headers()
                self.wfile.write(f"{RAW_BODY} {SECRET}".encode())

            def log_message(self, *args):
                pass

        trace = AgentArtsTraceRecorder("demo")
        trace.record_span("inspect_scene")
        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(worker.join, 5)
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}"
                ok = trace.upload(endpoint + "/ok", SECRET)
                failed = trace.upload(endpoint + "/fail", SECRET)
                redirected = trace.upload(endpoint + "/redirect", SECRET)
            finally:
                server.shutdown()
        self.assertEqual((ok["uploaded"], ok["http_status"]), (True, 202))
        self.assertEqual((failed["upload_status"], failed["http_status"], failed["error_code"]), ("failed", 500, "TRACE_HTTP_ERROR"))
        self.assertEqual((redirected["upload_status"], redirected["http_status"]), ("failed", 307))
        self.assertEqual([request[0] for request in requests], ["/ok", "/fail", "/redirect"])
        self.assertEqual(requests[0][1], f"Bearer {SECRET}")
        self.assertEqual(requests[0][2], trace.to_otlp_like_payload())
        self.assertNotIn(RAW_BODY, json.dumps(failed))
        self.assertNotIn(SECRET, json.dumps(failed))


class AgentArtsGatewayTests(unittest.TestCase):
    def test_manifest_whitelist_and_arguments(self):
        manifest = build_agentarts_tool_manifest()
        self.assertEqual(manifest["schema_version"], "1.0")
        self.assertEqual({tool["name"] for tool in manifest["tools"]}, {
            "inspect_scene_summary", "plan_local_edit", "execute_reviewed_plan", "verify_delivery", "export_eval_record",
        })
        self.assertEqual(manifest["forbidden_capabilities"], [
            "execute_python", "raw_bpy", "direct_source_mutation", "unverified_delivery_publish",
        ])
        self.assertEqual(manifest["security_policy"], {
            "require_reviewed_plan_sha256": True, "require_independent_verification": True,
        })
        inspect = Mock(return_value={"objects": []})
        gateway = AgentArtsToolGateway({"inspect_scene_summary": inspect, "execute_python": Mock()})
        self.assertEqual(gateway.invoke("inspect_scene_summary", {"source_file": "asset.blend"}), {"objects": []})
        inspect.assert_called_once_with(source_file="asset.blend")
        with self.assertRaises(ContractError):
            gateway.invoke("inspect_scene_summary", {"source_file": "a.blend", "script": "anything"})
        with self.assertRaises(PermissionDenied):
            gateway.invoke("execute_python", {})

    def test_execution_requires_exact_reviewed_bytes(self):
        execute = Mock(return_value={"status": "COMMITTED"})
        gateway = AgentArtsToolGateway({"execute_reviewed_plan": execute})
        with TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.json"
            write_json(plan, {"status": "READY"})
            original = plan.read_bytes()
            arguments = {"plan_path": str(plan), "expected_plan_sha256": file_sha256(plan), "run_dir": "run"}
            with self.assertRaises(ContractError):
                gateway.invoke("execute_reviewed_plan", arguments | {"expected_plan_sha256": "bad"})
            with self.assertRaises(ContractError):
                gateway.invoke("execute_reviewed_plan", {"plan_path": str(plan), "run_dir": "run"})
            self.assertEqual(gateway.invoke("execute_reviewed_plan", arguments), {"status": "COMMITTED"})
            execute.assert_called_once_with(
                expected_plan_sha256=arguments["expected_plan_sha256"], run_dir="run", reviewed_plan_bytes=original,
            )
            write_json(plan, {"status": "READY", "extra": "changed"})
            with self.assertRaises(PermissionDenied):
                gateway.invoke("execute_reviewed_plan", arguments)
            self.assertEqual(execute.call_count, 1)


class AgentArtsEvalTests(unittest.TestCase):
    def test_exports_verified_rolled_back_and_failed_runs_using_trusted_sections(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"AGENTARTS_API_KEY": SECRET}, clear=True):
            root = Path(directory)
            verified = root / "a-verified"
            rolled_back = root / "b-rolled-back"
            failed = root / "c-failed"
            passed = {"status": "passed"}
            rejected = {"status": "failed"}
            write_json(verified / "result.json", {"status": "COMMITTED", "execution": {"status": "COMMITTED", "targets": rejected}})
            write_json(verified / "reports" / "independent_verification.json", {
                "status": "VERIFIED", "targets": passed, "locality": passed | {"unauthorized_changes": []}, "export": passed,
            })
            contract = {"source_sha256": "a" * 64, "export": {"enabled": True}}
            write_json(verified / "reports" / "contract.json", contract)
            trace = AgentArtsTraceRecorder("a-verified", {"planner": "agentarts_huawei_cloud"})
            trace.record_span("agent", duration_ms=10)
            trace.record_span("independent_verify", duration_ms=500)
            trace.save(verified / "reports" / "agentarts_trace.json")
            write_json(rolled_back / "result.json", {
                "status": "ROLLED_BACK", "duration_ms": 20, "targets": passed,
                "locality": rejected | {"unauthorized_changes": [{"secret": SECRET}]},
            })
            write_json(rolled_back / "reports" / "contract.json", contract)
            write_json(failed / "result.json", {
                "status": "FAILED", "execution": {"status": "ABORTED", "error": {"message": RAW_BODY}},
            })
            write_json(failed / "attempts" / "attempt_001" / "result.json", {"status": "COMMITTED"})
            output, summary_path = root / "eval.jsonl", root / "summary.json"
            summary = export_agentarts_eval(root, output, summary_path)
            self.assertEqual(summary, json.loads(summary_path.read_text(encoding="utf-8")))
            content = output.read_text(encoding="utf-8")
            self.assertNotIn(SECRET, content)
            self.assertNotIn(RAW_BODY, content)
            records = [json.loads(line) for line in content.splitlines()]
            self.assertEqual([item["status"] for item in records], ["COMMITTED", "ROLLED_BACK", "FAILED"])
            self.assertEqual(records[0]["verification_status"], "VERIFIED")
            self.assertEqual(records[0]["trace_id"], trace.trace_id)
            self.assertEqual(records[0], build_eval_record(verified))
            self.assertEqual(summary, {
                "total_runs": 3, "committed_rate": 1 / 3, "verified_rate": 1 / 3,
                "target_pass_rate": 2 / 3, "locality_pass_rate": 1 / 3, "unauthorized_diff_runs": 1,
                "export_runs": 2, "export_pass_rate": 1 / 2, "duration_samples": 2, "avg_duration_ms": 15.0,
            })
            self.assertEqual(export_agentarts_eval(verified, output)["total_runs"], 1)


class AgentArtsCLITests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source.blend"
        self.source.write_bytes(b"source stays unchanged")
        self.run_dir = self.root / "runs" / "job"
        self.trace_path = self.run_dir / "reports" / "agentarts_trace.json"
        self.agent_args = [
            "agent", "--source", str(self.source), "--run-dir", str(self.run_dir),
            "--instruction", "create box Fixture, dimensions [1, 1, 1], at [0, 0, 0]",
            "--planner", "deterministic", "--blender", "fake-blender", "--no-inspect-cache", "--no-export",
        ]
        self.enterContext(patch.dict(os.environ, {"AGENTARTS_API_KEY": SECRET}, clear=True))
        self.enterContext(patch.object(cli, "_inspect_scene", return_value={"blender_version": "test", "unit_settings": {}}))

    def invoke(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["blendguard", *args]), redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main()
            except SystemExit as exit:
                self.assertEqual(exit.code, code, out.getvalue() + err.getvalue())
            else:
                self.assertEqual(code, 0)
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
        return out.getvalue()

    def test_plan_only_trace_archive_and_dry_run(self):
        self.invoke(*self.agent_args, "--agentarts-trace", "--agentarts-upload-trace")
        self.assertFalse(self.run_dir.exists())
        path = self.run_dir.with_suffix(".plan.json.trace.json")
        trace = AgentArtsTraceRecorder.load(path)
        self.assertEqual(trace.upload_result["upload_status"], "local_archive")
        self.assertEqual([span["stage"] for span in trace.spans], ["agent", "inspect_scene", "plan_proposal", "compile_contract"])
        self.assertEqual(trace.metadata["source_sha256"], file_sha256(self.source))
        before = path.read_bytes()
        preview = json.loads(self.invoke("agentarts", "upload-trace", "--trace", str(path), "--dry-run"))
        self.assertTrue(preview["dry_run"])
        self.assertIn("resourceSpans", preview["payload"])
        self.assertEqual(path.read_bytes(), before)

    def mock_runner(self, request, blender, timeout):
        attempt = Path(request["run_dir"])
        for directory in ("input", "reports", "export", "delivery"):
            (attempt / directory).mkdir(parents=True, exist_ok=True)
        write_json(attempt / "reports" / "contract.json", request["contract"])
        return 0, {"status": "COMMITTED", "targets": {"status": "passed"}, "locality": {"status": "passed"}}

    def mock_verify(self, command, **kwargs):
        result_path = Path(command[command.index("--result") + 1])
        write_json(result_path, {"status": "VERIFIED", "locality": {"status": "passed", "unauthorized_changes": []}})
        return subprocess.CompletedProcess(command, 0)

    def test_retry_records_each_attempt_without_promoting_a_rolled_back_delivery(self):
        def runner(request, blender, timeout):
            if Path(request["run_dir"]).name == "attempt_001":
                return 2, {
                    "status": "ROLLED_BACK", "reason": "VALIDATION_FAILED",
                    "targets": {"status": "failed"}, "locality": {"status": "passed"},
                }
            return self.mock_runner(request, blender, timeout)

        with patch.object(cli, "run_blender_request", side_effect=runner):
            self.invoke(*self.agent_args, "--execute", "--agentarts-trace", "--retry-budget", "1")
        trace = AgentArtsTraceRecorder.load(self.trace_path)
        attempts = {
            (span["attributes"]["attempt"], span["stage"]): span
            for span in trace.spans if "attempt" in span["attributes"]
        }
        self.assertEqual(len(attempts), 8)
        self.assertEqual(attempts[1, "attempt_runner"]["status"], "blocked")
        self.assertEqual(attempts[1, "promote_delivery"]["status"], "blocked")
        self.assertFalse(attempts[2, "attempt_plan"]["attributes"]["reused_initial_plan"])
        self.assertEqual(attempts[2, "promote_delivery"]["status"], "ok")

    def test_retry_planning_error_marks_unreached_stages_blocked(self):
        planner = cli._create_planner("deterministic", None)
        proposal = planner.propose(self.agent_args[self.agent_args.index("--instruction") + 1], {})
        planner.propose = Mock(side_effect=[proposal, PlanningError("Retry planning failed")])
        runner = Mock(return_value=(2, {
            "status": "ROLLED_BACK", "reason": "VALIDATION_FAILED",
            "targets": {"status": "failed"}, "locality": {"status": "passed"},
        }))
        with patch.object(cli, "_create_planner", return_value=planner), patch.object(cli, "run_blender_request", runner):
            self.invoke(*self.agent_args, "--execute", "--agentarts-trace", "--retry-budget", "1", code=2)
        trace = AgentArtsTraceRecorder.load(self.trace_path)
        self.assertEqual(
            [(span["stage"], span["status"]) for span in trace.spans if span["attributes"].get("attempt") == 2],
            [("attempt_plan", "error"), ("attempt_compile", "blocked"),
             ("attempt_runner", "blocked"), ("promote_delivery", "blocked")],
        )
        self.assertEqual(runner.call_count, 1)
        self.assertFalse((self.run_dir / "delivery").exists())

    def test_run_trace_upload_failure_verify_append_manifest_and_export(self):
        with (
            patch.object(cli, "run_blender_request", side_effect=self.mock_runner),
            patch.dict(os.environ, {"AGENTARTS_TRACE_ENDPOINT": "http://cloud.example.test"}),
        ):
            transaction = json.loads(self.invoke(*self.agent_args, "--execute", "--agentarts-upload-trace"))
        self.assertEqual(transaction["status"], "COMMITTED")
        trace = AgentArtsTraceRecorder.load(self.trace_path)
        self.assertEqual(trace.upload_result["upload_status"], "failed")
        spans = {span["stage"]: span for span in trace.spans}
        parent = spans["execute_session"]["span_id"]
        for name in ("attempt_plan", "attempt_compile", "attempt_runner", "promote_delivery"):
            self.assertEqual(spans[name]["parent_span_id"], parent)
        with patch.object(cli.subprocess, "run", side_effect=self.mock_verify):
            self.invoke("verify", "--run-dir", str(self.run_dir), "--blender", "fake-blender")
        verified_trace = AgentArtsTraceRecorder.load(self.trace_path)
        self.assertEqual(verified_trace.trace_id, trace.trace_id)
        verification = verified_trace.spans[-1]
        self.assertEqual((verification["stage"], verification["status"]), ("independent_verify", "ok"))
        self.assertEqual(verification["parent_span_id"], spans["agent"]["span_id"])
        self.assertEqual(verification["attributes"]["status"], "VERIFIED")
        self.assertEqual(verification["attributes"]["unauthorized_differences"], 0)
        self.assertGreaterEqual(verification["attributes"]["duration_ms"], 0)
        # An unsuccessful new verifier process must not reuse the preceding success in the Trace.
        with patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            self.invoke("verify", "--run-dir", str(self.run_dir), "--blender", "fake-blender", code=1)
        self.assertEqual(AgentArtsTraceRecorder.load(self.trace_path).spans[-1]["error_code"], "VERIFIER_NO_RESULT")
        manifest = self.root / "manifest.json"
        output, summary = self.root / "eval.jsonl", self.root / "summary.json"
        self.invoke("agentarts", "manifest", "--output", str(manifest))
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), build_agentarts_tool_manifest())
        metrics = json.loads(self.invoke(
            "agentarts", "export-eval", "--runs-dir", str(self.run_dir.parent),
            "--output", str(output), "--summary", str(summary),
        ))
        self.assertEqual(metrics["verified_rate"], 1)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["trace_id"], trace.trace_id)
        self.assertEqual(self.source.read_bytes(), b"source stays unchanged")


if __name__ == "__main__":
    unittest.main()
