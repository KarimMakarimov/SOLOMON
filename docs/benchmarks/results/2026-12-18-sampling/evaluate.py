"""5.10: compare sampling profiles on the live stack (Qwen3.5-4B)."""
import json, os, signal, subprocess, sys, time
import httpx2 as httpx
sys.path.insert(0, "/home/ingrc/SOLOMON/scripts"); sys.path.insert(0, "/home/ingrc/SOLOMON/backend")
import e2e_report_task as t

OUT = "/tmp/claude-1000/s/831491123835/scratchpad/sampling"
PROFILES = {
    "t0.7_default": {"SOLOMON_TEMPERATURE": "0.7"},
    "t0.2": {"SOLOMON_TEMPERATURE": "0.2"},
    "t0.7_p0.8_k20": {"SOLOMON_TEMPERATURE": "0.7", "SOLOMON_TOP_P": "0.8", "SOLOMON_TOP_K": "20"},
}
RUNS = int(os.environ.get("RUNS", "4"))
PROBES = [("greeting", "Hello! Who are you, in one sentence?", []),
          ("one_average", "What is the average of 3, 4 and 8? Use the tool.", ["calculate_average"])]


def client():
    token = open(os.path.join(os.environ["XDG_RUNTIME_DIR"], "solomon", "api-token")).read().strip()
    return httpx.Client(base_url="http://127.0.0.1:8001", headers={"Authorization": f"Bearer {token}"}, timeout=900)


def stream(c, content):
    cid = c.post("/chats", json={}).json()["id"]
    events, started = [], time.time()
    with c.stream("POST", f"/chats/{cid}/messages/stream", json={"content": content}) as r:
        for line in r.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events, time.time() - started


def verdict_of(c, events):
    done = next((e for e in events if e.get("status") == "complete"), None)
    if not done:
        return None, None
    view = c.get(f"/tasks/{done['task_id']}").json()
    report = next((e["details"] for e in view["events"] if e["kind"] == "verification"), {})
    return done["task_status"], report.get("verdict")


results = []
for name, env in PROFILES.items():
    log = open(f"{OUT}/stack_{name}.log", "w")
    stack = subprocess.Popen(["/home/ingrc/SOLOMON/scripts/solomon", "start", "--no-gui"], stdout=log,
                             stderr=subprocess.STDOUT, env={**os.environ, **env}, start_new_session=True)
    for _ in range(120):
        time.sleep(2)
        if "All services are ready" in open(f"{OUT}/stack_{name}.log").read():
            break
    c = client()
    for probe, content, expected in PROBES:
        for i in range(2):
            events, seconds = stream(c, content)
            tools = [e["name"] for e in events if e.get("type") == "tool_start"]
            answer = "".join(e.get("token", "") for e in events)
            status, verdict = verdict_of(c, events)
            results.append({"profile": name, "kind": probe, "tools": tools, "tools_ok": tools == expected,
                            "answer_ok": ("5" in answer) if probe == "one_average" else bool(answer.strip()),
                            "seconds": round(seconds, 1), "status": status, "verdict": verdict})
            print(json.dumps(results[-1]), flush=True)
    for i in range(RUNS):
        events, seconds = stream(c, t.request(t.SETS[:8]))
        answer = "".join(e.get("token", "") for e in events)
        judged = t.judge({"events": events, "answer": answer, "seconds": seconds}, t.SETS[:8])
        status, verdict = verdict_of(c, events)
        failed = sum(1 for e in events if e.get("type") == "tool_result" and not e.get("ok"))
        rounds = sum(1 for e in events if e.get("status") == "thinking")
        results.append({"profile": name, "kind": "report8", **{k: judged[k] for k in (
            "averages", "creates", "validations", "workbook_ok", "link_ok", "false_validation_claim", "error")},
            "failed_calls": failed, "rounds": rounds, "seconds": round(seconds, 1), "status": status,
            "verdict": verdict})
        print(json.dumps(results[-1]), flush=True)
    os.killpg(stack.pid, signal.SIGINT)
    stack.wait(timeout=60)
    time.sleep(3)
json.dump(results, open(f"{OUT}/results.json", "w"), indent=1)
print("DONE")
