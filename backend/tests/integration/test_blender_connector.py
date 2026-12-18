"""The Blender connector against the real Blender program (roadmap 6.8)."""

from __future__ import annotations

import shutil

import pytest

from connectors.blender.connector import BlenderFailure, BlenderConnector

pytestmark = [pytest.mark.integration, pytest.mark.requires_blender,
              pytest.mark.skipif(shutil.which("blender") is None, reason="Blender is not installed")]

SCENE = {"name": "Test scene", "objects": [
    {"name": "Floor", "type": "plane", "scale": 4, "material": {"color": "#808080"}},
    {"name": "Box", "type": "cube", "location": [0, 0, 1], "rotation_deg": [0, 0, 20], "material": {"color": "#c03020"}},
    {"name": "Ball", "type": "sphere", "location": [2, 0, 0.5], "scale": 0.5, "smooth": True,
     "material": {"color": "#2050d0", "metallic": 0.7}}],
    "camera": {"location": [7, -7, 5], "look_at": [0, 0, 0.5]},
    "render": {"engine": "workbench", "width": 320, "height": 180}}


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    return BlenderConnector(shutil.which("blender"), tmp_path_factory.mktemp("blender"), timeout_s=120)


@pytest.fixture(scope="module")
def scene(engine):
    return engine.create_scene(dict(SCENE))


def test_create_saves_renders_and_proves_the_file_matches(engine, scene):
    assert scene["version"] == 1 and scene["validation"]["status"] == "passed"
    assert scene["validation"]["problems"] == [] and scene["validation"]["warnings"] == []
    assert "reopened in a new Blender process" in scene["validation"]["method"]
    assert scene["defaults_added"] == ["light"]  # no light was asked for: a sun was added and reported
    assert sorted(scene["summary"]["objects"]) == ["Ball", "Box", "Floor"]
    assert (scene["image"]["width"], scene["image"]["height"]) == (320, 180) and scene["image"]["luminance_spread"] > 0.01
    assert engine.resolve_file(scene["scene_id"], "scene_v1.blend").stat().st_size > 0
    assert engine.resolve_file(scene["scene_id"], "render_v1.png").read_bytes()[:4] == b"\x89PNG"


def test_inspect_reads_the_saved_file(engine, scene):
    found = engine.inspect_scene({"scene_id": scene["scene_id"]})
    box = next(o for o in found["scene"]["objects"] if o["name"] == "Box")
    assert box["type"] == "cube" and box["location"] == [0, 0, 1] and box["material"]["color"] == "#c03020"
    assert box["dimensions"] == [1, 1, 1]  # every primitive is 1 m across at scale 1
    assert abs(box["rotation_deg"][2] - 20) < 0.01 and box["vertices"] == 8
    assert found["matches_request"] and found["scene"]["blender_version"].startswith(engine.version)


def test_modify_makes_a_new_version_and_keeps_the_old_one(engine, scene):
    changed = engine.modify_scene({"scene_id": scene["scene_id"], "remove_objects": ["Ball"],
                                   "update_objects": [{"name": "Box", "location": [0, 0, 2], "material": {"color": "#20a040"}}],
                                   "add_objects": [{"name": "Cone", "type": "cone", "location": [-2, 0, 1]}]})
    assert changed["version"] == 2 and changed["validation"]["status"] == "passed"
    assert sorted(changed["summary"]["objects"]) == ["Box", "Cone", "Floor"]
    assert engine.resolve_file(scene["scene_id"], "scene_v1.blend") is not None  # the first version is kept
    with pytest.raises(BlenderFailure, match="No object named 'Ghost'"):
        engine.modify_scene({"scene_id": scene["scene_id"], "remove_objects": ["Ghost"]})
    assert engine.resolve_file(scene["scene_id"], "scene_v3.blend") is None  # a failed change saves nothing


def test_export(engine, scene):
    exported = engine.export_scene({"scene_id": scene["scene_id"], "format": "stl"})
    assert exported["bytes"] > 1000 and exported["files"]["stl"].endswith("/export_v2.stl")


def test_a_camera_looking_at_nothing_fails_validation(engine):
    empty_view = engine.create_scene({"name": "Away", "objects": [{"name": "Box", "type": "cube"}],
                                      "camera": {"location": [0, 0, 50], "look_at": [0, 0, 100]},
                                      "world": {"color": "#336699"},
                                      "render": {"engine": "workbench", "width": 128, "height": 128}})
    assert empty_view["validation"]["status"] == "failed"
    assert any("single flat colour" in p for p in empty_view["validation"]["problems"])


LIVE_BAD_REQUEST = {  # Qwen3.5-4B's first live request (2026-12-18), which gave a white, badly framed picture
    "name": "grey_floor", "camera": {"lens_mm": 50, "location": [0, 3, 5], "look_at": [0, 1, 0]},
    "lights": [{"name": "sun", "type": "sun", "energy": 10000, "location": [5, 5, 5]}],
    "objects": [{"name": "floor", "type": "plane", "scale": 10, "material": {"color": "#808080"}},
                {"name": "cube", "type": "cube", "location": [0, 1, 0], "material": {"color": "#FF0000"}}]}


def test_absurd_light_is_refused_before_blender_runs_with_what_to_use(engine):
    with pytest.raises(ValueError, match=r"sun energy 10000 would burn the image white; use 1–10"):
        engine.create_scene(dict(LIVE_BAD_REQUEST))


