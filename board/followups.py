"""Follow-ups of research, report and review threads.

A research thread used to end with a merged document and then nothing happened: the user saw "merged", not what was
found, and the work it recommended was never started (the user, 13 Dec: "I was presented with no results, and I frankly
have no idea what was or was not going on with that research"). Now:

- A research thread (made with "research": true, or whose title reads as research, a report, a review, an audit or a
  catalogue) is told in its prompt to end its final report with a ```follow-ups block: a JSON digest of its result
  (found, recommends, costs) and its recommended actions, each with an id, a title, a goal, the ids it must wait for
  ("after"), a size, and "choice": why only the user can decide it ("" when the action is plain work inside the goal).
- When the thread finishes (the board found its goal reached, or it is closed), watch() reads the newest such block of
  its answers, keeps it on the thread (t["followups"]: the page shows it as the thread's result) and sorts every action:
  "starts" (inside the user's policy) or "user" (the agent named a choice, or the action names a step the policy keeps
  for the user). The orchestrator hears it once, as a "followups" event with the list: it makes one thread per action
  that can start now and asks the user once, with the list, about the rest. Conditional dispatch of research follow-ups
  requires a direct request from the user or a verified supervisor.
- A thread made by the orchestrator with "follow_up_of": {"thread": "T12", "action": "3"} is linked to that action, so
  the source's result shows which thread does what.
- A research thread that finished without the block: the orchestrator hears that once, and asks it for the list.

Threads made before this existed are never research threads (the flag is set when a thread is made), so no old thread
gets an event.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from . import events, policy, store, textrules

ACTIONS_MAX = 20
FIELD_MAX = 400
KINDS = ("research", "report", "review")
START_APPROVAL = "Only the user or a verified supervisor can set start_when for a research follow-up"
PREREQUISITES_PENDING = "Recorded prerequisites must finish before this research follow-up can start"

# a title that is the research itself: "research: guardrails", "board: catalogue every way ...", "architecture review
# of ...", "audit the ..."; a fix of the review gate ("fix review gate") is not one
TITLE = re.compile(
    r"(?i)^(?:[\w .-]{1,30}:\s*)?(?:research|report|audit|assess|catalogu|investigat|survey|evaluat|stud(?:y|ies)\b"
    r"|analy[sz]|compar|review\b|(?:architecture|design|security|code)\s+review)"
    r"|\b(?:architecture|design)\s+review\b|\(report first\)")
BLOCK = re.compile(r"```[ \t]*follow-?ups[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.S | re.I)


def looks_like_research(title: str, goal: str = "") -> bool:
    """The thread's work is research, a report or a review: its title says so."""
    return bool(TITLE.search(" ".join(str(title or "").split())))


def is_research(t: dict[str, Any]) -> bool:
    """A research thread: flagged when it was made. The board's own review and probe threads are not."""
    return bool(t.get("research")) and t.get("kind") not in ("review", "probe")


def prompt_rule(tid: str, t: dict[str, Any]) -> str:
    """The end a research thread's final report must have, for its prompt."""
    if not is_research(t):
        return ""
    return (
        "Research, report and review results: this thread's work is research, a report or a review, so its result must "
        "lead somewhere. End your final report (the one that says the goal is reached) with a block in exactly this "
        "form, above the closing lines; the board reads it, shows the user the digest, and the orchestrator makes the "
        "follow-up threads from it:\n"
        "```follow-ups\n"
        "{\"found\": \"<one or two sentences: what you found>\", \"recommends\": \"<one or two sentences: what you "
        "recommend>\", \"costs\": \"<one sentence: what the recommendations cost: size, money, risk>\", \"actions\": "
        "[{\"id\": \"1\", \"title\": \"<short, lowercase>\", \"goal\": \"<one sentence: what done looks like, with the "
        "document and section it comes from>\", \"after\": [], \"size\": \"small|medium|large\", \"choice\": \"\"}]}\n"
        "```\n"
        "One action per piece of work a thread can do on its own, in the order of work. \"after\" lists the ids an "
        "action must wait for. \"choice\" is empty for work inside the goal and the user's policy; otherwise it says in "
        "a few words why only the user can decide it (a product choice, money, production, an optional extra). Leave "
        "out what is already done or under way, and say so in \"found\". With nothing to recommend, give \"actions\": [].")


