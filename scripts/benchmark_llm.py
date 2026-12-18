"""Reproducible llama-server benchmark for SOLOMON model selection.

Starts one llama-server configuration on a private port, measures load time,
memory use, generation speed and tool-calling accuracy with SOLOMON's real
tool declarations, then stops the server and writes a JSON report.

Run from the repository root with the backend virtual environment and a
clean PYTHONPATH, for example:

    env -u PYTHONPATH backend/.venv/bin/python -B scripts/benchmark_llm.py \
        --name gpt-oss-20b-ncmoe16 --model models/gpt-oss-20b-MXFP4.gguf \
        --out docs/benchmarks/results -- -ngl 99 --n-cpu-moe 16 -c 8192

Everything after ``--`` is passed to llama-server unchanged.
Only one benchmark may run at a time; it needs the GPU and most of the RAM.

Like the Runtime Manager (TD-25), the server gets a key generated for this
run (from a 0600 file in a private temporary directory) and refuses
browser pages, so the benchmark does not leave a model open to the browser.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from security.secret_file import new_secret, write_secret_file  # noqa: E402
from tools import build_default_registry  # noqa: E402


DEFAULT_SERVER = Path.home() / "Projects" / "llama.cpp" / "build" / "bin" / "llama-server"
LOAD_TIMEOUT_S = 600
REQUEST_TIMEOUT_S = 600

SYSTEM_PROMPT = (
    "You are SOLOMON, a helpful local AI assistant. When a task requires a "
    "calculation that an available tool performs, call the tool instead of "
    "calculating yourself. Do not call tools when none is needed."
)

TOOL_CASES = [
    {
        "id": "average",
        "prompt": "Use the tool to compute the average of 12, 7.5, 30 and 4.",
        "expected_tool": "calculate_average",
        "expected_arguments": {"values": [12, 7.5, 30, 4]},
    },
    {
        "id": "area",
        "prompt": "What is the area of a rectangle 3.5 wide and 8 high? Use the tool.",
        "expected_tool": "calculate_area",
        "expected_arguments": {"width": 3.5, "height": 8},
    },
    {
        "id": "temperature_ru",
        "prompt": "Переведи 37 градусов Цельсия в Фаренгейты с помощью инструмента.",
        "expected_tool": "celsius_to_fahrenheit",
        "expected_arguments": {"celsius": 37},
    },
    {
        "id": "no_tool",
        "prompt": "What is the capital of France? Answer in one word.",
        "expected_tool": None,
        "expected_arguments": None,
    },
    {
        "id": "excel",
        "prompt": (
            "Create an Excel workbook named Budget with one sheet 'Costs' that has "
            "columns Item and Cost and rows Motors 500, Sensors 300."
        ),
        "expected_tool": "create_excel_workbook",
        "expected_arguments": None,  # only the tool choice is checked
    },
]


# Authorization for the benchmark's own llama-server; set in main().
REQUEST_HEADERS: dict[str, str] = {}


def _http_json(url: str, payload: dict | None = None, timeout: float = 10) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **REQUEST_HEADERS},
        method="POST" if payload is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _meminfo() -> dict[str, int]:
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, rest = line.split(":", 1)
        values[key] = int(rest.split()[0]) // 1024  # MiB
    return values


def _rss_mib(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except OSError:
        return None
    return None


def _vram_used_mib() -> int | None:
    try:
        output = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        return int(output.strip().splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _log_facts(log_text: str) -> dict:
    facts: dict = {}
    patterns = {
        "offloaded_layers": r"offloaded (\d+/\d+) layers to GPU",
        "n_ctx": r"llama_context: n_ctx\s+=\s+(\d+)",
        "n_parallel": r"n_parallel\s*=\s*(\d+)|n_slots\s*=\s*(\d+)",
        "general_name": r"general\.name\s+str\s+=\s+(.+)",
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, log_text)
        if match:
            facts[key] = next(group for group in match.groups() if group).strip()
    facts["buffers"] = sorted(set(re.findall(r"(\w+(?:_Host)?) (?:model|KV|compute) buffer size =\s+([\d.]+ MiB)", log_text)))
    facts["errors"] = [line[-200:] for line in log_text.splitlines() if " E " in line or "error" in line.lower()][:10]
    return facts


def _numbers_equal(actual, expected) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and set(actual) == set(expected) and all(
            _numbers_equal(actual[key], expected[key]) for key in expected
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            _numbers_equal(a, e) for a, e in zip(actual, expected)
        )
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(actual - expected) < 1e-9
    return actual == expected


def _chat(base: str, messages: list, tools: list | None, max_tokens: int, temperature: float) -> tuple[dict, float]:
    payload = {
        "model": "benchmark",
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    started = time.monotonic()
    response = _http_json(f"{base}/v1/chat/completions", payload, timeout=REQUEST_TIMEOUT_S)
    return response, time.monotonic() - started


def run_speed_tests(base: str, temperature: float) -> list[dict]:
    filler = " ".join(
        f"Section {i}: the robot workshop logged sensor calibration values and motor torque notes."
        for i in range(1, 121)
    )
    cases = [
        ("short_prompt", "Explain in about 150 words what a PID controller does."),
        ("long_prompt", filler + "\n\nSummarise the log above in about 150 words."),
    ]
    results = []
    for case_id, prompt in cases:
        response, elapsed = _chat(
            base,
            [{"role": "user", "content": prompt}],
            tools=None,
            max_tokens=512,
            temperature=temperature,
        )
        timings = response.get("timings", {})
        usage = response.get("usage", {})
        message = response["choices"][0]["message"]
        results.append({
            "case": case_id,
            "wall_s": round(elapsed, 2),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "prompt_tps": round(timings.get("prompt_per_second", 0), 1),
            "generation_tps": round(timings.get("predicted_per_second", 0), 1),
            "has_reasoning": bool(message.get("reasoning_content")),
            "answer_chars": len(message.get("content") or ""),
        })
    return results


def run_tool_tests(base: str, temperature: float) -> list[dict]:
    tools = build_default_registry().openai_schemas()
    results = []
    for case in TOOL_CASES:
        record = {"case": case["id"], "expected_tool": case["expected_tool"]}
        try:
            response, elapsed = _chat(
                base,
                [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": case["prompt"]}],
                tools=tools,
                max_tokens=2048,
                temperature=temperature,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            record.update({"passed": False, "error": str(error)[:300]})
            results.append(record)
            continue

        message = response["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        called = calls[0]["function"]["name"] if calls else None
        try:
            arguments = json.loads(calls[0]["function"]["arguments"]) if calls else None
        except (json.JSONDecodeError, TypeError):
            arguments = "<invalid JSON>"

        tool_ok = called == case["expected_tool"]
        args_ok = case["expected_arguments"] is None or _numbers_equal(arguments, case["expected_arguments"])
        record.update({
            "called_tool": called,
            "tool_call_count": len(calls),
            "arguments": arguments if called != "create_excel_workbook" else "<omitted>",
            "passed": tool_ok and args_ok,
            "wall_s": round(elapsed, 2),
            "completion_tokens": response.get("usage", {}).get("completion_tokens"),
            "content_preview": (message.get("content") or "")[:120],
        })
        results.append(record)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", required=True)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--server", default=DEFAULT_SERVER, type=Path)
    parser.add_argument("--port", default=8090, type=int)
    parser.add_argument("--temperature", default=0.7, type=float, help="same as the SOLOMON API default")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("server_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    server_args = [a for a in args.server_args if a != "--"]
    model = args.model.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    log_path = args.out / f"{args.name}.server.log"

    key_dir = Path(tempfile.mkdtemp(prefix="solomon-bench-"))  # mode 0700
    key_file = key_dir / "llama-api-key"
    key = new_secret()
    write_secret_file(key_file, key)
    REQUEST_HEADERS["Authorization"] = f"Bearer {key}"

    command = [
        str(args.server), "-m", str(model),
        "--host", "127.0.0.1", "--port", str(args.port),
        "--api-key-file", str(key_file), "--cors-origins", "localhost", "--no-webui",
        *server_args,
    ]
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = "/usr/local/cuda/lib64:" + env.get("LD_LIBRARY_PATH", "")

    report: dict = {
        "name": args.name,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model_file": model.name,
        "model_size_mib": model.stat().st_size // (1024 * 1024),
        "server_args": server_args,
        "temperature": args.temperature,
        "before": {
            "mem_available_mib": _meminfo()["MemAvailable"],
            "swap_used_mib": _meminfo()["SwapTotal"] - _meminfo()["SwapFree"],
            "vram_used_mib": _vram_used_mib(),
        },
    }

    base = f"http://127.0.0.1:{args.port}"
    started = time.monotonic()
    with log_path.open("w") as log_file:
        process = subprocess.Popen(
            command, stdout=log_file, stderr=subprocess.STDOUT,
            cwd=str(args.server.parent), env=env, start_new_session=True,
        )
    print(f"[bench] {args.name}: started llama-server pid {process.pid}", flush=True)

    try:
        while True:
            if process.poll() is not None:
                raise RuntimeError(f"llama-server exited with code {process.returncode}")
            if time.monotonic() - started > LOAD_TIMEOUT_S:
                raise TimeoutError("model did not load in time")
            try:
                if _http_json(f"{base}/health", timeout=3).get("status") == "ok":
                    break
            except (urllib.error.URLError, OSError, json.JSONDecodeError):
                pass
            time.sleep(1)

        report["load_s"] = round(time.monotonic() - started, 1)
        print(f"[bench] loaded in {report['load_s']} s", flush=True)

        report["speed"] = run_speed_tests(base, args.temperature)
        print(f"[bench] speed: {report['speed']}", flush=True)
        report["tools"] = run_tool_tests(base, args.temperature)
        passed = sum(1 for item in report["tools"] if item["passed"])
        report["tool_accuracy"] = f"{passed}/{len(report['tools'])}"
        print(f"[bench] tools: {report['tool_accuracy']}", flush=True)

        report["after"] = {
            "server_rss_mib": _rss_mib(process.pid),
            "mem_available_mib": _meminfo()["MemAvailable"],
            "swap_used_mib": _meminfo()["SwapTotal"] - _meminfo()["SwapFree"],
            "vram_used_mib": _vram_used_mib(),
        }
        report["status"] = "ok"

    except Exception as error:  # report every failure instead of hiding it
        report["status"] = "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        print(f"[bench] FAILED: {report['error']}", flush=True)

    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        shutil.rmtree(key_dir, ignore_errors=True)

    report["server_log_facts"] = _log_facts(log_path.read_text(errors="replace"))
    result_path = args.out / f"{args.name}.json"
    result_path.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"[bench] report: {result_path}", flush=True)
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
