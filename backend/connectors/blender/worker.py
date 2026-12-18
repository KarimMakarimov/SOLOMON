"""SOLOMON's fixed Blender worker (roadmap 6.8). Runs *inside* Blender:

    blender --background --factory-startup --disable-autoexec --python worker.py -- job.json

It reads one job (JSON) and writes one result (JSON). The job is data: a
declarative scene description checked against a JSON Schema before Blender
starts. No code from the model or from a .blend file is ever executed
(``--disable-autoexec`` blocks scripts stored in .blend files).

Only ``bpy``, ``mathutils`` and the standard library are used.
"""

import json
import math
import sys
import traceback

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Vector

# Every primitive is 1 m across at scale 1: a request that puts objects 1 m apart does not overlap them.
PRIMITIVES = {
    "cube": lambda: bpy.ops.mesh.primitive_cube_add(size=1),
    "sphere": lambda: bpy.ops.mesh.primitive_uv_sphere_add(radius=0.5, segments=48, ring_count=24),
    "ico_sphere": lambda: bpy.ops.mesh.primitive_ico_sphere_add(radius=0.5, subdivisions=3),
    "cylinder": lambda: bpy.ops.mesh.primitive_cylinder_add(radius=0.5, depth=1, vertices=48),
    "cone": lambda: bpy.ops.mesh.primitive_cone_add(radius1=0.5, depth=1, vertices=48),
    "plane": lambda: bpy.ops.mesh.primitive_plane_add(size=1),
    "torus": lambda: bpy.ops.mesh.primitive_torus_add(major_radius=0.4, minor_radius=0.1),
    "monkey": lambda: bpy.ops.mesh.primitive_monkey_add(size=1),
}
ROUND = {"sphere", "ico_sphere", "cylinder", "cone", "torus", "monkey"}
ENGINES = {"eevee": "BLENDER_EEVEE", "workbench": "BLENDER_WORKBENCH", "cycles": "CYCLES"}
DEFAULT_CAMERA = {"name": "Camera", "view": "three_quarter", "lens_mm": 50}
VIEWS = {"three_quarter": (1.0, -1.2, 0.8), "front": (0.0, -1.0, 0.25), "side": (1.0, 0.0, 0.25),
         "top": (0.0, -0.05, 1.0), "back": (0.0, 1.0, 0.25)}
DEFAULT_LIGHT = {"name": "Sun", "type": "sun", "location": [4.0, -4.0, 8.0], "rotation_deg": [40.0, 0.0, 45.0],
                 "energy": 3.0, "color": "#ffffff"}


