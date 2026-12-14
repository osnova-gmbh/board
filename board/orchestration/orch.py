"""ORCH, the orchestrator thread: batched events to it, and keeping its question in step with the threads it names."""
import json
import re
import threading
import time
from typing import Any
from .. import fence
from . import batches

from .. import config

from . import decider, effective, events, followups, intake, orders, status

from .. import store, textrules

from . import threads, told

from .. import useronly

DETAIL_SEP = chr(10) * 2          # between the event lines and the detail of an event (a batch's report)

def flush_events(now_s: float | None = None) -> str | None:
    """When the most urgent waiting event is due (its time + its level's delay) and ORCH is idle, send ONE message to
    ORCH with every waiting event, most urgent first. Returns the text sent, or None. An event about a thread the review
    round or the CI watch already told ORCH about, unchanged and answered, is left out (board/told.py)."""
    now_s = now_s or time.time()
    twice: list[dict[str, Any]] = []
    with store.lock:
        box = events.events_box()
        o = store.state["threads"].get("ORCH")
        if not box["pending"] or not o:
            return None
        if "ORCH" in store.procs or o.get("run") == "running" or any(m["thread"] == "ORCH" and m["state"] == "queued" for m in store.state["messages"]):
            return None                                  # never interrupt ORCH; events keep merging meanwhile
        twice = [e for e in box["pending"]
                 if e["decision"] != "batch" and told.covered(e["thread"], told.thread_sig(e["thread"]), "events", now_s)]
        if twice:
            box["pending"] = [e for e in box["pending"] if e not in twice]
        due = bool(box["pending"]) and min(max(e["at"] + events.level_delay(e.get("level")), float(e.get("retry") or 0))
                                           for e in box["pending"]) <= now_s
        if not due:
            text = None                                  # nothing is due yet
        else:
            evs = sorted(box["pending"], key=lambda e: (events.level_delay(e.get("level")), e["at"]))
            mk = fence.new_marker()
            text = f"Events (board, {time.strftime('%H:%M', time.localtime(now_s))}). {fence.RULE}\n" + fence.block("The events", " · ".join(
                f"[{e.get('level', '?')}] {e['thread']} {events.EVENT_WORDS[e['decision']]}: {e['line']}" for e in evs), mk)
            text += "".join(DETAIL_SEP + fence.block("More on an event", e["detail"], mk) for e in evs if e.get("detail"))
            box["pending"] = []
            box["sent"] = [x for x in box.get("sent", []) if x >= now_s - 86400] + [now_s]
            sigs = {e["thread"]: told.thread_sig(e["thread"]) for e in evs}
    for e in twice:
        store.log_decision({"thread": e["thread"], "decision": "told-already", "source": "rule", "kind": e["decision"],
                            "message": textrules.short(e["line"], 200),
                            "reason": "the review round or the CI watch already told the orchestrator about this thread "
                                      "and nothing changed since: the event is not sent again"})
    if twice and text is None:
        store.save_and_push()
    if text is None:
        return None
    store.log_decision({"thread": "ORCH", "decision": "events", "message": textrules.short(text, 600), "count": len(evs),
                  "levels": [e.get("level") for e in evs]})
    done = list(dict.fromkeys(str(e["batch"]) for e in evs if e.get("batch")))
    extra: dict[str, Any] = {"batches": done} if done else {}
    msg = threads.enqueue("ORCH", text, event=True, by_orch=True, orch_kind="events", events=evs, **extra)
    if isinstance(msg, dict):
        with store.lock:
            for tid, sig in sigs.items():
                told.note(tid, sig, "events", msg["id"], now_s)
    return text


EVENTS_RETRY_S = 15 * 60          # events whose message got no usable answer are sent again after this


def events_back(m: dict[str, Any]) -> int:
    """The run of an events message ended without a usable answer (its run failed, was stopped or ended at the usage
    limit): its events wait again for the next round of sending, never lost with the run. Returns how many went back.
    Under the lock."""
    evs = m.pop("events", None) if m.get("orch_kind") == "events" else None     # once: a message is not put back twice
    if not isinstance(evs, list) or not evs or (m.get("state") == "answered" and told.usable(m.get("id"))):
        return 0
    box = events.events_box()
    have = {(e["thread"], e["decision"], e["line"]) for e in box["pending"]}
    back = [dict(e, retry=time.time() + EVENTS_RETRY_S) for e in evs
            if (e.get("thread"), e.get("decision"), e.get("line")) not in have]
    box["pending"] = back + box["pending"]
    return len(back)


