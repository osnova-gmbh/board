"""ORCH, the orchestrator thread: batched events to it, and keeping its question in step with the threads it names."""
import json
import os
import re
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any
from . import agents, db, engines, fence, followups, openwork, quality, quota, supervisor_handover
from . import batches, config, decider, events, intake, orders, status, store, textrules, threads, useronly

def flush_events(now_s: float | None = None) -> str | None:
    """When the most urgent waiting event is due (its time + its level's delay) and ORCH is idle, send ONE message to
    ORCH with every waiting event, most urgent first. Returns the text sent, or None."""
    now_s = now_s or time.time()
    with store.lock:
        box = events.events_box()
        o = store.state["threads"].get("ORCH")
        pending = box.get("pending")
        if not isinstance(pending, list) or not isinstance(o, dict) or not o:
            return None
        box["pending"] = [e for e in pending if isinstance(e, dict) and isinstance(e.get("at"), (int, float))]
        if not box["pending"]:
            return None
        if min(e["at"] + events.level_delay(str(e.get("level"))) for e in box["pending"]) > now_s:
            return None                                  # nothing is due yet
        if ("ORCH" in store.procs or o.get("run") == "running" or any(isinstance(m, dict) and m.get("thread") == "ORCH" and m.get("state") == "queued" for m in store.state["messages"])) \
                and not intake.takes_board(o):
            return None                                  # never interrupt ORCH; events keep merging meanwhile (unless its intake lane is free)
        evs = sorted(box["pending"], key=lambda e: (events.level_delay(str(e.get("level"))), e["at"]))
        mk = fence.new_marker()
        text = f"Events (board, {time.strftime('%H:%M', time.localtime(now_s))}). {fence.RULE}\n" + fence.block("The events", " · ".join(
            f"[{e.get('level', '?')}] {e.get('thread', '?')} {events.EVENT_WORDS.get(str(e.get('decision', '')), str(e.get('decision') or 'event'))}: {e.get('line', '')}" for e in evs), mk)
        text += "".join("\n\n" + fence.block("More on an event", str(e["detail"]), mk) for e in evs if e.get("detail"))
        # the threads whose events may lead to follow-up threads: their repositories' open work goes below (git, gh:
        # read after the lock is released)
        sources = [str(e["thread"]) for e in evs if e.get("decision") in openwork.KINDS and e.get("thread")]
        box["pending"] = []
        sent = box.get("sent")
        box["sent"] = [x for x in (sent if isinstance(sent, list) else []) if isinstance(x, (int, float)) and x >= now_s - 86400] + [now_s]
    try:
        work = openwork.facts(sources) if sources else ""
    except Exception as exc:                       # the events still go out without it
        work = f"Open work per repository: the board could not read it now ({textrules.short(str(exc), 120)})."
    if work:
        text += "\n\n" + fence.block("Open work per repository", work, mk)
    store.log_decision({"thread": "ORCH", "decision": "events", "message": textrules.short(text, 600), "count": len(evs),
                  "levels": [e.get("level") for e in evs]})
    done = list(dict.fromkeys(str(e["batch"]) for e in evs if e.get("batch")))
    extra: dict[str, Any] = {"batches": done} if done else {}
    about = list(dict.fromkeys(str(e["thread"]) for e in evs if e.get("thread") and e.get("thread") != "ORCH"))
    if about:
        extra["about"] = about                           # the threads they concern: one lane per thread (board/intake.py)
    threads.enqueue("ORCH", text, event=True, by_orch=True, orch_kind="events", **extra)
    intake.offer(immediate=True)                         # a busy main run: its intake lane takes them now
    return text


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
    last = next((str(m["id"]) for m in reversed(store.state["messages"]) if isinstance(m, dict) and m.get("id") and m.get("thread") == tid and not m.get("review")), "")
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


def _watch_name(watch: Any, seen: set[str]) -> str:
    mod = str(getattr(watch, "__module__", "") or "").removeprefix("board.")
    qual = str(getattr(watch, "__qualname__", "") or getattr(watch, "__name__", "") or type(watch).__name__)
    base = f"{mod}.{qual}" if mod else qual
    name = base
    n = 2
    while name in seen:
        name = f"{base}#{n}"
        n += 1
    seen.add(name)
    return name


