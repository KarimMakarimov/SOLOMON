"""``python3 -m runtime [start|check|doctor]`` (``launcher.py`` and ``scripts/solomon`` run this).

    start [--no-gui]   start SOLOMON (default; the app closes → everything stops)
    check              pre-start checks only
    doctor [--json]    report on every component, running or not (roadmap 4.3)

``--check`` is kept as an alias of ``check``. Exit codes: 0 fine, 1 a step
or check failed, 2 invalid settings.
"""

from __future__ import annotations

import argparse
import sys

from runtime.config import load_config, load_settings_module
from runtime.manager import Reporter, RuntimeManager, ShutdownRequested, install_signal_handlers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="solomon", description="Start, check and diagnose SOLOMON.")
    parser.add_argument("command", nargs="?", choices=("start", "check", "doctor"), default="start")
    parser.add_argument("--no-gui", action="store_true", help="start: the model and the API only")
    parser.add_argument("--check", action="store_true", help="same as the check command")
    parser.add_argument("--json", action="store_true", help="doctor: machine-readable report")
    args = parser.parse_args(argv)
    command = "check" if args.check else args.command
    if args.no_gui and command != "start":
        parser.error("--no-gui applies to start only")
    if args.json and command != "doctor":
        parser.error("--json applies to doctor only")

    try:
        config = load_config()
    except load_settings_module().SettingsError as error:
        print(f"[SOLOMON] [FAIL] configuration: {error}", file=sys.stderr)
        return 2

    if command == "doctor":
        from runtime import doctor

        sections = doctor.run_doctor(config)
        if args.json:
            print(doctor.as_json(sections))
            return 1 if any(c.failed for s in sections for c in s.checks) else 0
        text, code = doctor.render(sections)
        print(text)
        return code

    gui = command == "start" and not args.no_gui
    reporter = Reporter(config.log_dir / "runtime.log", notify=gui and not sys.stdout.isatty())
    reporter.open()
    manager = RuntimeManager(config, reporter, gui=gui)
    try:
        if command == "check":
            return 1 if any(result.failed for result in manager.preflight()) else 0
        install_signal_handlers(manager)
        return manager.run()
    except ShutdownRequested:
        # A signal between run() returning and the reporter closing.
        return 0
    finally:
        reporter.close()


if __name__ == "__main__":
    sys.exit(main())