def restates_threads(o: dict[str, Any]) -> list[str]:
    """The threads ORCH's question points at, when every one of them already shows its own question on its own row,
    waits there, or is closed: the user answers there. [] when ORCH asks something of its own (it names no thread, or
    one that asks nothing itself). What a question points at is in its NEEDS line and its buttons' labels; a thread
    a button's message only names along the way is context (11 Dec: "Run the T3 bootstrap on subscription ..." came
    off the row because its button said "... then start T4 once T140 is done", and T140 was finished). Under the lock."""
    text = (o.get("needs") or "") + " " + " ".join(str(x.get("label") or "") for x in (o.get("options") or []))
    named = [k for k in store.state["threads"] if k != "ORCH" and mentions(text, k)]

    def shows(k: str) -> bool:
        t = store.state["threads"][k]
        return bool(t.get("status") == "done" or t.get("parked") or t.get("complete") or status.deciding(t)
                    or (t.get("status") == "need" and not textrules.is_none(t.get("needs"))))
    return named if named and all(shows(k) for k in named) else []


def drop_restated(o: dict[str, Any]) -> list[str]:
    """ORCH's row never asks a second time what a thread's own row already asks: when its question only points at
    such threads, it comes off the row (its overview stays in its chat). Not under the strict policy as shipped.
    Returns the threads it restated. Under the lock."""
    if useronly.legacy() or textrules.is_none(o.get("needs")):
        return []
    named = restates_threads(o)
    if named:
        store.log_decision({"thread": "ORCH", "decision": "not-repeated", "threads": named, "source": "rule",
                            "ask_user": textrules.short(o.get("needs"), 300),
                            "reason": "its question only repeats what these threads' own rows already show"})
        o["needs"], o["options"], o["status"] = "", [], "done"
    return named


def thread_sig(tid: str) -> tuple[str, str, str]:
    """What a thread is doing now: its status, its NEEDS line and its latest message. Called under the lock."""
    t = store.state["threads"].get(tid) or {}
    last = next((m["id"] for m in reversed(store.state["messages"]) if m["thread"] == tid and not m.get("review")), "")
    return (t.get("status", ""), t.get("needs", ""), last)


def orch_recheck() -> None:
    """ORCH's question must follow the threads it names. Whenever one of them moves on by itself (runs again, asks
    something else, is answered or closed) or the owner answered it in the thread, ORCH's NEEDS line and buttons are
    regenerated from what those threads are doing now. Runs every 10 s, only while ORCH is idle."""
    with store.lock:
        o = store.state["threads"].get("ORCH") or {}
        if not o or o.get("run") == "running" or "ORCH" in store.procs or _orch_sync.get("inflight"):
            return
        snap = (o.get("needs", ""), json.dumps(o.get("options") or []))
        named = [k for k in store.state["threads"] if k != "ORCH" and mentions(snap[0] + " " + snap[1], k)]
        sigs = {k: thread_sig(k) for k in named}
        a = o.get("answeredElsewhere") or []
        if _orch_sync.get("snap") != snap:          # ORCH has a new question: what its threads do now is the baseline
            _orch_sync["snap"], _orch_sync["base"] = snap, sigs
            changed = []
        else:
            base = _orch_sync.get("base") or {}
            changed = [k for k in named if base.get(k) != sigs[k]]
        stale = [x for x in a if x["thread"] in named]
        if not changed and not stale:
            return
        dropped = drop_restated(o)                    # the threads ask it themselves now: no rewrite, and no model call
        if not dropped:
            _orch_sync["base"] = sigs                 # each change is acted on once
            _orch_sync["gen"] += 1
            _orch_sync["inflight"] = True
            gen = _orch_sync["gen"]
    if dropped:
        store.save_and_push()
        return
    threading.Thread(target=reask_orch, args=(gen, snap, list(a), changed), daemon=True).start()