def _run_watch(name: str, watch: Any, started_mono: float) -> None:
    error = ""
    try:
        watch()
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:300]
        print(f"watch ({name}):", type(e).__name__, e, flush=True)
    finally:
        finished_at = store.now()
        duration_ms = round((time.monotonic() - started_mono) * 1000)
        with _watch_lock:
            rec = _watch_stats.setdefault(name, {
                "lastRunAt": "", "durationMs": None, "consecutiveFailures": 0, "lastError": "",
                "inFlight": False, "startedMonotonic": None, "skippedOverlaps": 0,
            })
            rec["inFlight"] = False
            rec["startedMonotonic"] = None
            rec["lastRunAt"] = finished_at
            rec["durationMs"] = duration_ms
            if error:
                rec["consecutiveFailures"] = int(rec.get("consecutiveFailures") or 0) + 1
                rec["lastError"] = error
            else:
                rec["consecutiveFailures"] = 0
                rec["lastError"] = ""


def dispatch_watches(watches: list[Any] | None = None) -> list[threading.Thread]:
    """Run each watch callback in its own single-flight daemon thread so a stalled gh/disk check
    cannot block sibling sweeps or HTTP endpoints. Returns the threads launched in this round."""
    items = list(WATCHES if watches is None else watches)
    seen: set[str] = set()
    started: list[threading.Thread] = []
    for watch in items:
        name = _watch_name(watch, seen)
        t0 = time.monotonic()
        with _watch_lock:
            rec = _watch_stats.setdefault(name, {
                "lastRunAt": "", "durationMs": None, "consecutiveFailures": 0, "lastError": "",
                "inFlight": False, "startedMonotonic": None, "skippedOverlaps": 0,
            })
            if rec.get("inFlight"):
                rec["skippedOverlaps"] = int(rec.get("skippedOverlaps") or 0) + 1
                continue
            rec["inFlight"] = True
            rec["startedMonotonic"] = t0
        worker = threading.Thread(target=_run_watch, args=(name, watch, t0), daemon=True, name=f"watch-{name}")
        worker.start()
        started.append(worker)
    return started


def watch_health() -> dict[str, dict[str, Any]]:
    """Snapshot of per-watch sweep health: lastRunAt, durationMs, consecutiveFailures, lastError, inFlight."""
    now_mono = time.monotonic()
    out: dict[str, dict[str, Any]] = {}
    with _watch_lock:
        for name, rec in _watch_stats.items():
            in_flight = bool(rec.get("inFlight"))
            started = rec.get("startedMonotonic")
            out[name] = {
                "lastRunAt": str(rec.get("lastRunAt") or ""),
                "durationMs": rec.get("durationMs"),
                "consecutiveFailures": int(rec.get("consecutiveFailures") or 0),
                "lastError": str(rec.get("lastError") or ""),
                "inFlight": in_flight,
                "runningMs": round((now_mono - started) * 1000) if in_flight and isinstance(started, (int, float)) else 0,
                "skippedOverlaps": int(rec.get("skippedOverlaps") or 0),
            }
    return out


def _external_orchestrator_round() -> bool:
    """BOARD_SPLIT_DAEMONS=1 and board-orchestrator owns the sweeps: run only the server-side watches this round.
    Unset or 0: False at once, before any import or database read."""
    if os.environ.get("BOARD_SPLIT_DAEMONS") != "1":
        return False
    from .daemons import orchestrator as split_orch
    try:
        # BOARD_ORCHESTRATOR_DAEMON=1 decides without a database read; otherwise a live orchestrator lease does
        if not (split_orch.orchestrator_daemon_enabled() or split_orch.should_skip_inprocess_orch(store.board_store())):
            return False
    except Exception as e:
        print("split orchestrator:", type(e).__name__, e, flush=True)
        return False
    dispatch_watches(split_orch.server_watches(WATCHES))   # board-watchdog's run rows still reach the page
    return True


