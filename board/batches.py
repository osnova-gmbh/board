"""Batches: the threads the orchestrator made in one of its runs work on one plan. They share a batch id (the id of
the orchestrator's message that run answered) and the plan (that message's words), kept in state["batches"].

Each thread of a batch sees the plan and its sibling threads in its prompt, compares its work with theirs before it
reports done, and proposes a follow-up thread to the orchestrator (a note through /api/send) for what lies outside
its own task. When every thread of a batch has finished, the board tells the orchestrator once (a "batch" event), so
it checks the results against each other and the plan, starts a follow-up thread if one is needed, and tells the
user in one message. A batch has a topic (its name on the page, where its threads are shown as one group); threads
that belong together but were made apart are grouped by the orchestrator (/api/threads/batch: assign, leave). Order
inside a batch is the board's start-when (board/startwhen.py): a thread waits for a sibling and is in the batch
from the start."""
import time
import uuid
from typing import Any
from . import config, events, store, textrules

PLAN_MAX = 8000                 # the plan's characters kept (a whole handover fits; a pasted log is cut)
PROMPT_PLAN_MAX = 4000          # of which a thread's prompt shows this much (the rest is in state.json)
COMPARE_LABEL = "compare with the batch"
TOPIC_MAX = 60


def _box() -> dict[str, Any]:
    return store.state.setdefault("batches", {})


def orch_message() -> dict[str, Any] | None:
    """The orchestrator's message its current run answers (the one that is running), or None. Under the lock."""
    return next((m for m in reversed(store.state["messages"]) if m["thread"] == "ORCH" and m.get("state") == "running"),
                None)


def topic_of(text: str) -> str:
    """A batch's name: short, one line."""
    return textrules.short(" ".join(str(text or "").split()), TOPIC_MAX)


def open_for_orch(topic: str = "") -> str:
    """The batch of the orchestrator's current run: made on its first new thread, with the plan and its topic (the
    one the orchestrator names, else the plan's first words). '' when ORCH isn't running. Under the lock."""
    m = orch_message()
    if not m:
        return ""
    bid = str(m["id"])
    plan = str(m.get("text") or "")[:PLAN_MAX]
    b = _box().setdefault(bid, {"id": bid, "plan": plan, "at": store.now(), "reported": False, "topic": ""})
    if topic.strip():
        b["topic"] = topic_of(topic)
    elif not b.get("topic"):
        from .threads import title_from
        b["topic"] = title_from(plan, TOPIC_MAX)
    b["reported"] = False                      # a new member: the batch is not finished
    return bid


def assign(tids: list[str], topic: str = "", bid: str = "", plan: str = "") -> tuple[str, str]:
    """Group threads that already exist into a batch (the orchestrator's /api/threads/batch): into batch bid when it
    is given and exists, else into a new one named topic. With no threads, only renames the batch (topic) or sets
    its plan. Returns (batch id, '') or ('', why not). A batch whose threads have all finished already is not
    reported again. Under the lock."""
    th = store.state["threads"]
    bad = [k for k in tids if k not in th or k == "ORCH" or th[k].get("kind") in ("probe", "review")]
    if bad:
        return "", "not threads that can be in a batch: " + ", ".join(bad)
    box = _box()
    if bid and bid not in box:
        return "", f"no batch {bid}"
    if not bid:
        if not tids or not topic.strip():
            return "", "name the threads and a topic for a new batch"
        bid = "b" + uuid.uuid4().hex[:8]
        box[bid] = {"id": bid, "plan": "", "at": store.now(), "reported": False, "topic": "", "by": "assigned"}
    b = box[bid]
    if topic.strip():
        b["topic"] = topic_of(topic)
    if plan.strip():
        b["plan"] = plan.strip()[:PLAN_MAX]
    for k in tids:
        th[k]["batch"] = bid
    ms = members(bid)
    b["reported"] = bool(ms) and all(finished(th[k]) for k in ms)
    return bid, ""


def leave(tids: list[str]) -> None:
    """Threads leave their batch (the orchestrator's call). Under the lock."""
    for k in tids:
        t = store.state["threads"].get(k)
        if t:
            t.pop("batch", None)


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
        topic = str(b.get("topic") or "")
        sib = [(k, dict(store.state["threads"][k])) for k in members(bid) if k != tid]
    plan = str(b.get("plan") or "").strip()
    if len(plan) > PROMPT_PLAN_MAX:
        plan = plan[:PROMPT_PLAN_MAX].rstrip() + " … (cut; the whole plan is in the board's state file)"
    rows = [f"- {k}: {textrules.short(s.get('title') or '', 80)} | {_state_of(s)} | branch: {_branches(k)} | "
            f"folder: {s.get('cwd') or '-'}" for k, s in sib] or ["- none yet"]
    port, state = config.PORT, (config.DATA / "state.json").as_posix()
    return "\n".join([
        f"BATCH: you are {tid}, one of the threads working together on one plan (batch {bid}"
        + (f", \"{topic}\"" if topic else "") + ").",
        "The plan they came from (the user's request as the orchestrator got it):" if plan else
        "No plan text was kept for this batch; its topic and the threads below say what it is about.",
        *(["<<<PLAN", plan, "PLAN>>>"] if plan else []),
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
        with store.lock:
            topic = str(_box().get(bid, {}).get("topic") or bid)
        line = (f"all {len(ms)} threads of \"{textrules.short(topic, 40)}\" finished ({', '.join(ms)}): check them "
                "against each other and the plan, then tell the user")
        events.record_event(ms[-1], "batch", line)
        store.log_decision({"thread": "ORCH", "decision": "batch-finished", "batch": bid, "threads": ms,
                            "source": "board"})
    return [d[0] for d in due]
