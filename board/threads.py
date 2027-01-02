"""Threads: new threads, queued messages (with the user-only backstop), thread settings and the earlier conversation."""
import itertools
import json
import logging
import os
import pathlib
import re
import time
import uuid
from typing import Any
from collections.abc import Callable
from . import agents, capabilities, config, engines, events, grants, holds, orders, runs, senders, startwhen, status, store, textrules
from .shapes import Message, Thread

SETTING_MODES = config.SETTING_MODES
BOARD_SETTINGS = re.compile(r"(?i)^\s*board settings:\s*(?:mode\s+(\S+)|allow\s+(.+?)|revoke\s+(.+?))\s*\.?\s*$")


def apply_settings(tid: str, mode: str | None = None, allow: str | None = None, revoke: str | None = None) -> str:
    """The only way a thread's settings change: the board page (/api/settings, or a "Board settings: …" button the
    user clicks). Returns '' when applied, else why not. They take effect from the thread's next run. Under the lock."""
    t = store.state["threads"].get(tid)
    if not t or tid == "ORCH":
        return "unknown thread"
    if mode is None and allow is None and revoke is None:
        return "nothing to change: give mode, allow or revoke"
    m = None
    if mode is not None:
        m = next((x for x in SETTING_MODES if x.lower() == str(mode).strip().lower()), None)
        if not m:
            return "mode must be one of " + ", ".join(SETTING_MODES)
        if status.read_only_probe(t):
            return "a probe in its parent's folder only reads: make a work thread for this"
    tools = []
    for tool, add in ((allow, True), (revoke, False)):
        if tool is not None:
            tool = str(tool).strip().strip("`'" + chr(34))
            if not tool or len(tool) > 200 or "," in tool:
                return "name one tool (no commas)"
            tools.append((tool, add))
    if m:
        t["mode"] = m
    cur = t.setdefault("allowed", [])
    for tool, add in tools:
        if add and tool not in cur:
            cur.append(tool)
        elif not add and tool in cur:
            cur.remove(tool)
    store.log_decision({"thread": tid, "decision": "settings", "mode": t.get("mode"), "allowed": list(t.get("allowed") or []),
                  "source": "user"})
    return ""


ENGINE_SID = engines.sid_fields()   # each engine's own conversation id (engines/caps.py)


def change_profile(tid: str, profile: str, source: str = "user") -> str:
    """The user's or orchestrator's capability profile for an idle thread (board/capabilities.py), from its next run on.
    Returns '' when changed, else why not. Under the lock (the caller logs the decision once the lock is released)."""
    t = store.state["threads"].get(tid)
    if not t:
        return "unknown thread"
    if tid == "ORCH":
        return "the orchestrator's own runs keep the board's launch: profiles are for its threads"
    if tid in store.procs or tid in runs._starting or t.get("run") == "running":
        return "it's working; change its capability profile when this run has finished"
    t["capability_profile"] = profile
    t["capabilityProfileBy"] = source
    return ""


def change_engine(tid: str, engine: str, model: str, source: str = "user") -> str:
    """The user's or orchestrator's "run on …" for an idle work thread (engine and model checked by agents.pick_engine). A conversation
    can't move between engines: the next run starts a fresh one on the new engine, which is handed where the thread
    stands and where the earlier agent's history is (runs.start_run). Returns '' when changed, else why not. Under the lock."""
    t = store.state["threads"].get(tid)
    if not t:
        return "unknown thread"
    if tid == "ORCH" and (t.get("cloud") or engine not in agents.OWN_RUNS):
        return ("the orchestrator runs on this PC, on " + ", ".join(agents.OWN_RUNS)
                + (": a cloud orchestrator is moved with its cloud setting" if t.get("cloud") else f" (not {engine})"))
    if t.get("kind") == "probe":
        return "a probe runs on the board's probe engine"
    if tid in store.procs or tid in runs._starting or t.get("run") == "running":
        return "it's working; change its engine when this run has finished"
    from . import cloud, continuity
    was_cloud, old_engine = bool(t.get("cloud")), continuity.engine_of(t)
    switching = old_engine != engine
    # The stored local choice can name another engine than the one the thread runs on (a cloud thread's provider):
    # the decision is engine_of's, and a local choice that moves still never resumes that engine's older conversation.
    local_moved = str(t.get("engine") or engines.CLAUDE) != engine
    if not switching and not local_moved and (t.get("model") or "") == model:
        return ""
    if switching:
        queued = [m for m in store.state["messages"] if m.get("thread") == tid
                  and m.get("state") == "queued" and not m.get("dropped")]
        if was_cloud:
            why = _cloud_switch_blocked(tid, t, queued)
            if why:
                return why
        named = continuity.named_claude(t)           # read while the cloud keys still hold the pick; kept below
        if not model and engine == engines.CLAUDE:
            model = named if named is not None else continuity.model_for(engine, t)
        if was_cloud:
            # a stale wait would make set_cloud refuse: lifted for it, and put back when it refuses anyway, so a
            # refusal leaves the thread and its messages as they were
            waits = [(m, {k: m.pop(k) for k in ("remoteWait", "blockingTurn", "alerted") if k in m}) for m in queued]
            why = cloud.set_cloud(tid, False)
            if why:
                for m, kept in waits:
                    m.update(kept)
                return why
        continuity.hold_named(t, named)
    if switching or local_moved:
        sid_field = ENGINE_SID.get(engine) or engines.caps_of(engine).sid_field
        if sid_field:
            t.pop(sid_field, None)                   # never resume an older conversation of that engine: start fresh
    t["engine"], t["model"] = engine, model
    if tid == "ORCH":
        t["orchListed"] = agents.orch_engines()       # a choice made now holds until the settings change
    if was_cloud:
        if switching:
            why = cloud.set_cloud(tid, True)
            if why:
                t["localWhy"] = why
        else:
            t["cloudPick"] = model                # changing the model starts a matching remote conversation next time
    if switching:
        from . import delivery
        _drop_foreign_limit(tid, t, old_engine)
        continuity.reset_chain(t)
        if status.cloud_blocked(t) or str(t.get("needs") or "").startswith((delivery.WAIT, "Observing active Codex Cloud turn")):
            t["needs"] = ""
        t.pop("observingCloud", None)
        t.pop("slotWait", None)                  # the new engine has its own capacity check
        for m in store.state["messages"]:
            if m.get("thread") == tid and m.get("state") == "queued" and not m.get("dropped"):
                for key in ("sweepNext", "sweepTries", "undeliverable", "failoverFrom"):
                    m.pop(key, None)
    store.log_decision({"thread": tid, "decision": "engine", "engine": engine, "model": model, "source": source,
                        **({"by": source} if source.startswith("supervisor:") else {})})
    return ""


