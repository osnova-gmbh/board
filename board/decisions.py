"""The decision engine: exactly one decision for every finished run, checked against the hard rules and carried out."""
import re
import threading
import time
from typing import Any, cast
from . import brakes, buttons, config, decider, events, probes, reviews, status, store, textrules, threads, useronly
from .shapes import Thread, Message, Summary, Decision

# ---- The decision engine ----------------------------------------------------------------------------------------
# Every time a thread's run ends (not ORCH, not stopped or failed, nothing queued), decide_next makes exactly one
# decision: continue (with one precise instruction), review, ask-user, complete or pause. Brakes and fixed rules come
# first and cost nothing; otherwise a fresh, read-only Codex run decides within authority.md. The board carries the
# decision out, but never sends anything on the user-only list, and a user message always wins.

# ---- The orchestrator's decisions -------------------------------------------------------------------------------
# When a thread stops for a decision, a fresh, read-only decider (Codex) gets the question, the thread's context, its
# standing approvals and the user's authority file (authority.md). It approves, answers, starts a review, or passes the
# question to the user. The board carries the decision out, but refuses anything on the "always ask the user" list.

GENERIC = re.compile(r"(?i)^\W*(ok(ay)?|yes|go( on| ahead)?|proceed|continue|carry on|keep (going|working))\b[\s\S]{0,45}$")
WORDS = {"continue": "continue", "review": "review", "ask-user": "asks you", "complete": "complete", "pause": "paused",
         "spawn": "probe"}


_engine_busy: set[str] = set()      # threads with an engine run going (one at a time per thread)
_spawn_lock = threading.Lock()


