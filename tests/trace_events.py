"""Read-only: why didn't a thread's ask-user / pause / complete events reach ORCH? Usage:  python -I tests\\trace_events.py T01"""
import json
import pathlib
import sys
import urllib.request

tid = sys.argv[1]
HERE = pathlib.Path(__file__).resolve().parent.parent
state = json.load(urllib.request.urlopen("http://127.0.0.1:7820/api/state", timeout=10))
decs = [json.loads(ln) for ln in (HERE / "data" / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
rows = []
for d in decs:
    if d.get("thread") == tid and d.get("decision") in ("ask-user", "pause", "complete") and d.get("importance"):
        rows.append((d["at"], "DECISION", f"{d['decision']} [{d['importance']}] {d.get('ask_user') or d.get('reason')}"[:120]))
    if d.get("decision") == "events":
        rows.append((d["at"], "EVENTS->ORCH", ("mentions " + tid if tid in (d.get("message") or "") else "no " + tid) + ": " + (d.get("message") or "")[:90]))
for m in state["messages"]:
    if m["thread"] == tid and not m.get("by_orch") and not m.get("review"):
        rows.append((m["at"], "USER WROTE", (m.get("text") or "")[:100]))
first = min((r[0] for r in rows if r[1] == "DECISION"), default="")
for r in sorted(rows):
    if r[0] >= first:
        print(*r, sep="  ")