def _clip(v: Any, n: int = FIELD_MAX) -> str:
    # An agent may give a field as a list of sentences; keep the sentences, never a Python list repr ("['a', 'b']").
    if isinstance(v, (list, tuple)):
        v = " ".join(str(x) for x in v if x not in (None, ""))
    return textrules.short(" ".join(str(v or "").split()), n)


def parse(answer: str | None) -> dict[str, Any] | None:
    """The last ```follow-ups block of an answer, cleaned; None when there is none or it is not valid JSON."""
    if not answer or "```" not in answer or "follow" not in answer.lower():
        return None
    found = BLOCK.findall(answer)
    if not found:
        return None
    try:
        raw = json.loads(found[-1])
    except ValueError:
        return None
    return clean(raw)


def clean(raw: Any) -> dict[str, Any] | None:
    """A digest as the board keeps it: found, recommends, costs and at most ACTIONS_MAX actions with known "after"
    ids only; None when raw is not an object."""
    if not isinstance(raw, dict):
        return None
    acts: list[dict[str, Any]] = []
    for i, a in enumerate(raw.get("actions") or []):
        if not isinstance(a, dict) or not (a.get("title") or a.get("goal")):
            continue
        aid = _clip(a.get("id") or i + 1, 12)
        after = a.get("after") or []
        after = [_clip(x, 12) for x in (after if isinstance(after, list) else [after]) if str(x).strip()]
        size = str(a.get("size") or "").strip().lower()
        acts.append({"id": aid, "title": _clip(a.get("title") or a.get("goal"), 80), "goal": _clip(a.get("goal")),
                     "after": after, "size": size if size in ("small", "medium", "large", "hierarchical") else "",
                     "choice": _clip(a.get("choice"), 160)})
        if len(acts) >= ACTIONS_MAX:
            break
    ids = {a["id"] for a in acts}
    for a in acts:
        a["after"] = [x for x in a["after"] if x in ids and x != a["id"]]
    return {"found": _clip(raw.get("found")), "recommends": _clip(raw.get("recommends")),
            "costs": _clip(raw.get("costs")), "actions": acts}


def sort_action(a: dict[str, Any], pol: dict[str, Any] | None = None) -> tuple[str, str]:
    """("starts", "") for an action inside the user's policy, ("user", why) for one only the user decides: the agent
    named a choice, or its words name a step the policy keeps for the user."""
    if a.get("choice"):
        return "user", a["choice"]
    try:
        from . import useronly
        pol = pol or policy.load()
        kept = [c for c in useronly.affirmed(f"{a.get('title', '')}. {a.get('goal', '')}", pol)
                if policy.tier(c, pol) == policy.U]
    except Exception:
        kept = []
    if kept:
        return "user", "a step only you decide: " + ", ".join(kept)
    return "starts", ""


def _latest(tid: str) -> tuple[str, dict[str, Any] | None]:
    """The id of the newest answer with a follow-ups block and the block. Under the lock."""
    for m in reversed(store.state["messages"]):
        if m.get("thread") == tid and m.get("answer"):
            got = parse(str(m["answer"]))
            if got is not None:
                return str(m.get("id") or ""), got
    return "", None


def finished(t: dict[str, Any]) -> bool:
    """The board found the goal reached, or the thread is closed (not discarded), and nothing runs."""
    if t.get("discarded") or t.get("run") == "running":
        return False
    return bool(t.get("complete") or t.get("status") == "done")


def _sig(got: dict[str, Any] | None) -> str:
    return hashlib.sha1(json.dumps(got, sort_keys=True).encode(), usedforsecurity=False).hexdigest()[:12] if got else "missing"