def events_loop() -> None:
    while True:
        try:
            orch_recheck()
        except Exception as e:
            print("orch recheck:", type(e).__name__, e, flush=True)
        try:
            batches.watch()                   # a batch whose threads have all finished: the orchestrator hears it
        except Exception as e:
            print("batches:", type(e).__name__, e, flush=True)
        try:
            followups.watch()                 # a research thread that finished: its digest and recommended actions go to the orchestrator
        except Exception as e:
            print("followups:", type(e).__name__, e, flush=True)
        try:
            intake.tick()                     # messages for a busy orchestrator: its intake lane (board/intake.py)
        except Exception as e:
            print("intake:", type(e).__name__, e, flush=True)
        try:
            flush_events()
        except Exception as e:
            print("events:", type(e).__name__, e, flush=True)
        for watch in WATCHES:                 # e.g. the policy file, edited by hand (set by the board's start)
            try:
                watch()
            except Exception as e:
                print("watch:", type(e).__name__, e, flush=True)
        time.sleep(10)


_orch_sync: dict[str, Any] = {"gen": 0}   # newest ORCH re-ask; older ones that finish late are dropped
WATCHES: list[Any] = []                    # called every round of events_loop


def mentions(text: str, tid: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(tid)}(?![0-9])", text or ""))


def user_answered(tid: str, text: str) -> None:
    """The user answered a thread in the thread itself: ORCH must stop asking about it. Its waiting events go,
    and if ORCH's NEEDS line or buttons are about it, they are regenerated for what is still open."""
    if not tid or tid == "ORCH":
        return
    with store.lock:
        box = events.events_box()
        box["pending"] = [e for e in box["pending"] if e["thread"] != tid]
        o = store.state["threads"].get("ORCH")
        if not o:
            return
        o.setdefault("answeredElsewhere", [])
        o["answeredElsewhere"] = [a for a in o["answeredElsewhere"] if a["thread"] != tid] + [
            {"thread": tid, "text": textrules.short(text, 200), "at": store.now()}]
    store.save_and_push()                     # orch_recheck regenerates ORCH's question within ~10 s if it names this thread


