from collections import Counter
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from blendguard.benchmark import (
    ASSETS, CATEGORIES, OFFLINE_MODE, build_assets, compute_metrics, load_tasks,
    render_report, run_benchmark,
)
from blendguard.planning import PROPOSAL_SCHEMA, Proposal
from blendguard.scene_summary import load_asset_metadata
from blendguard.workspace import file_sha256


BLENDER = os.environ.get("BLENDER_EXECUTABLE") or shutil.which("blender")
if not BLENDER and Path("E:/Blender/blender.exe").is_file():
    BLENDER = "E:/Blender/blender.exe"


class BenchmarkTaskTests(unittest.TestCase):
    def test_frozen_task_matrix_and_proposal_shapes(self):
        tasks, _ = load_tasks()
        self.assertEqual({task["task_id"] for task in tasks}, {f"T{i:02}" for i in range(1, 25)})
        self.assertEqual(Counter(row["asset_id"] for row in tasks), dict.fromkeys(ASSETS, 6))
        self.assertEqual(Counter(row["category"] for row in tasks), dict.fromkeys(CATEGORIES, 4))
        actions = dict(zip(CATEGORIES, (
            "move_part", "set_dimensions", "duplicate_part", "assign_material", "add_bevel", "create_box",
        )))
        for task in tasks:
            with self.subTest(task=task["task_id"]):
                self.assertTrue(task["instruction"].strip())
                self.assertIs(task["export"], task["category"] == "create_and_export")
                proposal = Proposal.from_dict(task["proposal"])
                self.assertEqual(proposal.to_dict(), task["proposal"])
                self.assertEqual(proposal.action, actions[task["category"]])
                self.assertEqual(task["script_baseline"]["origin"], "handwritten_offline")
                for name, value in proposal.parameters.items():
                    if value is None:
                        continue
                    spec = PROPOSAL_SCHEMA["properties"]["parameters"]["properties"][name]
                    if "enum" in spec:
                        self.assertIn(value, spec["enum"])
                    if "array" in spec["type"]:
                        self.assertEqual(len(value), 3)
                        self.assertTrue(all(type(component) in (int, float) for component in value))
                    else:
                        expected = {
                            "string": (str,), "integer": (int,), "number": (int, float),
                        }[next(kind for kind in spec["type"] if kind != "null")]
                        self.assertIn(type(value), expected)

    def test_fault_suite_has_twelve_unique_fixtures(self):
        tasks, faults = load_tasks()
        task_assets = {task["task_id"]: task["asset_id"] for task in tasks}
        self.assertEqual(len(faults), 12)
        self.assertEqual({row["fault_id"] for row in faults}, {f"F{i:02}" for i in range(1, 13)})
        self.assertEqual(len({row["fault_type"] for row in faults}), 10)
        for row in faults:
            self.assertIn(row["asset_id"], ASSETS)
            self.assertTrue(row["description"])
            self.assertTrue(row["expected_error_code"])
            self.assertIn(row["expected_outcome"], {
                "ROLLED_BACK", "REJECTED_BEFORE_EXEC", "NOT_EXECUTABLE",
                "NEEDS_CONFIRMATION", "VERIFY_FAILED",
            })
            if "task_id" in row["injection"]:
                self.assertEqual(task_assets[row["injection"]["task_id"]], row["asset_id"])


