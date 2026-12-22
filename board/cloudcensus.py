"""What holds the account's Claude cloud tasks when the cloud refuses one ("Too many tasks at once").

22 Dec 2026: refusals came at about 18 board cloud threads, so the board's own count does not explain them. At a busy
refusal the run counts what RemoteTrigger shows of the account (cloud_runner.py, "census": every trigger, and the latest
session of each that fired lately or runs on a schedule, working or idle). Here that is split by what the board knows:
  thisBoardRunning  working sessions of this board's cloud threads with a run going
  thisBoardNoRun    working sessions of this board's cloud threads with no run going (a page Stop that did not end the
                    cloud turn, a run the board closed while its session went on)
  otherBoards       working sessions named like a board's ("board <id>: ...") that are not this board's threads
  scheduled         working sessions of scheduled triggers (routines)
  other             working sessions of any other one-off trigger
with the board's own numbers next to them: its cloud runs going, its cloud reviews going, the stops whose cloud turn
was not confirmed ended (last STOP_HOURS), the launch queue, and the Claude account's usage as the board's quota
telemetry last read it (board/quota.py: its Yellow/Red level and each window's use and reset), so a refusal can be
told apart from a usage limit. Logged as a decision ("cloud-refusal-census") on the
refused thread, so the real ceiling can be read from decisions.jsonl. Nothing is capped or held here; the one thing a
census ends is a working session of a thread that is done or stopped with no run going (board/cloudend.py census_end),
found by its session id."""
import time
from typing import Any

from . import cloudend, engines, quota, store

STOP_HOURS = 6


def split(census: dict[str, Any]) -> dict[str, Any]:
    """The runner's census with the board's own view. Under the lock."""
    threads = store.state["threads"]
    cloud = {tid for tid, t in threads.items() if isinstance(t, dict) and t.get("cloud")}
    running = {tid for tid in store.procs if tid in cloud}
    names = {f"board {tid}: {threads[tid].get('title', '')}"[:90]: tid for tid in cloud}
    since = time.time() - STOP_HOURS * 3600
    msgs = [m for m in store.state["messages"] if isinstance(m, dict) and m.get("thread") in cloud]
    working = {"thisBoardRunning": 0, "thisBoardNoRun": 0, "otherBoards": 0, "scheduled": 0, "other": 0}
    states: dict[str, int] = {}
    for s in census.get("sessions") or []:
        if not isinstance(s, dict):
            continue
        state = str(s.get("state") or "unread")[:20]
        states[state] = states.get(state, 0) + 1
        if state != "working":
            continue
        name = str(s.get("name") or "")
        tid = names.get(name[:90])
        if tid:
            working["thisBoardRunning" if tid in running else "thisBoardNoRun"] += 1
        elif s.get("kind") == "scheduled":
            working["scheduled"] += 1
        elif name.startswith("board "):
            working["otherBoards"] += 1
        else:
            working["other"] += 1
    return {
        "where": str(census.get("where") or "")[:20],
        "working": working, "workingTotal": sum(working.values()), "sessions": states,
        "triggers": census.get("triggers"), "enabled": census.get("enabled"), "scheduledTriggers": census.get("scheduled"),
        "pending": census.get("pending"), "fired": census.get("fired"), "unread": census.get("unread"),
        "boardRuns": len(running),
        "boardReviews": sum(1 for m in msgs if m.get("review") and m.get("state") == "running"),
        "stopsUnconfirmed": sum(1 for m in msgs if m.get("remoteCancelConfirmed") is False
                                and store.ts(m.get("answeredAt") or m.get("at")) >= since),
        "queue": census.get("queue") if isinstance(census.get("queue"), dict) else None,
        "quota": {"level": quota.level(engines.CLAUDE),
                  "windows": {name: {k: w.get(k) for k in ("used", "status", "resets", "stale")}
                              for name, w in quota.windows(engines.CLAUDE).items()}},
        **({"error": str(census["error"])[:200]} if census.get("error") else {}),
    }


def record(tid: str, ev: dict[str, Any]) -> None:
    """Log a runner's refusal census as a decision of the refused thread (call without the lock)."""
    census = ev.get("census")
    if not isinstance(census, dict):
        return
    with store.lock:
        entry = split(census)
    store.log_decision({"thread": tid, "decision": "cloud-refusal-census", "source": "rule", "census": entry})
    cloudend.census_end(census)
