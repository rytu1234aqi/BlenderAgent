"""Blender subprocess entry point for benchmark-only ablations and common scoring."""

from dataclasses import replace
import json
import math
from pathlib import Path
import sys

import bpy
from mathutils import Vector

from .blender_export import export_glb
from .blender_runner import _inject_fault
from .blender_scene import inspect_scene, material_by_id, object_by_id
from .blender_tools import execute_tool
from .contracts import EditContract, Operation
from .errors import BlendGuardError
from .scene_ir import object_id_for
from .validators import validate_constraints
from .verifier import verify_scene_files
from .workspace import RunWorkspace, write_json


def _open(path):
    bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False)
    bpy.context.preferences.filepaths.save_version = 0


def _direct_edit(operation, behavior):
    """Authored bpy script bodies. Arguments carry intent and no permission policy."""
    tool, args = operation.tool, operation.arguments
    if tool == "create_box":
        bpy.ops.mesh.primitive_cube_add(size=1, location=args["location"])
        box = bpy.context.object
        box.name = args["name"]
        box.dimensions = args["dimensions"]
        return
    if tool == "duplicate_part":
        original = object_by_id(args["source_object_id"])
        originals = [original]
        if behavior != "root_only_duplicate":
            originals.extend(original.children_recursive)
        copies = {}
        for item in originals:
            copy = item.copy()
            key = object_id_for(item.name, item.type)
            copy.name = args["name"] if item == original else args["child_names"][key]
            item.users_collection[0].objects.link(copy)
            copies[item] = copy
        copies[original].location += Vector(args["offset"])
        for item in originals[1:]:
            copies[item].parent = copies[item.parent]
        return
    if tool == "move_curve_endpoint" and behavior == "omit_curve_updates":
        return
    obj = object_by_id(args["object_id"])
    if tool == "move_part":
        axis = "xyz".index(args["axis"])
        if behavior == "parent_component_move":
            obj.location[axis] += args["delta"]
        else:
            direction = obj.matrix_world.to_3x3().col[axis].normalized()
            position = obj.matrix_world.translation + args["delta"] * direction
            obj.location = (
                (obj.parent.matrix_world @ obj.matrix_parent_inverse).inverted() @ position
                if obj.parent else position
            )
    elif tool == "rotate_part":
        obj.rotation_euler.rotate_axis(args["axis"].upper(), math.radians(args["angle_deg"]))
    elif tool == "move_curve_endpoint":
        port = object_by_id(args["target_port_object_id"])
        point = obj.data.splines[0].points[0 if args["end"] == "start" else -1]
        point.co = (*(obj.matrix_world.inverted() @ port.matrix_world.translation), point.co.w)
    elif tool == "set_dimensions":
        obj.dimensions = args["dimensions"]
    elif tool == "assign_material":
        material = material_by_id(args["material_id"])
        index = args["slot_index"]
        if behavior == "data_material_slot":
            obj.data.materials[index] = material
        else:
            obj.material_slots[index].link = "OBJECT"
            obj.material_slots[index].material = material
    elif tool == "add_bevel":
        if behavior == "apply_existing_bevel":
            bpy.context.view_layer.objects.active = obj
            bpy.ops.object.modifier_apply(modifier=obj.modifiers[0].name)
        modifier = obj.modifiers.new(args["name"], "BEVEL")
        modifier.width, modifier.segments = args["width"], args["segments"]
    else:
        raise ValueError(f"No benchmark script body for {tool}")


def _error(exc):
    return exc.to_dict() if isinstance(exc, BlendGuardError) else {
        "code": "TOOL_EXECUTION_FAILED", "message": str(exc), "details": {"type": type(exc).__name__},
    }


def _execute(payload):
    request = payload["request"]
    config = payload["config"]
    contract = EditContract.from_dict(request["contract"])
    contract.validate()
    workspace = RunWorkspace(Path(request["source_file"]), Path(request["run_dir"]), contract.source_sha256)
    workspace.prepare()
    # This permissive contract exists only in the B2 subprocess. Retain the
    # intended contract in reports so independent verification sees the scope.
    unrestricted = replace(contract, write_set=["scene.objects"], freeze_set=[])
    self_check = replace(contract, constraints=[
        check for check in contract.constraints if check["type"] != "modifier_stack_preserved"
    ])
    write_json(workspace.reports / "contract.json", contract.to_dict())
    write_json(workspace.reports / "plan.json", {"operations": request["operations"]})
    operations = [Operation.from_dict(item, index) for index, item in enumerate(request["operations"])]
    _open(workspace.working_file)
    initial = inspect_scene() if config in {"b1", "b2"} else None
    attempts = []
    for index in range(2 if config == "b1" else 1):
        if index:
            _open(workspace.working_file)  # The initial disk copy is still pristine.
        behavior = payload["behavior"]
        if index and behavior in {"root_only_duplicate", "omit_curve_updates", "parent_component_move"}:
            behavior = "direct_edit"
        error = None
        target = None
        try:
            if payload["delete_objects"]:
                for obj in list(bpy.context.scene.objects):
                    bpy.data.objects.remove(obj, do_unlink=True)
            for operation in operations:
                if config == "b2":
                    execute_tool(operation, unrestricted)
                else:
                    _direct_edit(operation, behavior)
                bpy.context.view_layer.update()
                _inject_fault(request.get("fault_injection"), operation)
            if config in {"b1", "b2"}:
                policy = self_check if config == "b1" else contract
                target = validate_constraints(initial, inspect_scene(), policy)
                if target["status"] == "failed":
                    error = {"code": "TARGET_CONSTRAINT_FAILED"}
        except Exception as exc:
            error = _error(exc)
        attempts.append({"behavior": behavior, "error": error, "target_check": target})
        if error is None:
            break

    bpy.ops.wm.save_as_mainfile(filepath=str(workspace.working_file), check_existing=False)
    report = {"run_id": contract.run_id, "attempts": attempts, "status": "COMMITTED"}
    if error:
        # Free-script arms expose their half-written output. B2's target gate
        # withholds delivery, leaving the dirty working copy for audit.
        if config in {"b0", "b1"}:
            workspace.commit()
        return report | {"status": "PARTIAL_OUTPUT", "error": error}
    if contract.export.get("enabled"):
        try:
            export_glb(workspace.export_dir / "output.glb")
        except Exception as exc:
            return report | {"status": "PARTIAL_OUTPUT", "error": _error(exc)}
        workspace.commit_export()
    workspace.commit()
    report.update(contract_sha256=contract.digest(), manifest=workspace.manifest())
    write_json(workspace.delivery / "quality_report.json", report)
    return report


def main():
    action, payload_path, result_path = sys.argv[sys.argv.index("--") + 1:]
    payload = json.loads(Path(payload_path).read_text(encoding="utf-8"))
    if action == "execute":
        result = _execute(payload)
    elif action == "audit":
        result = verify_scene_files(
            Path(payload["source"]), Path(payload["candidate"]),
            EditContract.from_dict(payload["contract"]), Path(payload["glb"]),
            restored=Path(payload["restored"]) if payload["restored"] else None,
        )
    else:
        raise ValueError(f"Unknown benchmark worker action: {action}")
    write_json(Path(result_path), result)
