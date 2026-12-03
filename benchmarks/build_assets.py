"""Build the original BlendGuard fixtures with Blender's bundled Python."""

import argparse
import json
import math
from pathlib import Path
import sys

import bpy
from mathutils import Vector


def material(name, rgb, metallic=0.0, roughness=0.45):
    result = bpy.data.materials.new(name)
    result.diffuse_color = (*rgb, 1)
    result.use_nodes = True
    shader = result.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (*rgb, 1)
    shader.inputs["Metallic"].default_value = metallic
    shader.inputs["Roughness"].default_value = roughness
    return result


def box(name, size, location, surface, parent=None):
    bpy.ops.mesh.primitive_cube_add(size=1)
    obj = bpy.context.object
    obj.name = name
    obj.data.name = f"{name}_mesh"
    for vertex in obj.data.vertices:
        vertex.co = [coordinate * length for coordinate, length in zip(vertex.co, size)]
    obj.data.update()
    obj.parent = parent
    obj.location = location
    obj.data.materials.append(surface)
    return obj


def empty(name, location, parent=None):
    obj = bpy.data.objects.new(name, None)
    bpy.context.collection.objects.link(obj)
    obj.parent = parent
    obj.location = location
    obj.empty_display_size = 0.025
    return obj


def bevel(obj, name, width, segments=2):
    modifier = obj.modifiers.new(name, "BEVEL")
    modifier.width = width
    modifier.segments = segments


def cable(name, start, end, surface, routing_x):
    bpy.context.view_layer.update()
    a, b = start.matrix_world.translation, end.matrix_world.translation
    data = bpy.data.curves.new(f"{name}_path", "CURVE")
    data.dimensions = "3D"
    data.bevel_depth = 0.004
    data.bevel_resolution = 2
    spline = data.splines.new("POLY")
    spline.points.add(3)
    points = [a, (routing_x, a.y - 0.12, a.z), (routing_x, b.y - 0.12, b.z), b]
    for point, position in zip(spline.points, points):
        point.co = (*position, 1)
    obj = bpy.data.objects.new(name, data)
    bpy.context.collection.objects.link(obj)
    data.materials.append(surface)
    return [
        {"cable": name, "end": side, "port": port.name, "target": port.parent.name}
        for side, port in zip(("start", "end"), (start, end))
    ]


def stage(center, extent):
    scene = bpy.context.scene
    scene.unit_settings.system = "METRIC"
    scene.render.resolution_x, scene.render.resolution_y = 840, 620
    scene.render.resolution_percentage = 100
    views = {
        "Overview": (1.6, -2.4, 1.45),
        "Front": (0, -2.7, 0.08),
        "Right": (2.4, -0.04, 0.17),
        "Cable": (0.65, -1.7, 0.38),
    }
    for view, offset in views.items():
        name = f"Preview_{view}"
        data = bpy.data.cameras.new(name)
        data.type = "ORTHO"
        data.ortho_scale = extent * (0.72 if view == "Cable" else 1.2)
        obj = bpy.data.objects.new(name, data)
        bpy.context.collection.objects.link(obj)
        obj.location = Vector(center) + Vector(offset)
        obj.rotation_euler = (Vector(center) - obj.location).to_track_quat("-Z", "Y").to_euler()
        if view == "Overview":
            scene.camera = obj
    for name, location, watts, size in [
        ("Key_Light", (1.9, -2, 3.2), 480, 2.5),
        ("Fill_Light", (-2, 0.7, 2.2), 260, 2),
    ]:
        data = bpy.data.lights.new(name, "AREA")
        data.energy, data.size = watts, size
        obj = bpy.data.objects.new(name, data)
        bpy.context.collection.objects.link(obj)
        obj.location = location
        obj.rotation_euler = (Vector(center) - obj.location).to_track_quat("-Z", "Y").to_euler()


