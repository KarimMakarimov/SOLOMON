"""The context store contract, for the in-memory and the PostgreSQL store (roadmap 5.1).

The PostgreSQL store runs in a temporary schema built by the real
migrations and dropped afterwards; the live schema is never touched.
"""

from __future__ import annotations

import contextlib
import uuid

from datetime import timedelta

import pytest

import database
import migrations
from context import InMemoryContextStore, PostgresContextStore, TaskRecord
from context.store import CheckpointRecord, ExecutionRecord, PlanRecord, utcnow
from orchestrator.state import InvalidTransition

pytestmark = pytest.mark.integration

psycopg = pytest.importorskip("psycopg")


@pytest.fixture(scope="module")
def pg_schema():
    try:
        admin = database.connect_direct(autocommit=True)
    except (ValueError, psycopg.Error) as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"solomon_test_{uuid.uuid4().hex[:12]}"
    admin.execute(f'CREATE SCHEMA "{name}"')
    try:
        migrations.apply(admin, schema=name)
        yield name
    finally:
        admin.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        admin.close()


def schema_connect(schema):
    @contextlib.contextmanager
    def connect():
        connection = database.connect_direct()
        try:
            connection.execute(f'SET search_path TO "{schema}"')
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    return connect


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.requires_db)])
def store(request):
    if request.param == "memory":
        return InMemoryContextStore()
    schema = request.getfixturevalue("pg_schema")
    connect = schema_connect(schema)
    with connect() as connection:
        connection.execute("INSERT INTO conversations (title) VALUES ('t') ON CONFLICT DO NOTHING")
    return PostgresContextStore(connect)


def conversation_id(store):
    if isinstance(store, InMemoryContextStore):
        return 1
    with store._connect() as connection:
        return connection.execute("SELECT id FROM conversations ORDER BY id LIMIT 1").fetchone()[0]


def new_task(store, **values):
    task = TaskRecord(id=str(uuid.uuid4()), conversation_id=conversation_id(store), goal="goal", **values)
    store.create_task(task)
    return task


def execution(task_id, *, status="started", tool="t", round=1, **values):
    return ExecutionRecord(id=str(uuid.uuid4()), task_id=task_id, call_id="c", round=round, tool=tool,
                           arguments_sha256="a" * 64, arguments_preview="{}", idempotent=False, status=status,
                           **values)


def checkpoint(task, sequence, status="validated"):
    return CheckpointRecord(id=str(uuid.uuid4()), task_id=task.id, conversation_id=task.conversation_id,
                            sequence=sequence, version=1, reason="threshold", source="deterministic",
                            body={"n": sequence}, body_sha256="b" * 64, status=status)


def test_tasks_round_trip(store):
    task = new_task(store)
    assert task.status == "created"
    store.update_task(task.id, rounds_used=3, tool_calls_used=4, prompt_tokens_total=99)
    for state in ("ready", "running", "compacting"):
        store.transition_task(task.id, state)

    loaded = store.get_task(task.id)
    assert (loaded.status, loaded.rounds_used, loaded.tool_calls_used, loaded.prompt_tokens_total) == (
        "compacting", 3, 4, 99)
    assert store.get_task(str(uuid.uuid4())) is None
    assert store.latest_task(task.conversation_id, ("compacting",)).id == task.id
    with pytest.raises(ValueError, match="only through transition_task"):
        store.update_task(task.id, status="completed")


def test_transitions_are_checked_and_leave_an_ordered_history(store):
    task = new_task(store)
    assert store.transition_task(task.id, "planning", details={"note": "x"}) == "created"
    with pytest.raises(InvalidTransition, match="planning → verifying is not allowed"):
        store.transition_task(task.id, "verifying")
    with pytest.raises(InvalidTransition, match="expected"):
        store.transition_task(task.id, "ready", expected=["running"])
    store.transition_task(task.id, "ready")
    store.append_task_event(task.id, "routed", {"agents": ["calculator"]})
    store.transition_task(task.id, "running")
    store.transition_task(task.id, "verifying")
    store.transition_task(task.id, "partially_completed", kind="state", error_code=None, rounds_used=2)
    with pytest.raises(InvalidTransition):  # terminal
        store.transition_task(task.id, "running")
    with pytest.raises(KeyError):
        store.transition_task(str(uuid.uuid4()), "ready")

    events = store.task_events(task.id)
    assert [(e.seq, e.kind, e.from_status, e.to_status) for e in events] == [
        (1, "created", None, "created"), (2, "state", "created", "planning"), (3, "state", "planning", "ready"),
        (4, "routed", None, None), (5, "state", "ready", "running"), (6, "state", "running", "verifying"),
        (7, "state", "verifying", "partially_completed")]
    assert events[1].details == {"note": "x"} and events[3].details == {"agents": ["calculator"]}
    assert store.get_task(task.id).rounds_used == 2


def test_event_details_are_redacted_and_bounded(store):
    task = new_task(store)
    store.append_task_event(task.id, "note", {"token": "ghp_abcdefghijklmnopqrstuvwxyz0123", "long": "x" * 5000})
    details = store.task_events(task.id)[-1].details
    assert "ghp_" not in str(details) and len(details["long"]) <= 2000
    assert store.latest_task(task.conversation_id, ("cancelled",)) is None