def thread_now(tid: str) -> str:
    """One line on where a thread stands right now by the board's own check, sorted as the page sorts its tabs: for
    the re-ask prompt and for the note every message to ORCH carries (board_view). Called under the lock."""
    t = store.state["threads"].get(tid) or {}
    cur = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m["state"] == "running"), None)
    if t.get("status") == "done":
        return f"{tid}: closed (done)."
    card = next((p for p in store.state["permissions"] if p.get("thread") == tid and p.get("state") == "waiting"), None)
    if card:                                  # its run is open but stands still until the user answers the card
        step = textrules.short(" ".join(str((card.get("input") or {}).get("command") or card.get("tool") or "").split()), 160)
        return f"{tid}: NOT finished; it waits for the user: a permission card on its own row asks to allow: {step}"
    if t.get("run") == "running" and cur:
        return f"{tid}: working now on: {textrules.short(cur.get('text'), 200)} (it asks the user nothing while it works)"
    if status.deciding(t):
        return f"{tid}: working: the orchestrator is deciding its last answer (it asks the user nothing)."
    now_e = effective.effective_state(tid, t, time.time(), effective.facts_of(
        tid, t, [m for m in store.state["messages"] if m["thread"] == tid and m.get("state") != "deleted"], False,
        store.state["threads"], store.procs))
    note = effective.expired_note(now_e, lambda w: textrules.short(w, 140))
    if note:
        return (f"{tid}: NOT finished; {note}. It is on the user's screen too; don't push it before you have decided "
                "which of the three.")
    ho = t.get("handoff") if isinstance(t.get("handoff"), dict) else None
    if ho and isinstance(t.get("reviewLimit"), dict):
        return (f"{tid}: NOT finished; the board stopped it on the review limit: {textrules.short(ho.get('item'), 160)}. "
                "Decide it with POST /api/threads/review-limit (accept, fix or change)."
                " A message alone clears it only when the thread's next report is finished.")
    if ho:
        return (f"{tid}: NOT finished; its report names something still open that the board handed to YOU, the "
                f"orchestrator: {textrules.quoted_item(textrules.short(ho.get('item'), 200), ho.get('fromAgent', True))} "
                f"({textrules.short(ho.get('why'), 120)}). Do it "
                "yourself or route it (a thread of its own, or a message to this thread). Don't put it to the user.")
    lim = t.get("limit") if isinstance(t.get("limit"), dict) else None
    if lim and lim.get("rest"):
        at = time.strftime("%H:%M", time.localtime(store.ts(lim.get("until"))))
        return (f"{tid}: resting, a board event and nothing for the user: {textrules.short(lim.get('why'), 160)}; the board "
                f"goes on with it by itself at {at}. Don't put it to the user.")
    hold = t.get("hold") if isinstance(t.get("hold"), dict) else None
    if hold:
        lead = f"{tid}: on hold ({textrules.short(hold.get('why'), 120)}); "
        if t.get("run") == "running":
            return lead + "its run is still ending. Send it nothing; only the user's message or a release lifts the hold."
        return lead + "nothing is sent to it until the user writes to it or you release it. Don't push it."
    sw = t.get("startWhen") if isinstance(t.get("startWhen"), dict) else None
    if sw and sw.get("blocked"):
        return (f"{tid}: not started and blocked: {textrules.short(sw.get('blocked'), 200)}, so its start condition "
                f"({textrules.short(sw.get('text'), 160)}) can't happen. Its row asks the user to start it anyway or "
                "discard it; you may change its condition, start or discard it with /api/threads/start-when.")
    if sw:
        return (f"{tid}: not started yet; it waits to start until {textrules.short(sw.get('text'), 200)}. The board starts "
                "it by itself then; send it nothing (change, start or discard it with /api/threads/start-when).")
    wf = t.get("waitFor") if isinstance(t.get("waitFor"), dict) else None
    if wf:
        return (f"{tid}: NOT finished; it waits until {textrules.short(wf.get('text'), 200)}. The board checks that and "
                "wakes it by itself (or tells it when it can no longer happen); don't push it or ask about it. Change or "
                "cancel the wait with /api/threads/wait.")
    if t.get("complete"):
        return f"{tid}: finished by the board's check; \"accept as done\" is on its row."
    aside, until = "", store.ts(t.get("snoozeUntil"))
    if until > time.time():
        day = "%H:%M" if time.localtime(until)[:3] == time.localtime()[:3] else "%d %b, %H:%M"
        aside = (f" The user put it aside until {time.strftime(day, time.localtime(until))}: don't push it and don't "
                 "ask about it before then.")
    park = t.get("parked") or {}
    if park and textrules.is_none(t.get("needs")):
        why = " ".join(str(park.get("why") or "").split())
        note = textrules.short(park.get("note"), 220).rstrip(". ") or "what its last report lists as open"
        return (f"{tid}: NOT finished; it waits and asks nothing. It waits for: {note}"
                + (f" (why it may wait: {textrules.short(why, 160).rstrip('. ')})" if why else "") + "." + aside)
    if not textrules.is_none(t.get("needs")):
        ask = textrules.short(t.get("needs"), 220)
        return f"{tid}: NOT finished; its own row asks the user: {ask}{'' if ask[-1:] in '.?!…' else '.'}{aside}"
    return f"{tid}: NOT finished; idle, with nothing asked.{aside}"


def board_view() -> str:
    """Goes with every message to ORCH: where each open thread stands by the board's own check, so that its overview
    uses the board's states and not its own earlier words. (5 Dec: for more than four hours it reported seven waiting
    threads as "complete; they only need your accept as done", with a button to move them to done.) '' when no thread
    is open."""
    with store.lock:
        lines = [thread_now(k) for k, t in store.state["threads"].items() if k != "ORCH" and t.get("status") != "done"]
        now = time.time()
        # the open items of every thread in one pass over the messages: one pass for each of 450 threads over 3000
        # messages held the lock for 0.8 s whenever a message went to ORCH (13 Dec)
        open_by: dict[str, list[dict[str, Any]]] = {}
        for m in store.state["messages"]:
            if m.get("state") in orders.OPEN and m.get("decider") in orders.LEASED and not m.get("review"):
                open_by.setdefault(str(m.get("thread")), []).append(m)
        for k in list(store.state["threads"]):
            if k == "ORCH":
                continue
            live = [m for m in open_by.get(k, []) if now - store.ts(m.get("at")) < orders.LEASE_SECS]
            if live:                          # named by kind: ORDERS are yours, DECISIONS the decision engine's
                lines.append(f"{k} has open: " + "; ".join(orders.describe(m, textrules.short) for m in live)
                             + ". Send it no second order until this is answered: the board refuses it.")
    if not lines:
        return ""
    return ("The board's note, read now: where every open thread stands by the board's own check. Use these states, "
            "not your earlier words about a thread. A thread is finished only when its line here says so. A thread that "
            "waits or asks is not finished: never call it finished, complete or done, never tell the user to accept it, "
            "and offer no button for that; say what it waits for or what it asks. Only the user closes a thread, on its "
            "own row.\n"
            + fence.RULE + "\n" + fence.block("Where the threads stand", "\n".join("- " + ln for ln in lines), fence.new_marker())
            + "\nEnd of the board's note. The message:\n\n")


