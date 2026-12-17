
import importlib.util
import os
import signal
import socket
import subprocess
import sys
import time
import traceback
import urllib.request
from pathlib import Path


# --------------------------------------------------
# PROJECT PATHS
# --------------------------------------------------

ROOT = Path(__file__).resolve().parent


def _load_settings():
    """Load backend/settings.py by path (standard library only).

    The launcher runs with the system Python, so the backend package is not
    put on sys.path; only the settings module is loaded.
    """

    spec = importlib.util.spec_from_file_location(
        "solomon_settings", ROOT / "backend" / "settings.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.load_settings()


# Hosts, ports and paths: backend/settings.py (SOLOMON_* environment variables).
SETTINGS = _load_settings()

LLAMA_DIR = SETTINGS.llama_dir
LLAMA_SERVER = SETTINGS.llama_server

# Canonical local model (ADR-001, docs/benchmarks/2026-12-17-model-selection.md).
MODEL = SETTINGS.model_path

BACKEND = ROOT / "backend"
PYTHON = BACKEND / ".venv" / "bin" / "python"

FRONTEND_BUNDLE = (
    ROOT / "frontend" / "build" / "linux" /
    "x64" / "release" / "bundle"
)
GUI_APP = FRONTEND_BUNDLE / "solomon_app"

LOG_DIR = SETTINGS.log_dir
LOG_DIR.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

LLAMA_HOST = SETTINGS.llama_host
LLAMA_PORT = SETTINGS.llama_port
API_HOST = SETTINGS.api_host
API_PORT = SETTINGS.api_port

LLAMA_URL = f"http://{LLAMA_HOST}:{LLAMA_PORT}/v1/models"
API_URL = f"http://{API_HOST}:{API_PORT}/health"

# GPU/CPU placement is left to llama.cpp's memory fitting (--fit, default on):
# all 25 layers go to the GPU and the MoE expert weights that do not fit stay
# in system RAM, keeping about 1 GiB of VRAM free. Fixed placements were
# benchmarked: --n-cpu-moe 24 is slower, --n-cpu-moe 14 runs out of VRAM.
LLAMA_COMMAND = [
    str(LLAMA_SERVER),
    "-m", str(MODEL),
    "--fit", "on",
    "-c", "8192",
    "--host", LLAMA_HOST,
    "--port", str(LLAMA_PORT),
]

API_COMMAND = [
    str(PYTHON),
    "-m", "uvicorn",
    "api:app",
    "--host", API_HOST,
    "--port", str(API_PORT),
]


# --------------------------------------------------
# ENVIRONMENT
# --------------------------------------------------

ENV = os.environ.copy()

# The backend sees exactly the settings the launcher uses.
ENV.update(SETTINGS.to_environment())

# Make CUDA libraries available even when started
# from the Ubuntu desktop instead of a terminal.
cuda_path = "/usr/local/cuda/lib64"

existing_path = ENV.get("LD_LIBRARY_PATH", "")

ENV["LD_LIBRARY_PATH"] = (
    cuda_path + ":" + existing_path
    if existing_path
    else cuda_path
)

ENV["PATH"] = (
    "/usr/local/cuda/bin:" + ENV.get("PATH", "")
)


# --------------------------------------------------
# PROCESS MANAGEMENT
# --------------------------------------------------

processes = {}
log_handles = {}


def check_files():
    required = {
        "llama-server": LLAMA_SERVER,
        "model": MODEL,
        "Python environment": PYTHON,
        "SOLOMON desktop application": GUI_APP,
    }

    for name, path in required.items():
        if not path.exists():
            raise FileNotFoundError(
                f"{name} not found: {path}"
            )


def check_port(host, port, service):
    with socket.socket(
        socket.AF_INET,
        socket.SOCK_STREAM
    ) as sock:

        result = sock.connect_ex((host, port))

        if result == 0:
            raise RuntimeError(
                f"Port {port} is already in use. "
                f"Check whether {service} is already running."
            )


def start_process(name, command, cwd):
    log_path = LOG_DIR / f"{name}.log"

    log_file = open(
        log_path,
        "a",
        encoding="utf-8",
        buffering=1
    )

    process = subprocess.Popen(
        command,
        cwd=str(cwd),
        env=ENV,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    processes[name] = process
    log_handles[name] = log_file

    print(f"[SOLOMON] Started {name}. PID: {process.pid}")

    return process


def wait_for_service(name, process, url, timeout):
    print(f"[SOLOMON] Waiting for {name}...")

    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:

        if process.poll() is not None:
            raise RuntimeError(
                f"{name} exited with code {process.returncode}. "
                f"Check {LOG_DIR / (name + '.log')}"
            )

        try:
            with urllib.request.urlopen(
                url,
                timeout=3
            ) as response:

                if response.status == 200:
                    print(f"[SOLOMON] {name} is ready.")
                    return

        except Exception:
            pass

        time.sleep(1)

    raise TimeoutError(
        f"{name} did not become ready in {timeout} seconds. "
        f"Check {LOG_DIR / (name + '.log')}"
    )


def stop_process(name):
    process = processes.get(name)

    if process is None or process.poll() is not None:
        return

    print(f"[SOLOMON] Stopping {name}...")

    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=10)

    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()

    except ProcessLookupError:
        pass


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():
    try:
        check_files()

        # Make sure we do not conflict with old servers.
        check_port(LLAMA_HOST, LLAMA_PORT, "llama-server")
        check_port(API_HOST, API_PORT, "FastAPI")

        # 1. Start the local model.
        llama = start_process(
            "llama-server",
            LLAMA_COMMAND,
            LLAMA_DIR
        )

        wait_for_service(
            "llama-server",
            llama,
            LLAMA_URL,
            timeout=180
        )

        # 2. Start the Python backend.
        api = start_process(
            "fastapi",
            API_COMMAND,
            BACKEND
        )

        wait_for_service(
            "FastAPI",
            api,
            API_URL,
            timeout=30
        )

        # 3. Open the desktop application.
        print("[SOLOMON] All systems are ready.")
        print("[SOLOMON] Opening desktop application...")

        gui = start_process(
            "desktop",
            [str(GUI_APP)],
            FRONTEND_BUNDLE
        )

        gui.wait()

        print("[SOLOMON] Desktop application closed.")

    except KeyboardInterrupt:
        print("\n[SOLOMON] Shutdown requested.")

    except Exception:
        print("[SOLOMON] Startup error:")
        traceback.print_exc()
        print(f"[SOLOMON] Check logs in: {LOG_DIR}")

    finally:
        # Stop GUI first, then backend, then model.
        stop_process("desktop")
        stop_process("fastapi")
        stop_process("llama-server")

        for handle in log_handles.values():
            handle.close()

        print("[SOLOMON] All managed processes stopped.")


if __name__ == "__main__":
    main()