def _cloud_switch_blocked(tid: str, t: Thread, queued: list[Message]) -> str:
    """A stale wait can go. A real request still needs its observer on the original session."""
    from . import cloudturns
    if t.get("cloudObservedPending"):
        return "waiting for the recovered answer to be processed"
    why = cloudturns.restart_reason(tid, t, str(t.get("cutOff") or ""))
    if why:
        return why
    if any(m.get("remoteWait") for m in queued) and (cloudturns.has_guard(tid) or cloudturns.legacy_receipt(tid, t)):
        return "waiting for remote turn"
    for m in queued:
        if cloudturns.seen(cloudturns.guard(tid), str(m["id"])):
            return "the queued request already has a remote receipt or its history is unavailable"
    return ""


def _drop_foreign_limit(tid: str, t: Thread, old_engine: str) -> None:
    """A usage-limit wait belongs to the account of the engine whose run hit it: after a move to another account it
    would only keep the thread waiting (18 Dec: T1013 kept 'until 2026-12-22' after it moved to Claude, and the limit
    kept its timed wake from firing). The wait goes; its message runs on the new engine, at once, or after that
    engine's own reset when the board knows it is out (runs.start_run's guard). A rest of the board's own and the
    decision engine's limit stay. Under the lock."""
    from . import continuity, limits, retries
    lim = t.get("limit")
    if not isinstance(lim, dict) or lim.get("rest") or lim.get("what") != "run":
        return
    owner = continuity.account(str(lim.get("engine") or old_engine or ""))
    new = continuity.account(continuity.engine_of(t))
    if not owner or owner == new:
        return
    t.pop("limit", None)
    retries.reset(t, "limit")
    msg = next((m for m in store.state["messages"] if m.get("id") == lim.get("msg") and m.get("thread") == tid), None)
    if msg and msg.get("state") in ("failed", "queued"):
        store.preserve_finished(msg, carry_authority=True)
        for key in ("limit", "account", "answer", "answeredAt", "cost", "live", "brokeOff", "incomplete"):
            msg.pop(key, None)
        msg.update(state="queued", now=True)
        back = continuity.back_at(new)
        if back:                                 # the new engine is out too: its own reset, not the old one's
            t["limit"] = {"until": limits._stamp(continuity._secs(back) + limits.MARGIN_SECS), "when": "",
                          "msg": msg.get("id"), "what": "run", "at": store.now(), "engine": new, "prestart": True}
    if isinstance(t.get("parked"), dict) and t["parked"].get("on") == "outside":
        t.pop("parked", None)
    store.log_decision({"thread": tid, "decision": "limit-dropped", "source": "rule", "engine": new, "was": owner,
                        "until": lim.get("until"), "reason": f"the wait was for {owner}'s reset; the thread runs on {new} now"})


ORCH_INSTRUCTIONS ={"continue", "notify", "probe", "review-fix", "approve", "answer"}   # board-made work for a thread


