"""A populated BOARD_DATA for the browser gate. Pass a fixed epoch for repeatable snapshots."""
import json
import time

PARENT = "Reconcile invoice totals after partial refunds"
INTERNAL = ("reviewSeen", "reviewFix", "reviewRecheck", "reviewOk", "compactions")


def stamp(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def build(data, now=None):
    now = int(time.time()) if now is None else now
    data.mkdir(parents=True, exist_ok=True)
    threads, messages, permissions = {}, [], []
    for i in range(547):
        tid = f"T{i}" if i else "ORCH"
        status = "done" if 1 <= i <= 500 else "working" if 541 <= i <= 545 else "need"
        title = f"Validate migration {i} against the archived customer reports"
        t = threads[tid] = dict(id=tid, title=title, status=status, run="running" if status == "working" else "idle", driver="board",
                                engine="codex" if i % 2 else "claude", updated=stamp(now - i * 60))
        if not i:
            t.update(title="Orchestrator", kind="orch")
        elif status == "done":
            for key in INTERNAL:
                t[key] = {"quality": {"run": f"run-{i}", "at": t["updated"]}}
            # Ordinary completed work reopens at startup. Finished reviews keep stale flags.
            if i % 20 == 0:
                t.update(kind="review", reviewDone=True, complete=True, needs="stale text")
            if i == 1:
                t["title"] = PARENT
        elif i in (501, 502):
            t.update(kind="review", title="quality review of T1", parent="T1", reviewOf="T1")
        elif i <= 540:
            if i % 5 == 0:
                t.update(complete=True)
            elif i % 5 == 1:
                t.update(parked={"on": "outside", "note": "Waiting for vendor confirmation"})
            else:
                t.update(needs="Which reporting period should we publish?", title=title + " including adjustments" * 8)
            if i in (503, 504):
                permissions.append(dict(id=f"p{i}", thread=tid, state="waiting", tool="Read",
                                        input={"file_path": "report.csv"}, at=t["updated"]))
        count = 25 if not i else 4 + i % 3
        for j in range(count):
            at = now - i * 60 - (count - j) * 300
            checks = [
                f"Invoice {i:04d}-{j}-{k}: checked {11 + (i + j + k) % 83} entries, "
                f"including a {(i * 13 + j * 7 + k) % 5000}.{k:02d} EUR adjustment. Ledger totals match."
                for k in range(12)
            ]
            messages.append(dict(id=f"{tid}-{j}", thread=tid, state="answered", at=stamp(at),
                                 text=f"Check the export for {tid} batch {j}", answeredAt=stamp(at + 120),
                                 subtitle="Verified the export", answer=f"Report {tid}/{j} verified. " + "\n".join(checks)))
        if t.get("complete"):
            messages[-1]["answer"] += "\nDONE: Verified the export\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    zombie = dict(id="interrupted", thread="T546", state="running", text="Resume interrupted export",
                  at=stamp(now - 3600), startedAt=stamp(now - 3590))
    messages.append(zombie)
    state = dict(orchRounds={"on": False}, threads=threads, messages=messages, permissions=permissions)
    (data / "state.json").write_text(json.dumps(state), encoding="utf-8")

    with (data / "usage.jsonl").open("w", encoding="utf-8") as usage, (data / "decisions.jsonl").open("w", encoding="utf-8") as decisions:
        for marker in ("backfill", "tokens-filled", "spend-filled"):
            print(json.dumps(dict(ev=marker)), file=usage)
        for i in range(1500):
            current = i >= 500
            at = now - (2 if current else 9) * 86400 - i * 90
            tid = f"T{1 + i % 500}"
            run = dict(ev="start", run=f"r{i}", thread=tid, at=at, end=at + 60, kind="work",
                       engine="codex", model="gpt-5", where="cloud", repo="example/billing",
                       tokens=4200 if current else 1200, outcome="answered")
            print(json.dumps(run), file=usage)
            print(json.dumps(dict(thread=tid, at=stamp(at), decision="ask-user", inputs={"run": run["run"]})), file=decisions)
        # Record the open threads' outcomes too. Otherwise recovery treats the
        # answers as interrupted decisions and starts the decision engine.
        for i in range(501, 546):
            print(json.dumps(dict(thread=f"T{i}", at=stamp(now - 60), decision="ask-user")), file=decisions)
    return zombie