def engine_prompt(tid: str, t: Thread, msg: Message, summ: Summary, msgs: list[Message], decs: list[dict[str, Any]]) -> str:
    """Everything the engine sees for one decision (pure: builds text only)."""
    authority = config.authority_text()
    approvals = t.get("approvals") or []
    others = "; ".join(f"{k}: {v.get('title', '')} ({v.get('status', '')})" for k, v in store.state["threads"].items() if k not in (tid, "ORCH"))
    past = "\n".join(f"- {d.get('at')}: {d.get('decision')}: {textrules.short(d.get('message') or d.get('ask_user') or '', 160)} "
                     f"(why: {textrules.short(d.get('reason'), 120)})"
                     for d in [d for d in decs if d.get("decision") not in ("superseded", "engine-retry", "engine-failed")][-6:])
    dones = "\n".join(f"- {textrules.short(textrules.parse_summary(m['answer']).get('done') or '(no DONE line)', 140)}"
                      for m in brakes.answered_runs(tid, msgs)[-5:])
    body = "\n".join(ln for ln in (msg.get("answer") or "").splitlines()
                     if not re.match(r"\s*[*-]*\s*OPTION:", ln, re.I))[-5000:]
    secs = store.ts(msg.get("answeredAt")) - store.ts(msg.get("startedAt")) if msg.get("startedAt") else 0
    cost = msg.get("cost")
    since = brakes.user_spoke_at(tid, msgs)
    streak = sum(1 for d in decs if d.get("decision") in ("continue", "approve", "answer") and (d.get("at") or "") >= since)
    must = (summ.get("must_fix") or "").strip()
    said = "\n".join(f"- {m.get('at')}: {textrules.short(m.get('text'), 300)}" for m in
                     [m for m in msgs if m["thread"] == tid and not m.get("by_orch") and not m.get("auto")
                      and not m.get("from_agent") and not m.get("review") and m.get("state") != "deleted"][-4:])
    return "\n".join([
        "You are the board's DECISION ENGINE for one thread. Its agent just finished a run and nothing is queued.",
        "Decide exactly ONE next step, with a real reason. You may run read-only checks in the thread's folder",
        "(git status, git log, git diff, test output files, the files the agent says it changed) to verify its claims.",
        "Change nothing, start nothing, push nothing.",
        "Choose one:",
        "- continue: the next step is clear and inside the authority. Write ONE precise instruction for this thread: the",
        "  concrete next step and how to check it. Never a generic 'keep going'. Keep the user's hard limits in it.",
        "- review: an independent review is due (security | quality | architecture | approach); say why.",
        "- ask-user: only the user may decide (the always-passed list, money, business choices), or the authority doesn't",
        "  cover it. One short question in plain words and 2-3 OPTION lines: one per real choice, including the",
        "  user-only ones (raise a limit, approve a push); never mention a choice without its button.",
        "  The agent's NEEDS YOU is a request, not a verdict: if what it asks is inside the authority (an optional extra,",
        "  a small default, cleaning up its own leftovers, rerunning its own check, a read-only fact), decide it yourself.",
        "  An optional extra is not a business or product choice.",
        "- complete: ONLY when every required part of the thread's ORIGINAL TASK (below, and any task document it names:",
        "  read it) is built and proven. Judge against that task, not the one-line goal and not the agent's GOAL REACHED.",
        "  Copied template code is not built work. If anything required is deferred by the agent, pending, unproven, not",
        "  rerun, only proven locally when the task asks for more, or waiting for a user answer not yet given, it is NOT",
        "  complete: choose continue when the agent can do it, else ask-user saying exactly what is missing and what the",
        "  user must do or give for it.",
        "  Not required, so they never stop complete: optional extras the task doesn't need, new work beyond the goal, and",
        "  items the user already put off (see the user's messages below). Say so in REASON with the words 'optional' or",
        "  'deferred by the user', and give each as an OPTION line: the board shows them next to 'Accept as done'.",
        "- pause: no real progress (the same DONE again, rising cost with nothing new, the same error again).",
        "- spawn: the next step needs evidence or an experiment before anyone can decide. The board starts ONE probe",
        "  thread (read-only; experiments only in its own labelled Docker sandbox) and sends its RESULT / EVIDENCE /",
        f"  CONFIDENCE back here. Folder: this thread's own folder ({t.get('cwd', '')}) or 'scratch'. Never other repositories.",
        f"  Limits the board enforces: 1 open probe per thread, {config.PROBES_AT_ONCE} on the board, {config.PROBES_PER_DAY} a day, "
        f"${config.PROBE_COST_CAP:.2f} each. Open probes now: {', '.join(probes.open_probes()) or 'none'}.",
        "", "AUTHORITY (the user's own rules):", authority, "",
        *events.event_prompt_lines(), "",
        f"THREAD {tid}: {t.get('title', '')}", f"Goal: {t.get('goal', '')}", f"Where: {t.get('where') or t.get('cwd', '')}",
        "ORIGINAL TASK (the thread's first message):\n" + (status.first_task(tid) or "(none recorded)"),
        f"Where it stands: {summ.get('done') or t.get('done') or ''}", f"LEFT: {summ.get('left') or ''}",
        f"NEEDS YOU: {t.get('asked') or summ.get('needs') or 'nothing'}", f"CHECKPOINT: {summ.get('checkpoint') or 'none'}",
        f"GOAL REACHED: {summ.get('goal_reached') or 'not said'}",
        (f"This run was an independent {msg['review']} review. VERDICT: {summ.get('verdict') or '?'}. MUST FIX: {must or 'nothing'}"
         if msg.get("review") else ""),
        f"Reviews the board's rules would offer now: {', '.join(reviews.review_kinds(tid, t, summ)) or 'none'}",
        "Standing approvals for this thread: " + ("; ".join(approvals) if approvals else "none")
        + " (they never cover push, merge, deploy, credentials, spending or live systems unless they name that exact action)",
        f"This run: cost {f'${cost:.2f}' if cost is not None else 'unknown'}, took {secs // 60} min. "
        f"Spent this hour (runs and engine): ${brakes.spend_last_hour(tid, msgs, time.time(), decs):.2f} of ${config.SPEND_CAP_PER_HOUR:.2f}.",
        f"Automatic continues since the user last wrote: {streak} of {config.CONTINUE_LIMIT}.",
        "DONE lines of the last answers (oldest first):\n" + (dones or "none"),
        "The user's own last messages to this thread (oldest first; what they put off stays put off):\n" + (said or "none"),
        "Git, read by the board (branch and last commits; no command of yours is needed for these):\n"
        + ((decider.git_facts(t["cwd"]) if t.get("cwd") else "") or "not a repository, or unreadable"),
        "Earlier decisions for this thread:\n" + (past or "none"),
        "The agent's last answer:\n" + body, "",
        f"Other threads (for NOTIFY): {others}", "",
        "Reply with ONLY these lines:",
        "DECISION: continue | review | ask-user | complete | pause | spawn",
        "REASON: <ONE short sentence, at most 25 words: the authority rule or the key evidence>",
        "MESSAGE: <for continue: the exact instruction for the thread, one paragraph: next step and how to check it>",
        "REVIEW: <for review: security | quality | architecture | approach>",
        "ASK USER: <for ask-user: one short question; for pause: one line, why it is stuck and what would unblock it>",
        "OPTION: <label> | <message>   (for ask-user and pause: 2-3 lines; for complete: 0-3, the optional extras or "
        "deferred items, each a button)",
        f"IMPORTANCE: <for ask-user, pause and complete: {' | '.join(events.event_settings()['levels'])}, by the importance rules; "
        "say which rule in REASON>",
        "SPAWN: <short title> | <folder or scratch> | <the question to answer> | <what counts as evidence>   (for spawn)",
        "NOTIFY: <other thread id> | <message>   (optional, only if another thread really needs to know)",
    ])