def enqueue(tid: str, text: str, read_as: str | None = None, *,
            eligible: Callable[[], bool] | None = None, on_admit: Callable[[], None] | None = None,
            consent: Callable[[], Thread] | None = None, expected_wait: dict[str, Any] | None = None,
            **flags: Any) -> Message | None:
    """Add a message to a thread and start it if the thread is idle. Two backstops for messages the board itself writes:
    eligible, consent (a non-mutating thread preview) and on_admit run under the admission lock.
    Only a fresh append commits side effects. A merge returns the original message unchanged.
    - one that affirms something only the user may do is never sent: the thread waits for the user instead;
    - a thread waiting for its probe gets nothing started meanwhile (only the probe's own result may start it);
    - a thread on hold (board/holds.py) gets nothing at all: the message is logged and dropped.
    read_as: the words the first backstop reads, when the board added a sentence of its own that quotes a step (the
    one the user refused on a card: "Leave out the step ... (the command)")."""
    with store.lock:
        pending = (store.state["threads"].get(tid) or {}).get("localWorktreePending")
    if pending and any(flags.get(k) for k in ("auto", "wake", "autoRetry", "resumed", "by_orch", "from_agent")):
        return None
    with store.lock:
        h = holds.hold_of(store.state["threads"].get(tid)) if tid not in config.ORCH_LIKE else None
    if h:
        holds.log(tid, "hold-kept", h, "rule", kind=flags.get("orch_kind") or ("auto" if flags.get("auto") else "board"),
                  message=textrules.short(text, 200))
        return None
    if flags.get("auto") or flags.get("wake") or flags.get("autoRetry") or flags.get("resumed"):
        with store.lock:                             # a thread whose question is the user's is not nudged or continued by the board
            asking = status.asks_user(tid)
            qkey = status.question_key(store.state["threads"].get(tid) or {}) if asking else ""
        if asking:
            store.log_decision_once({"thread": tid, "decision": "ask-kept", "source": "rule",
                                     "message": textrules.short(text, 200),
                                     "reason": "its question is the user's: the board's own message waits for them to write or click"},
                                    qkey)
            return None
    with store.lock:
        if startwhen.waiting(store.state["threads"].get(tid)) and not flags.get("review"):
            kept = True                              # waits to start: only its own start condition starts it
        else:
            kept = False
    if kept:
        store.log_decision({"thread": tid, "decision": "kept-from-waiting-thread", "source": "rule",
                            "message": textrules.short(text, 200),
                            "reason": "it waits to start: nothing is sent to it before its start condition holds"})
        return None
    who = orders.decider_of(flags)
    with store.lock:
        current = store.state["threads"].get(tid)
        if eligible and not eligible():
            return None
        if tid not in config.ORCH_LIKE and (holds.hold_of(current) or (startwhen.waiting(current) and not flags.get("review"))):
            return None
        if expected_wait is not None and (not current or current.get("waitFor") is not expected_wait
                                          or current.get("status") == "done" or current.get("run") == "running"
                                          or tid in store.procs or status.asks_user(tid)):
            return None
        need = {}
        if flags.get("by_orch") and flags.get("orch_kind") in ORCH_INSTRUCTIONS and tid not in config.ORCH_LIKE:
            need = grants.missing(consent() if consent else current, text if read_as is None else read_as,
                                  flags.get("classes") or ())
        if not need:
            verdict, other = (orders.check(store.state["messages"], tid, text, who, time.time(), store.ts)
                              if tid not in config.ORCH_LIKE and who else ("ok", None))
            if verdict != "ok" and other is not None:
                held = orders.held_entry(tid, who, verdict, other, text, textrules.short)
            else:
                held = None
                msg = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": text, "at": store.now(), "state": "queued",
                       "ref": orders.new_id(), **({"decider": who} if who else {}), **flags}
                msg.setdefault("principal", senders.internal(msg))
                received = time.time()
                msg.update(requestedAt=received, receivedAt=received, enqueuedAt=received,
                           requestedBy=msg["principal"], entryChannel="board",
                           lifecycleEpisode=(current or {}).get("episodeId") or tid)
                if on_admit:
                    on_admit()
                if expected_wait is not None and current:
                    current.pop("waitFor", None)
                store.state["messages"].append(msg)
    if need:
        # Consent may have changed after the engine screened the instruction. Recheck
        # eligibility under lock before replacing the row with the user's question.
        hold_for_user(tid, text, flags.get("orch_kind", ""), eligible)
        return None
    if held is not None:
        # one decider at a time (board/orders.py): a repeat of the sender's own open message is merged into it, the
        # other kind's open order or decision holds the thread until it is answered
        store.log_decision(held)
        return other if verdict == "merge" else None
    with store.lock:
        store.drop_probe_prefix(tid)
        t = store.state["threads"].get(tid) or {}
        if flags.get("reviewFix") and t.get("status") == "done":
            from . import measurements
            t["episodeId"] = uuid.uuid4().hex
            status.reopen_lifecycle(t)
            msg["lifecycleEpisode"] = t["episodeId"]
            measurements.emit("created", thread=tid, episodeId=t["episodeId"])
        waiting = ((bool(t.get("waitingProbe")) and flags.get("by_orch") and flags.get("orch_kind") != "probe")
                   or (bool(t.get("waitingWinVerify")) and flags.get("by_orch") and flags.get("orch_kind") != "win-verify"))
        busy = (tid in store.procs or waiting) and not msg.get("review")   # a review runs in its own thread: it never waits
        if tid == "ORCH" and not busy:
            from . import intake         # one lane per thread: a note about a thread the intake run holds waits for it
            busy = intake.claimed(msg)
    store.save_and_push()
    if not busy:
        runs.start_run(tid, msg)
    return msg