def events_loop() -> None:
    while True:
        if _external_orchestrator_round():
            time.sleep(10)
            continue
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
        dispatch_watches()                    # each watch runs single-flight off the loop so stalls never starve siblings
        time.sleep(10)


_orch_sync: dict[str, Any] = {"gen": 0}   # newest ORCH re-ask; older ones that finish late are dropped
WATCHES: list[Any] = []                    # called every round of events_loop
_watch_lock = threading.Lock()
_watch_stats: dict[str, dict[str, Any]] = {}


_UNSET: Any = object()


def mentions(text: str, tid: str) -> bool:
    if not text or not tid or tid not in text:
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(tid)}(?![0-9])", text))


KEEP_WHEN_BOARD_CLOSES = ("review-no-verdict",)      # what ORCH has not heard yet and only it can act on


def user_answered(tid: str, text: str, *, queued: dict[str, Any] | None = None, by_board: bool = False) -> None:
    """The user answered a thread in the thread itself: ORCH must stop asking about it. Its waiting events go
    (by_board: the board's own routine accepted the thread, no one read them: the ones in KEEP_WHEN_BOARD_CLOSES stay),
    and if ORCH's NEEDS line or buttons are about it, they are regenerated for what is still open."""
    with store.lock:
        # Commit the notification and its replay marker together. Never hold the
        # shared lock while waiting for the snapshot writer below.
        if queued is not None and not queued.pop("notifyOrch", None):
            return
        if tid and tid != "ORCH":
            box = events.events_box()
            box["pending"] = [e for e in box["pending"]
                              if e["thread"] != tid or (by_board and e.get("decision") in KEEP_WHEN_BOARD_CLOSES)]
            o = store.state["threads"].get("ORCH")
            if o:
                o.setdefault("answeredElsewhere", [])
                o["answeredElsewhere"] = [a for a in o["answeredElsewhere"] if a["thread"] != tid] + [
                    {"thread": tid, "text": textrules.short(text, 200), "at": store.now()}]
        elif queued is None:
            return
    store.save_and_push()                     # orch_recheck regenerates ORCH's question within ~10 s if it names this thread


def thread_now(tid: str, *, running_msg: Any = _UNSET, waiting_card: Any = _UNSET) -> str:
    """One line on where a thread stands right now by the board's own check, sorted as the page sorts its tabs: for
    the re-ask prompt and for the note every message to ORCH carries (board_view). Called under the lock."""
    t = store.state["threads"].get(tid) or {}
    if t.get("status") == "done":
        return f"{tid}: closed (done)."
    if waiting_card is _UNSET:
        perms = store.state.get("permissions")
        card = next((p for p in (perms if isinstance(perms, list) else [])
                     if isinstance(p, dict) and p.get("thread") == tid and p.get("state") == "waiting"), None)
    else:
        card = waiting_card
    if card:                                  # its run is open but stands still until the user answers the card
        data = card.get("input")
        data = data if isinstance(data, dict) else {}
        step = textrules.short(" ".join(str(data.get("command") or card.get("tool") or "").split()), 160)
        return f"{tid}: NOT finished; it waits for the user: a permission card on its own row asks to allow: {step}"
    if t.get("run") == "running":
        if running_msg is _UNSET:
            cur = next((m for m in reversed(store.state["messages"]) if isinstance(m, dict) and m.get("thread") == tid and m.get("state") == "running"), None)
        else:
            cur = running_msg
        if cur:
            return f"{tid}: working now on: {textrules.short(cur.get('text'), 200)} (it asks the user nothing while it works)"
    if status.deciding(t):
        return f"{tid}: working: the orchestrator is deciding its last answer (it asks the user nothing)."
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
    aside, until, now = "", store.ts(t.get("snoozeUntil")), time.time()
    if until > now:
        day = "%H:%M" if time.localtime(until)[:3] == time.localtime(now)[:3] else "%d %b, %H:%M"
        aside = (f" The user put it aside until {time.strftime(day, time.localtime(until))}: don't push it and don't "
                 "ask about it before then.")
    park = t.get("parked") or {}
    if isinstance(park, dict) and park and textrules.is_none(t.get("needs")):
        why = " ".join(str(park.get("why") or "").split())
        note = textrules.short(park.get("note"), 220).rstrip(". ") or "what its last report lists as open"
        return (f"{tid}: NOT finished; it waits and asks nothing. It waits for: {note}"
                + (f" (why it may wait: {textrules.short(why, 160).rstrip('. ')})" if why else "") + "." + aside)
    if not textrules.is_none(t.get("needs")):
        ask = textrules.short(t.get("needs"), 220)
        return f"{tid}: NOT finished; its own row asks the user: {ask}{'' if ask[-1:] in '.?!…' else '.'}{aside}"
    return f"{tid}: NOT finished; idle, with nothing asked.{aside}"


