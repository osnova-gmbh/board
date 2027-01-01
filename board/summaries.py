"""The short note for each answer (a small model run), and withdrawing "complete" when the answer or its note still
names something open: the thread then asks its real question, or is parked when it asks nothing."""
import logging
import json
import tempfile
import re
import threading
from typing import Any
from . import assessments, agents, buttons, continuity, engines, events, fence, followups, limits, prompts, status, store, textrules, useronly
from .core import config
from .shapes import Message

def summary_landed(msg: Message) -> None:
    """The summary for msg is written (or failed): a thread that only waited for it moves to "needs you"."""
    tid = str(msg.get("thread") or "")
    with store.lock:
        msg.pop("summarizing", None)
        t = store.state["threads"].get(tid)
        if not t or t.get("needAfterSummary") != msg.get("id"):
            return
        t.pop("needAfterSummary", None)
        if (t.get("status") == "working" and not t.get("deciding") and t.get("run") != "running"
                and not t.get("waitingProbe") and not t.get("waitingReview") and not t.get("waitingWinVerify")
                and status.is_latest(tid, msg)):
            t["status"] = "need"
    store.save_and_push()


def summarize_then_settle(msg: Message) -> None:
    try:
        summarize(msg)
    finally:
        summary_landed(msg)


def summary_engines(thread_eng: Any = "") -> list[str]:
    """The engines a summary may use: the configured order for work (continuity.order). Without an order only Claude: it
    is the engine a thread of the settings' "agents" runs on when that is Claude, and the one engine every board has
    when the settings name none. Codex and Pi never write a summary unless the order lists them. [] when the thread's
    own engine is another one."""
    configured = continuity.order("work") if continuity.enabled() else []
    if configured:
        return list(dict.fromkeys(configured))
    if not isinstance(config.settings().get("agents"), str):
        return [engines.CLAUDE]                      # the settings name no engine at all
    own = str(thread_eng or "") or agents.agents_engine()
    return [engines.CLAUDE] if own == engines.CLAUDE else []


def summary_note(prompt: str, tid: str) -> dict[str, Any]:
    """Try local drivers in settings/continuity order. A failed or malformed reply cannot hide the answer."""
    with store.lock:
        thread_eng = (store.state["threads"].get(tid) or {}).get("engine")
    if agents.fixture_enabled() and (agents.own_engine("summary") == engines.FIXTURE or thread_eng == engines.FIXTURE):
        chain: list[str] = [engines.FIXTURE]
    else:
        chain = summary_engines(thread_eng)
    skipped: list[str] = []
    if not chain:
        own = str(thread_eng or "") or agents.agents_engine()
        skipped.append(f"{own}: the settings give no order for summaries, and without one only Claude writes them")
    for engine in chain:
        try:
            why = ("out of the account" if continuity.is_out(engine) else continuity.over_cap(engine, tid)
                   or agents.engine_missing(engine))
            if why:
                skipped.append(f"{engine}: {why}")
                continue
            driver = engines.get(engine)
            # A report needs no access to the board's live data or the worktree.
            with tempfile.TemporaryDirectory(prefix="board-summary-", ignore_cleanup_errors=True) as cwd:
                reply, info = driver.ask(prompt, cwd, summary_thread=tid)
            if info.get("usage_limit") or info.get("error"):
                skipped.append(f"{engine}: {'usage limit' if info.get('usage_limit') else 'failed'}")
                continue
            note = note_from_reply(reply)
            if note["summary"]:
                return note
            skipped.append(f"{engine}: empty note")
        except Exception as error:
            logging.getLogger(__name__).warning("summary_note failed (%s)", type(error).__name__)
            skipped.append(f"{engine}: {type(error).__name__}")
            continue
    reason = "; ".join(skipped) or "no engine is configured for it"
    logging.getLogger(__name__).info("no summary written: %s", reason)
    raise RuntimeError("no summary engine of the configured order returned a usable note (" + reason + ")")