def hold_for_user(tid: str, text: str, kind: str, eligible: Callable[[], bool] | None = None) -> None:
    """A board-made message that affirms a user-only action: logged, not sent; the thread waits for the user."""
    reason = f"the board kept this for you: a {kind or 'board'} message touches something only you may approve"
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or (eligible and not eligible()):
            return
        store.log_decision({"thread": tid, "decision": "ask-user", "reason": reason, "ask_user": textrules.short(text, 300),
                            "source": "guard", "held": kind, "importance": events.event_level("ask-user", "")})
        if tid not in store.procs:
            t["status"] = "need"
        t["needs"] = f"{reason}: {textrules.short(text, 160)}"
        t["options"] = t.get("options") or status.fallback_options(t)
        t["lastDecision"] = {"kind": "ask-user", "words": "asks you", "short": textrules.short(text, 70), "reason": reason,
                             "at": store.now(), "source": "guard"}
    store.save_and_push()
    events.record_event(tid, "ask-user", f"{reason}: {textrules.short(text, 120)}", events.event_level("ask-user", ""))


REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_conv_paths: dict[str, pathlib.Path] = {}


def conversation_file(ccid):
    """The Claude conversation file for a session id, under ~/.claude/projects/<folder>/<ccid>.jsonl."""
    if not ccid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", ccid):
        return None
    p = _conv_paths.get(ccid)
    if p and p.exists():
        return p
    for p in (pathlib.Path.home() / ".claude" / "projects").glob(f"*/{ccid}.jsonl"):
        _conv_paths[ccid] = p
        return p
    return None


def history_page(t, before="", limit=40):
    """One newest-first timeline, with an exclusive (timestamp, id) cursor.

    Disk reads happen outside store.lock. Board records take precedence over mirrored
    session turns; unmatched conversation text remains visible after board adoption.
    """
    import base64
    import hashlib
    import copy

    limit = max(1, min(100, int(limit)))
    with store.lock:
        t = copy.deepcopy(t)
        live = copy.deepcopy([m for m in store.state["messages"] if m.get("thread") == t["id"]])
        permissions = copy.deepcopy([p for p in store.state["permissions"] if p.get("thread") == t["id"]])
    records = {}
    starts: dict[str, str] = {}
    ccids = list(dict.fromkeys([*(t.get("oldCcids") or []), t.get("ccid")]))
    tid_prefix = str(t["id"])
    for folder in (config.DATA / "archive", config.STATE_FILE.with_name("archive-messages")):
        if not folder.exists():
            continue
        for path in sorted(folder.glob("*.json")):
            stem_match = re.match(r"^(ORCH|T\d+)[-.]", path.name)
            if stem_match and stem_match.group(1) != tid_prefix:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as ex:
                logging.getLogger(__name__).warning("Cannot read history archive %s: %s", path, ex)
                continue
            msgs = data if isinstance(data, list) else data.get("messages", []) if isinstance(data, dict) else None
            if not isinstance(msgs, list):
                logging.getLogger(__name__).warning("Invalid message list in history archive %s", path)
                continue
            relevant = []
            for m in msgs:
                if not isinstance(m, dict) or m.get("thread") != t["id"]:
                    continue
                if not isinstance(m.get("id"), str) or not m["id"]:
                    logging.getLogger(__name__).warning("Missing or invalid message id in history archive %s", path)
                    continue
                relevant.append(m)
            if (isinstance(data, dict) and data.get("thread") == t["id"]
                    and isinstance(data.get("ccid"), str) and data["ccid"]):
                cid = data["ccid"]
                ccids.append(cid)
                if relevant:
                    start = min(m.get("at", "") for m in relevant)
                    starts[cid] = min(starts.get(cid, start), start)
            for m in relevant:
                if not m.get("principal"):
                    m["principal"] = senders.legacy(m)
                records[str(m["id"])] = m
    for m in live:
        if m.get("thread") == t["id"]:
            records[str(m["id"])] = m
    current = [m.get("at", "") for m in live if m.get("thread") == t["id"]]
    if current and t.get("ccid"):
        start = min(current)
        starts[t["ccid"]] = min(starts.get(t["ccid"], start), start)
    board_start = min((m.get("at", "") for m in records.values()), default=None)
    for cid in dict.fromkeys(ccids):
        path = conversation_file(cid)
        if not path:
            continue
        with path.open(encoding="utf-8") as source:
            for line in source:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") not in ("user", "assistant") or e.get("isSidechain") or e.get("isMeta"):
                    continue
                at = (e.get("timestamp") or "")[:19] + "Z"
                c = (e.get("message") or {}).get("content")
                parts = [c] if isinstance(c, str) else [x.get("text", "") for x in (c or [])
                                                         if isinstance(x, dict) and x.get("type") == "text"]
                text = REMINDER.sub("", "\n".join(parts)).strip()
                if not text or text.startswith(("<command-", "<local-command", "[Request interrupted")):
                    continue
                # Board prompts frame the user's words and append a message id. The
                # answer is mirrored verbatim. Keep other conversation-only text.
                if board_start and at >= starts.get(cid, board_start):
                    mirrored = False
                    for m in records.values():
                        if str(m.get("id", "")).startswith("conversation:"):
                            continue
                        fields = ("text",) if e["type"] == "user" else ("answer", "reply")
                        if any(text == str(m.get(field) or "").strip() for field in fields):
                            mirrored = True
                            break
                        if e["type"] == "user" and m.get("text") and m["text"] in text and str(m["id"]) in text:
                            mirrored = True
                            break
                    if mirrored:
                        continue
                ident = "conversation:" + str(e.get("uuid") or hashlib.sha256(
                    (str(cid) + line).encode()).hexdigest())
                records[ident] = {"id": ident, "thread": t["id"], "at": at, "answeredAt": at,
                                  "principal": "unknown", "answerPrincipal": "agent:claude",
                                  "state": "answered", "summary": "",
                                  "text": text if e["type"] == "user" else "",
                                  "answer": text if e["type"] == "assistant" else ""}
    key = lambda m: (str(m.get("at", "")), str(m["id"]))
    boundary = None
    if before:
        try:
            boundary = tuple(json.loads(base64.urlsafe_b64decode(before.encode())))
            if len(boundary) != 2 or not all(isinstance(x, str) for x in boundary):
                raise ValueError("invalid history cursor")
        except Exception as ex:
            raise ValueError("invalid history cursor") from ex
    ordered = sorted((m for m in records.values() if m.get("state") != "deleted"
                      and (boundary is None or key(m) < boundary)), key=key, reverse=True)
    page = ordered[:limit]
    cursor = base64.urlsafe_b64encode(json.dumps(key(page[-1])).encode()).decode() if len(ordered) > limit else None
    return {"thread": t["id"], "messages": page, "permissions": permissions, "next": cursor}