def edge_cabinet():
    frame = material("cabinet_powder_coat", (0.10, 0.16, 0.20), 0.55)
    alloy = material("edge_alloy", (0.39, 0.48, 0.55), 0.74)
    green = material("edge_teal", (0.03, 0.40, 0.36), 0.3)
    amber = material("power_amber", (0.86, 0.30, 0.04), 0.1)
    black = material("edge_black", (0.024, 0.037, 0.045), 0.2)
    box("demo_floor", (3.6, 3.1, 0.04), (0, 0, -0.02), black)
    base = box("cabinet_frame", (0.83, 0.62, 0.075), (0, 0, 0.055), frame)
    for x, label in [(-0.38, "left"), (0.38, "right")]:
        for y, row in [(-0.26, "front"), (0.26, "rear")]:
            box(f"upright_{label}_{row}", (0.045, 0.04, 1.36), (x, y, 0.72), frame, base)
    box("vented_roof", (0.83, 0.62, 0.045), (0, 0, 1.42), frame, base)
    for index in range(5):
        box(f"roof_fin_{index + 1:02}", (0.05, 0.40, 0.018), (-0.25 + index * 0.125, 0, 1.45), alloy, base)
    for index, z in enumerate((1.19, 1.02), 1):
        name = f"edge_node_{index:02}"
        node = box(name, (0.61, 0.39, 0.04445), (0, -0.04, z), alloy)
        box(f"{name}_front", (0.62, 0.018, 0.042), (0, -0.20, 0), green, node)
        empty(f"{name}_port", (0.18, -0.219, 0), node)
    ups = box("ups_01", (0.62, 0.44, 0.116), (0, 0, 0.27), black)
    router = box("router_01", (0.64, 0.35, 0.055), (0, -0.035, 0.82), frame)
    box("router_face", (0.625, 0.018, 0.044), (0, -0.18, 0), alloy, router)
    ups_port = empty("ups_01_port", (-0.19, -0.24, 0), ups)
    router_fiber = empty("router_01_port_01", (0.17, -0.207, 0), router)
    router_power = empty("router_01_port_02", (-0.18, -0.207, 0), router)
    connections = cable("fiber_01", bpy.data.objects["edge_node_01_port"], router_fiber, green, 0.32)
    connections.extend(cable("power_01", ups_port, router_power, amber, -0.33))
    bay = empty("rotated_bay", (0, 0.11, 0.57))
    bay.rotation_euler.z = math.pi / 2
    tray = box("bay_tray", (0.34, 0.16, 0.038), (0, 0, 0), alloy, bay)
    tray.rotation_euler.z = math.pi / 2
    box("bay_tray_handle", (0.08, 0.022, 0.023), (0, -0.089, 0), amber, tray)
    bpy.ops.mesh.primitive_cylinder_add(vertices=16, radius=0.057, depth=0.022, location=(0, 0.16, 1.40))
    fan = bpy.context.object
    fan.name = "fan_rotor"
    fan.data.materials.append(black)
    for index in range(4):
        angle = index * math.tau / 4
        blade = box(f"fan_blade_{index + 1}", (0.09, 0.026, 0.009),
                    (0.076 * math.cos(angle), 0.076 * math.sin(angle), 0.012), green, fan)
        blade.rotation_euler.z = angle + 0.20
    for frame_number, angle, height in [(1, 0, 1.40), (14, math.pi, 1.402), (28, math.tau, 1.40)]:
        fan.location.z, fan.rotation_euler.z = height, angle
        fan.keyframe_insert(data_path="location", frame=frame_number)
        fan.keyframe_insert(data_path="rotation_euler", frame=frame_number)
    bpy.context.scene.frame_set(1)
    stage((0, 0, 0.73), 1.64)
    return ["cabinet_frame", "demo_floor"], connections


def workstation_rig():
    dark = material("rig_charcoal", (0.06, 0.08, 0.11), 0.42)
    silver = material("rig_aluminium", (0.46, 0.57, 0.65), 0.76, 0.32)
    orange = material("rig_safety_orange", (0.95, 0.25, 0.04), 0.25)
    glass = material("rig_lens_blue", (0.035, 0.27, 0.50), 0.35, 0.18)
    white = material("rig_diffuser", (0.79, 0.9, 0.94), roughness=0.28)
    box("demo_floor", (3.9, 3.0, 0.04), (0, 0, -0.02), dark)
    box("bench_base", (1.4, 0.84, 0.12), (0, 0, 0.17), dark)
    for x in (-0.58, 0.58):
        box(f"bench_foot_{x:+.2f}", (0.11, 0.72, 0.12), (x, 0, 0.055), silver)
    pillar = box("gantry_pillar", (0.12, 0.13, 0.92), (-0.54, 0.24, 0.68), silver)
    box("gantry_beam", (1.13, 0.11, 0.12), (0.47, 0, 0.39), dark, pillar)
    carriage = box("carriage_01", (0.18, 0.17, 0.14), (-0.12, 0.24, 1.07), orange)
    box("carriage_mount", (0.11, 0.19, 0.048), (0, -0.15, -0.04), silver, carriage)
    sensor = box("sensor_head", (0.14, 0.17, 0.097), (0, -0.23, -0.105), dark, carriage)
    bevel(sensor, "Factory Edge Radius", 0.004, 3)
    box("sensor_window", (0.086, 0.090, 0.014), (0, 0, -0.054), glass, sensor)
    light = box("light_bar", (0.56, 0.045, 0.065), (0.13, -0.25, 0.75), silver)
    box("light_diffuser", (0.52, 0.035, 0.012), (0, 0, -0.033), white, light)
    clamp = box("clamp_left", (0.145, 0.22, 0.08), (-0.28, -0.01, 0.28), orange)
    clamp.data.name = "clamp_mesh"
    right = clamp.copy()
    right.name = "clamp_right"
    right.location.x = 0.28
    bpy.context.collection.objects.link(right)
    stage((0, 0, 0.59), 1.60)
    return ["bench_base", "demo_floor"], []