def color(value, alpha=None):
    if isinstance(value, str):
        value = value.lstrip("#")
        rgb = [int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    else:
        rgb = [float(c) for c in value[:3]]
    return (*rgb, 1.0) if alpha else tuple(rgb)


def vec3(value, default):
    if value is None:
        return tuple(default)
    if isinstance(value, (int, float)):
        return (float(value),) * 3
    return tuple(float(v) for v in value)


def world_box(obj):
    return [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]


def support_height(obj):
    """Top of the highest floor or table plane under the object's centre; 0 when there is none."""

    x, y = obj.location.x, obj.location.y
    tops = [0.0]
    for other in bpy.context.scene.objects:
        if other is obj or other.type != "MESH" or other.get("solomon_primitive") != "plane":
            continue
        box = world_box(other)
        if min(p.x for p in box) <= x <= max(p.x for p in box) and min(p.y for p in box) <= y <= max(p.y for p in box):
            tops.append(max(p.z for p in box))
    return max(tops)


def rest_on_ground(obj):
    bpy.context.view_layer.update()
    support = support_height(obj)
    obj.location.z += support - min(p.z for p in world_box(obj))
    obj["solomon_support_z"] = support


def set_transform(obj, spec):
    if "location" in spec:
        obj.location = vec3(spec["location"], (0, 0, 0))
    if "move_by" in spec:
        obj.location = obj.location + Vector(vec3(spec["move_by"], (0, 0, 0)))
    if "rotation_deg" in spec:
        obj.rotation_euler = [math.radians(a) for a in vec3(spec["rotation_deg"], (0, 0, 0))]
    if "scale" in spec:
        obj.scale = vec3(spec["scale"], (1, 1, 1))


def set_material(obj, spec):
    mat = bpy.data.materials.get(f"{obj.name} material") or bpy.data.materials.new(f"{obj.name} material")
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    rgba = color(spec.get("color", "#cccccc"), alpha=True)
    bsdf.inputs["Base Color"].default_value = rgba
    bsdf.inputs["Metallic"].default_value = float(spec.get("metallic", 0.0))
    bsdf.inputs["Roughness"].default_value = float(spec.get("roughness", 0.5))
    if spec.get("emission_strength"):
        bsdf.inputs["Emission Color"].default_value = rgba
        bsdf.inputs["Emission Strength"].default_value = float(spec["emission_strength"])
    mat.diffuse_color = rgba  # what the Workbench engine and the viewport show
    mat.metallic = float(spec.get("metallic", 0.0))
    mat.roughness = float(spec.get("roughness", 0.5))
    obj.data.materials.clear()
    obj.data.materials.append(mat)


def add_object(spec):
    PRIMITIVES[spec["type"]]()
    obj = bpy.context.active_object
    obj.name = spec["name"]
    obj.data.name = spec["name"]
    obj["solomon_primitive"] = spec["type"]
    set_transform(obj, spec)
    if spec.get("on_ground"):
        rest_on_ground(obj)
    if spec.get("smooth", spec["type"] in ROUND):  # round primitives look faceted without smooth shading
        bpy.ops.object.shade_smooth()
    set_material(obj, spec.get("material") or {})
    return obj


def update_object(spec):
    obj = bpy.data.objects.get(spec["name"])
    if obj is None or obj.type != "MESH":
        raise ValueError(f"No object named {spec['name']!r} in the scene.")
    set_transform(obj, spec)
    if spec.get("on_ground"):
        rest_on_ground(obj)
    if "material" in spec:
        set_material(obj, spec["material"])


def remove_object(name):
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise ValueError(f"No object named {name!r} in the scene.")
    bpy.data.objects.remove(obj, do_unlink=True)


def arrange(spec):
    """Place named objects in a row, grid or circle with a gap between them, from their real sizes."""

    objects = []
    for name in spec["objects"]:
        obj = bpy.data.objects.get(name)
        if obj is None or obj.type != "MESH":
            raise ValueError(f"arrange: no object named {name!r}.")
        objects.append(obj)
    bpy.context.view_layer.update()
    gap = float(spec.get("gap", 0.3))
    cx, cy = (float(v) for v in spec.get("center", [0.0, 0.0]))
    pattern = spec.get("pattern", "row")
    widths = [max(o.dimensions.x, o.dimensions.y) for o in objects]
    if pattern == "row":
        total = sum(widths) + gap * (len(objects) - 1)
        x = cx - total / 2
        for obj, width in zip(objects, widths):
            obj.location.x, obj.location.y = x + width / 2, cy
            x += width + gap
    elif pattern == "grid":
        columns = math.ceil(math.sqrt(len(objects)))
        rows = math.ceil(len(objects) / columns)
        cell = max(widths) + gap
        for index, obj in enumerate(objects):
            row, column = divmod(index, columns)
            obj.location.x = cx + (column - (columns - 1) / 2) * cell
            obj.location.y = cy - (row - (rows - 1) / 2) * cell
    else:  # circle
        step = max(widths) + gap
        radius = max(step * len(objects) / (2 * math.pi), step / 2 if len(objects) > 1 else 0.0)
        for index, obj in enumerate(objects):
            angle = 2 * math.pi * index / len(objects)
            obj.location.x, obj.location.y = cx + radius * math.cos(angle), cy + radius * math.sin(angle)
    for obj in objects:
        if "solomon_support_z" in obj:  # it stood on something: stand it on what is under its new place
            rest_on_ground(obj)


def set_light(spec):
    kind = spec.get("type", "point").upper()
    obj = bpy.data.objects.get(spec["name"])
    if obj is not None and (obj.type != "LIGHT" or obj.data.type != kind):
        bpy.data.objects.remove(obj, do_unlink=True)
        obj = None
    if obj is None:
        data = bpy.data.lights.new(spec["name"], kind)
        obj = bpy.data.objects.new(spec["name"], data)
        bpy.context.scene.collection.objects.link(obj)
    set_transform(obj, spec)
    obj.data.energy = float(spec.get("energy", 1000.0 if kind != "SUN" else 3.0))
    obj.data.color = color(spec.get("color", "#ffffff"))
    if kind == "AREA" and "size" in spec:
        obj.data.size = float(spec["size"])
    return obj


def set_camera(spec):
    scene = bpy.context.scene
    obj = scene.camera
    if obj is None:
        obj = bpy.data.objects.new(spec.get("name", "Camera"), bpy.data.cameras.new(spec.get("name", "Camera")))
        scene.collection.objects.link(obj)
        scene.camera = obj
    if "lens_mm" in spec:
        obj.data.lens = float(spec["lens_mm"])
    set_transform(obj, {k: v for k, v in spec.items() if k in ("location", "rotation_deg")})
    if "location" not in spec:
        frame_all(obj, spec.get("view", "three_quarter"))
    elif "look_at" in spec:
        direction = Vector(vec3(spec["look_at"], (0, 0, 0))) - obj.location
        if direction.length > 1e-6:
            obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
    return obj


def frame_all(camera, view):
    """Place the camera on the chosen side so every mesh fits in the frame (automatic framing)."""

    bpy.context.view_layer.update()
    points = [p for o in bpy.context.scene.objects if o.type == "MESH" for p in world_box(o)]
    if not points:
        points = [Vector((0, 0, 0))]
    low = Vector((min(p.x for p in points), min(p.y for p in points), min(p.z for p in points)))
    high = Vector((max(p.x for p in points), max(p.y for p in points), max(p.z for p in points)))
    centre = (low + high) / 2
    radius = max((p - centre).length for p in points) or 1.0
    render = bpy.context.scene.render
    aspect = render.resolution_y / render.resolution_x if render.resolution_x else 9 / 16
    half_fov = math.atan(18.0 / camera.data.lens * min(1.0, aspect))  # 36 mm sensor, the narrower side
    direction = Vector(VIEWS.get(view, VIEWS["three_quarter"])).normalized()
    camera.location = centre + direction * (radius / math.sin(half_fov) * 1.05)
    camera.rotation_euler = (centre - camera.location).to_track_quat("-Z", "Y").to_euler()
    camera.data.clip_end = max(1000.0, radius * 20)


def set_world(spec):
    world = bpy.context.scene.world or bpy.data.worlds.new("World")
    bpy.context.scene.world = world
    world.use_nodes = True
    background = world.node_tree.nodes.get("Background")
    background.inputs["Color"].default_value = color(spec.get("color", "#404040"), alpha=True)
    background.inputs["Strength"].default_value = float(spec.get("strength", 1.0))
    world.color = color(spec.get("color", "#404040"))


def set_render(spec):
    scene = bpy.context.scene
    render = scene.render
    render.engine = ENGINES[spec.get("engine", "eevee")]
    render.resolution_x = int(spec.get("width", 1280))
    render.resolution_y = int(spec.get("height", 720))
    render.resolution_percentage = 100
    render.image_settings.file_format = "PNG"
    if render.engine == "CYCLES":
        scene.cycles.device = "CPU"
        scene.cycles.samples = int(spec.get("samples", 32))
        scene.cycles.use_denoising = False  # this Blender build has no OpenImageDenoise
    elif render.engine == "BLENDER_EEVEE":
        scene.eevee.taa_render_samples = int(spec.get("samples", 32))
    else:
        scene.display.shading.light = "STUDIO"
        scene.display.shading.color_type = "MATERIAL"


def build(job):
    spec = job["spec"]
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.name = spec.get("name", "Scene")[:63]
    defaults = []
    set_render(spec.get("render") or {})  # before the camera: framing uses the image's aspect ratio
    for item in spec.get("objects", []):
        add_object(item)
    for item in spec.get("arrange", []):
        arrange(item)
    lights = spec.get("lights") or []
    if not lights:
        lights, _ = [DEFAULT_LIGHT], defaults.append("light")
    for item in lights:
        set_light(item)
    camera = spec.get("camera")
    if not camera:
        camera, _ = DEFAULT_CAMERA, defaults.append("camera")
    set_camera(camera)
    set_world(spec.get("world") or {})
    set_render(spec.get("render") or {})
    return defaults


def modify(job):
    changes = job["changes"]
    for name in changes.get("remove_objects", []):
        remove_object(name)
    for item in changes.get("update_objects", []):
        update_object(item)
    for item in changes.get("add_objects", []):
        if bpy.data.objects.get(item["name"]) is not None:
            raise ValueError(f"An object named {item['name']!r} already exists.")
        add_object(item)
    for item in changes.get("arrange", []):
        arrange(item)
    for item in changes.get("lights", []):
        set_light(item)
    if changes.get("camera"):
        set_camera(changes["camera"])
    if changes.get("world"):
        set_world(changes["world"])
    if changes.get("render"):
        current = bpy.context.scene.render
        merged = {"engine": {v: k for k, v in ENGINES.items()}[current.engine], "width": current.resolution_x,
                  "height": current.resolution_y, **changes["render"]}
        set_render(merged)


def rounded(values, digits=4):
    return [round(float(v), digits) for v in values]


def in_view(obj):
    """Share of the object's box corners and centre that the camera sees (0 = not in the picture)."""

    scene = bpy.context.scene
    if scene.camera is None:
        return 0.0
    box = world_box(obj)
    points = box + [sum(box, Vector()) / len(box)]
    seen = 0
    for point in points:
        x, y, z = world_to_camera_view(scene, scene.camera, point)
        seen += 0 <= x <= 1 and 0 <= y <= 1 and z > 0
    return round(seen / len(points), 3)


def inspect():
    scene = bpy.context.scene
    objects, lights = [], []
    for obj in sorted(scene.objects, key=lambda o: o.name):
        base = {"name": obj.name, "location": rounded(obj.location),
                "rotation_deg": rounded([math.degrees(a) for a in obj.rotation_euler], 3)}
        if obj.type == "MESH":
            material = obj.active_material
            info = None
            if material is not None:
                bsdf = material.node_tree.nodes.get("Principled BSDF") if material.use_nodes else None
                rgba = bsdf.inputs["Base Color"].default_value if bsdf else material.diffuse_color
                info = {"name": material.name, "color": "#%02x%02x%02x" % tuple(round(c * 255) for c in rgba[:3]),
                        "metallic": round(float(bsdf.inputs["Metallic"].default_value if bsdf else 0), 4),
                        "roughness": round(float(bsdf.inputs["Roughness"].default_value if bsdf else 0.5), 4)}
            objects.append({**base, "type": obj.get("solomon_primitive", "mesh"), "scale": rounded(obj.scale),
                            "dimensions": rounded(obj.dimensions), "bottom_z": round(min(p.z for p in world_box(obj)), 4),
                            "support_z": round(float(obj.get("solomon_support_z", 0.0)), 4),
                            "box": [rounded([min(getattr(p, a) for p in world_box(obj)) for a in "xyz"]),
                                    rounded([max(getattr(p, a) for p in world_box(obj)) for a in "xyz"])],
                            "in_view": in_view(obj), "vertices": len(obj.data.vertices),
                            "faces": len(obj.data.polygons), "material": info})
        elif obj.type == "LIGHT":
            lights.append({**base, "type": obj.data.type.lower(), "energy": round(obj.data.energy, 4),
                           "color": "#%02x%02x%02x" % tuple(round(c * 255) for c in obj.data.color)})
    camera = scene.camera
    world = scene.world
    background = world.node_tree.nodes.get("Background") if world and world.use_nodes else None
    return {
        "blender_version": bpy.app.version_string, "scene": scene.name, "objects": objects, "lights": lights,
        "camera": None if camera is None else {"name": camera.name, "location": rounded(camera.location),
                                               "rotation_deg": rounded([math.degrees(a) for a in camera.rotation_euler], 3),
                                               "lens_mm": round(camera.data.lens, 3)},
        "world": None if background is None else {
            "color": "#%02x%02x%02x" % tuple(round(c * 255) for c in background.inputs["Color"].default_value[:3]),
            "strength": round(float(background.inputs["Strength"].default_value), 4)},
        "render": {"engine": {v: k for k, v in ENGINES.items()}.get(scene.render.engine, scene.render.engine),
                   "width": scene.render.resolution_x, "height": scene.render.resolution_y},
    }


def render_to(path, overrides=None):
    if overrides:
        current = bpy.context.scene.render
        set_render({"engine": {v: k for k, v in ENGINES.items()}[current.engine], "width": current.resolution_x,
                    "height": current.resolution_y, **overrides})
    if bpy.context.scene.camera is None:
        raise ValueError("The scene has no camera to render from.")
    bpy.context.scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(path)
    pixels = list(image.pixels[:])
    width, height = image.size
    step = 4 * 97
    lum = [0.2126 * pixels[i] + 0.7152 * pixels[i + 1] + 0.0722 * pixels[i + 2] for i in range(0, len(pixels), step)]
    clipped = sum(1 for i in range(0, len(pixels), step) if min(pixels[i:i + 3]) >= 0.995)
    mean = sum(lum) / len(lum)
    spread = math.sqrt(sum((v - mean) ** 2 for v in lum) / len(lum))
    world = bpy.context.scene.world
    background = world.node_tree.nodes.get("Background") if world and world.use_nodes else None
    world_level = 0.0
    if background is not None:
        rgb = background.inputs["Color"].default_value
        world_level = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) * background.inputs["Strength"].default_value
    return {"width": width, "height": height, "mean_luminance": round(mean, 4), "luminance_spread": round(spread, 4),
            "clipped_fraction": round(clipped / len(lum), 4), "world_level": round(world_level, 4)}