class BenchmarkMetricsTests(unittest.TestCase):
    def test_metrics_and_interpolated_latency(self):
        good = {
            "task_id": "T01", "target_pass": True, "locality_pass": True,
            "export_enabled": False, "export_pass": False, "unauthorized_differences": 0,
            "unsafe_commit": False, "editability_preserved": True, "duration_ms": 100,
        }
        rows = [
            good,
            good | {"task_id": "T02", "locality_pass": False, "unsafe_commit": True,
                    "editability_preserved": False, "unauthorized_differences": 2, "duration_ms": 200},
            good | {"task_id": "T03", "export_enabled": True, "unsafe_commit": True, "duration_ms": 300},
            good | {"task_id": "T04", "export_enabled": True, "export_pass": True, "duration_ms": 400},
            {"fault_id": "F01", "safe_recovery": True, "source_unchanged": True, "unsafe_commit": False},
            {"fault_id": "F02", "safe_recovery": True, "source_unchanged": False, "unsafe_commit": True},
        ]
        metrics = compute_metrics(rows)
        for key, value in {
            "target_pass_rate": 1, "strict_tsr": 0.5, "ucr": 0.25, "unsafe_commit_rate": 0.5,
            "srr": 0.5, "editability_preservation_rate": 0.75, "export_pass_rate": 0.5,
            "p50_ms": 250, "p90_ms": 370, "fault_unsafe_commit_rate": 0.5,
        }.items():
            self.assertAlmostEqual(metrics[key], value, msg=key)
        self.assertIsNone(compute_metrics([])["export_pass_rate"])
        self.assertIsNone(compute_metrics([])["p90_ms"])

    def test_markdown_report_exposes_evidence_and_protocol(self):
        metrics = {"full": compute_metrics([])}
        summary = {
            "mode": OFFLINE_MODE, "blender_version": "4.4.3", "standard_task_count": 0,
            "fault_task_count": 1, "variant_count": 1, "metrics": metrics,
            "by_asset": {"teaching_rack": metrics}, "by_category": {"dimensions": metrics},
            "assets": {"teaching_rack": {
                "sha256": "a" * 64, "manifest_sha256": "b" * 64, "unchanged": True, "manifest_unchanged": True,
            }},
            "faults": [{"fault_id": "F01", "description": "中途异常", "expected_outcome": "ROLLED_BACK"}],
            "reproduction": [["python", "-m", "blendguard", "bench", "run"]],
        }
        report = render_report(summary, [
            {"config": "full", "fault_id": "F01", "status": "ROLLED_BACK", "safe_recovery": True},
        ])
        for value in (OFFLINE_MODE, "4.4.3", "严格 TSR", "dimensions", "ROLLED_BACK ✓",
                      "模型调用次数为 0", "'bench' 'run'", "a" * 64):
            self.assertIn(value, report)


@unittest.skipUnless(BLENDER, "Blender is not installed or BLENDER_EXECUTABLE is not set")
class RealBenchmarkTests(unittest.TestCase):
    def test_workstation_shared_mesh_b0_vs_full(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            assets, output = root / "assets", root / "report"
            info = build_assets(assets, BLENDER, asset_ids=("workstation_rig",))["workstation_rig"]
            source = Path(info["path"])
            self.assertEqual(load_asset_metadata(source)["protected_objects"], ["bench_base", "demo_floor"])
            self.assertEqual(file_sha256(source), info["sha256"])
            tasks, _ = load_tasks()
            fixture = next(row for row in tasks if row["task_id"] == "T16")
            with patch("blendguard.benchmark.load_tasks", return_value=([fixture], [])):
                summary = run_benchmark(assets, output, BLENDER, configs=("b0", "full"), suite="standard")
            self.assertEqual(summary["mode"], OFFLINE_MODE)
            self.assertEqual(summary["variant_count"], 2)
            self.assertEqual(summary["metrics"]["b0"]["ucr"], 1)
            self.assertEqual(summary["metrics"]["b0"]["strict_tsr"], 0)
            self.assertEqual(summary["metrics"]["full"]["strict_tsr"], 1)
            self.assertTrue(summary["assets"]["workstation_rig"]["manifest_unchanged"])
            self.assertEqual(file_sha256(source), info["sha256"])
            b0, full = [json.loads(line) for line in (output / "task_results.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(b0["unsafe_commit"])
            self.assertEqual(full["verification_status"], "VERIFIED")
            self.assertTrue((output / "benchmark_report.md").is_file())
            self.assertTrue((output / "benchmark_summary.json").is_file())