def decide_next(tid: str, msg: Message, summ: Summary) -> str | None:
    """The decision engine: exactly one decision for a finished run. Returns the decision kind (or None/'superseded',
    or 'engine-failed' when every engine attempt failed)."""
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or tid == "ORCH" or tid in _engine_busy or tid in store.procs:
            if t:
                t.pop("deciding", None)
            return None
        _engine_busy.add(tid)
        msgs = list(store.state["messages"])
    req_at = store.now()
    try:
        decs = store.recent_decisions(tid, n=400)
        must = (summ.get("must_fix") or "").strip() if msg.get("review") else ""
        must = "" if textrules.is_none(must) or re.match(r"(?i)^(nothing|none|-)\b", must) else must
        hit = brakes.brakes(tid, msgs, decs, time.time())
        info: dict[str, Any] = {}
        d: Decision
        source, fix = "engine", False
        stuck = "" if hit else brakes.stalled(tid, msgs)
        with store.lock:
            held = t.pop("heldAsk", None)   # a step the board held back for the user while the thread did the rest
        if held and brakes.user_spoke_at(tid, msgs) > (held.get("at") or ""):
            held = None                     # the user wrote since: their message decides, not the old question
        if hit:
            d, source = {"decision": hit[0], "reason": hit[1], "options": [], "notify": []}, "brake"
            if hit[0] == "pause":
                d["ask_user"] = hit[1] + ". Raise SPEND_CAP_PER_HOUR in server.py or wait, then continue."
        elif stuck:
            d, source = {"decision": "pause", "reason": stuck, "options": [], "notify": [],
                         "ask_user": stuck + ". A step back (approach review) or a new instruction would unblock it."}, "rule"
        elif held:
            # the allowed part is done: now ask the user the held step itself, with its button (B8)
            d, source = held_question(held, t), "rule"
        elif must:
            # authority rule 4: fixing review findings inside the goal is the orchestrator's call; no model run needed
            d, source, fix = {"decision": "continue", "reason": "authority rule 4: fixing review findings inside the goal",
                              "options": [], "notify": [],
                              "message": f"The independent {msg['review']} review found these must-fix items: {must} "
                                         f"Fix them now, re-run the checks that prove each fix, and report ({time.strftime('%H:%M')}). "
                                         "Anything in them that only the user may do (merge, push to the default, staging or production branch, "
                                         "deploy, credentials, live systems, "
                                         "spending) stays deferred: note it and do the rest."}, "rule", True
        else:
            d, info, failed, tries = decider.ask_engine(tid, msg, engine_prompt(tid, t, msg, summ, msgs, decs), t["cwd"], req_at)
            if failed and failed != "superseded":
                return engine_gave_up(tid, t, msg, failed, info, tries)
        return apply_decision(tid, t, msg, summ, d, req_at, source=source, info=info, fix=fix)
    except Exception as e:
        return engine_failed(tid, t, msg, e)
    finally:
        with store.lock:
            _engine_busy.discard(tid)
            t.pop("deciding", None)
        store.save_and_push()
        buttons.match_decision_buttons(tid)        # the decision's text and buttons are final now: match them


