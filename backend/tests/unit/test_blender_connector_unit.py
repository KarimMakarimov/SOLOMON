"""Blender connector without Blender (roadmap 6.8): framework, request checks, storage safety, failures."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from connectors.base import ConnectorRegistry
from connectors.blender.connector import (CHANGES_SCHEMA, SCENE_SCHEMA, BlenderConnector, BlenderFailure,
                                          blender_connector, compare, expected_scene, image_problems)
from tools.spec import Mechanism, RiskLevel, ToolUnavailable

pytestmark = pytest.mark.unit

SPEC = {"name": "Test", "objects": [
    {"name": "Cube", "type": "cube", "location": [0, 0, 1], "rotation_deg": [0, 0, 30], "scale": 1,
     "material": {"color": "#D03020"}},
    {"name": "Floor", "type": "plane", "scale": [5, 5, 1]}],
    "lights": [{"name": "Key", "type": "area"}], "render": {"engine": "eevee", "width": 640, "height": 360}}
ACTUAL = {"objects": [
    {"name": "Cube", "type": "cube", "location": [0, 0, 1.0], "rotation_deg": [0, 0, 390.0001], "scale": [1, 1, 1],
     "material": {"color": "#d03020"}},
    {"name": "Floor", "type": "plane", "location": [0, 0, 0], "rotation_deg": [0, 0, 0], "scale": [5, 5, 1]}],
    "lights": [{"name": "Key", "type": "area"}], "camera": {"name": "Camera"},
    "render": {"engine": "eevee", "width": 640, "height": 360}}


def test_a_matching_scene_has_no_problems_angles_wrap_and_colours_ignore_case():
    assert compare(expected_scene(SPEC), ACTUAL) == []


def test_every_kind_of_difference_is_reported():
    actual = json.loads(json.dumps(ACTUAL))
    actual["objects"][0].update(location=[0, 0, 2], material={"color": "#00ff00"}, type="sphere")
    actual["objects"].append({"name": "Stray", "type": "cube"})
    del actual["objects"][1]
    actual["lights"] = []
    actual["camera"] = None
    actual["render"]["width"] = 1280
    problems = compare(expected_scene(SPEC), actual)
    for expected in ("is a sphere, not a cube", "is at [0, 0, 2]", "colour #00ff00, not #D03020",
                     "'Floor' is missing", "not asked for: Stray", "light 'Key' is missing", "no camera",
                     "no light", "render width is 1280, not 640"):
        assert any(expected in p for p in problems), (expected, problems)


def test_image_checks():
    assert image_problems({"width": 640, "height": 360, "luminance_spread": 0.2}, {"width": 640, "height": 360}) == []
    assert image_problems(None, {}) == ["no image was rendered"]
    flat = image_problems({"width": 64, "height": 64, "luminance_spread": 0.0}, {"width": 640, "height": 360})
    assert len(flat) == 2 and "single flat colour" in flat[1]


@pytest.mark.parametrize("bad", [
    {"name": "x", "objects": []},
    {"name": "x", "objects": [{"name": "a", "type": "teapot"}]},
    {"name": "x", "objects": [{"name": "../../etc", "type": "cube"}]},
    {"name": "x", "objects": [{"name": "a", "type": "cube", "location": [0, 0, 99999]}]},
    {"name": "x", "objects": [{"name": "a", "type": "cube", "material": {"color": "red"}}]},
    {"name": "x", "objects": [{"name": "a", "type": "cube", "script": "import os"}]},
    {"name": "x", "objects": [{"name": "a", "type": "cube"}], "render": {"width": 10000}},
    {"name": "x", "objects": [{"name": "a", "type": "cube"}], "python": "bpy.ops.wm.quit_blender()"},
])
def test_the_scene_schema_refuses_code_paths_and_absurd_values(bad):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, SCENE_SCHEMA)


def test_the_schemas_accept_a_full_request():
    jsonschema.validate(SPEC, SCENE_SCHEMA)
    jsonschema.validate({"scene_id": "0b2f2c86-1c55-4a55-9d5a-1d7f0c0c9e01", "remove_objects": ["Cube"]},
                        CHANGES_SCHEMA)


def test_without_blender_the_connector_offers_nothing(tmp_path):
    connector, engine = blender_connector(None, tmp_path)
    assert not connector.available and connector.unavailable_reason
    assert ConnectorRegistry([connector]).tool_specs() == []
    with pytest.raises(ToolUnavailable):
        engine.run({"action": "inspect"})


def test_the_connector_declares_everything_the_framework_asks_for(tmp_path):
    connector, _ = blender_connector(None, tmp_path)
    connector.version = "4.0.2"  # as if detected
    described = connector.describe()
    assert described["mechanism"] == "scripting" and described["authentication"]["kind"] == "none"
    assert described["verification"] and described["failure_handling"]["explained"]
    ops = {op["name"]: op for op in described["operations"]}
    assert set(ops) == {"create_blender_scene", "modify_blender_scene", "inspect_blender_scene",
                        "export_blender_scene"}  # create and modify render themselves: no separate step to forget
    assert all(op["input_schema"]["type"] == "object" and op["output_schema"] for op in ops.values())
    specs = {s.name: s for s in connector.tool_specs()}
    assert all(s.risk_level is RiskLevel.LOW and s.mechanism is Mechanism.SCRIPTING for s in specs.values())
    assert specs["inspect_blender_scene"].idempotent and not specs["modify_blender_scene"].idempotent
    with pytest.raises(ValueError):
        ConnectorRegistry([connector, connector])


def test_files_are_found_by_id_and_fixed_names_only(tmp_path):
    engine = BlenderConnector(None, tmp_path)
    scene = tmp_path / "0b2f2c86-1c55-4a55-9d5a-1d7f0c0c9e01"
    scene.mkdir()
    (scene / "scene.json").write_text("{}")
    (scene / "render_v1.png").write_bytes(b"png")
    (tmp_path / "secret.txt").write_text("no")
    assert engine.resolve_file(scene.name, "render_v1.png") == scene / "render_v1.png"
    assert engine.resolve_file(scene.name, "render_v2.png") is None
    for name in ("../secret.txt", "scene.json", "render_v1.png/../../secret.txt", "x.py"):
        with pytest.raises(ValueError):
            engine.resolve_file(scene.name, name)
    for scene_id in ("..", "not-a-uuid", "11111111-1111-1111-1111-111111111111"):
        with pytest.raises(ValueError):
            engine.resolve_file(scene_id, "render_v1.png")


def fake_blender(tmp_path, body: str) -> str:
    script = tmp_path / "blender"
    script.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'Blender 9.9.9'; exit 0; fi\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def test_a_hanging_blender_is_killed_and_reported(tmp_path):
    engine = BlenderConnector(fake_blender(tmp_path, "sleep 30\n"), tmp_path / "out", timeout_s=1)
    assert engine.version == "9.9.9"
    with pytest.raises(BlenderFailure, match="did not finish within 1 s"):
        engine.run({"action": "inspect"})


def test_a_crashing_blender_is_reported_with_its_output(tmp_path):
    engine = BlenderConnector(fake_blender(tmp_path, "echo 'Segmentation fault'; exit 139\n"), tmp_path / "out")
    with pytest.raises(BlenderFailure, match="Segmentation fault"):
        engine.run({"action": "inspect"})


def test_the_process_gets_a_private_home_and_no_inherited_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLOMON_API_TOKEN", "must-not-leak")
    body = ('job="$(eval echo \\${$#})"; dir=$(dirname "$job"); '
            'env > "$dir/env.txt"; cp "$dir/env.txt" ' + str(tmp_path / "seen_env.txt") + '; '
            'echo \'{"ok": true, "scene": {}}\' > "$dir/result.json"\n')
    engine = BlenderConnector(fake_blender(tmp_path, body), tmp_path / "out")
    engine.run({"action": "inspect"})
    seen = (tmp_path / "seen_env.txt").read_text()
    assert "must-not-leak" not in seen and "HOME=" + str(tmp_path / "out" / ".jobs") in seen


def record(tool, payload, rid="e1"):
    return SimpleNamespace(tool=tool, status="completed", ok=True, id=rid, deduplicated_from=None,
                           result={"ok": True, "result": payload}, arguments_preview="")


def test_the_verifier_uses_the_latest_saved_version_of_each_scene():
    from orchestrator.verification import Verdict, verify

    sid = "0b2f2c86-1c55-4a55-9d5a-1d7f0c0c9e01"
    created = record("create_blender_scene", {"scene_id": sid, "validation": {"status": "failed",
                                                                              "problems": ["object 'A' is missing"]}})
    fixed = record("modify_blender_scene", {"scene_id": sid, "validation": {"status": "passed", "problems": []}}, "e2")
    assert verify(plan_steps=[], executions=[created], answer="done").verdict is Verdict.VERIFICATION_FAILED
    report = verify(plan_steps=[], executions=[created, fixed], answer=f"Scene {sid} is ready.")
    assert report.verdict is Verdict.VERIFIED and report.checks[0].evidence == ["e2"]
    other = verify(plan_steps=[], executions=[created, fixed], answer="See 11111111-1111-1111-1111-111111111111")
    assert any(c.kind == "answer_reference" and c.status == "failed" for c in other.checks)


def test_blown_out_images_fail_unless_the_world_is_white():
    blown = {"width": 64, "height": 64, "luminance_spread": 0.2, "clipped_fraction": 0.7, "world_level": 0.0}
    assert "too strong" in image_problems(blown, {"width": 64, "height": 64})[0]
    assert image_problems({**blown, "world_level": 1.0}, {"width": 64, "height": 64}) == []