# Compare the rendered facts before adding the random fence. Only the main ORCH run
# advances this process-local snapshot. Intake and on-demand reads always get everything.
_Snapshot = dict[tuple[str, str], str]
_previous: tuple[tuple[str, bool, str], _Snapshot] | None = None
_pending: tuple[str, _Snapshot] | None = None


def _session(t: dict[str, Any]) -> tuple[str, bool, str]:
    engine = engines.engine_of(t)
    cloud = bool(t.get("cloud"))
    return engine, cloud, str(t.get("cloudSession" if cloud else engines.caps_of(engine).sid_field) or "")


def finish_view(run_id: str, t: dict[str, Any], delivered: bool) -> None:
    """Called under store.lock when the engine has reported its session ID."""
    global _previous, _pending
    if _pending and _pending[0] == run_id:
        session = _session(t)
        _previous = (session, _pending[1]) if delivered and session[2] else None
        _pending = None


def reset_view() -> None:
    global _previous, _pending
    with store.lock:
        _previous = _pending = None


def _snapshot() -> _Snapshot:
    with store.lock:
        now = time.time()
        running_by_tid: dict[str, dict[str, Any]] = {}
        leased_by_tid: dict[str, list[dict[str, Any]]] = {}
        for m in store.state["messages"]:
            if not isinstance(m, dict):
                continue
            mtid = m.get("thread")
            if not mtid or mtid == "ORCH":
                continue
            mst = m.get("state")
            if mst == "running":
                running_by_tid[mtid] = m
            if mst in orders.OPEN and m.get("decider") in orders.LEASED and not m.get("review"):
                if now - store.ts(m.get("at")) < orders.LEASE_SECS:
                    leased_by_tid.setdefault(mtid, []).append(m)
        waiting_card_by_tid: dict[str, dict[str, Any]] = {}
        perms = store.state.get("permissions")
        for p in perms if isinstance(perms, list) else ():
            if isinstance(p, dict) and p.get("state") == "waiting":
                ptid = p.get("thread")
                if ptid and ptid not in waiting_card_by_tid:
                    waiting_card_by_tid[ptid] = p
        rows = {
            ("thread", k): thread_now(k, running_msg=running_by_tid.get(k), waiting_card=waiting_card_by_tid.get(k))
            for k, t in store.state["threads"].items()
            if k != "ORCH" and t.get("status") != "done"
        }
        for k in list(store.state["threads"]):
            if k == "ORCH":
                continue
            live = leased_by_tid.get(k)
            if live:                          # named by kind: ORDERS are yours, DECISIONS the decision engine's
                rows["orders", k] = (f"{k} has open: " + "; ".join(orders.describe(m, textrules.short) for m in live)
                                     + ". Send it no second order until this is answered: the board refuses it.")
    if health := quality.health():
        rows["quality", ""] = health
    return rows