def summarize(msg):
    """Short, human-readable version of an answer (title + 2-4 lines), made by a small tool-free model run."""
    text = "\n".join(ln for ln in (msg.get("answer") or "").splitlines()
                     if not re.match(r"\s*[*-]*\s*(OPTION|GOAL REACHED|CHECKPOINT):", ln, re.I))
    if not text.strip():
        return
    asked = " ".join((msg.get("text") or "").split())[:1500]
    if asked.lower().startswith(("keep going toward the goal", "continue")):
        asked = ""                                   # an automatic nudge: there's no question to answer
    facts = buttons.release_facts((store.state["threads"].get(msg.get("thread")) or {}).get("cwd") or "")
    tid = str(msg.get("thread") or "")
    assessment_scope = assessments.permitted(tid, msg.get("answer") or "")
    task = status.first_task(tid, whole=assessment_scope)
    if not assessment_scope:
        task = textrules.short(" ".join(task.split()), 600)
    marker = fence.new_marker()
    prompt = (prompts.SUMMARY_PROMPT + f"Board facts: {facts}\n\n" + own_buttons_line(msg.get("answer") or "")
              + (assessments.CONTEXT + "\nKeep adverse results visible as Finding: lines in summary; open is for missing delivery.\n"
                 if assessment_scope else "")
              + (fence.block("The thread's task (first message)", task, marker) + "\n\n"
                 if task and task != asked else "")
              + (fence.block("The owner's message", asked, marker) + "\n\n" if asked else "")
              + fence.block("Report", text if assessment_scope else text[:14000], marker))
    try:
        note = summary_note(prompt, str(msg.get("thread") or ""))
        with store.lock:
            msg.pop("summaryError", None)
            msg["title"], msg["subtitle"], msg["summary"] = note["title"], note["subtitle"], note["summary"]
            t = store.state["threads"].get(msg.get("thread")) or {}
            gen = buttons.generated_buttons(note["buttons"], t.get("options") or [])
            if gen:
                msg["buttons"] = gen
        uncomplete_if_open(msg)
        with store.lock:
            buttons.add_generated(msg.get("thread"), msg)
        buttons.match_decision_buttons(msg.get("thread"))
        with store.lock:
            t_snap = dict(store.state["threads"].get(tid) or {})
            msg_snap = dict(msg)
        from . import result_cards
        result_cards.record_turn_card(tid, t_snap, msg_snap)
        store.save_and_push()
    except Exception as e:
        with store.lock:
            msg["summaryError"] = type(e).__name__


def own_buttons_line(answer: str) -> str:
    """One line for the summary writer: the agent's own buttons (its OPTION lines, without the ones that only close the
    thread), or none. When there are any, the writer makes no buttons of its own."""
    own = [o["label"] for o in status.without_close(textrules.parse_summary(answer)["options"]) if o.get("label")]
    return "The agent's own buttons: " + ("; ".join(own) if own else "none") + "\n\n"


def note_from_reply(reply: str) -> dict[str, Any]:
    """The note's title, subtitle and body from the writer's reply (JSON, maybe with text around it). What the writer
    names in "open" (what the report leaves undone or unproven) becomes the body's last line, "Still open: …": the
    user reads it there, and the board's check (textrules.not_finished) finds it there, so the two cannot disagree."""
    j = json.loads(reply[reply.index("{"):reply.rindex("}") + 1])
    body = str(j.get("summary") or "").replace("\\n", "\n").strip()[:900]
    gap = j.get("open")
    gap = "; ".join(str(x) for x in gap) if isinstance(gap, list) else str(gap or "")
    gap = re.sub(r"(?i)^\W*still open\W+", "", " ".join(gap.split())).strip(" .")[:300]
    if gap and not textrules.NOTHING_NAMED.match(gap):
        # a gap that brings its own label keeps it: "Not checked: whether the next run picks up the fix."
        body = (body + "\n" if body else "") + (gap if textrules.labelled(gap) in ("proof", "work") else f"Still open: {gap}") + "."
    raw = j.get("buttons")
    return {"title": str(j.get("title") or "").strip()[:120], "subtitle": str(j.get("subtitle") or "").strip()[:220],
            "summary": body, "buttons": raw if isinstance(raw, list) else []}


def last_answer(tid: str) -> Any:
    """The thread's last answer of its own: not a review's, and not the board's "compacted: …" line."""
    return next((m for m in reversed(store.state["messages"])
                 if m["thread"] == tid and m.get("answer") and not m.get("review") and not m.get("compact")), None)