def messy_assembly():
    grey = material("legacy_heatshield", (0.26, 0.29, 0.32), 0.57)
    blue = material("legacy_enamel", (0.10, 0.24, 0.57), 0.20)
    red = material("legacy_oxide", (0.60, 0.12, 0.07), 0.45)
    tree = grey.node_tree
    noise = tree.nodes.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = 19
    remap = tree.nodes.new("ShaderNodeMapRange")
    remap.inputs["To Min"].default_value = 0.38
    remap.inputs["To Max"].default_value = 0.61
    tree.links.new(noise.outputs["Fac"], remap.inputs["Value"])
    tree.links.new(remap.outputs["Result"], tree.nodes["Principled BSDF"].inputs["Roughness"])
    box("base_plate", (1.54, 1.04, 0.085), (0, 0, 0.055), grey)
    box("Cube.001", (0.23, 0.19, 0.20), (0.46, -0.27, 0.22), red).rotation_euler.z = 0.12
    cube = box("Cube.002", (0.18, 0.24, 0.16), (-0.53, 0.31, 0.20), grey)
    cube.modifiers.new("Normals - keep", "WEIGHTED_NORMAL")
    for label, position, skew, surface in [
        ("alpha", (-0.26, -0.15, 0.27), -0.17, blue),
        ("beta", (0.31, 0.21, 0.29), 0.31, red),
    ]:
        root = box(f"module_{label}", (0.37, 0.30, 0.31), position, surface)
        root.rotation_euler.z = skew
        lid = box(f"module_{label}_cap", (0.36, 0.27, 0.032), (0, 0, 0.17), grey, root)
        box(f"module_{label}_cap_latch", (0.047, 0.048, 0.03), (0.08, -0.10, 0.029), red, lid)
        empty(f"module_{label}_mount", (-0.13, -0.12, 0.14), root)
        bevel(root, "Old edge finish", 0.006)
        root.modifiers.new("Keep linked normals", "WEIGHTED_NORMAL")
    stage((0, 0, 0.28), 1.57)
    return ["base_plate", "Preview_Overview", "Key_Light"], []


BUILDERS = {build.__name__: build for build in (edge_cabinet, workstation_rig, messy_assembly)}


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent / "generated_assets")
    parser.add_argument("--asset", choices=BUILDERS, action="append")
    args = parser.parse_args(argv)
    root = args.output_dir.resolve()
    for asset_id in args.asset or BUILDERS:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.context.preferences.filepaths.save_version = 0
        protected, connections = BUILDERS[asset_id]()
        folder = root / asset_id
        source = folder / f"{asset_id}.blend"
        manifest = folder / "asset_manifest.json"
        if (folder.resolve() != folder or source.is_symlink() or manifest.is_symlink()
                or source.exists() and source.stat().st_nlink > 1
                or manifest.exists() and manifest.stat().st_nlink > 1):
            raise ValueError(f"Refusing linked asset output: {folder}")
        folder.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=str(source), check_existing=False)
        manifest.write_text(json.dumps({
            "asset_version": "1.0",
            "title": asset_id.replace("_", " ").title(),
            "source": source.name,
            "license": "Original procedural geometry; no external assets",
            "rack_unit_m": 0.04445,
            "protected_objects": protected,
            "connections": connections,
        }, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