def _detail(tid: str, t: dict[str, Any], f: dict[str, Any]) -> str:
    lines = [f'Follow-ups (board facts): {tid} "{textrules.short(t.get("title") or "", 70)}" finished.',
             f"Found: {f['found'] or '-'}", f"Recommends: {f['recommends'] or '-'}", f"Costs: {f['costs'] or '-'}",
             f"Actions ({len(f['actions'])}):"]
    for a in f["actions"]:
        how = "starts" if a["where"] == "starts" else f"the user's choice: {a['why']}"
        lines.append(f"- {a['id']} \"{a['title']}\": {a['goal'] or '-'} [{how}"
                     + (f"; after {', '.join(a['after'])}" if a["after"] else "")
                     + (f"; size {a['size']}" if a["size"] else "") + "]")
    return "\n".join(lines)


def watch() -> list[str]:
    """Report every research thread that finished, once per result: keep the digest on the thread and tell the
    orchestrator. A thread that has a block but was not flagged (any thread may end with one) counts too. Returns the
    threads reported. Runs in the board's events loop."""
    due: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    with store.lock:
        finished_tids = {
            tid for tid, t in store.state["threads"].items()
            if tid != "ORCH" and t.get("kind") not in ("review", "probe") and finished(t)
        }
        latest_by_tid: dict[str, tuple[str, dict[str, Any]]] = {}
        if finished_tids:
            for m in reversed(store.state["messages"]):
                tid_m = m.get("thread")
                if tid_m not in finished_tids or tid_m in latest_by_tid:
                    continue
                ans = m.get("answer")
                if not ans:
                    continue
                got = parse(str(ans))
                if got is not None:
                    latest_by_tid[tid_m] = (str(m.get("id") or ""), got)
                    if len(latest_by_tid) == len(finished_tids):
                        break
        for tid, t in store.state["threads"].items():
            if tid not in finished_tids:
                continue
            mid, got = latest_by_tid.get(tid, ("", None))
            if got is None and not is_research(t):
                continue
            sig = _sig(got)
            previous = t.get("followups") or {}
            # An API record is authoritative until a different valid report arrives.
            # Missing/invalid blocks and the report already present at recording cannot erase it.
            if previous.get("sig") == "recorded" and (got is None or previous.get("report_sig") == sig):
                continue
            if previous.get("sig") == sig:
                continue
            old = {a["id"]: a for a in (t.get("followups") or {}).get("actions") or []}
            f: dict[str, Any] = {"sig": sig, "at": store.now(), "msg": mid}
            if got is None:
                f["missing"] = True
            else:
                f.update(got)
                for a in f["actions"]:
                    a["where"], a["why"] = sort_action(a)
                    if old.get(a["id"], {}).get("thread"):
                        a["thread"] = old[a["id"]]["thread"]       # a thread already made for it stays linked
            t["followups"] = f
            due.append((tid, dict(t), f))
    for tid, t, f in due:
        if f.get("missing"):
            line = ("finished its research without the list of recommended actions: ask it to add the follow-ups "
                    "block to its report")
            events.record_event(tid, "followups", line)
            store.log_decision({"thread": tid, "decision": "followups-missing", "source": "board",
                                "message": textrules.short(t.get("title") or "", 120)})
            continue
        starts = sum(a["where"] == "starts" for a in f["actions"])
        user = len(f["actions"]) - starts
        line = (f"finished with {len(f['actions'])} recommended actions: make the follow-up threads"
                f" ({starts} start, {user} wait for the user's choice)") if f["actions"] else \
            "finished with no recommended actions: tell the user its digest"
        events.record_event(tid, "followups", line, detail=_detail(tid, t, f))
        store.log_decision({"thread": tid, "decision": "followups", "source": "board", "actions": len(f["actions"]),
                            "starts": starts, "user": user, "message": textrules.short(f["recommends"], 300)})
    if due:
        store.save_and_push()
    return [d[0] for d in due]