def recheck_complete_at_start(wait: bool = False):
    """At startup: every thread still marked complete whose latest answer (or its summary) asks the user or lists
    open work loses the mark, also while it runs (its next result is judged fresh anyway). A waiting thread whose
    question the board once made up itself is judged again too."""
    with store.lock:
        to_check = [last for tid, t in list(store.state["threads"].items())
                    if t.get("complete") and (last := last_answer(tid)) is not None]
    for last in to_check:
        uncomplete_if_open(last, at_start=True)
    recheck_made_up_questions()
    # text from before this check existed: give it its buttons, or drop it. The git checks run side by side in the
    # background, so a slow folder never holds up the board's start.
    def match_all() -> None:
        import concurrent.futures
        with store.lock:
            tids = list(store.state["threads"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(buttons.match_decision_buttons, tids))
    worker = threading.Thread(target=match_all, daemon=True)
    worker.start()
    if wait:
        worker.join()


def summary_adds_release(found: str, answer: str) -> bool:
    """A push/merge/deploy question only the summary writer raised: it doesn't reopen a finished thread."""
    return textrules.note_only_release(found, answer)


def uncomplete_if_open(msg, at_start=False):
    """The summary often arrives after the decision: a thread already judged complete whose answer or summary still
    names something open loses the mark. It asks the user only what its answer really asks; otherwise it is parked."""
    tid = str(msg.get("thread") or "")
    with store.lock:
        t = store.state["threads"].get(tid)
        last = last_answer(tid)
        if not t or not t.get("complete") or last is not msg or (t.get("run") == "running" and not at_start):
            return
        if not at_start and not status.is_latest(tid, msg):     # a newer turn has started: its own result decides
            return
        if t.get("status") == "done":
            return                                    # a closed thread stays closed: only the user reopens it
        answer, note = msg.get("answer") or "", textrules.note_of(msg)
        if t.get("kind") == "probe":
            # a probe is closed once it has reported: only a question of its own, or open work in its note, reopens it
            found = textrules.self_says_open(answer) or textrules.open_in_prose(textrules.blocking_part(
                answer + "\n" + note if at_start else note))
            if found and summary_adds_release(found, answer):
                found = ""
            # open work in its note keeps it open (parked); only what the probe itself asks is a question
            ask = textrules.asks_user(answer) if found else ""
        else:
            # the same check as the decision's: the agent's own lines (goal reached, nothing left, nothing asked), then
            # open work in its text and in its note. Nothing the engine wrote switches it off. Only what the agent
            # itself asks becomes a question; a note that says "your call" by itself never does.
            found = assessments.not_finished(tid, answer, note)
            ask = textrules.asks_user(answer) if found else ""
        if not found:
            return
        t["complete"] = False
        t["options"] = [o for o in (t.get("options") or []) if (o.get("label") or "").strip().lower() != "move to done"]
        # the orchestrator is not told "complete" about it any more, if that event has not gone out yet
        box = events.events_box()
        box["pending"] = [e for e in box["pending"] if not (e.get("thread") == tid and e.get("decision") == "complete")]
        if t.get("run") == "running":                 # only the stale mark goes: the running turn keeps its status
            return
        # a live trial is ordered for operational changes only: never to a research or read-only report thread from its
        # note (the decision path orders it where a research thread measurably changed code: decisions.changed_code)
        gap = assessments.verification_gap(tid, answer, note) \
            if t.get("kind") not in ("probe", "review") and not followups.is_research(t) else ""
        if gap:
            t["lastDecision"] = {"kind": "continue", "words": "continue", "short": "Live verification required",
                                 "reason": gap, "at": store.now(), "source": "summary", "run": msg.get("id")}
            entry = {"thread": tid, "decision": "continue", "source": "summary", "reason": gap}
        else:
            entry = settle_unfinished(tid, t, msg, found, ask, "complete withdrawn")
    store.log_decision(entry)
    if gap:
        from . import threads
        threads.enqueue(tid, "Run the live behavioral verification before claiming completion. Report commands and outputs. " + gap,
                        auto=True, by_orch=True)


def settle_unfinished(tid: str, t: Any, msg: Any, found: str, ask: str, why: str) -> dict[str, Any]:
    """An unfinished thread that waits on msg's answer, settled without the engine: it asks what its agent's own answer
    asks (ask), with the agent's own buttons; when that asks nothing it is parked. Returns the log entry. Called under
    the lock."""
    answer = msg.get("answer") or ""
    ld = t.get("lastDecision") or {}
    t.pop("escalated", None)
    # the agent's own buttons (best first) answer its own question or name what is left, so they go on the row when
    # it gave any, not the follow-up ideas that came with the withdrawn "complete" or the made-up question
    own = [] if t.get("kind") == "probe" else buttons.vet(tid, textrules.parse_summary(answer)["options"])[:buttons.MAX_BUTTONS]
    if ask:
        status.show_need(tid, t, msg, check_latest=False)
        t.pop("parked", None)
        t["needs"] = textrules.short(ask, 240)
        t["options"] = own or t.get("options") or status.fallback_options(t)
        t["lastDecision"] = dict(ld, kind="ask-user", words="asks you", short=textrules.short(t["needs"], 70), at=store.now(),
                                 reason=(ld.get("reason") or "") + " · the board kept this for you: its own answer still asks you")
    else:
        # not done, and its answer asks nothing: no made-up question. Under the user's policy the orchestrator gets
        # what is open as a board event (it does it or routes it); under the strict one it is in "needs you"
        if own:
            t["options"] = own
        if not useronly.legacy():
            limits.handoff(tid, t, msg, textrules.waits_note(answer, found), "the board withdrew its own \"complete\": "
                           "the report still lists this as open")
            return {"thread": tid, "decision": "handoff", "source": "summary", "reason": f"{why}: " + textrules.short(found, 200),
                    "ask_user": ""}
        status.park(tid, t, msg, textrules.waits_note(answer, found), check_latest=False,
                    ground=None if useronly.legacy() else {"on": "report", "why": "only its agent's report still lists this as open"})
        t["lastDecision"] = dict(ld, kind="park", words="asks you", short=textrules.short(found, 70), at=store.now(),
                                 reason=(ld.get("reason") or "") + " · not done: its own answer still lists something open")
    return {"thread": tid, "decision": "ask-user" if ask else "park", "source": "summary",
            "reason": f"{why}: " + textrules.short(found, 200), "ask_user": t["needs"]}


# The questions the board itself used to make up from an agent's LEFT line, text or note, before a thread could be
# parked (until 4 Dec): "Not finished yet: … What should happen with that?", or a sentence of the answer or its note
# shown as if it asked ("Your decision is recorded.", "245 pass, 2 fail."). Their mark is in the decision's reason.
MADE_UP = re.compile(r"the board kept this for you: its (LEFT line still lists unfinished work|"
                     r"answer still lists something open or asks you|summary still asks you)")


def recheck_made_up_questions() -> None:
    """At startup: a waiting thread that still shows a question the board once made up itself is judged again by
    today's rule: it asks what its agent's own answer asks now; when that asks nothing, it is parked. Its buttons
    stay. A thread the user or a newer run has moved on since is left alone."""
    for tid, t in list(store.state["threads"].items()):
        with store.lock:
            made_up = MADE_UP.search((t.get("lastDecision") or {}).get("reason") or "") \
                or (t.get("needs") or "").startswith("Not finished yet: ")
            if (not made_up or tid == "ORCH" or t.get("status") != "need" or t.get("complete") or t.get("parked")
                    or t.get("run") == "running" or t.get("deciding") or tid in store.procs
                    or t.get("kind") in ("review", "probe")):
                continue
            last = last_answer(tid)
            msgs = store.state["messages"]
            if not last or last.get("state") != "answered" \
                    or any(m["thread"] == tid and not m.get("review") and not m.get("compact")
                           and m.get("state") in status.LATER_TURN for m in msgs[msgs.index(last) + 1:]):
                continue                              # a newer turn is waiting or has run: its own result decides
            answer = last.get("answer") or ""
            found = assessments.not_finished(tid, answer, textrules.note_of(last))
            if not found:
                continue
            t["options"] = [o for o in (t.get("options") or []) if (o.get("label") or "").strip().lower() != "move to done"]
            entry = settle_unfinished(tid, t, last, found, textrules.asks_user(answer), "made-up question withdrawn")
        store.log_decision(entry)
