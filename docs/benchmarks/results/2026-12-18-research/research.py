"""Live research tasks through the real API: approvals answered from this harness (the user's own test stack)."""
import json, os, sys, time
import httpx2 as httpx

def client():
    token = open(os.path.join(os.environ["XDG_RUNTIME_DIR"], "solomon", "api-token")).read().strip()
    return httpx.Client(base_url="http://127.0.0.1:8001", headers={"Authorization": f"Bearer {token}"}, timeout=900)

QUESTIONS = sys.argv[1:] or ["Who won the 2026 FIFA World Cup? Search the internet."]
c = client()
for question in QUESTIONS:
    cid = c.post("/chats", json={}).json()["id"]
    started = time.monotonic(); text = []; tools = []; approvals = 0; final = None
    with c.stream("POST", f"/chats/{cid}/messages/stream", json={"content": question}) as r:
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            e = json.loads(line[6:])
            kind = e.get("type")
            if kind == "approval_required" or kind == "approval_requested":
                approvals += 1
                d = c.post(f"/approvals/{e['id']}", json={"decision": os.environ.get("DECISION", "approve")})
                print(f"  {time.monotonic()-started:5.1f}s approval {e.get('name')} {str(e.get('arguments'))[:80]} -> {d.status_code}")
            elif kind == "tool_result" or (kind == "agent_status" and e.get("status") == "tool_finished"):
                tools.append((e.get("name"), e.get("ok")))
                if not e.get("ok"): print("  tool error", e.get("name"), e.get("error"))
            elif "token" in e:
                text.append(e["token"])
            elif kind == "error":
                print("  ERROR", e)
            if kind == "agent_status" and e.get("status") == "complete":
                final = e
    task = c.get(f"/tasks/{final['task_id']}").json() if final else {}
    print(f"\n### {question}\n  {time.monotonic()-started:.1f}s, approvals {approvals}, state {final and final.get('task_status')}")
    print("  completion:", final and final.get("completion"))
    print("  executions:", [(x["tool"], x["status"], x.get("ok")) for x in task.get("executions", [])])
    ver = (task.get("verification") or {})
    print("  verification:", ver.get("verdict"), [(k["kind"], k["status"], k["detail"][:70]) for k in ver.get("checks", [])])
    print("  routing:", (task.get("routing") or {}).get("agents") if isinstance(task.get("routing"), dict) else task.get("routing"))
    print("  ANSWER:", "".join(text).strip()[:900])