def notes() -> str:
    """What the board puts before every message that goes to ORCH."""
    problem = store.save_problem()           # state.json can't be saved: the orchestrator hears it with every message
    return (f"The board's warning: {problem}\n\n" if problem else "") + board_view() + answered_note() + intake.note()


# a button that would close threads: "accept ... as done", "accept finished threads", "move/mark ... to done",
# "close T04" / "close the finished threads"
CLOSES = re.compile(r"(?i)\baccept(?:ed|ing)?\s+(?:\S+\s+){0,8}?as\s+(?:done|finished|complete[d]?)\b"
                    r"|\baccept\w*\s+(?:the\s+|all\s+|these\s+|those\s+){0,2}(?:finished|complete[d]?|done)\s+threads?\b"
                    r"|\b(?:move|mark|set)\s+(?:\S+\s+){0,16}?(?:to|as)\s+done\b"
                    r"|\bclose\s+(?:\S+\s+){0,3}?(?:threads?\b|T\d+)")
THREADS = re.compile(r"(?i)\bthreads?\b|(?<![A-Za-z0-9])[TP]\d{1,3}(?![0-9])")


def closing_options(opts: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(the buttons that stay, the ones that can do nothing) of a list of orchestrator buttons. A message to ORCH cannot
    close a thread: only the user does, by their own "accept as done". So a button that names threads (13 Dec: "Close
    the 42 threads" with their ids) is kept and marked with those that are still open ("closes"): the page closes them as
    the user's own accept when it is clicked, and sends nothing to ORCH. A close button that names no open thread can do
    nothing and goes. Under the lock."""
    out: list[dict[str, Any]] = []
    gone: list[dict[str, Any]] = []
    for x in opts:
        said = f"{x.get('label', '')} | {x.get('text', '')}"
        if x.get("review") or not (CLOSES.search(said) and THREADS.search(said)):
            out.append(x)
            continue
        ids: list[str] = []
        for i in re.findall(r"(?<![A-Za-z0-9])T\d{1,4}(?![0-9])", said):
            t = store.state["threads"].get(i)
            if t and i != "ORCH" and t.get("status") != "done" and i not in ids:
                ids.append(i)
        if ids:
            out.append(dict(x, closes=ids))
        else:
            gone.append(x)
    return out, gone


def drop_closing(o: dict[str, Any]) -> list[str]:
    """The row's buttons: those that would close threads are kept and marked, or taken off when they can do nothing
    (13 Dec: the board used to take such a button off the row, and the user, who had just been shown it, found the screen
    gone). Returns the labels taken off. Under the lock."""
    opts = o.get("options") or []
    out, gone = closing_options(opts)
    if out != opts:
        o["options"] = out
    if gone:
        store.log_decision({"thread": "ORCH", "decision": "button-dropped", "source": "rule",
                            "buttons": [textrules.short(f"{x.get('label', '')} | {x.get('text', '')}", 200) for x in gone],
                            "reason": "a button on the orchestrator's row that closes threads names none that is still open: "
                                      "it can do nothing"})
    return [str(x.get("label") or "") for x in gone]


def fill_answer_options() -> None:
    """Every answer of the orchestrator keeps its own buttons, whatever became of the row's (13 Dec: of 16 answers between
    17:00 and 18:40Z, seven had no buttons stored although their text offered them). The row has one set of buttons; the
    board copied them onto the latest answer only while ORCH rested, so an answer of the intake lane, one overwritten by
    the main run's report, or one whose run was followed by another at once lost its own. Here an answer whose summary is
    in and that has none gets the OPTION lines its own text carries. Under the lock."""
    from . import buttons
    for m in store.state["messages"]:
        if (m.get("thread") != "ORCH" or not m.get("answer") or m.get("state") == "deleted" or m.get("options")
                or m.get("optionsFromText") or not (m.get("summary") or m.get("summaryError"))):
            continue
        m["optionsFromText"] = True
        opts = [dict(o, rec=False) for o in textrules.parse_summary(m["answer"]).get("options") or []][:4]
        if opts:
            m["options"] = closing_options(buttons.vet("ORCH", opts))[0]


def reask_orch(gen: int, before: tuple[str, str], answered: list[dict[str, Any]], changed: list[str] | None = None) -> None:
    try:
        _reask_orch(gen, before, answered, changed or [])
    finally:
        _orch_sync["inflight"] = False


def _reask_orch(gen: int, before: tuple[str, str], answered: list[dict[str, Any]], changed: list[str]) -> None:
    needs, opts = before[0], json.loads(before[1])
    with store.lock:
        named = [k for k in store.state["threads"] if k != "ORCH" and mentions(before[0] + " " + before[1], k)]
        now_lines = [thread_now(k) for k in named]
    prompt = "\n".join([
        "You rewrite the board orchestrator's question to the user so it matches what the threads are doing NOW.",
        "A question about a thread stays only if that thread still asks it (what its own row asks, below). If the",
        "thread is working, closed, finished, waits and asks nothing, asks something else, or the user already answered",
        "it in the thread itself, drop or update that part. Keep everything still open, word it for the current",
        "situation, never invent new questions, and offer no button that closes threads or accepts them as done.",
        "", "CURRENT NEEDS YOU: " + (needs or "nothing"), "CURRENT BUTTONS:",
        *[f"- {x.get('label', '')} | {x.get('text', '')}" for x in opts],
        "", fence.RULE, *fence.lines("WHAT THE THREADS IT NAMES ARE DOING NOW", [f"- {x}" for x in now_lines], fence.new_marker()),
        *(["", "ALREADY ANSWERED BY THE USER IN THE THREAD ITSELF:", *[f"- {a['thread']}: {a['text']}" for a in answered]]
          if answered else []),
        "", "Reply with exactly these lines and nothing else:",
        "NEEDS YOU: <one short line for what is still open, or nothing>",
        "OPTION: <label, 1-4 words> | <the message the button sends>   (one per still-open choice, at most 4; none if nothing is open)",
    ])
    text, info = decider.ENGINE(prompt, str(config.HERE))
    summ = textrules.parse_summary(text)
    with store.lock:
        o = store.state["threads"].get("ORCH")
        if not o or gen != _orch_sync["gen"] or o.get("run") == "running" or "ORCH" in store.procs \
                or (o.get("needs", ""), json.dumps(o.get("options") or [])) != before:
            return                      # something newer happened meanwhile: leave it
        done = {a["thread"] for a in answered if a["thread"] in named} | set(changed)
        if text and "needs" in summ:
            o["needs"] = "" if textrules.is_none(summ["needs"]) else summ["needs"]
            o["options"] = [dict(x, rec=False) for x in summ["options"][:4]]
        else:
            # no model answer (e.g. a usage limit): drop only the buttons that are about answered threads alone
            o["options"] = [x for x in opts if not (any(mentions(x.get("label", "") + " " + x.get("text", ""), d) for d in done)
                            and not any(mentions(x.get("label", "") + " " + x.get("text", ""), k)
                                        for k in store.state["threads"] if k not in done and k != "ORCH"))]
            o["needs"] = needs + " (moved on or answered since: " + ", ".join(sorted(done)) + ")"
        drop_closing(o)                 # no button here closes threads
        drop_restated(o)                # rewritten or not: what its threads' own rows ask is not asked here again
        if o["options"]:
            o["options"][0]["rec"] = True
        elif o.get("needs"):
            o["options"] = status.fallback_options(o)
        if not o.get("needs") and not o["options"]:
            o["status"] = "done"           # nothing open for the owner: ORCH leaves "needs you" until it asks again
        store.log_decision({"thread": "ORCH", "decision": "re-ask", "answered": sorted(done), "changed": changed, "needs": o["needs"],
                      "source": "model" if text else "rule", **({"error": info["error"]} if info.get("error") else {})})
    store.save_and_push()


def answered_note() -> str:
    """Once: tell ORCH which questions the owner answered in the threads themselves since its last message."""
    with store.lock:
        o = store.state["threads"].get("ORCH") or {}
        a = o.pop("answeredElsewhere", None) or []
    if not a:
        return ""
    return "(board: since your last answer the user answered these in the threads themselves; don't ask about them again: " + \
        "; ".join(f"{x['thread']}: {x['text']}" for x in a) + ")\n\n"
