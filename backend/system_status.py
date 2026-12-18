"""``GET /system/status``: health of every SOLOMON component (roadmap 4.5).

Owner decisions: components model, database, storage and resources,
security, plus the runtime state the Runtime Manager writes
(``runtime/state.py``). Each component has the same shape so the app can
show any of them:

    {"id", "title", "state": "ok" | "warning" | "error" | "unknown",
     "summary": one line, "details": {name: value}}

Every probe is isolated: a failing probe makes its component ``error`` or
``unknown`` and never fails the request. Probes have short timeouts; the
model server is asked with 2 s, ``nvidia-smi`` with 3 s (cached for 10 s).
No secrets and no file contents are returned.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("solomon.status")

GiB = 1024 ** 3
DISK_ERROR = 2 * GiB      # the Runtime Manager refuses to start below this
DISK_WARNING = 10 * GiB
RAM_WARNING = 1 * GiB
RUNTIME_STATUS_FILE = "runtime-status.json"  # runtime/state.py FILE_NAME
STATE_ORDER = {"ok": 0, "unknown": 1, "warning": 2, "error": 3}


@dataclass
class Component:
    id: str
    title: str
    state: str = "ok"
    summary: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "state": self.state,
                "summary": self.summary, "details": self.details}


def overall(components: list[Component]) -> str:
    """Worst state; ``unknown`` alone does not make the system unhealthy."""

    worst = max((STATE_ORDER[c.state] for c in components), default=0)
    return {0: "ok", 1: "ok", 2: "warning", 3: "error"}[worst]


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def _gib(value: float) -> float:
    return round(value / GiB, 1)


# ----------------------------------------------------------------- probes


def http_json(url: str, timeout: float = 2.0, headers: dict[str, str] | None = None) -> tuple[int | None, Any]:
    """``(status, body)``; status ``None`` when nothing answers."""

    try:
        request = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read() or b"null")
        except ValueError:
            return error.code, None
    except (OSError, ValueError):
        return None, None


def model_auth_headers(settings) -> dict[str, str]:
    """``Authorization`` with the key file the Runtime Manager writes; empty without it."""

    from security.secret_file import read_secret_file

    path = getattr(settings, "llama_api_key_file", None)
    key = read_secret_file(path) if path else None
    return {"Authorization": f"Bearer {key}"} if key else {}


def read_meminfo(path: Path = Path("/proc/meminfo")) -> dict[str, int]:
    values = {}
    for line in path.read_text().splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[name] = int(parts[0]) * 1024
    return values


class GpuProbe:
    """``nvidia-smi`` memory figures, cached; ``None`` without an NVIDIA GPU."""

    def __init__(self, ttl_s: float = 10.0, run: Callable = subprocess.run) -> None:
        self.ttl_s = ttl_s
        self.run = run
        self._lock = threading.Lock()
        self._cached: tuple[float, dict[str, Any] | None] | None = None

    def __call__(self) -> dict[str, Any] | None:
        with self._lock:
            now = time.monotonic()
            if self._cached and now - self._cached[0] < self.ttl_s:
                return self._cached[1]
            value = self._query()
            self._cached = (now, value)
            return value

    def _query(self) -> dict[str, Any] | None:
        try:
            result = self.run(
                ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0 or not result.stdout.strip():
            return None
        name, used, total = (part.strip() for part in result.stdout.strip().splitlines()[0].split(","))
        return {"name": name, "used": int(used) * 1024 ** 2, "total": int(total) * 1024 ** 2}


def pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ------------------------------------------------------------- components


def api_component(*, version: str, started_at: float, now: float) -> Component:
    return Component("api", "API", "ok", f"running for {_duration(now - started_at)}", {
        "version": version, "pid": os.getpid(), "started_at": _iso(started_at),
    })


def model_component(settings, *, gateway, runtime: dict[str, Any] | None, get=http_json) -> Component:
    base = f"http://{settings.llama_host}:{settings.llama_port}"
    expected = Path(settings.model_path).name
    component = Component("model", "Model", details={"expected_file": expected})
    if gateway is not None:
        stats = gateway.stats()
        component.details["queue"] = {key: stats[key] for key in ("active", "waiting", "concurrency", "busy")}

    service = ((runtime or {}).get("services") or {}).get("llama-server") or {}
    status, body = get(f"{base}/health")
    if status is None:
        component.state = "error"
        if service.get("state") == "restarting":
            component.summary = f"restarting ({service.get('note', '')})".replace(" ()", "")
        elif service.get("state") == "down":
            component.summary = "down and not restarted; run: solomon doctor"
        else:
            component.summary = "model server not reachable"
        return component
    if status == 503:
        component.state = "warning"
        component.summary = "loading the model"
        return component
    if status != 200:
        component.state = "error"
        component.summary = f"model server answered HTTP {status}"
        return component

    # /props needs llama-server's per-start key (TD-25); /health stays open.
    props_status, props = get(f"{base}/props", headers=model_auth_headers(settings))
    if props_status in (401, 403):
        component.state = "error"
        component.summary = "model server refused SOLOMON's key; restart SOLOMON"
        return component
    props = props if isinstance(props, dict) else {}
    loaded = Path(str(props.get("model_path") or "")).name or None
    generation = props.get("default_generation_settings") or {}
    n_ctx = generation.get("n_ctx") if isinstance(generation, dict) else None
    component.details.update(loaded_file=loaded, context_tokens=n_ctx, slots=props.get("total_slots"))
    if loaded and loaded != expected:
        component.state = "error"
        component.summary = f"wrong model loaded: {loaded} (expected {expected})"
        return component
    name = (loaded or expected)
    name = name[: -len(".gguf")] if name.lower().endswith(".gguf") else name
    queue = component.details.get("queue") or {}
    busy = f"; {queue['active']} answering, {queue['waiting']} waiting" if queue.get("active") else "; idle"
    component.summary = f"{name} ready{busy}"
    return component


def database_component(*, connect, pool_stats: Callable[[], dict | None], migration_status) -> Component:
    component = Component("database", "Database")
    try:
        with connect() as connection:
            connection.execute("SELECT 1")
            migration = migration_status(connection)
            pending_approvals = connection.execute(
                "SELECT count(*) FROM approvals WHERE status = 'pending'"
            ).fetchone()[0]
            documents = dict(connection.execute(
                "SELECT processing_status, count(*) FROM documents GROUP BY processing_status"
            ).fetchall())
    except Exception as error:  # psycopg errors, pool timeout
        logger.warning("Status: database probe failed: %s", error)
        return Component("database", "Database", "error", "not reachable", {"error": type(error).__name__})

    stats = pool_stats() or {}
    component.details = {
        "schema_version": migration.get("current"),
        "pending_migrations": migration.get("pending", []),
        "pool": {key: stats.get(key) for key in ("pool_size", "pool_available", "requests_waiting") if key in stats},
    }
    component.summary = f"connected, schema version {migration.get('current')}"
    if migration.get("pending"):
        component.state = "warning"
        component.summary += f"; {len(migration['pending'])} migration(s) pending"
    # Passed on to the other components, so the database is asked once.
    component.details["_pending_approvals"] = pending_approvals
    component.details["_documents"] = documents
    return component


def storage_component(settings, *, documents: dict[str, int] | None, consistency: dict | None,
                      disk_usage=shutil.disk_usage) -> Component:
    component = Component("storage", "Storage")
    worst_free = None
    disks = {}
    for label, path in (("storage", settings.storage_root), ("logs", settings.log_dir)):
        existing = Path(path)
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        try:
            free = disk_usage(existing).free
        except OSError:
            continue
        disks[label] = _gib(free)
        worst_free = free if worst_free is None else min(worst_free, free)
    component.details["free_gib"] = disks
    if documents is not None:
        component.details["documents"] = documents
    if consistency is not None:
        component.details["consistency_at_start"] = consistency

    count = sum((documents or {}).values())
    parts = [f"{count} document(s)"] if documents is not None else []
    if worst_free is not None:
        parts.append(f"{_gib(worst_free):.0f} GiB free")
    component.summary = ", ".join(parts) or "unknown"
    if worst_free is not None and worst_free < DISK_ERROR:
        component.state = "error"
        component.summary += " — less than 2 GiB left"
    elif worst_free is not None and worst_free < DISK_WARNING:
        component.state = "warning"
    if (documents or {}).get("failed"):
        component.state = max(component.state, "warning", key=STATE_ORDER.get)
        component.summary += f"; {documents['failed']} failed"
    if consistency is not None and not consistency.get("consistent", True):
        component.state = max(component.state, "warning", key=STATE_ORDER.get)
        component.summary += "; inconsistent at start (python -m document_engine.document_storage)"
    if worst_free is None and documents is None:
        component.state = "unknown"
    return component


def resources_component(*, meminfo=read_meminfo, gpu: Callable[[], dict | None]) -> Component:
    component = Component("resources", "Resources")
    parts = []
    try:
        memory = meminfo()
        available, total = memory["MemAvailable"], memory["MemTotal"]
        component.details["ram_gib"] = {"available": _gib(available), "total": _gib(total)}
        parts.append(f"RAM {_gib(available)} of {_gib(total)} GiB free")
        if available < RAM_WARNING:
            component.state = "warning"
    except (OSError, KeyError):
        component.state = "unknown"
    card = gpu()
    if card is None:
        component.details["gpu"] = None
        parts.append("no NVIDIA GPU")
    else:
        free = card["total"] - card["used"]
        component.details["gpu"] = {"name": card["name"], "used_gib": _gib(card["used"]),
                                    "total_gib": _gib(card["total"])}
        parts.append(f"GPU {_gib(free)} of {_gib(card['total'])} GiB free")
    component.summary = ", ".join(parts)
    return component


def security_component(*, policy: dict[str, Any], pending_approvals: int | None,
                       audit_sink: Any, token_active: bool) -> Component:
    component = Component("security", "Security", details={
        "policy": {key: policy.get(key) for key in ("medium_risk", "high_risk")},
        "pending_approvals": pending_approvals,
        "api_token": "active" if token_active else "not issued",
    })
    path = getattr(audit_sink, "path", None)
    if path is None:
        component.state = "warning"
        component.details["audit"] = "not written to a file"
        audit_text = "audit log not active"
    else:
        try:
            size = Path(path).stat().st_size
            component.details["audit"] = {"records": getattr(audit_sink, "_seq", None),
                                          "file_kib": round(size / 1024)}
            audit_text = "audit log active"
        except OSError:
            component.state = "error"
            component.details["audit"] = "file missing"
            audit_text = "audit log file missing"
    if not token_active:
        component.state = "error"
    approvals = "" if not pending_approvals else f", {pending_approvals} approval(s) waiting"
    component.summary = (
        f"{audit_text}; medium risk: {policy.get('medium_risk')}, high risk: {policy.get('high_risk')}{approvals}"
    )
    return component


def context_component(context: dict[str, Any]) -> Component:
    """Context Manager (roadmap 5.1): budget, last turn, compactions and failures."""

    stats = context.get("stats") or {}
    last = stats.get("last_turn") or {}
    details = {key: context.get(key) for key in ("profile", "limit_tokens", "reserve_tokens", "compact_percent")}
    details.update({key: stats.get(key) for key in (
        "tasks", "compactions", "checkpoint_failures", "restore_failures", "recovered_tasks")})
    if last:
        details["last_turn"] = {key: last.get(key) for key in (
            "prompt_tokens", "usable", "compact_at", "max_tokens", "pressure", "elided", "history_dropped")}
    component = Component("context", "Context", details=details)
    failures = (stats.get("checkpoint_failures") or 0) + (stats.get("restore_failures") or 0)
    compactions = stats.get("compactions") or 0
    if failures:
        component.state = "warning"
        component.summary = f"{failures} compaction(s) failed since start; tasks kept their current context or stopped"
    elif last:
        component.summary = (f"last turn {last.get('prompt_tokens')} of {last.get('usable')} tokens; "
                             f"{compactions} compaction(s) since start")
    else:
        component.summary = f"no model turn since start; {compactions} compaction(s)"
    return component


def read_runtime_state(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def runtime_component(state: dict[str, Any] | None) -> Component:
    component = Component("runtime", "Runtime Manager")
    if not isinstance(state, dict):
        component.state = "unknown"
        component.summary = "not used: the API was started without the Runtime Manager"
        return component
    if not pid_alive(state.get("manager_pid")):
        component.state = "warning"
        component.summary = "status file left by a manager that is no longer running"
        component.details = {"updated_at": state.get("updated_at")}
        return component

    services = state.get("services") or {}
    component.details = {
        "mode": state.get("mode"), "phase": state.get("phase"), "started_at": state.get("started_at"),
        "services": services,
    }
    restarts = sum(int(s.get("restarts") or 0) for s in services.values() if isinstance(s, dict))
    states = {name: s.get("state") for name, s in services.items() if isinstance(s, dict)}
    if any(value == "down" for value in states.values()):
        component.state = "error"
    elif any(value in ("crashed", "restarting", "starting") for value in states.values()):
        component.state = "warning"
    names = ", ".join(f"{name} {value}" for name, value in states.items())
    component.summary = f"{state.get('mode')}: {names or 'no services'}"
    if restarts:
        component.summary += f"; {restarts} restart(s)"
    return component


# ------------------------------------------------------------------- all


def collect(settings, *, version: str, started_at: float, gateway, connect, pool_stats, migration_status,
            policy: dict[str, Any], audit_sink: Any, token_active: bool, consistency: dict | None,
            gpu: Callable[[], dict | None], get=http_json, meminfo=read_meminfo,
            disk_usage=shutil.disk_usage, clock: Callable[[], float] = time.time,
            context: dict[str, Any] | None = None) -> dict[str, Any]:
    now = clock()
    runtime_state = read_runtime_state(Path(settings.api_token_file).parent / RUNTIME_STATUS_FILE)
    runtime = runtime_component(runtime_state)
    live_runtime = runtime_state if runtime.details.get("services") is not None else None

    database = database_component(connect=connect, pool_stats=pool_stats, migration_status=migration_status)
    pending = database.details.pop("_pending_approvals", None)
    documents = database.details.pop("_documents", None)

    components = [
        api_component(version=version, started_at=started_at, now=now),
        model_component(settings, gateway=gateway, runtime=live_runtime, get=get),
        database,
        storage_component(settings, documents=documents, consistency=consistency, disk_usage=disk_usage),
        resources_component(meminfo=meminfo, gpu=gpu),
        security_component(policy=policy, pending_approvals=pending, audit_sink=audit_sink,
                           token_active=token_active),
        runtime,
    ]
    if context is not None:
        components.insert(2, context_component(context))
    return {
        "status": overall(components),
        "checked_at": _iso(now),
        "components": [component.as_dict() for component in components],
    }


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 86400:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"
    return f"{seconds // 86400} d {seconds % 86400 // 3600} h"
