"""Live chat through the real API: several messages in one chat; approvals answered by this harness."""
import json, os, sys, time
import httpx2 as httpx

token = open(os.path.join(os.environ["XDG_RUNTIME_DIR"], "solomon", "api-token")).read().strip()
c = httpx.Client(base_url="http://127.0.0.1:8001", headers={"Authorization": f"Bearer {token}"}, timeout=900)
cid = c.post("/chats", json={}).json()["id"]
for message in sys.argv[1:]:
    started = time.monotonic(); text = []; final = None
    with c.stream("POST", f"/chats/{cid}/messages/stream", json={"content": message}) as r:
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            e = json.loads(line[6:])
            if e.get("type") == "approval_required":
                c.post(f"/approvals/{e['id']}", json={"decision": "approve"})
            elif e.get("type") == "tool_start":
                print(f"  {time.monotonic()-started:5.1f}s call {e.get('name')}", flush=True)
            elif e.get("type") == "tool_result":
                res = e.get("result") or {}
                print(f"  {time.monotonic()-started:5.1f}s  -> ok={e.get('ok')} v{res.get('version')} "
                      f"validation={(res.get('validation') or {}).get('status')} {(res.get('validation') or {}).get('problems') or ''} {(res.get('validation') or {}).get('warnings') or ''} "
                      f"{'' if e.get('ok') else e.get('error')}", flush=True)
            elif "token" in e:
                text.append(e["token"])
            elif e.get("type") == "error":
                print("  ERROR", e)
            if e.get("type") == "agent_status" and e.get("status") == "complete":
                final = e
    print(f"\n### {message}\n  {time.monotonic()-started:.1f}s state {final and final.get('task_status')} "
          f"verification {final and (final.get('completion') or {}).get('verification')}")
    print("  ANSWER:", "".join(text).strip()[:1200], "\n", flush=True)