def engine_gave_up(tid: str, t: Thread, msg: Message, why: str, info: dict[str, Any], tries: int) -> str:
    """Every engine attempt failed: a board problem, not a question. The thread waits for the user with an honest
    NEEDS line and its buttons; ORCH gets no 'asks you' event."""
    if why == "usage limit":
        also = f"; the Claude fallback failed too ({info['fallback_error']})" if info.get("fallback_error") else ""
        line = (f"the decision engine hit the Codex usage limit (try again at {info.get('usage_limit') or 'unknown time'})"
                f"{also}; continue it yourself or wait")
    else:
        line = f"the decision engine failed {tries} time{'s' if tries != 1 else ''} ({why}); continue it yourself or wait"
    asked = t.get("asked") or ""
    needs = line + ("" if textrules.is_none(asked) else f" · the agent asked: {textrules.short(asked, 160)}")
    store.log_decision({"thread": tid, "decision": "engine-failed", "reason": line, "error": why, "attempts": tries,
                  "source": "error", "inputs": {"run": msg.get("id")}})
    with store.lock:
        if tid not in store.procs and not any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"]) \
                and status.show_need(tid, t, msg):
            t["needs"] = needs
            t["options"] = t.get("options") or status.fallback_options(t)
        t["lastDecision"] = {"kind": "engine-failed", "words": "engine failing", "short": textrules.short(line, 70), "reason": line,
                             "at": store.now(), "source": "error"}
    return "engine-failed"


def engine_failed(tid: str, t: Thread, msg: Message, e: Exception) -> str:
    """The engine itself broke: the run still gets exactly one logged decision (ask-user), and the thread its buttons.
    The traceback goes to data/logs/engine-errors.log (the board's own console is usually hidden)."""
    import traceback
    with open(config.LOGS / "engine-errors.log", "a", encoding="utf-8") as f:
        f.write(f"{store.now()} {tid} run {msg.get('id')}\n{traceback.format_exc()}\n")
    reason = f"the board kept this for you: the decision engine failed ({type(e).__name__}: {textrules.short(str(e), 120)})"
    if not any(d.get("inputs", {}).get("run") == msg.get("id") and d.get("decision") in brakes.ENGINE_KINDS
               for d in store.recent_decisions(tid, n=5)):          # apply_decision may have logged before it broke
        store.log_decision({"thread": tid, "decision": "ask-user", "reason": reason, "source": "error",
                      "inputs": {"run": msg.get("id")}, "importance": events.event_level("ask-user", "")})
    with store.lock:
        if tid not in store.procs and not any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"]) \
                and status.show_need(tid, t, msg):
            t["needs"] = t.get("asked") or "the decision engine failed: pick the next step"
            t["options"] = t.get("options") or status.fallback_options(t)
        t["lastDecision"] = {"kind": "ask-user", "words": "asks you", "short": textrules.short(t.get("needs"), 70), "reason": reason,
                             "at": store.now(), "source": "error"}
    try:
        events.record_event(tid, "ask-user", reason, events.event_level("ask-user", ""))
    except Exception:
        pass
    return "ask-user"


def split_user_only(message: str) -> tuple[str, str]:
    """A continue message the user-only filter blocks, split into (the part the thread may do, the held-back step).
    The allowed part is '' when nothing concrete is left once the blocked sentences are out, or when it still trips
    the filter as a whole."""
    parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", message or "") if s.strip()]
    blocked = [s for s in parts if useronly.affirms_user_only(s)] or [message.strip()]
    allowed = " ".join(s for s in parts if s not in blocked)
    if len(allowed) < 20 or GENERIC.match(allowed) or useronly.affirms_user_only(allowed):
        allowed = ""
    return allowed, " ".join(blocked)