def history(t, limit=40):
    """Compatibility for callers displaying conversation text."""
    return history_page(t, limit=limit)["messages"]


# the buttons of a thread an older board made held (proposed by an agent); new threads are never held
HELD_OPTIONS = [{"label": "start it", "text": "Board: start this thread.", "rec": True},
                {"label": "discard it", "text": "Board: discard this thread.", "rec": False}]


def _is_packaged_install_dir(path: pathlib.Path) -> bool:
    """True when ``path`` is inside Python site-packages/dist-packages or the installed package root."""
    candidates = [path]
    try:
        resolved = path.resolve()
        if resolved != path:
            candidates.append(resolved)
    except OSError:
        pass
    here_candidates = [config.HERE]
    try:
        here_resolved = config.HERE.resolve()
        if here_resolved != config.HERE:
            here_candidates.append(here_resolved)
    except OSError:
        pass
    for cand in candidates:
        lowered = {part.lower() for part in cand.parts}
        if "site-packages" in lowered or "dist-packages" in lowered:
            return True
        for here in here_candidates:
            try:
                if cand == here or cand.is_relative_to(here):
                    return True
            except ValueError:
                pass
    return False


def _packaged_default_dir() -> pathlib.Path:
    """Default working folder for packaged wheel installs: current working directory, else config.DATA."""
    try:
        cwd = pathlib.Path.cwd()
        if cwd.is_dir() and not config.is_unc(str(cwd)) and not _is_packaged_install_dir(cwd):
            return cwd
    except OSError:
        pass
    return config.DATA


def ensure_orch() -> bool:
    """A fresh board has no threads: the orchestrator's row (ORCH) is made at start, so the page has somewhere to send
    the first task. It runs in the board's own folder in a checkout, or the working folder when installed from a wheel
    (local or cloud per orch_where). Returns True when it was made."""
    return ensure_chat_row("ORCH", "orchestrator", "oversee the board's threads")


def ensure_chat_row(tid: str, title: str, goal: str) -> bool:
    """ORCH's row, or Super's (board/super_agent.py): the same engine, folder, driver and cloud placement, only the
    id, title and goal differ. Returns True when it was made."""
    with store.lock:
        if tid in store.state["threads"]:
            return False
    engine = agents.own_engine("orch")
    orch_dir = _packaged_default_dir() if config.IS_PACKAGED_INSTALL else config.HERE
    orch_t: dict[str, Any] = {
        "id": tid, "displayId": tid, "uuid": str(uuid.uuid4()), "title": title, "goal": goal, "where": str(orch_dir),
        "whereShort": orch_dir.name or str(orch_dir), "status": "need", "done": "", "left": "", "needs": "", "now": "",
        "options": [], "ccid": "", "cwd": str(orch_dir), "driver": "board", "driverNote": "", "run": "idle",
        "updated": store.now(), "mode": "default", "allowed": [], "engine": engine,
        "model": "", "effort": "",      # its effort: the setting "effort"."orch" (agents.default_effort); speed: agents.thread_speed
        "steering": True, "created": store.now(), "orchListed": agents.orch_engines(),
    }
    from . import cloud
    if cloud.orch_where() == "cloud":
        use_cloud, why = cloud.orch_place(orch_t)
        if use_cloud:
            orch_t["cloud"] = True
            orch_t["cloudProvider"] = engines.engine_of(orch_t)
        elif why:
            orch_t["localWhy"] = why
    with store.lock:
        if tid in store.state["threads"]:
            return False
        store.state["threads"][tid] = orch_t
    return True


