"""Start SOLOMON: the model server, the API and the desktop application.

The desktop entry runs this file with ``/usr/bin/python3``. The work is done
by the Runtime Manager in ``runtime/`` (roadmap 4.2): pre-start checks,
ordered start with health waits, model identity check and reverse shutdown.

    python3 launcher.py            # everything, closes with the app
    python3 launcher.py --no-gui   # model + API, Ctrl-C to stop
    python3 launcher.py check      # checks only (also --check)
    python3 launcher.py doctor     # report on every component (roadmap 4.3)

scripts/solomon wraps this file: solomon [start|check|doctor].
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from runtime.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
