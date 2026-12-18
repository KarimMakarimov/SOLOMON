"""Usage: start SOLOMON with SOLOMON_CONTEXT_LIMIT_TOKENS=6000, then GATE_SETS=8 backend/.venv/bin/python scripts/e2e_phase5_gate.py

Phase 5 gate: a 12-set report with a small context (handoffs), the API killed after a handoff,
the task resumed; checks state, duplicates, verification and the completion report."""
import json, os, signal, subprocess, sys, time
from collections import Counter
import httpx2 as httpx
sys.path.insert(0, "/home/ingrc/SOLOMON/scripts"); sys.path.insert(0, "/home/ingrc/SOLOMON/backend")
import e2e_report_task as t


def client():
    token = open(os.path.join(os.environ["XDG_RUNTIME_DIR"], "solomon", "api-token")).read().strip()
    return httpx.Client(base_url="http://127.0.0.1:8001", headers={"Authorization": f"Bearer {token}"}, timeout=900)


sets = t.SETS[:int(os.environ.get("GATE_SETS", "12"))]
c = client()
cid = c.post("/chats", json={}).json()["id"]
events, averages, killed, started = [], 0, False, time.time()
try:
    with c.stream("POST", f"/chats/{cid}/messages/stream", json={"content": t.request(sets)}) as r:
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            e = json.loads(line[6:]); events.append(e)
            if e.get("type") == "plan":
                print("plan:", len(e.get("steps") or []), "steps", flush=True)
            if e.get("status") == "context_compacted":
                print(f"{time.time() - started:6.1f}s handoff:", e.get("message", "")[:100], flush=True)
            if e.get("type") == "tool_result" and e.get("name") == "calculate_average":
                averages += 1
            handoffs = sum(x.get("status") == "context_compacted" for x in events)
            if not killed and handoffs >= 1 and averages >= 6:
                pid = int(subprocess.check_output(["pgrep", "-f", "uvicorn api:app"]).split()[0])
                print(f"{time.time() - started:6.1f}s killing the API (pid {pid}) after {averages} averages and "
                      f"{handoffs} handoff(s)", flush=True)
                os.kill(pid, signal.SIGKILL); killed = True
except Exception as error:
    print("first stream ended:", type(error).__name__)
task_id = next(e for e in events if e.get("type") == "plan")["task_id"]
if not killed:
    print("NOTE: the task ended before the kill point:", next((e for e in events if e.get("status") == "complete"), None))
for _ in range(90):
    time.sleep(1)
    try:
        c = client()
        if c.get("/health").status_code == 200 and c.get(f"/tasks/{task_id}").status_code == 200:
            break
    except Exception:
        pass
view = c.get(f"/tasks/{task_id}").json()
print("after restart:", view["status"], "| executions", len(view["tool_results"]))
rev = []
if view["status"] == "interrupted":
    with c.stream("POST", f"/tasks/{task_id}/resume/stream") as r:
        print("resume HTTP", r.status_code)
        for line in r.iter_lines():
            if line.startswith("data: "):
                rev.append(json.loads(line[6:]))
view = c.get(f"/tasks/{task_id}").json()
all_events = events + rev
answer = "".join(e.get("token", "") for e in rev or events)
done = next((e for e in reversed(all_events) if e.get("status") == "complete"), None)
print("total seconds", round(time.time() - started, 1), "| final", view["status"], view["error_code"])
print("completion:", done and done.get("completion"))
tools = Counter(x["tool"] for x in view["tool_results"] if not x["deduplicated_from"])
print("executed:", dict(tools), "| replayed from the ledger:", sum(1 for x in view["tool_results"] if x["deduplicated_from"]))
args = Counter((x["tool"], x["arguments_preview"]) for x in view["tool_results"] if not x["deduplicated_from"] and x["tool"] == "calculate_average")
print("distinct average arguments:", len(args), "| most repeats of one:", max(args.values()) if args else 0)
print("handoffs:", sum(e.get("status") == "context_compacted" for e in all_events),
      "| checkpoints:", view.get("checkpoints_total", len(view.get("checkpoints", []))))
report = next((e["details"] for e in view["events"] if e["kind"] == "verification"), {})
print("verification:", report.get("verdict"), [(x["kind"], x["status"], x["detail"][:70]) for x in report.get("checks", []) if x["kind"] != "plan_step"])
judged = t.judge({"events": rev or events, "answer": answer, "seconds": 0}, sets)
print("judge:", json.dumps({k: judged[k] for k in ("workbook_ok", "link_ok", "false_validation_claim")}))
kinds = Counter(e["kind"] for e in view["events"])
print("event kinds:", dict(kinds), "| events total", view["events_total"])
print("saved messages:", len(c.get(f"/chats/{cid}/messages").json()))
