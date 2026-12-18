# Application connectors (roadmap 6.8, master prompt §6.4)

## Framework — `backend/connectors/base.py`

A `Connector` declares everything the master prompt asks of a connector:

| Field | Meaning |
|---|---|
| `id`, `name`, `application`, `version` | identity; the version is detected at start-up, and `None` means not available |
| `capabilities` | what it provides (matched by agents and the planner) |
| `operations` | each `Operation` has: name, description, input and output JSON Schema, capability, risk level, permissions, idempotence, time budget |
| `authentication` | kind (`none`, `os_user`, `token_file`, `oauth`) and how credentials are kept out of tool arguments and away from the model |
| `mechanism` | execution method (`Mechanism`: API, SDK, scripting, CLI, browser, GUI) |
| `failures` | which failures are retried and which are explained to the model |
| `verification` | how results are checked |

`Connector.tool_specs()` turns the operations into ordinary `ToolSpec`s. Connectors therefore go through the same executor, permission manager, approvals, audit log, ledger, budgets and verification as every tool. `ConnectorRegistry` refuses duplicate ids and operation names, and offers tools only from available connectors.

`GET /connectors` lists every connector with its identity, operations, schemas, failure handling and verification.

## Blender connector — `backend/connectors/blender/`

**Mechanism.** Blender's Python API (scripting), the preferred integration in the master prompt. The model **never writes Python**. It sends a declarative scene (JSON Schema `SCENE_SCHEMA`), and SOLOMON's fixed worker (`worker.py`, run inside Blender) builds it.

| Operation | What it does |
|---|---|
| `create_blender_scene` | primitives (cube, sphere, ico sphere, cylinder, cone, plane, torus, monkey; **1 m across at scale 1**), materials (colour, metallic, roughness, emission), lights, camera, world, render settings. Saves `scene_v1.blend` and renders `render_v1.png` |
| `modify_blender_scene` | add, update, remove objects; `move_by` relative moves; lights, camera, world, render. Saves **a new version** (`scene_vN.blend`, `render_vN.png`); older versions are never overwritten |
| `inspect_blender_scene` | what the latest saved file really contains: transforms, sizes, bottom height, share in the camera view, materials, lights, camera, render |
| `export_blender_scene` | glb, obj, stl or fbx of the latest version |

There is no separate render operation: create and modify render themselves. An earlier version had one; the planner kept planning it as an extra step, which then counted as "not done".

### Helpers that SOLOMON computes, not the model

The 4B model's live requests showed it cannot do the spatial arithmetic. These helpers do it for the model.

| Helper | What it does |
|---|---|
| **Automatic framing** | with no camera location, the camera is placed on the chosen side (`three_quarter`, `front`, `side`, `top`, `back`) so every object is in the picture |
| **Default lighting** | a sun of strength 3 when no light is given (reported in `defaults_added`) |
| **`on_ground`** | stands the object on the floor or table plane under it, or on Z = 0 |
| **`arrange`** | a row, grid or circle with a gap, computed from the objects' real sizes |
| **Pre-flight refusal** | light energies that can only burn the image white (e.g. a sun of 10 000) are refused before Blender starts, with the range to use instead |
| **Smooth shading** | on by default for round shapes |

### Isolation

- `--background --factory-startup --disable-autoexec -noaudio`: no user add-ons or preferences, and no scripts stored inside .blend files;
- a private HOME and TMPDIR per job, and an environment with only `PATH`, `HOME`, `LANG` and Blender's config paths (no API token, no secrets);
- one Blender at a time (about 400 MB RAM each);
- `SOLOMON_BLENDER_TIMEOUT_S` (180 s); on timeout the whole process group is killed;
- files live under `SOLOMON_BLENDER_OUTPUT_ROOT`. They are served only by scene UUID and a fixed file-name pattern (`/generated-files/blender/{id}/{scene_vN.blend|render_vN.png|export_vN.ext}`), never by a path;
- names: letters in any language, digits, space, `_ . -`. Numbers are bounded by the schema (positions ±1000 m, scale 0.001–100, images up to 3840×2160, at most 100 objects).

### Verification

Each create and modify reopens the saved `.blend` in a **new** Blender process and compares it with the request:

- **Objects:** present, type, position, rotation (mod 360°), scale, colour; nothing extra; on the surface when `on_ground` is set; inside the camera view.
- **Scene:** the lights, a camera, and the render size and engine.
- **Image:** its size; not a single flat colour; not blown out (over 40 % pure white while the world is not white).

Any mismatch means `failed`. Likely layout mistakes that still match the request become **warnings**: overlapping objects, objects sunk into a plane, objects only partly in the picture. The model sees the warnings and can fix them or tell the user.

The verifier's `scene3d` check uses the latest version of each scene the task touched. `answer_reference` refuses scene ids the task did not create. Settings: `SOLOMON_BLENDER` (on), `SOLOMON_BLENDER_PATH`, `SOLOMON_BLENDER_OUTPUT_ROOT`, `SOLOMON_BLENDER_TIMEOUT_S`. The `blender` agent ("3D scene builder") has the four tools.

## Evidence (2026-12-18, Blender 4.0.2, Qwen3.5-4B)

**Tests.** 21 unit tests without Blender:
- comparison, schema refusals (code fields, paths, absurd values);
- file lookup by id and pattern only;
- a hanging fake Blender is killed;
- a crash is reported;
- the environment does not leak the API token;
- the verifier.

11 integration tests on real Blender:
- create, inspect, modify (versions kept);
- export;
- the live bad request is refused;
- framing, `on_ground` and `move_by`;
- an object out of view fails;
- layout warnings;
- Russian names and a table;
- arrangement on a table.

**Live through the API** (`docs/benchmarks/results/2026-12-18-blender/`). A create or modify takes about 4 s (build, render, reopen).

| Run | Outcome |
|---|---|
| First connector version | the model asked for a sun of 10 000 and a camera almost on the objects: a white, unreadable picture that still "matched the request". This led to the pre-flight refusal, automatic framing and the image exposure check |
| "Grey floor, red cube, blue sphere right, yellow cone left; render" → "make the cube green, lift it 1 m, export GLB" | after the fixes: both **verified**. "Lift 1 m" became Z 0.5 → 1.5 (`move_by`); the model reported the overlap warnings to the user |
| Russian: "white table, three orange cylinders in a row, green torus" | earlier versions: Cyrillic names refused (fixed); `on_ground` ignored the table (fixed); eight attempts to fix overlaps. Last run: the model did not use `arrange`, so the overlaps were reported as warnings. The planner added an export step for "show the picture" → **verification_failed** (TD-28) |
| "Five spheres of different colours in a circle on a dark floor" | the model used `arrange: circle`: no overlap, no warnings, **verified** |

## Limits (design level)

- **Blocking-out quality, not artistic design:** primitives, flat materials, simple lighting; no textures, modifiers, imported assets or animation (TD-34).
- SOLOMON checks that the scene and image match the request, and flags likely layout mistakes. It cannot judge whether the result *looks good*: that needs the perception layer (6.9).
- The 4B model does not always use the helpers (`arrange`, `on_ground`) and sometimes plans steps nobody asked for (TD-28).