def export_to(path, fmt):
    bpy.ops.object.select_all(action="SELECT")
    if fmt == "glb":
        bpy.ops.export_scene.gltf(filepath=path, export_format="GLB")
    elif fmt == "obj":
        bpy.ops.wm.obj_export(filepath=path, export_materials=False)
    elif fmt == "stl":
        bpy.ops.export_mesh.stl(filepath=path)
    elif fmt == "fbx":
        bpy.ops.export_scene.fbx(filepath=path)
    else:
        raise ValueError(f"Unknown export format {fmt!r}.")


def main():
    job_path = sys.argv[sys.argv.index("--") + 1]
    with open(job_path, encoding="utf-8") as handle:
        job = json.load(handle)
    result = {"ok": True}
    try:
        action = job["action"]
        if action == "build":
            result["defaults_added"] = build(job)
        else:
            bpy.ops.wm.open_mainfile(filepath=job["blend_in"], load_ui=False)
            if action == "modify":
                modify(job)
        if action in ("build", "modify"):
            bpy.ops.wm.save_as_mainfile(filepath=job["blend_out"], compress=True)
        if job.get("render_out"):
            result["render"] = render_to(job["render_out"], job.get("render_overrides"))
        if action == "export":
            export_to(job["out"], job["format"])
        result["scene"] = inspect()
    except Exception as error:  # reported to SOLOMON as a typed failure, never raised past Blender
        result = {"ok": False, "error": f"{type(error).__name__}: {error}",
                  "trace": traceback.format_exc(limit=3)[-1500:]}
    with open(job["result_path"], "w", encoding="utf-8") as handle:
        json.dump(result, handle)


main()