def title_from(text: str, n: int = 60) -> str:
    """A short title from a message: its first non-empty line, cut at a word near n characters."""
    line = next((" ".join(x.split()) for x in str(text or "").splitlines() if x.strip()), "")
    if len(line) <= n:
        return line
    cut = line[:n].rsplit(" ", 1)[0] if " " in line[:n] else line[:n]
    return cut.rstrip(" ,.;:-") + "…"


def goal_from(text: str, n: int = 200) -> str:
    """A thread's goal from its first message: the message's words, shortened."""
    return textrules.short(text, n)


def _folder_key(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def is_worktree_folder(p: str) -> bool:
    """A folder inside a git worktree folder (".worktrees", or Claude Code's ".claude/worktrees")."""
    parts = [x.lower() for x in pathlib.PureWindowsPath(p).parts]
    return ".worktrees" in parts or any(a == ".claude" and b == "worktrees" for a, b in itertools.pairwise(parts))


def recent_folders(limit: int = 15) -> list[str]:
    """The folders threads worked in, the most recently updated first, each once, only those that still exist
    (no network paths, not the orchestrator's own, and no worktree: that one belongs to the thread that made it)."""
    with store.lock:
        ts = [t for k, t in store.state["threads"].items() if k != "ORCH" and t.get("cwd")
              and not is_worktree_folder(str(t["cwd"]))]
    ts.sort(key=lambda t: str(t.get("updated") or t.get("created") or ""), reverse=True)
    seen, out = set(), []
    for t in ts:
        cwd = str(t["cwd"])
        k = _folder_key(cwd)
        if k in seen or config.is_unc(cwd):
            continue
        seen.add(k)
        if pathlib.Path(cwd).is_dir():
            out.append(cwd)
            if len(out) >= limit:
                break
    return out


def configured_work_roots(*, existing_only: bool = True) -> list[str]:
    """Configured host work roots from board-settings.json (codex_dirs and optional work_roots), deduplicated,
    with existing directories ordered first and network/worktree paths excluded."""
    raw: list[Any] = list(config.codex_dirs())
    extra = config.setting("work_roots", [])
    if isinstance(extra, list):
        raw.extend(extra)
    seen: set[str] = set()
    existing: list[str] = []
    missing: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        candidate = item.strip()
        if not candidate or config.is_unc(candidate) or is_worktree_folder(candidate):
            continue
        key = _folder_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        if pathlib.Path(candidate).is_dir():
            existing.append(candidate)
        elif not existing_only:
            missing.append(candidate)
    return existing if existing_only else [*existing, *missing]


def _configured_default_folder() -> str:
    d = config.setting("default_folder", "")
    if isinstance(d, str) and d.strip() and not config.is_unc(d) and pathlib.Path(d.strip()).is_dir():
        return d.strip()
    return ""


def default_folder() -> str:
    """Where a new thread works when none is given: the most recent folder, else the board's default_folder setting,
    else the first existing configured work root, else the folder above the board (or the current working folder when
    installed from a wheel)."""
    recent = recent_folders(1)
    if recent:
        return recent[0]
    configured_default = _configured_default_folder()
    if configured_default:
        return configured_default
    roots = configured_work_roots(existing_only=True)
    if roots:
        return roots[0]
    if config.IS_PACKAGED_INSTALL:
        return str(_packaged_default_dir())
    return str(config.HERE.parent)


def allowed_browse_roots() -> list[pathlib.Path]:
    """Resolved existing host work roots permitted for scoped folder browsing (codex_dirs, work_roots, default_folder)."""
    candidates = configured_work_roots(existing_only=True)
    configured_default = _configured_default_folder()
    if configured_default:
        candidates.append(configured_default)
    seen: set[str] = set()
    roots: list[pathlib.Path] = []
    for raw in candidates:
        try:
            resolved = pathlib.Path(raw).resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        key = _folder_key(str(resolved))
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return roots


def _within_roots(path: pathlib.Path, roots: list[pathlib.Path]) -> bool:
    for root in roots:
        if path == root or path.is_relative_to(root):
            return True
    return False


_BROWSE_SKIP_DIRS = frozenset({".git", ".worktrees", ".claude", "node_modules", "__pycache__"})
_BROWSE_MAX_ENTRIES = 200


def browse_folder(raw_path: str) -> dict[str, Any]:
    """List immediate subdirectories of raw_path strictly within configured allowed host work roots.

    Raises PermissionError for traversal or paths outside configured work roots (never revealing outside existence),
    and ValueError for invalid, relative, UNC, or non-directory paths inside allowed roots.
    """
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\x00" in cleaned or config.is_unc(cleaned):
        raise ValueError("invalid browse path")
    roots = allowed_browse_roots()
    if not roots:
        raise PermissionError("no allowed work roots configured for folder browsing")
    raw_parts = pathlib.PureWindowsPath(cleaned).parts if "\\" in cleaned else pathlib.PurePosixPath(cleaned).parts
    if ".." in raw_parts:
        raise PermissionError("path traversal is not permitted")
    candidate = pathlib.Path(cleaned)
    if not candidate.is_absolute():
        raise ValueError("browse path must be an absolute path")
    try:
        lex_resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise ValueError("invalid browse path") from exc
    if not _within_roots(lex_resolved, roots):
        raise PermissionError("browse path is outside configured allowed work roots")
    try:
        target = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("browse path does not exist") from exc
    if not _within_roots(target, roots):
        raise PermissionError("browse path escapes configured allowed work roots")
    if not target.is_dir():
        raise ValueError("browse path is not a directory")

    entries: list[dict[str, str]] = []
    try:
        children = sorted(target.iterdir(), key=lambda p: p.name.casefold())
    except OSError as exc:
        raise ValueError(f"cannot list browse path: {type(exc).__name__}") from exc
    for child in children:
        if child.name in _BROWSE_SKIP_DIRS or child.name.startswith("."):
            continue
        try:
            resolved_child = child.resolve(strict=True)
        except OSError:
            continue
        if not resolved_child.is_dir() or not _within_roots(resolved_child, roots):
            continue
        entries.append({"name": child.name, "path": str(resolved_child)})
        if len(entries) >= _BROWSE_MAX_ENTRIES:
            break

    parent_path = target.parent
    parent_str = str(parent_path) if parent_path != target and _within_roots(parent_path, roots) else None
    return {
        "roots": [str(r) for r in roots],
        "browse": str(target),
        "parent": parent_str,
        "entries": entries,
    }


def folders_payload(*, browse: str | None = None, limit: int = 15) -> dict[str, Any]:
    """Folder discovery payload for GET /api/folders and board.folders.list.

    Combines recent thread folders with configured codex_dirs / work_roots (deduplicated, existing dirs first)
    so fresh VPS boards with zero prior threads still return selectable host work folders alongside default.
    """
    recent = recent_folders(limit=limit)
    configured = configured_work_roots(existing_only=True)
    default = default_folder()
    if configured:
        seen: set[str] = set()
        folders: list[str] = []
        extra_default = [_configured_default_folder()] if _configured_default_folder() else []
        for path in (*recent, *configured, *extra_default):
            key = _folder_key(path)
            if key in seen:
                continue
            seen.add(key)
            folders.append(path)
    else:
        folders = recent
    out: dict[str, Any] = {"folders": folders, "default": default}
    if browse is not None:
        out.update(browse_folder(browse))
    return out


def dispatch_folder(cwd: str) -> tuple[str, str]:
    """Resolve a proposed working folder before using it. Outside the lock."""
    from . import scratch

    try:
        path = pathlib.Path(cwd).resolve(strict=True)
        here, data = config.HERE.resolve(), config.DATA.resolve()
        if path != here and path != data:
            if path.is_relative_to(data):
                if scratch.is_managed_workspace(path, data):
                    return str(path), ""
            elif not path.is_relative_to(here):
                return str(path), ""
    except (OSError, RuntimeError, ValueError):
        return "", "could not resolve cwd to an existing folder"
    return "", "cwd is in the running Board checkout or its data folder. Choose a separate work folder, repo or scratch folder"


SIZES = ("tiny", "small", "medium", "large", "hierarchical")     # the orchestrator's triage sizes, smallest first
# tiny: a chore (a status text, a label, a one-line doc fix): Sonnet by default (Haiku when the brief names it), and the
# review gate treats it as small
LARGE_RE = re.compile(r"(?i)(##\s*task\s*\d|\btask\s+\d+\s+of\b|tasks\.md|parallel agents|one thread per task)")


def estimate_size(first: str) -> str:
    """A size for a thread the orchestrator never sized, from its first message: a task list or a plan is large, a few
    lines small, the rest medium."""
    text = first or ""
    if LARGE_RE.search(text):
        return "large"
    if len(text) < 700:
        return "small"
    return "medium" if len(text) < 4000 else "large"


DRAIN_FILE = "drain"      # in the data folder: the fleet tool puts it there, and this board takes no new threads (docs/fleet.md)


class Draining(ValueError):
    """The board has a drain marker: threads that run go on, no new thread starts."""


def draining() -> bool:
    return (config.DATA / DRAIN_FILE).exists()


def new_thread(title: str, goal: str, cwd: str, first: str | Callable[[str], str], where: str | None = None,
               msg_flags: dict[str, Any] | None = None, on_created: Callable[[str], None] | None = None,
               engine: str | None = None, model: str | None = None, start_when: list[dict[str, Any]] | None = None,
               start_by: str = "orchestrator", start_otherwise: str = "", eligible: Callable[[], bool] | None = None,
               admission: tuple[store.BoardStore, int] | None = None, cloud_launch: bool = False, effort: str = "",
               own_folder: bool = False, request: dict[str, Any] | None = None, **extra: Any) -> str:
    """An ordinary thread with a fresh conversation; its first run starts at once, also when the orchestrator made it.
    first may be a function of the new thread id; extra fields (e.g. kind="probe") go onto the thread.
    on_created(tid) runs under the lock BEFORE the first run starts (a parent must be waiting before its probe can finish).
    With start_when (conditions checked by startwhen.check) the thread waits to start: its first message is kept and
    nothing runs until the board sees the conditions hold (board/startwhen.py).
    effort: the brief's own reasoning effort ('' by default: the run takes the one its size gives, agents.thread_effort);
    a brief's ultracode comes in extra (ultracode=True).
    own_folder: the brief named no folder (cwd is ''): the thread gets its own scratch folder under the board's data
    folder, made here once its id is known, and removed when the thread is closed (board/scratch.py)."""
    if config.is_unc(cwd):
        raise ValueError("a thread's folder can't be a network path")
    if draining():
        raise Draining("this board is draining: it takes no new threads until the drain marker is removed")
    # the engine the caller chose (checked already, see agents.pick_engine), else the board's default
    engine = engine or agents.threads_engine()
    if not cloud_launch:
        # Yellow/Red: a new thread starts on the next engine of the owner's order while its own is near its limit
        from . import quota
        original = engine
        engine = quota.route(engine, "probe" if extra.get("kind") == "probe" else
                             "review" if extra.get("kind") == "review" else "work", remote=bool(extra.get("cloud")))
        if original != engine:
            model = ""
            if extra.get("cloud"):
                extra["cloudProvider"] = engine
    if model is None:
        model = ""                       # a Codex thread's model follows its size (config.codex_pick) until one is set
    # every thread carries its capability profile: the one asked for, else the default (board/capabilities.py)
    extra["capability_profile"] = capabilities.normalize_profile(extra.get("capability_profile")) \
        if extra.get("capability_profile") else capabilities.profile_of(extra)
    with store.lock:
        if eligible and not eligible():
            return ""
        nums = [int(k[1:]) for k in store.allocated_codes() if k[:1] == "T" and k[1:].isdigit()]
        width = 1 if os.getenv("BOARD_THREAD_CODES") == "compact" else 2
        tid = f"T{max(nums or [0]) + 1:0{width}d}"
        if own_folder:
            from . import scratch
            cwd = scratch.make(tid)
            extra["scratch"] = {"path": cwd, "kind": "scratch"}
        where = " ".join(str(where or cwd).split())
        store.state["threads"][tid] = {
            "id": tid, "title": title[:80], "goal": goal, "where": where, "whereShort": pathlib.Path(cwd).name,
            "status": "working", "done": "", "left": "", "needs": "", "now": "", "options": [], "ccid": "",
            "cwd": cwd, "driver": "board", "driverNote": "", "run": "idle", "updated": store.now(),
            "mode": "default", "allowed": [],
            # the chosen engine (the board's "agents" setting when none was chosen), steerable, fast tier
            "engine": engine, "model": model,
            "effort": effort, "steering": True,      # (no "tier": its speed is agents.thread_speed)
            "created": store.now(), **extra, "uuid": str(uuid.uuid4()), "displayId": tid,
        }
        if callable(first):
            first = first(tid)
        th = store.state["threads"][tid]
        received = time.time()
        th.update(request or {"requestedAt": received, "requestedBy": "board", "entryChannel": "board"},
                  receivedAt=received, outcome="open")
        if th.get("size") not in SIZES and th.get("kind") not in ("review", "probe"):
            # every work thread has a size: the orchestrator's triage size, else one estimated from its first
            # message, kept as estimated (the stats page counts them apart; the review gate reads only "size")
            th.pop("size", None)
            th["sizeEstimate"] = estimate_size(first)
        msg = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": first, "at": store.now(), "state": "queued",
               **{field: th[field] for field in ("requestedAt", "receivedAt", "requestedBy", "entryChannel",
                                                "dispatchedBy", "scheduledVia", "sourceMessageIds", "requestMessageId") if field in th},
               "lifecycleEpisode": th.get("episodeId") or tid,
               "principal": "board", **(msg_flags or {})}
        if start_when:
            msg["state"] = "pending"
            th["scheduledAt"] = msg["scheduledAt"] = received
            startwhen.put(store.state["threads"][tid], start_when, start_by, start_otherwise)
        else:
            th["enqueuedAt"] = msg["enqueuedAt"] = received
        store.state["messages"].append(msg)
        if th.get("kind") not in ("review", "probe"):
            from . import measurements
            measurements.emit("created", thread=tid, episodeId=tid)
        if on_created:
            on_created(tid)
        if admission:
            repository, seq = admission
            try:
                store.record_send(repository, seq, msg, {}, th, {"ok": True, "thread": tid, "uuid": th["uuid"], "displayId": tid})
            except OSError:
                store.state["messages"].remove(msg)
                del store.state["threads"][tid]
                raise
    if th.get("requestedBy") == "orchestrator" or th.get("dispatchedBy") == "orchestrator":
        store.log_decision({"thread": tid, "decision": "thread-created", "source": "orchestrator"})
    if start_when:
        store.log_decision({"thread": tid, "decision": "start-when-set", "source": start_by, "conditions": start_when,
                            "reason": "waits to start: " + startwhen.plain(store.state["threads"][tid]["startWhen"])})
        store.save_and_push()
        return tid
    runs.start_run(tid, msg)
    return tid