def record(src: str, raw: Any, by: str, replace: bool = False) -> tuple[int, dict[str, Any]]:
    """POST /api/threads/follow-ups: the digest and actions of a thread that is not running and ended without its own list (one
    made before this existed, or whose report left the block out). The first caller records it; only the user,
    the orchestrator (replace) or the same recorder again may change one. Nothing is sent to the orchestrator: the caller makes the follow-up
    threads itself. Returns (http status, answer)."""
    got = clean(raw)
    if got is None:
        return 400, {"error": "a digest is {found, recommends, costs, actions: [{id, title, goal, after, size, choice}]}"}
    with store.lock:
        t = store.state["threads"].get(src)
        if not t or src == "ORCH":
            return 404, {"error": f"no thread {src}"}
        if t.get("run") == "running":
            return 409, {"error": f"{src} is running: its own report carries the list"}
        old = t.get("followups") or {}
        if old and not old.get("missing") and not replace and old.get("by") != by:
            return 409, {"error": f"{src} has its result already"}
        _, report = _latest(src)
        f: dict[str, Any] = {"sig": "recorded", "report_sig": _sig(report), "at": store.now(), "by": by, **got}
        mine = {}                      # threads already made for an action of this thread (follow_up_of), the newest last
        for k, o in store.state["threads"].items():
            ref = o.get("followUpOf") or {}
            if ref.get("thread") == src and ref.get("action"):
                mine[str(ref["action"])] = k
        for a in f["actions"]:
            a["where"], a["why"] = sort_action(a)
            if a["id"] in mine:
                a["thread"] = mine[a["id"]]
        t["followups"] = f
        title = t.get("title") or ""
    store.log_decision({"thread": src, "decision": "followups-recorded", "source": by, "actions": len(f["actions"]),
                        "message": textrules.short(title, 120)})
    store.save_and_push()
    return 200, {"ok": True, "thread": src, "actions": [{"id": a["id"], "where": a["where"]} for a in f["actions"]]}


def link(new: str, of: Any) -> str:
    """A thread made as a follow-up of a research thread's action: {"thread": "T12", "action": "3"}. Returns why it
    can't be linked ("" when it is, or when nothing was asked). Under the lock, before the new thread exists: check()."""
    src, aid = _ref(of)
    if not src:
        return ""
    store.state["threads"][new]["followUpOf"] = {"thread": src, **({"action": aid} if aid else {})}
    f = store.state["threads"][src].get("followups") or {}
    for a in f.get("actions") or []:
        if a.get("id") == aid:
            a["thread"] = new
    return ""


def _ref(of: Any) -> tuple[str, str]:
    if not isinstance(of, dict):
        return "", ""
    return str(of.get("thread") or "").strip().upper(), str(of.get("action") or "").strip()


def check(of: Any) -> str:
    """Why a follow_up_of value is refused, "" when it is fine or absent. Under the lock."""
    if of in (None, "", {}):
        return ""
    src, _aid = _ref(of)
    if not src:
        return "follow_up_of is {\"thread\": \"T12\", \"action\": \"<its action id>\"}"
    if src == "ORCH" or src not in store.state["threads"]:
        return f"follow_up_of: no thread {src}"
    return ""


def needs_start_approval(of: Any) -> bool:
    """Whether a link is to a report or named report action. Under the lock."""
    src, aid = _ref(of)
    if not src:
        return False
    parent = store.state["threads"].get(src) or {}
    return bool(aid or parent.get("followups") or is_research(parent))


def immediate_start_refusal(of: Any) -> str:
    """Why a report action cannot start without direct approval. Under the lock."""
    src, aid = _ref(of)
    if not src:
        return ""
    threads = store.state["threads"]
    parent = threads.get(src)
    if parent is None:
        return "The follow-up report is no longer available"
    report = parent.get("followups") or {}
    actions = {a.get("id"): a for a in report.get("actions") or []}
    action = actions.get(aid)
    if action is None:
        if any(a.get("after") for a in actions.values()):
            return "Name a recorded action in follow_up_of when the report has prerequisites"
        return ""
    for prerequisite in action.get("after") or []:
        linked = (actions.get(prerequisite) or {}).get("thread")
        if not linked or not finished(threads.get(linked) or {}):
            return PREREQUISITES_PENDING
    return ""
