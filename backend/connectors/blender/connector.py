"""Blender connector (roadmap 6.8): scenes through Blender's Python API, run by SOLOMON's fixed worker.

The model describes a scene as data (:data:`SCENE_SCHEMA`); SOLOMON's worker
builds it in a separate Blender process, saves a new version in managed
storage, renders it, and SOLOMON then reopens the saved file in a *fresh*
process and compares what is really in it with what was asked
(:func:`compare`). The result carries that validation, so the verifier and
the user see evidence, not the model's word.

Isolation: ``--background --factory-startup --disable-autoexec``, a private
HOME, no network use, one Blender at a time, a time limit, killed on timeout.
Every version is kept (``scene_v1.blend``, ``scene_v2.blend``…): nothing the
user received is overwritten.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from connectors.base import Authentication, Connector, FailureHandling, Operation
from tools.spec import Mechanism, ToolUnavailable

WORKER = Path(__file__).with_name("worker.py")
NAME = {"type": "string", "pattern": r"^\w[\w .-]{0,62}$", "description": "Letters in any language, digits, space, _ . -"}
COLOR = {"type": "string", "pattern": r"^#[0-9A-Fa-f]{6}$", "description": "Hex colour such as #ff8800."}
VEC = {"type": "array", "items": {"type": "number", "minimum": -1000, "maximum": 1000}, "minItems": 3, "maxItems": 3}
ANGLES = {"type": "array", "items": {"type": "number", "minimum": -720, "maximum": 720}, "minItems": 3, "maxItems": 3,
          "description": "Rotation in degrees around X, Y, Z."}
SCALE = {"oneOf": [{"type": "number", "minimum": 0.001, "maximum": 100},
                   {"type": "array", "items": {"type": "number", "minimum": 0.001, "maximum": 100},
                    "minItems": 3, "maxItems": 3}]}
PRIMITIVE_TYPES = ["cube", "sphere", "ico_sphere", "cylinder", "cone", "plane", "torus", "monkey"]
MATERIAL = {"type": "object", "additionalProperties": False, "properties": {
    "color": COLOR, "metallic": {"type": "number", "minimum": 0, "maximum": 1},
    "roughness": {"type": "number", "minimum": 0, "maximum": 1},
    "emission_strength": {"type": "number", "minimum": 0, "maximum": 100}}}
OBJECT = {"type": "object", "additionalProperties": False, "required": ["name", "type"], "properties": {
    "name": NAME, "type": {"enum": PRIMITIVE_TYPES,
                           "description": "Every primitive is 1 m across at scale 1 (a plane is 1 x 1 m)."},
    "location": {**VEC, "description": "Centre of the object in metres; Z is up."}, "rotation_deg": ANGLES,
    "scale": SCALE, "smooth": {"type": "boolean", "description": "Smooth shading; on by default for round shapes."},
    "on_ground": {"type": "boolean", "description": "Stand the object on the floor or table plane under it "
                                                  "(or on Z = 0); SOLOMON computes the height."},
    "material": MATERIAL}}
OBJECT_UPDATE = {**OBJECT, "required": ["name"], "properties": {
    **{k: v for k, v in OBJECT["properties"].items() if k != "type"},
    "move_by": {**VEC, "description": "Move relative to where it is, e.g. [0, 0, 1] lifts it 1 m."}}}
LIGHT = {"type": "object", "additionalProperties": False, "required": ["name", "type"], "properties": {
    "name": NAME, "type": {"enum": ["sun", "point", "area", "spot"]}, "location": VEC, "rotation_deg": ANGLES,
    "energy": {"type": "number", "minimum": 0, "maximum": 100000,
               "description": "Sun: strength 1–10 (3 = daylight). Point/area/spot: watts, e.g. 300–2000."},
    "color": COLOR, "size": {"type": "number", "minimum": 0.01, "maximum": 100}}}
CAMERA = {"type": "object", "additionalProperties": False, "description":
          "Best: give only a view; SOLOMON then frames every object automatically.", "properties": {
    "view": {"enum": ["three_quarter", "front", "side", "top", "back"]},
    "location": VEC, "look_at": {**VEC, "description": "Point the camera aims at (with location)."},
    "rotation_deg": ANGLES, "lens_mm": {"type": "number", "minimum": 8, "maximum": 300}}}
WORLD = {"type": "object", "additionalProperties": False, "properties": {
    "color": COLOR, "strength": {"type": "number", "minimum": 0, "maximum": 10}}}
RENDER = {"type": "object", "additionalProperties": False, "properties": {
    "engine": {"enum": ["eevee", "workbench", "cycles"]},
    "width": {"type": "integer", "minimum": 64, "maximum": 3840},
    "height": {"type": "integer", "minimum": 64, "maximum": 2160},
    "samples": {"type": "integer", "minimum": 1, "maximum": 256}}}
ARRANGE = {"type": "object", "additionalProperties": False, "required": ["objects"], "description":
           "Let SOLOMON place objects side by side without overlapping (positions are computed from their sizes).",
           "properties": {"objects": {"type": "array", "items": NAME, "minItems": 2, "maxItems": 50},
                          "pattern": {"enum": ["row", "grid", "circle"]},
                          "gap": {"type": "number", "minimum": 0, "maximum": 50, "description": "Metres between objects."},
                          "center": {"type": "array", "items": {"type": "number", "minimum": -1000, "maximum": 1000},
                                     "minItems": 2, "maxItems": 2}}}
SCENE_NAME = {"type": "string", "minLength": 1, "maxLength": 80, "pattern": r"^[^\x00-\x1f/\\]+$"}
SCENE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["name", "objects"], "properties": {
    "name": SCENE_NAME, "objects": {"type": "array", "items": OBJECT, "minItems": 1, "maxItems": 100},
    "lights": {"type": "array", "items": LIGHT, "maxItems": 10}, "camera": CAMERA, "world": WORLD,
    "arrange": {"type": "array", "items": ARRANGE, "maxItems": 10},
    "render": RENDER, "render_image": {"type": "boolean", "description": "Render a PNG (default true)."}}}
CHANGES_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["scene_id"], "properties": {
    "scene_id": {"type": "string", "format": "uuid"},
    "add_objects": {"type": "array", "items": OBJECT, "maxItems": 50},
    "update_objects": {"type": "array", "items": OBJECT_UPDATE, "maxItems": 50},
    "remove_objects": {"type": "array", "items": NAME, "maxItems": 50},
    "arrange": {"type": "array", "items": ARRANGE, "maxItems": 10},
    "lights": {"type": "array", "items": LIGHT, "maxItems": 10}, "camera": CAMERA, "world": WORLD, "render": RENDER,
    "render_image": {"type": "boolean"}}}
SCENE_RESULT = {"type": "object", "required": ["scene_id", "version", "validation"], "properties": {
    "scene_id": {"type": "string"}, "version": {"type": "integer"}, "validation": {"type": "object"},
    "files": {"type": "object"}, "summary": {"type": "object"}}}
EXPORT_FORMATS = ("glb", "obj", "stl", "fbx")
FILE_NAME = re.compile(r"^(scene_v\d+\.blend|render_v\d+\.png|export_v\d+\.(glb|obj|stl|fbx))$")
POSITION_TOLERANCE = 1e-3
MAX_ENERGY = {"sun": 30.0, "point": 20000.0, "spot": 20000.0, "area": 20000.0}
CLIPPED_LIMIT = 0.4  # share of fully white pixels that means a blown-out picture (unless the world itself is white)


def preflight(lights: list[dict]) -> None:
    """Refuse values that can only give a ruined picture, before Blender starts, with what to use instead."""

    for light in lights:
        energy, kind = light.get("energy"), light.get("type", "point")
        if energy is not None and energy > MAX_ENERGY[kind]:
            hint = "1–10 (3 is daylight)" if kind == "sun" else "300–2000 W"
            raise ValueError(f"Light {light['name']!r}: {kind} energy {energy:g} would burn the image white; "
                             f"use {hint}. Leave lights out for SOLOMON's default lighting.")
ANGLE_TOLERANCE = 0.05  # degrees


class BlenderFailure(ValueError):
    """The worker reported an error; explained to the model."""


# ---------------------------------------------------------------- validation of a saved scene
def _close(a, b, tolerance) -> bool:
    return all(abs(float(x) - float(y)) <= tolerance for x, y in zip(a, b))


def _vec(value, default) -> list[float]:
    if value is None:
        return list(default)
    if isinstance(value, (int, float)):
        return [float(value)] * 3
    return [float(v) for v in value]


def _angles_close(a, b) -> bool:
    return all(abs(((float(x) - float(y)) + 180) % 360 - 180) <= ANGLE_TOLERANCE for x, y in zip(a, b))


def _arranged(objects: dict, spec: dict) -> dict:
    for group in spec.get("arrange", []):
        for name in group["objects"]:
            if name not in objects:
                raise ValueError(f"arrange names {name!r}, which is not an object of the scene.")
            objects[name] = {k: v for k, v in objects[name].items() if k != "location"} | {"arranged": True}
    return objects


def expected_scene(spec: dict, previous: dict | None = None) -> dict:
    """What the saved file must contain: the requested objects (by name) and the counts of the rest."""

    objects = {o["name"]: o for o in (previous or {}).get("objects", {}).values()} if previous else {}
    return {"objects": _arranged({**objects, **{o["name"]: dict(o) for o in spec.get("objects", [])}}, spec),
            "lights": {**((previous or {}).get("lights") or {}), **{l["name"]: l for l in spec.get("lights", [])}},
            "render": {**((previous or {}).get("render") or {}), **(spec.get("render") or {})}}


def compare(expected: dict, actual: dict) -> list[str]:
    """Differences between what was asked and what the reopened file contains; [] when it matches."""

    problems: list[str] = []
    found = {o["name"]: o for o in actual.get("objects", [])}
    for name, want in expected["objects"].items():
        have = found.get(name)
        if have is None:
            problems.append(f"object {name!r} is missing")
            continue
        if want.get("type") and have.get("type") != want["type"]:
            problems.append(f"object {name!r} is a {have.get('type')}, not a {want['type']}")
        if want.get("on_ground"):
            if abs(have.get("bottom_z", 0.0) - have.get("support_z", 0.0)) > POSITION_TOLERANCE:
                problems.append(f"object {name!r} does not stand on the surface under it "
                                f"(bottom at {have.get('bottom_z')}, surface at {have.get('support_z', 0.0)})")
            if "location" in want and not _close(have["location"][:2], _vec(want["location"], (0, 0, 0))[:2],
                                                 POSITION_TOLERANCE):
                problems.append(f"object {name!r} is at {have['location']}, not {want['location']}")
        elif "location" in want and not _close(have["location"], _vec(want["location"], (0, 0, 0)),
                                               POSITION_TOLERANCE):
            problems.append(f"object {name!r} is at {have['location']}, not {want['location']}")
        if have.get("in_view") == 0 and actual.get("camera") is not None:
            problems.append(f"object {name!r} is not in the camera's view")
        if "rotation_deg" in want and not _angles_close(have["rotation_deg"], _vec(want["rotation_deg"], (0, 0, 0))):
            problems.append(f"object {name!r} is rotated {have['rotation_deg']}, not {want['rotation_deg']}")
        if "scale" in want and not _close(have["scale"], _vec(want["scale"], (1, 1, 1)), POSITION_TOLERANCE):
            problems.append(f"object {name!r} has scale {have['scale']}, not {want['scale']}")
        wanted_color = (want.get("material") or {}).get("color")
        have_color = (have.get("material") or {}).get("color")
        if wanted_color and (have_color is None or have_color.lower() != wanted_color.lower()):
            problems.append(f"object {name!r} has colour {have_color}, not {wanted_color}")
    extra = sorted(set(found) - set(expected["objects"]))
    if extra:
        problems.append(f"objects not asked for: {', '.join(extra)}")
    lights = {l["name"]: l for l in actual.get("lights", [])}
    for name, want in expected["lights"].items():
        have = lights.get(name)
        if have is None:
            problems.append(f"light {name!r} is missing")
        elif have["type"] != want["type"]:
            problems.append(f"light {name!r} is a {have['type']} light, not {want['type']}")
    if actual.get("camera") is None:
        problems.append("the scene has no camera")
    if not actual.get("lights"):
        problems.append("the scene has no light")
    render = actual.get("render") or {}
    for key in ("engine", "width", "height"):
        if key in expected["render"] and render.get(key) != expected["render"][key]:
            problems.append(f"render {key} is {render.get(key)}, not {expected['render'][key]}")
    return problems


def layout_warnings(actual: dict) -> list[str]:
    """Likely mistakes that still match the request: overlapping objects, objects in the floor, partly in view."""

    meshes = [o for o in actual.get("objects", []) if o.get("box")]
    floors = [o for o in meshes if o.get("type") == "plane"]
    solids = [o for o in meshes if o.get("type") != "plane"]
    warnings = []
    for i, first in enumerate(solids):
        for second in solids[i + 1:]:
            overlap = 1.0
            for axis in range(3):
                overlap *= max(0.0, min(first["box"][1][axis], second["box"][1][axis])
                               - max(first["box"][0][axis], second["box"][0][axis]))
            smaller = min(_volume(first["box"]), _volume(second["box"]))
            if smaller > 0 and overlap / smaller > 0.2:
                warnings.append(f"{first['name']!r} and {second['name']!r} overlap ({overlap / smaller:.0%} of the "
                                "smaller one); move them apart if they should stand side by side")
    for floor in floors:
        top = floor["box"][1][2]
        for solid in solids:
            sink = top - solid["box"][0][2]
            inside_floor = all(floor["box"][0][a] <= (solid["box"][0][a] + solid["box"][1][a]) / 2 <= floor["box"][1][a]
                               for a in (0, 1))
            if inside_floor and 0.01 < sink < (solid["box"][1][2] - solid["box"][0][2]):
                warnings.append(f"{solid['name']!r} sinks {sink:.2f} m into {floor['name']!r}; use on_ground")
    for item in solids:  # a floor larger than the picture is normal
        if 0 < item.get("in_view", 1) < 0.6:
            warnings.append(f"{item['name']!r} is only partly in the picture")
    return warnings


def _volume(box) -> float:
    return max(1e-9, (box[1][0] - box[0][0]) * (box[1][1] - box[0][1]) * max(box[1][2] - box[0][2], 1e-3))


def image_problems(render: dict | None, expected: dict) -> list[str]:
    if not render:
        return ["no image was rendered"]
    problems = []
    width, height = expected.get("width", 1280), expected.get("height", 720)
    if (render.get("width"), render.get("height")) != (width, height):
        problems.append(f"image is {render.get('width')}x{render.get('height')}, not {width}x{height}")
    if render.get("luminance_spread", 0) < 0.01:
        problems.append("the image is a single flat colour (nothing visible from the camera?)")
    elif render.get("clipped_fraction", 0) > CLIPPED_LIMIT and render.get("world_level", 0) < 0.8:
        problems.append(f"{render['clipped_fraction']:.0%} of the image is pure white: the lights are too strong")
    return problems


# ---------------------------------------------------------------- the connector
class BlenderConnector:
    def __init__(self, binary: str | None, output_root: Path, *, timeout_s: float = 180.0,
                 public_base_url: str = "") -> None:
        self.binary = binary
        self.output_root = Path(output_root)
        self.timeout_s = timeout_s
        self.download_base = f"{public_base_url}/generated-files/blender"
        self._lock = threading.Lock()  # one Blender at a time: ~400 MB RAM each, CPU-heavy renders
        self.version = self._detect_version()

    # ------------------------------------------------------------ process
    def _detect_version(self) -> str | None:
        if not self.binary:
            return None
        try:
            out = subprocess.run([self.binary, "--version"], capture_output=True, text=True, timeout=30,
                                 env=self._env(Path(tempfile.gettempdir())))
        except (OSError, subprocess.TimeoutExpired):
            return None
        match = re.search(r"Blender (\d+\.\d+(?:\.\d+)?)", out.stdout)
        return match.group(1) if match else None

    def _env(self, home: Path) -> dict[str, str]:
        return {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8",
                "BLENDER_USER_CONFIG": str(home / "config"), "BLENDER_USER_SCRIPTS": str(home / "scripts"),
                "TMPDIR": str(home)}

    def run(self, job: dict) -> dict:
        if self.version is None:
            raise ToolUnavailable("Blender is not installed or could not be started.")
        work = self.output_root / ".jobs"
        work.mkdir(parents=True, exist_ok=True)
        with self._lock, tempfile.TemporaryDirectory(dir=work) as tmp:
            home = Path(tmp)
            job = {**job, "result_path": str(home / "result.json")}
            (home / "job.json").write_text(json.dumps(job), encoding="utf-8")
            command = [self.binary, "--background", "--factory-startup", "--disable-autoexec", "-noaudio",
                       "--python-exit-code", "3", "--python", str(WORKER), "--", str(home / "job.json")]
            started = time.monotonic()
            process = subprocess.Popen(command, cwd=home, env=self._env(home), stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            try:
                output, _ = process.communicate(timeout=self.timeout_s)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise BlenderFailure(f"Blender did not finish within {self.timeout_s:.0f} s; stopped.") from None
            result_file = home / "result.json"
            if not result_file.exists():
                tail = output.decode(errors="replace")[-600:]
                raise BlenderFailure(f"Blender stopped without a result (exit {process.returncode}): {tail}")
            result = json.loads(result_file.read_text(encoding="utf-8"))
            result["seconds"] = round(time.monotonic() - started, 2)
        if not result.get("ok"):
            raise BlenderFailure(f"Blender could not do it: {result.get('error')}")
        return result

    # ------------------------------------------------------------ storage
    def _scene_dir(self, scene_id: str) -> Path:
        try:
            canonical = str(uuid.UUID(str(scene_id)))
        except ValueError:
            raise ValueError("scene_id must be the id returned by create_blender_scene.") from None
        folder = (self.output_root / canonical).resolve()
        if folder.parent != self.output_root.resolve() or not (folder / "scene.json").is_file():
            raise ValueError(f"No Blender scene {canonical} exists.")
        return folder

    def _meta(self, folder: Path) -> dict:
        return json.loads((folder / "scene.json").read_text(encoding="utf-8"))

    def _save_meta(self, folder: Path, meta: dict) -> None:
        tmp = folder / "scene.json.tmp"
        tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
        tmp.replace(folder / "scene.json")

    def resolve_file(self, scene_id: str, file_name: str) -> Path | None:
        if not FILE_NAME.match(file_name or ""):
            raise ValueError("Unknown file name.")
        path = self._scene_dir(scene_id) / file_name
        return path if path.is_file() else None

    def _url(self, scene_id: str, name: str) -> str:
        return f"{self.download_base}/{scene_id}/{name}"

    # ------------------------------------------------------------ operations
    def _finish(self, scene_id: str, folder: Path, meta: dict, version: int, result: dict, expected: dict,
                rendered: bool) -> dict:
        reopened = self.run({"action": "inspect", "blend_in": str(folder / f"scene_v{version}.blend")})
        problems = compare(expected, reopened["scene"])
        if not problems:  # checked: from now on the saved transforms are what later changes start from
            for found in reopened["scene"]["objects"]:
                if found["name"] in expected["objects"]:
                    expected["objects"][found["name"]].update(location=found["location"],
                                                              rotation_deg=found["rotation_deg"], scale=found["scale"])
                    expected["objects"][found["name"]].pop("on_ground", None)
        if rendered:
            problems += image_problems(result.get("render"), expected["render"])
        files = {"blend": self._url(scene_id, f"scene_v{version}.blend")}
        if rendered:
            files["render"] = self._url(scene_id, f"render_v{version}.png")
        summary = {"objects": [o["name"] for o in reopened["scene"]["objects"]],
                   "lights": [l["name"] for l in reopened["scene"]["lights"]],
                   "camera": reopened["scene"]["camera"], "render": reopened["scene"]["render"]}
        validation = {"status": "failed" if problems else "passed", "problems": problems,
                      "warnings": layout_warnings(reopened["scene"]),
                      "method": "saved .blend reopened in a new Blender process and compared with the request"
                                + ("; rendered image checked for size and content" if rendered else "")}
        meta["versions"].append({"version": version, "created_at": datetime.now(timezone.utc).isoformat(),
                                 "blend": f"scene_v{version}.blend",
                                 "render": f"render_v{version}.png" if rendered else None,
                                 "expected": expected, "validation": validation})
        self._save_meta(folder, meta)
        out = {"scene_id": scene_id, "version": version, "name": meta["name"], "files": files,
               "summary": summary, "validation": validation, "blender_version": reopened["scene"]["blender_version"],
               "seconds": round(result.get("seconds", 0) + reopened.get("seconds", 0), 2)}
        if result.get("defaults_added"):
            out["defaults_added"] = result["defaults_added"]
        if rendered:
            out["image"] = result["render"]
        return out

    def create_scene(self, arguments: dict[str, Any]) -> dict:
        spec = {k: v for k, v in arguments.items() if k != "render_image"}
        names = [o["name"] for o in spec["objects"]] + [l["name"] for l in spec.get("lights", [])]
        if len(set(names)) != len(names):
            raise ValueError("Every object and light needs its own name.")
        preflight(spec.get("lights", []))
        expected = expected_scene(spec)  # also checks that arrange names real objects, before Blender runs
        rendered = arguments.get("render_image", True)
        scene_id = str(uuid.uuid4())
        folder = self.output_root / scene_id
        folder.mkdir(parents=True)
        meta = {"scene_id": scene_id, "name": spec["name"], "versions": [], "exports": []}
        self._save_meta(folder, meta)
        result = self.run({"action": "build", "spec": spec, "blend_out": str(folder / "scene_v1.blend"),
                           "render_out": str(folder / "render_v1.png") if rendered else None})
        if "light" in result.get("defaults_added", []):
            expected["lights"] = {"Sun": {"name": "Sun", "type": "sun"}}
        return self._finish(scene_id, folder, meta, 1, result, expected, rendered)

    def modify_scene(self, arguments: dict[str, Any]) -> dict:
        folder = self._scene_dir(arguments["scene_id"])
        scene_id = folder.name
        with self._lock:
            meta = self._meta(folder)
        version = len(meta["versions"]) + 1
        last = meta["versions"][-1]
        changes = {k: v for k, v in arguments.items() if k not in ("scene_id", "render_image")}
        if not any(changes.values()):
            raise ValueError("No change was given.")
        preflight(changes.get("lights", []))
        rendered = arguments.get("render_image", True)
        result = self.run({"action": "modify", "changes": changes, "blend_in": str(folder / last["blend"]),
                           "blend_out": str(folder / f"scene_v{version}.blend"),
                           "render_out": str(folder / f"render_v{version}.png") if rendered else None})
        expected = json.loads(json.dumps(last["expected"]))
        for name in changes.get("remove_objects", []):
            expected["objects"].pop(name, None)
        for item in changes.get("update_objects", []):
            before = expected["objects"].get(item["name"], {})
            merged = {**before, **{k: v for k, v in item.items() if k != "move_by"}}
            if "move_by" in item and "location" not in item:
                merged["location"] = [a + b for a, b in zip(_vec(before.get("location"), (0, 0, 0)),
                                                            _vec(item["move_by"], (0, 0, 0)))]
                merged.pop("on_ground", None)
            if "material" in item:
                merged["material"] = {**(expected["objects"].get(item["name"], {}).get("material") or {}),
                                      **item["material"]}
            expected["objects"][item["name"]] = merged
        for item in changes.get("add_objects", []):
            expected["objects"][item["name"]] = item
        expected["objects"] = _arranged(expected["objects"], changes)
        for item in changes.get("lights", []):
            expected["lights"][item["name"]] = item
        expected["render"] = {**expected["render"], **(changes.get("render") or {})}
        if "width" not in expected["render"]:
            expected["render"] = {**result["scene"]["render"], **expected["render"]}
        return self._finish(scene_id, folder, meta, version, result, expected, rendered)

    def inspect_scene(self, arguments: dict[str, Any]) -> dict:
        folder = self._scene_dir(arguments["scene_id"])
        meta = self._meta(folder)
        last = meta["versions"][-1]
        result = self.run({"action": "inspect", "blend_in": str(folder / last["blend"])})
        problems = compare(last["expected"], result["scene"])
        return {"scene_id": folder.name, "version": last["version"], "scene": result["scene"],
                "matches_request": not problems, "problems": problems,
                "files": {"blend": self._url(folder.name, last["blend"]),
                          **({"render": self._url(folder.name, last["render"])} if last.get("render") else {})}}

    def export_scene(self, arguments: dict[str, Any]) -> dict:
        folder = self._scene_dir(arguments["scene_id"])
        fmt = arguments["format"]
        meta = self._meta(folder)
        last = meta["versions"][-1]
        name = f"export_v{last['version']}.{fmt}"
        target = folder / name
        if not target.exists():
            self.run({"action": "export", "blend_in": str(folder / last["blend"]), "out": str(target), "format": fmt})
        if not target.is_file() or target.stat().st_size == 0:
            raise BlenderFailure(f"Blender did not write the {fmt} file.")
        meta["exports"].append({"version": last["version"], "file": name})
        self._save_meta(folder, meta)
        return {"scene_id": folder.name, "version": last["version"], "format": fmt, "bytes": target.stat().st_size,
                "files": {fmt: self._url(folder.name, name)}}


def blender_connector(binary: str | None, output_root: Path, *, timeout_s: float = 180.0,
                      public_base_url: str = "") -> tuple[Connector, BlenderConnector]:
    engine = BlenderConnector(binary, output_root, timeout_s=timeout_s, public_base_url=public_base_url)
    sid = {"type": "object", "additionalProperties": False, "required": ["scene_id"],
           "properties": {"scene_id": {"type": "string", "format": "uuid"}}}
    operations = (
        Operation("create_blender_scene",
                  "Create a 3D scene in Blender from primitives (cube, sphere, cylinder, cone, plane, torus, monkey) "
                  "with colours; saves a .blend file and renders a PNG (no separate render step needed). Units are "
                  "metres, Z is up; every primitive is 1 m across at scale 1, so objects 1.5 m apart do not touch. "
                  "Give a floor or table plane a scale such as 6. Use on_ground for objects standing on it, arrange "
                  "(row, grid, circle) to place several objects side by side without overlap, and leave out lights "
                  "and camera for automatic lighting and framing. The result's validation says whether "
                  "the saved file and image match the request; its warnings point out likely layout mistakes.",
                  SCENE_SCHEMA, SCENE_RESULT, engine.create_scene, "scene3d.create",
                  produces=frozenset({"scene_id"}), timeout_s=timeout_s * 2 + 10),
        Operation("modify_blender_scene",
                  "Change a scene made by create_blender_scene: add, move (move_by [0, 0, 1] lifts 1 m), rotate, "
                  "scale, recolour or remove objects, arrange them (row, grid, circle), set lights, camera, world or "
                  "render settings. Saves and "
                  "renders a new version; older versions stay.",
                  CHANGES_SCHEMA, SCENE_RESULT, engine.modify_scene, "scene3d.modify", timeout_s=timeout_s * 2 + 10),
        Operation("inspect_blender_scene",
                  "Read what the latest saved version of a scene really contains: objects with positions, "
                  "rotations, sizes and colours, lights, camera and render settings.",
                  sid, {"type": "object"}, engine.inspect_scene, "scene3d.inspect", idempotent=True,
                  timeout_s=timeout_s + 10),
        Operation("export_blender_scene",
                  "Export the latest version of a scene as a 3D model file (glb, obj, stl or fbx) when the user asks "
                  "for a 3D file. Not for pictures: create and modify already make the PNG image.",
                  {**sid, "required": ["scene_id", "format"],
                   "properties": {**sid["properties"], "format": {"enum": list(EXPORT_FORMATS)}}},
                  {"type": "object"}, engine.export_scene, "scene3d.export", idempotent=True, timeout_s=timeout_s + 10),
    )
    connector = Connector(
        id="blender", name="Blender", application="Blender (blender.org)", mechanism=Mechanism.SCRIPTING,
        capabilities=("scene3d",), operations=operations,
        verification="the saved .blend is reopened in a new Blender process and compared with the request; "
                     "rendered images are checked for size and visible content",
        authentication=Authentication("none", "Local program; runs as the user with a private HOME and "
                                              "--factory-startup, so no user add-ons or settings are loaded."),
        failures=FailureHandling(retried=(), explained=("invalid scene", "unknown scene", "Blender error", "timeout"),
                                 notes="Blender not installed → APPLICATION_UNAVAILABLE; a timeout kills the process "
                                       "group. Scene changes are not retried automatically (not idempotent)."),
        version=engine.version,
        unavailable_reason="" if engine.version else "Blender was not found (SOLOMON_BLENDER_PATH).",
    )
    return connector, engine
