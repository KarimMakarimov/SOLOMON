"""``solomon doctor``: one report on every component (roadmap 4.3).

Works whether SOLOMON is running or not, changes nothing, and reads no
secrets. Sections (owner decision): configuration, resources, services,
database, data (audit chain, document storage), logs.
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from runtime import checks
from runtime.checks import Check
from runtime.config import RuntimeConfig
from runtime.logs import read_tail

DATA_TIMEOUT_S = 120
LOG_DIR_WARN_BYTES = 1024 ** 3
ERROR_LINE = re.compile(r"(?i)\b(error|exception|traceback|fatal|critical)\b|\s[EF]\s[a-z_]+\s")
CRASH_LINE = re.compile(r"exited unexpectedly|Start-up stopped|SOLOMON is stopping|Giving up|Restart of .* failed")
SERVICE_LOGS = ("llama-server.log", "fastapi.log", "desktop.log")
KNOWN_LOGS = {"runtime.log", "audit.jsonl", *SERVICE_LOGS}


@dataclass(frozen=True)
class Section:
    title: str
    checks: list[Check]


def get_json(url: str, timeout: float = 5, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    try:
        request = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read() or b"{}")
        except ValueError:
            return error.code, {}
    except (OSError, ValueError):
        return 0, {}


# --------------------------------------------------------------------- services

def check_services(
    config: RuntimeConfig,
    *,
    in_use: Callable[[str, int], bool] = checks.port_in_use,
    fetch: Callable[..., tuple[int, dict]] = get_json,
) -> list[Check]:
    s = config.settings
    results = []

    if not in_use(s.llama_host, s.llama_port):
        results.append(Check("model server", "info", f"not running ({s.llama_host}:{s.llama_port})"))
    else:
        status, _ = fetch(f"{config.llama_url}/health")
        if status == 200:
            results.append(Check("model server", "ok", f"running at {config.llama_url}"))
            # /props needs the per-start key since TD-25; /health stays open.
            results.append(checks.check_model_identity(
                config, fetch=lambda url, headers=None: fetch(url, headers=headers)[1]))
        elif status == 503:
            results.append(Check("model server", "warn", "running, model still loading"))
        else:
            results.append(Check("model server", "fail", f"port {s.llama_port} is used by something that is not llama-server",
                                 f"ss -ltnp 'sport = :{s.llama_port}'"))

    api_running = in_use(s.api_host, s.api_port)
    if not api_running:
        results.append(Check("API", "info", f"not running ({s.api_host}:{s.api_port})"))
    else:
        status, body = fetch(f"{config.api_url}/health")
        if status == 200 and body.get("application") == "SOLOMON":
            model = body.get("model") or "none (model server down)"
            results.append(Check("API", "ok", f"running; database {body.get('database')}; model {model}"))
        elif status == 503:
            results.append(Check("API", "fail", "running, but its database check fails",
                                 "See the PostgreSQL line below and logs/fastapi.log."))
        else:
            results.append(Check("API", "fail", f"port {s.api_port} is used by something that is not the SOLOMON API",
                                 f"ss -ltnp 'sport = :{s.api_port}'"))

    results.append(check_token_file(s.api_token_file, api_running=api_running))
    return results


def check_token_file(path: Path, *, api_running: bool) -> Check:
    if not path.exists():
        if api_running:
            return Check("API token", "fail", f"missing: {path}", "Restart SOLOMON; the API writes it at start.")
        return Check("API token", "info", "none (written when the API starts)")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        return Check("API token", "fail", f"{path} has mode {mode:o}", f"chmod 600 {path}")
    if not api_running:
        return Check("API token", "info", "left from an earlier run (replaced at the next start)")
    return Check("API token", "ok", f"{path} (mode 600)")


# ------------------------------------------------------------------------- data

def _backend(config: RuntimeConfig, args: list[str], run: Callable) -> subprocess.CompletedProcess | Check:
    try:
        return run([str(config.python), "-B", *args], cwd=str(config.backend_dir), env=config.environment,
                   capture_output=True, text=True, timeout=DATA_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return Check(" ".join(args[1:2]), "fail", f"no answer within {DATA_TIMEOUT_S} s")
    except OSError as error:
        return Check(" ".join(args[1:2]), "fail", f"cannot run: {error.strerror}")


def check_data(config: RuntimeConfig, *, run: Callable = subprocess.run) -> list[Check]:
    results = []

    audit = _backend(config, ["-m", "security.audit", "verify"], run)
    if isinstance(audit, Check):
        results.append(Check("audit trail", audit.status, audit.message))
    else:
        text = (audit.stdout.strip() or audit.stderr.strip() or "no output").splitlines()[-1]
        if audit.returncode == 0:
            results.append(Check("audit trail", "ok", text))
        elif text.startswith("No audit files"):
            results.append(Check("audit trail", "info", text))
        else:
            results.append(Check("audit trail", "fail", text,
                                 "The hash chain is broken: a record was changed or removed. Keep the files for review."))

    storage = _backend(config, ["-m", "document_engine.document_storage"], run)
    if isinstance(storage, Check):
        results.append(Check("document storage", storage.status, storage.message))
    else:
        try:
            report = json.loads(storage.stdout)
        except ValueError:
            error = (storage.stderr.strip().splitlines() or ["no report"])[-1]
            results.append(Check("document storage", "fail", f"check failed: {error}"))
        else:
            counts = {
                "orphan documents": report.get("orphan_count", 0),
                "rows with missing files": len(report.get("rows_with_missing_files", [])),
                "unsafe paths": len(report.get("rows_with_unsafe_paths", [])),
                "unknown entries": len(report.get("unknown_entries", [])),
                "stale uploads": len(report.get("stale_uploads", [])),
                "trash leftovers": len(report.get("trash_leftovers", [])),
            }
            documents = report.get("documents_in_database", 0)
            if report.get("consistent"):
                results.append(Check("document storage", "ok", f"consistent; {documents} document(s)"))
            else:
                found = ", ".join(f"{n} {name}" for name, n in counts.items() if n)
                results.append(Check("document storage", "warn", f"{documents} document(s); found {found}",
                                     "Details: cd backend && .venv/bin/python -m document_engine.document_storage"))
    return results


# ------------------------------------------------------------------------- logs

def check_logs(config: RuntimeConfig) -> list[Check]:
    log_dir = config.log_dir
    if not log_dir.is_dir():
        return [Check("logs", "info", f"no log directory yet ({log_dir})")]

    files = [path for path in log_dir.rglob("*") if path.is_file()]
    total = sum(path.stat().st_size for path in files)
    results = [Check("log directory", "warn" if total > LOG_DIR_WARN_BYTES else "ok",
                     f"{total / 1024 ** 2:.1f} MiB in {len(files)} file(s) at {log_dir}",
                     "Old rotated files (*.log.N) can be deleted." if total > LOG_DIR_WARN_BYTES else "")]

    for name in SERVICE_LOGS:
        lines = read_tail(log_dir / name, lines=400, chunk=256 * 1024)
        errors = [line for line in lines if ERROR_LINE.search(line)]
        if errors:
            results.append(Check(name, "info", f"last error line: {errors[-1].strip()[:160]}"))

    events = [line for line in read_tail(log_dir / "runtime.log", lines=2000, chunk=512 * 1024) if CRASH_LINE.search(line)]
    if events:
        results.append(Check("last incident", "info", events[-1].strip()[:200]))

    stray = sorted(path.name for path in log_dir.iterdir()
                   if path.is_file() and not any(path.name == k or path.name.startswith(k + ".") for k in KNOWN_LOGS))
    if stray:
        results.append(Check("other files", "info", ", ".join(stray[:8]) + (" …" if len(stray) > 8 else "")))
    return results


# ------------------------------------------------------------------------ report

def run_doctor(config: RuntimeConfig, **overrides: Callable) -> list[Section]:
    """Every section, in order. ``overrides`` replace the section functions in tests."""

    functions = {
        "files": lambda: checks.check_files(config, gui=True),
        "resources": lambda: checks.check_resources(
            config, model_running=checks.port_in_use(config.settings.llama_host, config.settings.llama_port)),
        "services": lambda: check_services(config),
        "postgres": lambda: [checks.check_postgres(config)],
        "data": lambda: check_data(config),
        "logs": lambda: check_logs(config),
        **overrides,
    }
    return [
        Section("Configuration", functions["files"]()),
        Section("Resources", functions["resources"]()),
        Section("Services", functions["services"]()),
        Section("Database", functions["postgres"]()),
        Section("Data", functions["data"]()),
        Section("Logs", functions["logs"]()),
    ]


def render(sections: list[Section]) -> tuple[str, int]:
    """Text report and exit code (1 if anything failed)."""

    lines = []
    for section in sections:
        lines.append(f"== {section.title}")
        lines.extend(f"  {check.line()}".replace("\n", "\n  ") for check in section.checks)
    all_checks = [check for section in sections for check in section.checks]
    failed = sum(check.failed for check in all_checks)
    warnings = sum(check.status == "warn" for check in all_checks)
    lines.append("")
    lines.append("No problems found." if not failed and not warnings
                 else f"{failed} problem(s), {warnings} warning(s).")
    return "\n".join(lines), 1 if failed else 0


def as_json(sections: list[Section]) -> str:
    return json.dumps([{"title": s.title, "checks": [asdict(c) for c in s.checks]} for s in sections], indent=2)
