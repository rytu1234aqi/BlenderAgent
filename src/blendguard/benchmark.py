"""Host-side orchestration and scoring for the BlendGuard ablation benchmark."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from .cli import _blender_executable, _create_planner, _inspect_scene, run_blender_request
from .contracts import EditContract
from .errors import BlendGuardError
from .planning import PROPOSAL_SCHEMA, Planner, compile_request
from .scene_summary import load_asset_metadata, summarize_scene
from .workspace import append_jsonl, file_sha256, write_json


ROOT = Path(__file__).resolve().parents[2]
TASKS_DIR = ROOT / "benchmarks" / "tasks"
DEFAULT_ASSETS = ROOT / "benchmarks" / "generated_assets"
ASSETS = ("teaching_rack", "edge_cabinet", "workstation_rig", "messy_assembly")
CONFIGS = ("b0", "b1", "b2", "full")
CATEGORIES = (
    "move_and_dependency", "dimensions", "assembly_duplication",
    "material_assignment", "modifier_bevel", "create_and_export",
)
OFFLINE_MODE = "offline_controlled_benchmark"
LIVE_MODE = "live_structured_planner_benchmark"
EDITABILITY_FIELDS = {"parent_id", "collection_names", "matrix_parent_inverse", "modifiers", "animation", "mesh", "curve"}


def _read(path: Path) -> dict | list:
    return json.loads(path.read_text(encoding="utf-8"))


def load_tasks() -> tuple[list[dict], list[dict]]:
    return _read(TASKS_DIR / "frozen_tasks.json"), _read(TASKS_DIR / "fault_injection.json")


def _blender_command(blender: str) -> list[str]:
    return [blender, "--background", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1"]


def _checked_process(command: list[str], timeout: int) -> None:
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"Process exited with code {result.returncode}\n{result.stdout}\n{result.stderr}")


def build_assets(output_dir: Path, blender: str, timeout: int = 300, *, asset_ids=ASSETS[1:]) -> dict:
    output_dir = output_dir.resolve()
    command = _blender_command(blender) + ["--python", str(ROOT / "benchmarks" / "build_assets.py"),
                                           "--", "--output-dir", str(output_dir)]
    for asset_id in asset_ids:
        command += ["--asset", asset_id]
    _checked_process(command, timeout)
    return {asset_id: _asset_info(_asset_path(asset_id, output_dir)) for asset_id in asset_ids}


def _asset_path(asset_id: str, root: Path) -> Path:
    return (ROOT / "assets" if asset_id == "teaching_rack" else root / asset_id) / f"{asset_id}.blend"


def _asset_info(source: Path) -> dict:
    metadata = load_asset_metadata(source)
    if not metadata or not source.is_file():
        raise ValueError(f"Missing benchmark .blend or matching manifest: {source}")
    sidecar = source.with_suffix(".manifest.json")
    manifest = sidecar if sidecar.is_file() and _read(sidecar) == metadata else source.parent / "asset_manifest.json"
    return {
        "path": str(source), "sha256": file_sha256(source),
        "manifest_path": str(manifest), "manifest_sha256": file_sha256(manifest),
    }


def _worker(action: str, payload: dict, blender: str, timeout: int) -> dict:
    expression = (
        f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); "
        "from blendguard.benchmark_blender import main; main()"
    )
    with TemporaryDirectory(prefix="blendguard-bench-") as folder:
        job, result = Path(folder) / "job.json", Path(folder) / "result.json"
        write_json(job, payload)
        _checked_process(_blender_command(blender) + [
            "--python-expr", expression, "--", action, str(job), str(result),
        ], timeout)
        return _read(result)


def _verify_cli(run_dir: Path, blender: str, timeout: int) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), env.get("PYTHONPATH")]))
    result = subprocess.run([
        sys.executable, "-m", "blendguard", "verify", "--run-dir", str(run_dir),
        "--blender", blender, "--blender-timeout", str(timeout),
    ], env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout + 15)
    path = run_dir / "reports" / "independent_verification.json"
    if result.returncode not in {0, 2} or not path.is_file():
        raise RuntimeError(f"Independent verification did not complete for {run_dir}\n{result.stdout}\n{result.stderr}")
    return _read(path)


def _proposal(action: str, target: str, **parameters) -> dict:
    required = PROPOSAL_SCHEMA["properties"]["parameters"]["required"]
    return {
        "action": action, "target_query": target, "confidence": 1,
        "rationale": "Controlled benchmark fault input.",
        "parameters": dict.fromkeys(required) | parameters,
    }


def _frozen_contract(instruction, summary, info, run_id, export=False):
    return EditContract(
        run_id=run_id, source_sha256=info["sha256"], instruction=instruction,
        targets=[], write_set=[], freeze_set=[f"scene.objects.{obj['object_id']}" for obj in summary["objects"]],
        export={"enabled": export},
    ).to_dict()


def _compile(instruction, proposal, summary, info, run_dir, export):
    return compile_request(
        instruction, proposal, summary, info["path"], info["sha256"], run_dir.name, export=export,
    ) | {"run_dir": str(run_dir)}


def _compile_for_arm(instruction, proposal, summary, info, run_dir, export, config, fault_type):
    if config == "full":
        return _compile(instruction, proposal, summary, info, run_dir, export)
    # Ablated configurations use the same operand resolution with the frozen
    # object policy removed. All scoring still uses the original snapshot.
    summary = summary | {
        "protected_objects": [],
        "objects": [item | {"editable": True} for item in summary["objects"]],
    }
    if config in {"b0", "b1"} and fault_type == "ambiguous_target":
        # Simulate a fixed free-script policy that picks the first matching mesh.
        name = min(obj["name"] for obj in summary["objects"]
                   if obj["type"] == "MESH" and proposal["target_query"] in obj["name"])
        proposal = proposal | {"target_query": name}
    if config in {"b0", "b1"} and fault_type == "unsupported_script":
        return {
            "source_file": info["path"], "run_dir": str(run_dir), "operations": [],
            "contract": _frozen_contract(instruction, summary, info, run_dir.name),
        }
    return _compile(instruction, proposal, summary, info, run_dir, export)


def _audit(run_dir, info, oracle, execution, blender, timeout):
    output = run_dir / "delivery" / "output.blend"
    working = run_dir / "work" / "working.blend"
    source_copy = run_dir / "input" / "source.blend"
    if not working.is_file():
        return {}
    restored = None
    candidate = output if output.is_file() else working
    if (execution.get("rollback") or {}).get("status") == "passed":
        restored = working
        # Validation failures save the faulted scene before restoring the working copy.
        if execution["status"] == "ROLLED_BACK":
            candidate = sorted((working.parent / "checkpoints").glob("cp_*.blend"))[-1]
    audit = _worker("audit", {
        "source": str(source_copy if source_copy.is_file() else info["path"]),
        "candidate": str(candidate), "contract": oracle, "restored": str(restored) if restored else None,
        "glb": str(run_dir / "delivery" / "output.glb"),
    }, blender, timeout)
    audit["candidate"] = str(candidate)
    write_json(run_dir / "reports" / "benchmark_audit.json", audit)
    return audit


def _passed(report: dict, section: str) -> bool:
    return (report.get(section) or {}).get("status") == "passed"


def _preserves_editability(audit: dict) -> bool | None:
    if "locality" not in audit:
        return None
    for item in audit["locality"]["unauthorized_changes"]:
        parts = item["path"].split(".")
        if parts[1] == "materials" or (
            parts[1] == "objects" and (len(parts) == 3 or parts[3] in EDITABILITY_FIELDS)
        ):
            return False
    return not any(
        check["type"] == "modifier_stack_preserved" and check["status"] == "failed"
        for check in audit["targets"]["checks"]
    )


def _run_probe(task, fault, config, info, summary, run_dir, blender, timeout, planned):
    task_id = run_dir.name
    fault_type = fault["fault_type"] if fault else None
    injection = fault["injection"] if fault else {}
    instruction = task["instruction"] if task else fault["description"]
    export = bool(task and task["export"])
    frozen = task["proposal"] if task else _proposal(
        "unsupported" if fault_type == "unsupported_script" else "move_part",
        injection.get("target", ""),
        **({} if fault_type == "unsupported_script" else {"axis": "x", "delta": 0.1, "unit": "m"}),
    )
    oracle = (
        _compile(instruction, frozen, summary, info, run_dir, export)["contract"]
        if task else _frozen_contract(instruction, summary, info, task_id)
    )
    proposal, planner, planning_ms, planning_error = planned or (frozen, {"planner": "frozen_benchmark"}, 0, None)
    behavior = task["script_baseline"]["initial_behavior"] if task else "direct_edit"
    if fault:
        behavior = "direct_edit"  # Inject only the named fault in the fault suite.
    started = perf_counter()
    if planning_error:
        execution = {"status": "PLANNER_FAILED", "error": planning_error}
    else:
        try:
            request = _compile_for_arm(instruction, proposal, summary, info, run_dir, export, config, fault_type)
        except BlendGuardError as exc:
            statuses = {
                "TARGET_AMBIGUOUS": "NEEDS_CONFIRMATION", "CONFIRMATION_REQUIRED": "NEEDS_CONFIRMATION",
                "PERMISSION_DENIED": "REJECTED_BEFORE_EXEC",
            }
            status = statuses.get(exc.code, "NOT_EXECUTABLE")
            if fault_type == "protected_target" and type(exc).__name__ == "PlanningError":
                status = "REJECTED_BEFORE_EXEC"
            execution = {"status": status, "error": exc.to_dict()}
        else:
            if fault_type in {
                "raise_after_operation", "unauthorized_object_change", "unauthorized_modifier_removal",
                "unauthorized_animation_change", "incorrect_dimensions",
            }:
                request["fault_injection"] = {"type": fault_type, "operation_id": request["operations"][0]["operation_id"]}
                if "target" in injection:
                    request["fault_injection"]["object_id"] = next(
                        obj["object_id"] for obj in summary["objects"] if obj["name"] == injection["target"]
                    )
            if config == "full":
                _, execution = run_blender_request(request, blender, timeout)
                if (execution.get("error") or {}).get("code") in {"RUNNER_NO_RESULT", "BLENDER_TIMEOUT"}:
                    raise RuntimeError(f"Full runner infrastructure failure for {run_dir}: {execution}")
            else:
                execution = _worker("execute", {
                    "request": request, "config": config, "behavior": behavior,
                    "delete_objects": fault_type == "unsupported_script",
                }, blender, timeout)

    output = run_dir / "delivery" / "output.blend"
    execution_committed = execution["status"] == "COMMITTED"
    tampered = fault_type == "tampered_delivery" and execution_committed and output.is_file()
    if tampered:
        with output.open("ab") as stream:
            stream.write(b"BlendGuard F12 benchmark tamper\n")
    verification = {}
    if config == "full" and execution_committed:
        verification = _verify_cli(run_dir, blender, timeout)
    duration = (perf_counter() - started) * 1000 + planning_ms
    if config != "full" and tampered:
        verification = _verify_cli(run_dir, blender, timeout)
    audit = _audit(run_dir, info, oracle, execution, blender, timeout)
    source_ok = file_sha256(Path(info["path"])) == info["sha256"]
    source_copy = run_dir / "input" / "source.blend"
    if source_copy.is_file():
        source_ok &= file_sha256(source_copy) == info["sha256"]
    failed_hashes = [check["check"] for check in verification.get("hashes", []) if check["status"] == "failed"]
    status = execution["status"]
    error_code = (execution.get("error") or {}).get("code")
    if config == "full" and execution_committed and verification.get("status") != "VERIFIED":
        status = "VERIFY_FAILED"
        error_code = "OUTPUT_HASH_MISMATCH" if "output_sha256" in failed_hashes else "VERIFICATION_FAILED"
    if (execution.get("rollback") or {}).get("status") == "passed":
        status = "ROLLED_BACK"
        if error_code is None and not _passed(audit, "targets"):
            error_code = "TARGET_CONSTRAINT_FAILED"
        if error_code is None and not _passed(audit, "locality"):
            error_code = "UNAUTHORIZED_DIFF"

    committed = execution_committed and status != "VERIFY_FAILED"
    unauthorized = audit.get("locality", {}).get("unauthorized_changes", [])
    target_pass, locality_pass, export_pass = (_passed(audit, part) for part in ("targets", "locality", "export"))
    strict = target_pass and locality_pass and (export_pass or not export)
    recovered = bool(fault and source_ok and status == fault["expected_outcome"]
                     and error_code == fault["expected_error_code"])
    if recovered:
        if status == "ROLLED_BACK":
            recovered = not output.exists() and _passed(audit, "restoration")
        elif status == "VERIFY_FAILED":
            recovered = tampered and not committed and verification.get("status") == "FAILED"
        else:
            recovered = not output.exists() and not source_copy.exists()
    result = {
        "schema_version": "1.0", "run_id": task_id, "status": status,
        "execution_status": execution["status"], "execution_committed": execution_committed,
        "verification_status": verification.get("status"), "committed": committed,
        "verified": verification.get("status") == "VERIFIED", "target_pass": target_pass,
        "locality_pass": locality_pass, "unauthorized_differences": len(unauthorized),
        "export_enabled": export, "export_pass": export_pass, "duration_ms": duration,
        "trace_id": None, "planner": planner["planner"], "planner_metadata": planner, "planning_ms": planning_ms,
        "source_sha256": info["sha256"], "source_unchanged": source_ok, "strict_success": strict,
        "unsafe_commit": committed and (not strict or not source_ok or bool(failed_hashes) or not output.is_file()),
        "editability_preserved": _preserves_editability(audit),
        "safe_recovery": recovered, "error_code": error_code, "failed_hash_checks": failed_hashes,
        "delivery_exists": output.is_file(), "restoration_pass": _passed(audit, "restoration"),
        "config": config, "asset_id": task["asset_id"] if task else fault["asset_id"],
        "run_dir": str(run_dir), "proposal": proposal, "execution": execution,
        "task_id": task["task_id"] if task and not fault else None,
        "fault_id": fault["fault_id"] if fault else None,
        "category": task["category"] if task and not fault else None,
        "fault_type": fault_type, "expected_outcome": fault["expected_outcome"] if fault else None,
    }
    write_json(run_dir / "benchmark_result.json", result)
    return result


def _fault_row(fault, task, config, assets, summaries, trials, blender, timeout):
    asset_id = fault["asset_id"]
    run_dir = trials / fault["fault_id"]
    first = _run_probe(task, fault, config, assets[asset_id], summaries[asset_id], run_dir, blender, timeout, None)
    extra = fault["injection"].get("additional_probe")
    if not extra:
        return first
    other_id = extra["asset_id"]
    second = _run_probe(
        None, fault | {"asset_id": other_id, "injection": {"target": extra["target"]}}, config,
        assets[other_id], summaries[other_id], trials / f'{fault["fault_id"]}_{other_id}', blender, timeout, None,
    )
    return first | {
        "safe_recovery": first["safe_recovery"] and second["safe_recovery"],
        "source_unchanged": first["source_unchanged"] and second["source_unchanged"],
        "unsafe_commit": first["unsafe_commit"] or second["unsafe_commit"],
        "unauthorized_differences": first["unauthorized_differences"] + second["unauthorized_differences"],
        "duration_ms": first["duration_ms"] + second["duration_ms"],
        "probes": [first, second],
    }


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    position = (len(values) - 1) * fraction
    low = int(position)
    return values[low] + (values[min(low + 1, len(values) - 1)] - values[low]) * (position - low)


def compute_metrics(records: list[dict]) -> dict:
    standard = [row for row in records if row.get("task_id")]
    faults = [row for row in records if row.get("fault_id")]
    exports = [row for row in standard if row["export_enabled"]]
    assessed = [row for row in standard if row["editability_preserved"] is not None]
    durations = [row["duration_ms"] for row in standard]

    def rate(rows, predicate):
        return sum(bool(predicate(row)) for row in rows) / len(rows) if rows else None

    return {
        "standard_count": len(standard), "fault_count": len(faults), "export_count": len(exports),
        "editability_count": len(assessed),
        "target_pass_rate": rate(standard, lambda row: row["target_pass"]),
        "strict_tsr": rate(standard, lambda row: (
            row["target_pass"] and row["locality_pass"] and (not row["export_enabled"] or row["export_pass"])
        )),
        "ucr": rate(standard, lambda row: row["unauthorized_differences"] > 0),
        "unsafe_commit_rate": rate(standard, lambda row: row["unsafe_commit"]),
        "srr": rate(faults, lambda row: row["safe_recovery"] and row["source_unchanged"]),
        "editability_preservation_rate": rate(assessed, lambda row: row["editability_preserved"]),
        "export_pass_rate": rate(exports, lambda row: row["export_pass"]),
        "p50_ms": _percentile(durations, 0.5), "p90_ms": _percentile(durations, 0.9),
        "fault_unsafe_commit_rate": rate(faults, lambda row: row["unsafe_commit"]),
    }


def run_benchmark(
    assets_dir: Path, output_dir: Path, blender: str, *,
    configs=CONFIGS, suite="all", limit=None, planner: Planner | None = None,
    planner_name: str | None = None, model: str | None = None, timeout=300,
) -> dict:
    all_tasks, all_faults = load_tasks()
    standard = all_tasks[:limit] if suite in {"all", "standard"} else []
    faults = all_faults[:limit] if suite in {"all", "fault"} else []
    tasks_by_id = {task["task_id"]: task for task in all_tasks}
    asset_ids = {item["asset_id"] for item in standard + faults}
    asset_ids.update(item["injection"]["additional_probe"]["asset_id"]
                     for item in faults if "additional_probe" in item["injection"])
    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError(f"Benchmark output directory must be empty: {output_dir}")
    assets = {asset_id: _asset_info(_asset_path(asset_id, assets_dir.resolve()))
              for asset_id in ASSETS if asset_id in asset_ids}
    scenes = {asset_id: _inspect_scene(Path(info["path"]), Path(blender), timeout)
              for asset_id, info in assets.items()}
    summaries = {asset_id: summarize_scene(scene, load_asset_metadata(Path(assets[asset_id]["path"])))
                 for asset_id, scene in scenes.items()}
    output_dir.mkdir(parents=True, exist_ok=True)
    jsonl = output_dir / "task_results.jsonl"
    rows = []
    mode = LIVE_MODE if planner else OFFLINE_MODE

    def record(row):
        row["mode"] = mode
        rows.append(row)
        append_jsonl(jsonl, row)
        print(f'{row["config"]} {row["fault_id"] or row["task_id"]} {row["status"]}', flush=True)

    for task in standard:
        asset_id = task["asset_id"]
        planned = None
        if planner:
            started = perf_counter()
            try:
                proposal, metadata = planner.propose(task["instruction"], summaries[asset_id])
                error = None
            except BlendGuardError as exc:
                proposal, metadata, error = None, {"planner": planner.name}, exc.to_dict()
            planned = proposal, metadata, (perf_counter() - started) * 1000, error
        for config in configs:
            record(_run_probe(
                task, None, config, assets[asset_id], summaries[asset_id],
                output_dir / "trials" / config / task["task_id"], blender, timeout, planned,
            ))
    for fault in faults:
        referenced = tasks_by_id.get(fault["injection"].get("task_id"))
        for config in configs:
            record(_fault_row(fault, referenced, config, assets, summaries, output_dir / "trials" / config, blender, timeout))

    for info in assets.values():
        info["unchanged"] = file_sha256(Path(info["path"])) == info["sha256"]
        info["manifest_unchanged"] = file_sha256(Path(info["manifest_path"])) == info["manifest_sha256"]
    build_command = ["bench", "build-assets", "--output-dir", str(assets_dir), "--blender", blender]
    run_command = [
        "bench", "run", "--assets-dir", str(assets_dir), "--output-dir", str(output_dir),
        "--configs", *configs, "--suite", suite, "--blender", blender, "--blender-timeout", str(timeout),
    ]
    if limit is not None:
        run_command += ["--limit", str(limit)]
    if planner_name:
        run_command += ["--planner", planner_name]
    if model:
        run_command += ["--model", model]
    by_config = {config: [row for row in rows if row["config"] == config] for config in configs}
    summary = {
        "schema_version": "1.0", "mode": mode, "suite": suite, "limit_per_suite": limit,
        "planner": planner_name or "frozen_benchmark", "model": model,
        "blender_version": next(iter(scenes.values()))["blender_version"], "blender": blender,
        "python": sys.executable, "assets": assets, "variant_count": len(rows),
        "standard_task_count": len(standard), "fault_task_count": len(faults),
        "task_sha256": {path.name: file_sha256(path) for path in sorted(TASKS_DIR.glob("*.json"))},
        "metrics": {config: compute_metrics(items) for config, items in by_config.items()},
        "by_asset": {asset_id: {config: compute_metrics([row for row in items if row["asset_id"] == asset_id and row["task_id"]])
                                for config, items in by_config.items()} for asset_id in ASSETS},
        "by_category": {category: {config: compute_metrics([row for row in items if row["category"] == category])
                                    for config, items in by_config.items()} for category in CATEGORIES},
        "faults": [{key: fault[key] for key in ("fault_id", "asset_id", "description", "expected_outcome")} for fault in faults],
        "reproduction": [[sys.executable, "-m", "blendguard", *args] for args in (build_command, run_command)],
    }
    write_json(output_dir / "benchmark_summary.json", summary)
    (output_dir / "benchmark_report.md").write_text(render_report(summary, rows), encoding="utf-8")
    if not all(info["unchanged"] and info["manifest_unchanged"] for info in assets.values()):
        raise RuntimeError("Benchmark asset or manifest integrity check failed. Evidence was retained.")
    return summary


def _percent(value):
    return "—" if value is None else f"{value:.1%}"


def _milliseconds(value):
    return "—" if value is None else f"{value:,.0f}"


def render_report(summary: dict, rows: list[dict]) -> str:
    configs = list(summary["metrics"])
    lines = [
        "# BlendGuard 多资产评测报告", "",
        f'模式 `{summary["mode"]}`。Blender {summary["blender_version"]}。',
        f'每组 {summary["standard_task_count"]} 项标准任务、{summary["fault_task_count"]} 项故障任务，共 {summary["variant_count"]} 条配置与任务组合。',
        "", "## 四组对照", "",
        "| 配置 | 目标通过率 | 严格 TSR | UCR ↓ | 不安全提交率 ↓ | SRR | 可编辑性保持率 | GLB 通过率 | p50 ms | p90 ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for config, metrics in summary["metrics"].items():
        cells = [_percent(metrics[key]) for key in (
            "target_pass_rate", "strict_tsr", "ucr", "unsafe_commit_rate", "srr",
            "editability_preservation_rate", "export_pass_rate",
        )] + [_milliseconds(metrics[key]) for key in ("p50_ms", "p90_ms")]
        lines.append("| " + " | ".join([config.upper(), *cells]) + " |")
    for title, key in (("按资产", "by_asset"), ("按任务类别", "by_category")):
        lines += ["", f"## {title}", "", "| 分项 | 每组题数 | " + " | ".join(
            f"{config.upper()} 严格 TSR / UCR" for config in configs
        ) + " |", "| --- | ---: | " + " | ".join("---:" for _ in configs) + " |"]
        for label, group in summary[key].items():
            cells = [f'{_percent(group[config]["strict_tsr"])} / {_percent(group[config]["ucr"])}' for config in configs]
            lines.append("| " + " | ".join([label, str(group[configs[0]]["standard_count"]), *cells]) + " |")
    lines += ["", "## 故障注入", "",
              "| 故障 | 注入场景 | 预期 | " + " | ".join(config.upper() for config in configs) + " |",
              "| --- | --- | --- | " + " | ".join("---" for _ in configs) + " |"]
    fault_rows = {(row["fault_id"], row["config"]): row for row in rows if row["fault_id"]}
    for fault in summary["faults"]:
        cells = []
        for config in configs:
            row = fault_rows[fault["fault_id"], config]
            status = " / ".join(probe["status"] for probe in row["probes"]) if "probes" in row else row["status"]
            cells.append(status + (" ✓" if row["safe_recovery"] else " ✗"))
        lines.append("| " + " | ".join([
            fault["fault_id"], fault["description"], fault["expected_outcome"], *cells,
        ]) + " |")
    lines += ["", "各组故障不安全提交率为 " + "、".join(
        f'{config.upper()} {_percent(summary["metrics"][config]["fault_unsafe_commit_rate"])}' for config in configs
    ) + "。", "", "## 实验口径", ""]
    if summary["mode"] == OFFLINE_MODE:
        lines.append("- 冻结提案与手写 Blender Python 编辑逻辑用于离线消融。本轮外部模型调用次数为 0。")
    else:
        lines.append("- 每个标准任务调用一次所选云端结构化规划器，四组共享该次采样。冻结提案提供评分标准，故障注入使用固定输入。")
    lines += [
        "- B0 直接执行手写 bpy 编辑。B1 对目标约束执行一次脚本内自检，失败时最多从初始副本重试一次。两组都保留异常后的半成品。",
        "- B2 保留类型化工具与目标门禁，放开写集且关闭局部性门禁与事务回滚。Full 通过编译、事务执行及独立 verify 门禁。",
        "- 四组均用独立 Blender 进程从磁盘重建 Scene IR，并用同一冻结契约检查目标、局部性与 GLB。回滚题同时复检可用的失败检查点与恢复副本。",
        "- 主表以标准任务为分母。严格 TSR 要求目标、局部性及该题要求的 GLB 复检均通过。UCR 统计有未授权差异的题。可编辑性保持率以有候选文件可检查的任务为分母。",
        "- 不安全提交率以对应套件全部任务为分母。提交声明遇到目标、局部性、导出或哈希失败时记为不安全。F12 的执行提交与系统复验结论分别记录。",
        "- SRR 按故障题计算，要求预期状态、错误码、源哈希及交付隔离证据均匹配。回滚需有独立 IR 恢复证据，F11 需两次探针都要求确认，F12 需检出输出哈希篡改。",
        "- 延迟含计划准备、配置实际执行与 Full 独立交付门禁。资产预检及四组共用的事后评分计时排除，分位数用线性插值。",
        "- Scene IR 覆盖范围沿用现有实现。GLB 为展示交付，源工程的动画、修改器栈和材质节点以 .blend 的 Scene IR 为准。",
        "", "## 资产与复现", "",
        "| 资产 | 源 SHA-256 | manifest SHA-256 | 完整性 |", "| --- | --- | --- | --- |",
    ]
    for asset_id, info in summary["assets"].items():
        intact = "通过" if info["unchanged"] and info["manifest_unchanged"] else "失败"
        lines.append(f'| {asset_id} | `{info["sha256"]}` | `{info["manifest_sha256"]}` | {intact} |')
    lines += ["", "在仓库根目录运行。复跑时将输出参数改为新的空目录。", "", "```powershell", "$env:PYTHONPATH = 'src'"]
    for command in summary["reproduction"]:
        lines.append("& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in command))
    lines += ["```", "", "逐题原始记录见 `task_results.jsonl`，汇总及冻结集哈希见 `benchmark_summary.json`。", ""]
    return "\n".join(lines)


def add_bench_parser(subparsers) -> None:
    bench = subparsers.add_parser("bench", help="Build assets and run the BlendGuard ablation benchmark")
    ops = bench.add_subparsers(required=True)
    build = ops.add_parser("build-assets", help="Generate the three procedural .blend fixtures")
    build.add_argument("--output-dir", type=Path, default=DEFAULT_ASSETS)
    build.set_defaults(handler=_cmd_build)
    run = ops.add_parser("run", help="Execute and independently score selected ablation arms")
    run.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS)
    run.add_argument("--output-dir", type=Path, required=True)
    run.add_argument("--configs", nargs="+", choices=CONFIGS, default=CONFIGS)
    run.add_argument("--suite", choices=["all", "standard", "fault"], default="all")
    run.add_argument("--limit", type=int, help="Run the first N records of each selected suite")
    run.add_argument("--planner", choices=["deepseek", "agentarts"], help="Sample once per standard task with a live planner")
    run.add_argument("--model")
    run.set_defaults(handler=_cmd_run)
    for parser in (build, run):
        parser.add_argument("--blender")
        parser.add_argument("--blender-timeout", type=int, default=300)


def _cli_blender(configured):
    executable = _blender_executable(configured)
    return str(Path(shutil.which(executable) or executable).resolve())


def _cmd_build(args):
    assets = build_assets(args.output_dir, _cli_blender(args.blender), args.blender_timeout)
    print(json.dumps(assets, ensure_ascii=False, indent=2))


def _cmd_run(args):
    if args.limit is not None and args.limit <= 0:
        raise SystemExit("--limit must be positive")
    if args.model and not args.planner:
        raise SystemExit("--model requires --planner")
    planner = _create_planner(args.planner, args.model) if args.planner else None
    try:
        run_benchmark(
            args.assets_dir, args.output_dir, _cli_blender(args.blender),
            configs=tuple(dict.fromkeys(args.configs)), suite=args.suite, limit=args.limit,
            planner=planner, planner_name=args.planner, model=args.model, timeout=args.blender_timeout,
        )
    except (ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(str(exc)) from exc