def held_question(held: dict[str, Any], t: Thread) -> Decision:
    """The step the board held back, asked as one precise question with its own button (never "a decision")."""
    step = " ".join((held.get("q") or "").split())
    stamp = time.strftime("%H:%M")
    own = [dict(o, rec=False) for o in (t.get("options") or []) if o.get("label") and o.get("text")
           and not o.get("review")][:1]
    return cast(Decision, {
        "decision": "ask-user", "notify": [],
        "reason": "the board held this step back: only you may approve it" + (f" ({textrules.short(held.get('why'), 120)})"
                                                                              if held.get("why") else ""),
        "ask_user": f"The orchestrator's next step needs your yes: {textrules.short(step, 200)} Go ahead?",
        "options": [{"label": "yes, go ahead", "text": f"Yes, go ahead ({stamp}): {step}"},
                    {"label": "not now", "text": f"Not now ({stamp}): leave this step for later and don't do it: {step}"},
                    *own]})


def apply_decision(tid: str, t: Thread, msg: Message, summ: Summary, d: Decision, req_at: str, source: str = "engine",
                   info: dict[str, Any] | None = None, fix: bool = False) -> str:
    """Check one decision against the hard rules, log it, and carry it out."""
    info = info or {}
    stamp = time.strftime("%H:%M")
    if decider.superseded_by_user(tid, msg, req_at):
        with store.lock:
            if tid not in store.procs and not any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"]) \
                    and status.show_need(tid, t, msg):
                t["needs"] = t.get("asked") or ""
        store.log_decision({"thread": tid, "decision": "superseded", "reason": "the user or another run acted first",
                      "proposed": brakes.norm_kind(d.get("decision")), "source": source})
        return "superseded"
    kind = brakes.norm_kind(d.get("decision"))
    proposed = kind                       # what the engine said; if the board changes it, the reply was rejected
    reason = (d.get("reason") or "").strip()
    message = (d.get("message") or "").strip()
    rv_words = (d.get("review") or "").strip().lower().split()
    rv = rv_words[0].strip(".,") if rv_words else ""
    if not kind:
        kind, reason = "ask-user", (reason + " · " if reason else "") + "the engine gave no valid decision"
    # every decision needs a real reason (an authority rule or evidence); one without is not carried out
    if textrules.is_none(reason) or len(reason.strip(" .·")) < 4 or re.fullmatch(r"\s*(<[^>]*>|n/?a|\?+|\.+|ok|yes|no|fine|because)\s*\.?", reason, re.I):
        kind, reason = "ask-user", "the board kept this for you: the engine gave no reason for its decision"
    if kind == "continue":
        if not message or GENERIC.match(message):
            kind, reason = "ask-user", reason + " · the board kept this for you: the engine gave no concrete next step"
        elif useronly.affirms_user_only(message):
            # B8: send the thread the part it may do; the step only the user may approve becomes a precise question
            allowed, blocked = split_user_only(message)
            held = {"q": blocked, "at": store.now(), "why": reason}
            if allowed:
                message = allowed + (" Do only this, then stop and report: the board asks the user about the step "
                                     "it held back.")
                reason += " · the board held one step back for you and will ask you about it"
                with store.lock:
                    t["heldAsk"] = held
            else:
                kind, reason = "ask-user", reason + " · the board kept this for you: it touches something only you may approve"
                hq = held_question(held, t)
                d["ask_user"], d["options"] = hq["ask_user"], hq["options"]
            d["blocked"] = blocked
    if kind == "review" and rv not in reviews.REVIEWS:
        kind, reason = "ask-user", reason + f" · the board kept this for you: unknown review kind '{rv}'"
    # optional extras and items the user put off never reopen a finished thread (B2, B9, B13): the checks below look
    # only at required items, and an engine that names what's left as optional or deferred has already judged them
    # a waived "complete" only offers "accept as done": the thread stays in "needs you" until the user closes it
    waived = kind == "complete" and source == "engine" and bool(textrules.WAIVES_OPEN.search(reason))
    own = textrules.self_says_open(msg.get("answer") or "") if kind == "complete" and not waived else ""
    if own:
        # backstop 0: the answer's own GOAL REACHED / NEEDS YOU lines say it isn't finished or ask the user (T16, 4 Dec)
        kind, reason = "ask-user", reason + " · the board kept this for you: its own summary lines say it still needs you"
        d["ask_user"] = textrules.short(own, 240)
    left = (summ.get("left") or "").strip()
    if kind == "complete" and not waived and not textrules.is_none(left) and textrules.UNPROVEN.search(textrules.blocking_part(left)) \
            and not re.match(r"(?i)^\s*(no|nothing|none)\b", left):          # "No remaining work" says the opposite
        # backstop: a thread whose own LEFT line still lists required work is not complete, whatever the engine said
        kind, reason = "ask-user", reason + " · the board kept this for you: its LEFT line still lists unfinished work"
        d["ask_user"] = d.get("ask_user") or f"Not finished yet: {textrules.short(left, 200)} What should happen with that?"
    still_open = textrules.open_in_prose(textrules.blocking_part((msg.get("answer") or "") + "\n" + (msg.get("summary") or ""))) \
        if kind == "complete" and not waived else ""
    if still_open:
        # backstop 2: the answer's own text still lists open work or asks the user, whatever its summary lines say
        kind, reason = "ask-user", reason + " · the board kept this for you: its answer still lists something open or asks you"
        d["ask_user"] = textrules.short(still_open, 240)
    probe, sp = "", d.get("spawn")
    if kind == "spawn":
        with _spawn_lock:                       # check and create in one step: two parents can't both take the last slot
            folder, why = probes.spawn_check(tid, t, sp)
            if folder and sp:
                try:
                    probe = probes.start_probe(tid, t, sp, folder, reason)
                except Exception as e:
                    why = f"it could not be started ({type(e).__name__})"
        if not probe:
            kind, reason = "ask-user", reason + f" · the board kept this for you: no probe ({why})"
    ask = (d.get("ask_user") or "").strip()
    headline = {"continue": message, "review": f"{rv} review", "complete": reason, "spawn": f"{probe}: {sp['question'] if sp else ''}",
                "pause": ask or reason, "ask-user": ask or t.get("asked") or reason}[kind]
    entry = {"thread": tid, "decision": kind, "reason": reason, "message": message if kind == "continue" else "",
             "review": rv if kind == "review" else "", "ask_user": ask if kind in ("ask-user", "pause") else "",
             "asked": t.get("asked", ""), "source": source, "cost_usd": info.get("cost_usd"), "usage": info.get("usage"),
             "cost_dup": bool(info.get("cost_logged")),     # already counted in its engine-fallback entry
             "engine_secs": info.get("secs"),
             "inputs": {"run": msg.get("id"), "review": msg.get("review", ""), "done": textrules.short(summ.get("done"), 120),
                        "left": textrules.short(summ.get("left"), 120), "needs": textrules.short(t.get("asked") or summ.get("needs"), 120),
                        "checkpoint": summ.get("checkpoint", ""), "goal_reached": summ.get("goal_reached", ""),
                        "run_cost": msg.get("cost")}}
    if fix:
        entry["fix"] = True
    if probe:
        entry["probe"], entry["spawn"] = probe, sp
    level = events.event_level(kind, d.get("importance"), source, reason) if kind in events.EVENT_WORDS else ""
    if level:
        entry["importance"] = level
    if source == "brake":
        entry["brake"] = True
    if d.get("blocked"):
        entry["blocked"] = d["blocked"]       # B8: the step the user-only filter held back, kept for the record
        entry["proposed_message"] = (d.get("message") or "").strip()
    if waived:
        entry["waived"] = True
    store.log_decision(entry)
    with store.lock:
        t["lastDecision"] = {"kind": kind, "words": WORDS[kind], "short": textrules.short(headline, 70), "reason": reason,
                             "at": store.now(), "source": source}
        if waived:
            t["lastDecision"]["waived"] = True   # the summary check later takes the same judgment
        t.pop("escalated", None)
    if kind == "continue":
        with store.lock:
            t["needs"] = ""
        threads.enqueue(tid, "Orchestrator: " + message, by_orch=True, orch_kind="continue", orch_reason=reason)
    elif kind == "review":
        with store.lock:
            t["needs"] = ""
        threads.enqueue(tid, f"Independent {rv} review ({stamp})", review=rv, by_orch=True, orch_kind="review", orch_reason=reason)
    elif kind == "spawn":
        store.save_and_push()                        # the probe runs; the parent waits for its result and gets nothing else
    else:
        with store.lock:
            opts: list[dict[str, Any]] = [dict(o, rec=False) for o in d.get("options", [])[:3] if o.get("label") and o.get("text")]
            if kind == "pause":
                t["needs"] = "paused: " + (ask or reason)
                opts = opts or [dict(reviews.review_option("approach"), rec=False),
                                {"label": "continue anyway", "rec": False,
                                 "text": f"Continue ({stamp}). The board paused you: {textrules.short(reason, 120)}. First say in one line what you will do differently."}]
            elif kind == "complete":
                t["complete"] = True
                # T15: the goal is met; extras (optional work, deferred items, new work) are buttons next to it
                t["needs"] = "the goal looks reached: accept as done" + (", or pick an extra below" if opts else "")
                # the agent's own next steps stay (the user, 3 Dec), plus a quality review unless one just ran
                kept = [dict(o, rec=False) for o in (t.get("options") or []) if o.get("review") != "quality"]
                opts = opts or (kept + ([dict(reviews.review_option("quality"), rec=False)] if msg.get("review") != "quality" else []))
            else:
                # never the bare words "a decision": say what the orchestrator stopped on (B8)
                t["needs"] = ask or t.get("asked") or f"the orchestrator stopped here: {textrules.short(reason, 200)}"
                # a standing approval can't unlock the user-only list, so it is only offered for other questions
                if not textrules.is_none(t.get("asked")) and source != "brake" and not useronly.USER_ONLY.search(t["needs"] + " " + t.get("asked", "")):
                    opts = [*opts, {"label": "allow for this thread", "rec": False, "text": f"Allowed for this thread from now on: {t['needs']}"}]
                t["escalated"] = {"reason": reason, "at": store.now()}
            if not [o for o in opts if o.get("label") != "allow for this thread"] and kind != "complete":
                opts = [dict(o) for o in status.fallback_options(t, stamp)] + opts
            if opts:
                opts[0]["rec"] = True
            t["options"] = opts if kind == "complete" else opts[:4]
            status.show_need(tid, t, msg)
            # a "complete" decision never moves the thread to done by itself: it waits in "needs you" with "accept as
            # done" first, and only the user's click closes it (reported on 4 Dec: threads kept being moved to done)
        store.save_and_push()
        events.record_event(tid, kind, headline, level)   # ask-user / pause / complete: how soon ORCH hears depends on importance
    # NOTIFY lines only travel with a reply the board accepted as given: a rejected reply sends nothing to anyone
    rejected = kind != proposed
    if rejected and d.get("notify"):
        store.log_decision({"thread": tid, "decision": "notify-blocked", "count": len(d["notify"]),
                      "reason": f"the reply was rejected ({proposed or 'no valid decision'} → {kind})"})
    for target, text in ([] if rejected else d.get("notify") or []):
        tt = store.state["threads"].get(target)
        if tt and target not in (tid, "ORCH") and tt.get("driver") == "board" and not useronly.affirms_user_only(text):
            store.log_decision({"thread": target, "decision": "notify", "from": tid, "message": text})
            threads.enqueue(target, f"Orchestrator (from {tid}): {text}", by_orch=True, orch_kind="notify")
    return kind