def board_view(run_id: str = "") -> str:
    global _pending
    rows = _snapshot()
    previous = None
    if run_id:
        with store.lock:
            if _previous and _previous[0] == _session(store.state["threads"]["ORCH"]):
                previous = _previous[1]
            _pending = (run_id, rows)
    if previous is not None:
        lines = [line for key, line in rows.items() if previous.get(key) != line]
        for kind, tid in previous:
            if (kind, tid) not in rows:
                if kind == "thread":
                    lines.append(f"{tid}: no longer on the open board (closed or removed).")
                elif kind == "orders":
                    lines.append(f"{tid}: no open orders or decisions remain.")
                else:
                    lines.append("Quality (7d): no current data.")
        hint = "Full view: POST /api/orch/view."
        if not lines:
            return f"The board's note: no changes. {hint}\n\n"
        return (f"The board's note: changes only. Replace these entries, keep the others. {hint}\n"
                + fence.RULE + "\n" + fence.block("Board changes", "\n".join("- " + ln for ln in lines), fence.new_marker())
                + "\nEnd of the board's note. The message:\n\n")
    lines = list(rows.values())
    if not lines:
        return ""
    return ("The board's note, read now: where every open thread stands by the board's own check. Use these states, "
            "not your earlier words about a thread. A thread is finished only when its line here says so. A thread that "
            "waits or asks is not finished: never call it finished, complete or done, never tell the user to accept it, "
            "and offer no button for that; say what it waits for or what it asks. Only the user closes a thread, on its "
            "own row.\n"
            + fence.RULE + "\n" + fence.block("Where the threads stand", "\n".join("- " + ln for ln in lines), fence.new_marker())
            + "\nEnd of the board's note. The message:\n\n")


def notes(run_id: str = "") -> str:
    """What the board puts before every message that goes to ORCH."""
    problem = store.save_problem()           # state.json can't be saved: the orchestrator hears it with every message
    from . import quota
    return (f"The board's warning: {problem}\n\n" if problem else "") + board_view(run_id) + answered_note() + intake.note() \
        + quota.note()


# a button that would close threads: "accept ... as done", "accept finished threads", "move/mark ... to done",
# "close T04" / "close the finished threads"
CLOSES = re.compile(r"(?i)\baccept(?:ed|ing)?\s+(?:\S+\s+){0,8}?as\s+(?:done|finished|complete[d]?)\b"
                    r"|\baccept\w*\s+(?:the\s+|all\s+|these\s+|those\s+){0,2}(?:finished|complete[d]?|done)\s+threads?\b"
                    r"|\b(?:move|mark|set)\s+(?:\S+\s+){0,16}?(?:to|as)\s+done\b"
                    r"|\bclose\s+(?:\S+\s+){0,3}?(?:threads?\b|T\d+)")
THREADS = re.compile(r"(?i)\bthreads?\b|(?<![A-Za-z0-9])[TP]\d{1,3}(?![0-9])")


def drop_closing(o: dict[str, Any]) -> list[str]:
    """ORCH's row offers no button that would close threads: only the user closes a thread, by its own "accept as
    done" on its own row, and a message to ORCH cannot do that. Returns the labels taken off. Under the lock."""
    opts = o.get("options") or []

    def closes(x: dict[str, Any]) -> bool:
        said = f"{x.get('label', '')} | {x.get('text', '')}"
        return not x.get("review") and bool(CLOSES.search(said)) and bool(THREADS.search(said))
    gone = [x for x in opts if closes(x)]
    if gone:
        o["options"] = [x for x in opts if x not in gone]
        store.log_decision({"thread": "ORCH", "decision": "button-dropped", "source": "rule",
                            "buttons": [textrules.short(f"{x.get('label', '')} | {x.get('text', '')}", 200) for x in gone],
                            "reason": "a button on the orchestrator's row cannot close threads: only the user does, on each "
                                      "thread's own row"})
    return [str(x.get("label") or "") for x in gone]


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
        "OPTION: <label, 1-4 words> | <the message the button sends>   (one per still-open choice, usually 3 and at most 6, recommended first; none if nothing is open)",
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
            o["options"] = [dict(x, rec=False) for x in summ["options"][:textrules.MAX_BUTTONS]]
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