def test_automatic_framing_on_ground_and_relative_moves(engine):
    made = engine.create_scene({"name": "Auto", "objects": [
        {"name": "Floor", "type": "plane", "scale": 6, "material": {"color": "#909090"}},
        {"name": "Box", "type": "cube", "location": [-3, 0, 0], "on_ground": True, "material": {"color": "#c03020"}},
        {"name": "Ball", "type": "sphere", "location": [3, 1, 0], "scale": 0.6, "on_ground": True}],
        "camera": {"view": "three_quarter"}, "render": {"engine": "workbench", "width": 320, "height": 180}})
    assert made["validation"]["status"] == "passed", made["validation"]
    found = {o["name"]: o for o in engine.inspect_scene({"scene_id": made["scene_id"]})["scene"]["objects"]}
    assert found["Box"]["location"] == [-3, 0, 0.5] and found["Ball"]["bottom_z"] == 0
    assert all(o["in_view"] > 0.5 for o in found.values())  # SOLOMON framed every object
    lifted = engine.modify_scene({"scene_id": made["scene_id"], "update_objects": [{"name": "Box", "move_by": [0, 0, 1]}]})
    assert lifted["validation"]["status"] == "passed"
    assert {o["name"]: o for o in engine.inspect_scene({"scene_id": made["scene_id"]})["scene"]["objects"]}[
        "Box"]["location"] == [-3, 0, 1.5]


def test_an_object_outside_the_picture_fails_validation(engine):
    made = engine.create_scene({"name": "Off", "objects": [
        {"name": "Seen", "type": "cube"}, {"name": "Behind", "type": "cube", "location": [0, 0, 60]}],
        "camera": {"location": [10, 0, 0], "look_at": [0, 0, 0]}, "render": {"engine": "workbench", "width": 160, "height": 90}})
    assert made["validation"]["status"] == "failed"
    assert "object 'Behind' is not in the camera's view" in made["validation"]["problems"]


def test_layout_mistakes_are_warned_about_but_do_not_fail(engine):
    # The layout of Qwen3.5-4B's second live request: 2 m objects 1 m apart, sunk into the floor.
    made = engine.create_scene({"name": "Crowded", "objects": [
        {"name": "floor", "type": "plane", "material": {"color": "#808080"}},
        {"name": "cube", "type": "cube", "scale": 2}, {"name": "sphere", "type": "sphere", "location": [1, 0, 0], "scale": 2}],
        "render": {"engine": "workbench", "width": 160, "height": 90}})
    assert made["validation"]["status"] == "passed"
    warnings = " | ".join(made["validation"]["warnings"])
    assert "'cube' and 'sphere' overlap" in warnings and "'cube' sinks 1.00 m into 'floor'; use on_ground" in warnings



def test_on_ground_stands_on_the_table_plane_and_names_may_be_russian(engine):
    made = engine.create_scene({"name": "Стол", "objects": [
        {"name": "пол", "type": "plane", "scale": 8},
        {"name": "стол", "type": "plane", "scale": [3, 2, 1], "location": [0, 0, 0.8], "material": {"color": "#ffffff"}},
        {"name": "цилиндр 1", "type": "cylinder", "location": [-1, 0, 0], "scale": 0.4, "on_ground": True},
        {"name": "цилиндр 2", "type": "cylinder", "location": [3.5, 0, 0], "scale": 0.4, "on_ground": True}],
        "render": {"engine": "workbench", "width": 160, "height": 90}})
    assert made["validation"]["status"] == "passed", made["validation"]
    found = {o["name"]: o for o in engine.inspect_scene({"scene_id": made["scene_id"]})["scene"]["objects"]}
    assert found["цилиндр 1"]["bottom_z"] == 0.8 and found["цилиндр 1"]["support_z"] == 0.8  # on the table
    assert found["цилиндр 2"]["bottom_z"] == 0 and found["цилиндр 2"]["support_z"] == 0  # off the table: on the floor


def test_solomon_arranges_objects_without_overlap_on_the_table(engine):
    made = engine.create_scene({"name": "Ряд, стол", "objects": [
        {"name": "стол", "type": "plane", "scale": [6, 3, 1], "location": [0, 0, 0.75], "material": {"color": "#ffffff"}},
        *[{"name": f"цилиндр {i}", "type": "cylinder", "scale": [1, 1, 1.5], "on_ground": True,
           "material": {"color": "#ff8800"}} for i in (1, 2, 3)],
        {"name": "тор", "type": "torus", "on_ground": True, "material": {"color": "#20a040"}}],
        "arrange": [{"objects": ["цилиндр 1", "цилиндр 2", "цилиндр 3", "тор"], "pattern": "row", "gap": 0.3}],
        "render": {"engine": "workbench", "width": 320, "height": 180}})
    assert made["validation"]["status"] == "passed" and made["validation"]["warnings"] == [], made["validation"]
    found = {o["name"]: o for o in engine.inspect_scene({"scene_id": made["scene_id"]})["scene"]["objects"]}
    xs = [found[f"цилиндр {i}"]["location"][0] for i in (1, 2, 3)]
    assert xs == sorted(xs) and all(abs((b - a) - 1.3) < 1e-3 for a, b in zip(xs, xs[1:]))  # 1 m wide + 0.3 m gap
    assert all(found[n]["bottom_z"] == 0.75 for n in ("цилиндр 1", "тор"))  # standing on the table
    with pytest.raises(ValueError, match="arrange names 'ghost'"):
        engine.create_scene({"name": "x", "objects": [{"name": "a", "type": "cube"}],
                             "arrange": [{"objects": ["a", "ghost"]}]})
