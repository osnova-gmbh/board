"""Batches: the threads the orchestrator made in one of its runs work on one plan. They share a batch id (the id of
the orchestrator's message that run answered) and the plan (that message's words), kept in state["batches"].

Each thread of a batch sees the plan and its sibling threads in its prompt, compares its work with theirs before it
reports done, and proposes a follow-up thread to the orchestrator (a note through /api/send) for what lies outside
its own task. When every thread of a batch has finished, the board tells the orchestrator once (a "batch" event), so
it checks the results against each other and the plan and starts a follow-up thread if one is needed."""
import time
from typing import Any
from . import config, events, store, textrules

PLAN_MAX = 8000                 # the plan's characters kept (a whole handover fits; a pasted log is cut)
PROMPT_PLAN_MAX = 4000          # of which a thread's prompt shows this much (the rest is in state.json)
COMPARE_LABEL = "compare with the batch"


def _box() -> dict[str, Any]:
    return store.state.setdefault("batches", {})


def orch_message() -> dict[str, Any] | None:
    """The orchestrator's message its current run answers (the one that is running), or None. Under the lock."""
    return next((m for m in reversed(store.state["messages"]) if m["thread"] == "ORCH" and m.get("state") == "running"),
                None)


def open_for_orch() -> str:
    """The batch of the orchestrator's current run: made on its first new thread, with the plan. '' when ORCH isn't
    running. Under the lock."""
    m = orch_message()
    if not m:
        return ""
    bid = str(m["id"])
    _box().setdefault(bid, {"id": bid, "plan": str(m.get("text") or "")[:PLAN_MAX], "at": store.now(), "reported": False})
    return bid


def members(bid: str) -> list[str]:
    """The threads of a batch, in the order they were made. Under the lock."""
    ts = [k for k, t in store.state["threads"].items() if bid and t.get("batch") == bid]
    return sorted(ts, key=lambda k: (int(k[1:]) if k[1:].isdigit() else 0, k))


def finished(t: dict[str, Any]) -> bool:
    """A thread of a batch has finished: the board found its goal reached, or it is closed."""
    return bool(t.get("complete") or t.get("status") == "done")


def _branches(tid: str) -> str:
    try:
        from . import ownbranches
        names = sorted(ownbranches.of(tid))
    except Exception:
        names = []
    return ", ".join(names[:3]) or "-"


def _state_of(t: dict[str, Any]) -> str:
    if finished(t):
        return "finished"
    if t.get("run") == "running" or t.get("status") == "working":
        return "working"
    if t.get("parked"):
        return "waiting"
    return "needs the user" if t.get("status") == "need" else str(t.get("status") or "?")


def prompt_rule(tid: str, t: dict[str, Any]) -> str:
    """The part of a batch thread's prompt that shows the plan and its siblings and says how to give the orchestrator
    feedback. '' for a thread that is not in a batch."""
    bid = str(t.get("batch") or "")
    if not bid or t.get("kind") in ("probe", "review"):
        return ""
    with store.lock:
        b = dict(_box().get(bid) or {})
        sib = [(k, dict(store.state["threads"][k])) for k in members(bid) if k != tid]
    plan = str(b.get("plan") or "").strip()
    if len(plan) > PROMPT_PLAN_MAX:
        plan = plan[:PROMPT_PLAN_MAX].rstrip() + " … (cut; the whole plan is in the board's state file)"
    rows = [f"- {k}: {textrules.short(s.get('title') or '', 80)} | {_state_of(s)} | branch: {_branches(k)} | "
            f"folder: {s.get('cwd') or '-'}" for k, s in sib] or ["- none yet"]
    port, state = config.PORT, (config.DATA / "state.json").as_posix()
    return "\n".join([
        f"BATCH: you are {tid}, one of the threads the orchestrator started together from one plan (batch {bid}).",
        "The plan they came from (the user's request as the orchestrator got it):",
        "<<<PLAN", plan or "(no text)", "PLAN>>>",
        "The other threads of this batch when this run started (id | title | state | branch | folder):",
        *rows,
        f"More may have started since: read {state} (read only, never edit it); a thread with \"batch\": \"{bid}\" "
        "belongs to this batch, and \"batches\" holds the whole plan.",
        "Before you report your goal reached, compare your work with your siblings' where they touch the same files, "
        "config, interfaces, data or names (read their branches or worktrees; never change them). Fix what is inside "
        "your own task. For a conflict, a gap or a bug outside your task, don't ask the user and don't fix it in the "
        "other thread's place: send the orchestrator one short note proposing a follow-up thread, then go on:",
        f"  curl -s -X POST http://127.0.0.1:{port}/api/send -H \"Origin: http://127.0.0.1:{port}\" "
        f"-H \"Content-Type: application/json\" --data-binary @note.json",
        f"  with note.json {{\"thread\": \"ORCH\", \"text\": \"Batch note from {tid}: <what conflicts or is missing, "
        "which threads and files, and the follow-up thread you propose>\"}. Write the file in your scratchpad.",
        "Name the note in your report in one line. Send nothing when nothing needs reconciling.",
    ])


def compare_option() -> dict[str, Any]:
    return {"label": COMPARE_LABEL, "batch": True, "rec": False,
            "text": f"Compare your work with the other threads of your batch ({time.strftime('%H:%M')}): the plan and "
                    "the list are in your instructions. Where they touch the same files, config, interfaces or names, "
                    "check for conflicts, gaps and duplicated work. Fix what is inside your own task; for anything "
                    "outside it, send the orchestrator a batch note proposing a follow-up thread. Then report."}


def with_compare(t: dict[str, Any], opts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A batch thread's buttons get "compare with the batch" (once), after the agent's own ones. Under the lock."""
    bid = t.get("batch")
    if not bid or t.get("kind") in ("probe", "review") or len(members(str(bid))) < 2:
        return opts
    return [o for o in opts if not o.get("batch")] + [compare_option()]


def watch() -> list[str]:
    """When every thread of a batch (two or more) has finished, the orchestrator hears it once: a "batch" event.
    Returns the batches reported. Runs in the board's events loop."""
    due: list[tuple[str, list[str]]] = []
    with store.lock:
        for bid, b in _box().items():
            if b.get("reported"):
                continue
            ms = members(bid)
            if len(ms) < 2 or not all(finished(store.state["threads"][k]) for k in ms):
                continue
            b["reported"], b["reportedAt"] = True, store.now()
            due.append((bid, ms))
    for bid, ms in due:
        line = (f"all {len(ms)} threads of its batch finished ({', '.join(ms)}): check their results against each "
                "other and the plan; start a follow-up thread if needed")
        events.record_event(ms[-1], "batch", line)
        store.log_decision({"thread": "ORCH", "decision": "batch-finished", "batch": bid, "threads": ms,
                            "source": "board"})
    return [d[0] for d in due]