def _handover_open_threads() -> list[dict[str, Any]]:
    with store.lock:
        rows: list[dict[str, Any]] = []
        for tid, t in store.state.get("threads", {}).items():
            if tid == "ORCH" or not isinstance(t, Mapping):
                continue
            if str(t.get("status") or "").lower() == "done":
                continue
            rows.append({
                "id": str(tid),
                "title": str(t.get("title") or ""),
                "state": str(t.get("status") or ""),
            })
        return rows


def _normalize_quotas_map(raw: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        name = str(k).strip().lower()
        if name:
            out[name] = v
    return out


def _handover_inputs(
    *,
    settings: Mapping[str, Any] | None = None,
    engine: str = "",
    quotas: Mapping[str, Any] | None = None,
    remaining_pct: Any = _UNSET,
    lock_state: Any = _UNSET,
) -> tuple[dict[str, Any], str, Any, dict[str, Any], dict[str, Any]]:
    effective_settings = dict(settings) if isinstance(settings, Mapping) else config.settings()
    try:
        default_engine = str(agents.own_engine("orch") or "")
    except Exception:
        default_engine = ""
    active_engine = supervisor_handover.resolve_active_engine(
        effective_settings, explicit=engine, default_engine=default_engine
    )
    if quotas is not None:
        available_engines = _normalize_quotas_map(quotas)
    else:
        available_engines = supervisor_handover.quotas_from_snapshot(quota.snapshot())
    active_reading = available_engines.get(active_engine) if remaining_pct is _UNSET else remaining_pct
    if lock_state is _UNSET:
        repo = store.board_store()
        current_lock = supervisor_handover.read_db_lock_state(repo, config.DATA, migrate=False)
    elif isinstance(lock_state, Mapping):
        current_lock = dict(lock_state)
    else:
        current_lock = {}
    return effective_settings, active_engine, active_reading, available_engines, current_lock


def supervisor_handover_status(*, engine: str = "") -> dict[str, Any]:
    """Read-only status view: config, SQLite lock state, and live dry-run evaluation preview from quota.snapshot()."""
    effective_settings, active_engine, active_reading, available_engines, current_lock = _handover_inputs(engine=engine)
    decision = supervisor_handover.evaluate_handover(
        active_engine, active_reading, effective_settings, available_engines, current_lock
    )
    locked_until = supervisor_handover.lock_active(current_lock)
    return {
        "ok": True,
        "config": supervisor_handover.handover_config(effective_settings),
        "active_engine": active_engine,
        "lock": current_lock,
        "locked": locked_until is not None,
        "next_allowed_at": locked_until or current_lock.get("next_allowed_at") or None,
        "preview": decision.to_dict(),
        "decision": decision.to_dict(),
        "quotas": available_engines,
    }


def supervisor_handover_check(
    *,
    settings: Mapping[str, Any] | None = None,
    engine: str = "",
    quotas: Mapping[str, Any] | None = None,
    remaining_pct: Any = _UNSET,
    lock_state: Any = _UNSET,
    now: supervisor_handover.Now = None,
) -> dict[str, Any]:
    """Pure evaluation against optional request quotas/engine/settings or live quota. Never mutates state."""
    effective_settings, active_engine, active_reading, available_engines, current_lock = _handover_inputs(
        settings=settings,
        engine=engine,
        quotas=quotas,
        remaining_pct=remaining_pct,
        lock_state=lock_state,
    )
    decision = supervisor_handover.evaluate_handover(
        active_engine, active_reading, effective_settings, available_engines, current_lock, now=now
    )
    locked_until = supervisor_handover.lock_active(current_lock, now=now)
    return {
        "ok": True,
        "decision": decision.to_dict(),
        "config": supervisor_handover.handover_config(effective_settings),
        "active_engine": active_engine,
        "locked": locked_until is not None,
        "lock": current_lock,
    }


def supervisor_handover_trigger(
    *,
    settings: Mapping[str, Any] | None = None,
    engine: str = "",
    quotas: Mapping[str, Any] | None = None,
    remaining_pct: Any = _UNSET,
    actor: str = "user",
    generation: int | None = None,
    open_threads: Iterable[Any] | None = None,
    open_prs: Iterable[Any] | None = None,
    directives: Iterable[str] | None = None,
    next_actions: Iterable[str] | None = None,
    now: supervisor_handover.Now = None,
) -> tuple[int, dict[str, Any]]:
    """Evaluate handover, atomically acquire the SQLite lock (blocking duplicates with 409), and render the brief."""
    repo = store.board_store()
    if not isinstance(repo, db.SqliteBoardStore):
        return 503, {"ok": False, "error": "SQLite store unavailable"}
    effective_settings, active_engine, active_reading, available_engines, current_lock = _handover_inputs(
        settings=settings,
        engine=engine,
        quotas=quotas,
        remaining_pct=remaining_pct,
    )
    decision = supervisor_handover.evaluate_handover(
        active_engine, active_reading, effective_settings, available_engines, current_lock, now=now
    )
    if not decision.trigger:
        if decision.next_allowed_at is not None:
            persisted_lock = supervisor_handover.migrate_legacy_lock_state(repo, config.DATA) or current_lock
            locked_until = str(persisted_lock.get("next_allowed_at") or "") or decision.next_allowed_at
            return 409, {
                "ok": False,
                "triggered": False,
                "locked": True,
                "decision": decision.to_dict(),
                "lock": persisted_lock,
                "brief": str(persisted_lock.get("brief") or ""),
                "next_allowed_at": locked_until,
                "error": decision.reason,
            }
        locked_now = supervisor_handover.lock_active(current_lock, now=now) is not None
        return 200, {
            "ok": True,
            "triggered": False,
            "locked": locked_now,
            "decision": decision.to_dict(),
            "lock": current_lock,
            "brief": "",
        }
    threads_for_brief = _handover_open_threads() if open_threads is None else open_threads
    marker = fence.new_marker()
    brief_text = supervisor_handover.render_handover_brief(
        decision,
        generation=generation,
        open_threads=threads_for_brief,
        open_prs=open_prs,
        directives=directives,
        next_actions=next_actions,
        now=now,
        fence_rule=fence.RULE,
        fence_untrusted=lambda label, rows: fence.lines(label, rows, marker),
    )
    acquired, stored_lock = supervisor_handover.try_acquire_lock(
        repo,
        decision,
        effective_settings,
        brief=brief_text,
        now=now,
        data_dir=config.DATA,
    )
    if not acquired:
        until = str(stored_lock.get("next_allowed_at") or "") or None
        blocked = supervisor_handover.HandoverDecision(
            False,
            decision.from_engine,
            None,
            f"a handover already fired; the next one is allowed at {until}" if until else "a handover already fired",
            decision.remaining_pct,
            until,
        )
        return 409, {
            "ok": False,
            "triggered": False,
            "locked": True,
            "decision": blocked.to_dict(),
            "lock": stored_lock,
            "brief": str(stored_lock.get("brief") or ""),
            "next_allowed_at": until,
            "error": blocked.reason,
        }
    store.log_decision({
        "thread": "BOARD",
        "decision": "supervisor-handover",
        "source": actor,
        "from": decision.from_engine,
        "to": decision.to_engine,
        "remaining_pct": decision.remaining_pct,
        "next_allowed_at": stored_lock.get("next_allowed_at"),
        "reason": decision.reason,
    })
    return 200, {
        "ok": True,
        "triggered": True,
        "locked": True,
        "decision": decision.to_dict(),
        "lock": stored_lock,
        "brief": brief_text,
    }


def supervisor_handover_watch() -> dict[str, Any] | None:
    """Opt-in WATCHES callback gated by supervisor_handover.enabled (default False)."""
    settings = config.settings()
    if not supervisor_handover.handover_enabled(settings):
        return None
    _code, result = supervisor_handover_trigger(settings=settings, actor="watch")
    if result.get("triggered"):
        decision = result.get("decision") or {}
        events.record_event(
            "BOARD",
            "supervisor-handover",
            str(decision.get("reason") or "supervisor handover triggered"),
            events.event_level("handoff", ""),
        )
    return result


WATCHES.append(supervisor_handover_watch)