def test_executions_round_trip_with_json_results(store):
    task = new_task(store)
    record = execution(task.id)
    store.begin_execution(record)
    store.finish_execution(record.id, status="completed", ok=True, result={"ok": True, "result": {"x": [1, "ü"]}},
                           result_sha256="c" * 64, finished_at=utcnow())

    (loaded,) = store.executions(task.id)
    assert loaded.status == "completed" and loaded.ok is True
    assert loaded.result == {"ok": True, "result": {"x": [1, "ü"]}}
    assert store.get_execution(record.id).result_sha256 == "c" * 64


def test_activation_supersedes_and_pruning_keeps_the_active_checkpoint(store):
    task = new_task(store)
    records = [checkpoint(task, number) for number in (1, 2, 3, 4)]
    for record in records:
        store.insert_checkpoint(record)
    store.activate_checkpoint(task.id, records[0].id)
    store.activate_checkpoint(task.id, records[1].id)

    statuses = {c.sequence: c.status for c in store.checkpoints(task.id)}
    assert statuses == {1: "superseded", 2: "active", 3: "validated", 4: "validated"}
    assert store.get_task(task.id).active_checkpoint_id == records[1].id

    with pytest.raises(Exception):
        store.activate_checkpoint(task.id, records[0].id)  # superseded cannot come back
    with pytest.raises(Exception):
        store.insert_checkpoint(checkpoint(task, 2))  # sequence is unique per task

    store.prune_checkpoints(task.id, keep=1)
    assert {c.sequence for c in store.checkpoints(task.id)} == {2, 4}  # newest + active


def test_sessions(store):
    task = new_task(store)
    session = str(uuid.uuid4())
    store.open_session(session, task.id, None)
    store.close_session(session, "active", 1234)
    store.close_session(session, "retired")

    (row,) = store.sessions(task.id)
    assert (row["status"], row["prompt_tokens"]) == ("retired", 1234) and row["ended_at"] is not None


def test_start_up_recovery_marks_unfinished_work(store):
    running = new_task(store, status="running")
    done = new_task(store, status="completed")
    started = execution(running.id)
    finished = execution(running.id, status="completed")
    store.begin_execution(started)
    store.begin_execution(finished)
    session = str(uuid.uuid4())
    store.open_session(session, running.id, None)

    interrupted = store.interrupt_unfinished()

    assert running.id in interrupted and done.id not in interrupted
    assert store.get_task(running.id).status == "interrupted"
    last = store.task_events(running.id)[-1]
    assert (last.from_status, last.to_status, last.details) == ("running", "interrupted",
                                                                {"reason": "found unfinished at start-up"})
    assert store.get_task(done.id).status == "completed"
    assert {e.id: e.status for e in store.executions(running.id)} == {started.id: "unknown", finished.id: "completed"}
    assert store.sessions(running.id)[0]["status"] == "failed"


@pytest.mark.requires_db
def test_long_task_hands_off_through_postgres(pg_schema):
    """The end-to-end fake run of the unit tests, with PostgreSQL as the store."""

    from tests.unit.test_context_manager import averages, make_manager, run
    from tests.fakes.fake_llm import reply

    store = PostgresContextStore(schema_connect(pg_schema))
    manager = make_manager(limit=6000, store=store)
    result = run(manager, [*averages(10), reply("Done.")])

    task = store.get_task(result.task.task_id)
    assert task.status == "completed" and task.active_checkpoint_id
    active = store.get_checkpoint(task.active_checkpoint_id)
    assert active.status == "active" and active.body["task_id"] == task.id
    assert len(store.executions(task.id)) == 10
    assert all(s["status"] == "retired" for s in store.sessions(task.id))


def plan_record(task_id, version=1, status="active", **values):
    body = {"mode": "plan", "objective": "o", "steps": [{"id": "s1", "tool": None}]}
    return PlanRecord(id=str(uuid.uuid4()), task_id=task_id, version=version, mode="plan", source="model",
                      status=status, body=body, body_sha256="b" * 64, **values)


def test_plans_are_versioned_per_task_and_set_on_the_task(store):
    task = new_task(store)
    rejected = plan_record(task.id, 1, "rejected", validation_errors=["unknown tool x"], planner_ms=900,
                           prompt_tokens=500, completion_tokens=80)
    active = plan_record(task.id, 2, derived={"required_tools": ["calculate_average"], "risk_level": "low"})
    store.insert_plan(rejected)
    store.insert_plan(active)
    store.update_task(task.id, plan_mode="plan", active_plan_id=active.id, planning_outcome="repaired")

    plans = store.plans(task.id)
    assert [(p.version, p.status, p.validation_errors) for p in plans] == [
        (1, "rejected", ["unknown tool x"]), (2, "active", [])]
    assert store.get_plan(active.id).derived == {"required_tools": ["calculate_average"], "risk_level": "low"}
    assert store.get_plan(rejected.id).body == rejected.body
    stored = store.get_task(task.id)
    assert (stored.plan_mode, stored.active_plan_id, stored.planning_outcome) == ("plan", active.id, "repaired")
    with pytest.raises(Exception):
        store.insert_plan(plan_record(task.id, 2))  # one row per version
