#!/usr/bin/env bash
# Run the backend test suite in the project virtual environment.
#
# The suite is isolated from an externally exported PYTHONPATH (for example
# ROS 2 `setup.bash`), whose pytest plugins would otherwise be auto-loaded
# and fail to import inside the venv.
#
# Examples:
#   ./run_tests.sh                          # all tests
#   ./run_tests.sh -m unit                  # fast tests only
#   ./run_tests.sh -m "not requires_libreoffice"
set -euo pipefail
cd "$(dirname "$0")"
exec env -u PYTHONPATH PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
    .venv/bin/python -B -m pytest -p no:cacheprovider "$@"
