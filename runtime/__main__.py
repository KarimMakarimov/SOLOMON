"""``python3 -m runtime [--no-gui | --check]`` (``launcher.py`` runs this).

Exit codes: 0 normal stop, 1 a step failed, 2 invalid configuration.
"""

from __future__ import annotations

import argparse
import sys

from runtime.config import load_config, load_settings_module
from runtime.manager import Reporter, RuntimeManager, ShutdownRequested, install_signal_handlers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m runtime", description="Start and stop SOLOMON.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--no-gui", action="store_true", help="start the model and the API only")
    mode.add_argument("--check", action="store_true", help="run the pre-start checks and exit")
    args = parser.parse_args(argv)

    try:
        config = load_config()
    except load_settings_module().SettingsError as error:
        print(f"[SOLOMON] [FAIL] configuration: {error}", file=sys.stderr)
        return 2

    gui = not (args.no_gui or args.check)
    reporter = Reporter(config.log_dir / "runtime.log", notify=gui and not sys.stdout.isatty())
    reporter.open()
    manager = RuntimeManager(config, reporter, gui=gui)
    try:
        if args.check:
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
