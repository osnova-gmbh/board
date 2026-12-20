"""Routine "needs you" endings are settled by the decision engine or the orchestrator, never left for the user.

Every thread the page shows under "needs you" (status.board_tab == "need") gets a class here, and the code path that
put it there (PATHS). A class in ROUTINE is settled by a watch (sweep, every round of orch.events_loop) in the
decider's own name: "decision engine" (orders.ENGINE, principal decision-engine) or "orchestrator", never "you".

Settled by the decider:
- continue after a stop the user did not make, an outage or a parked report ("continue" class family);
- engine switch when every engine of the order failed or a hand-over was left unresolved;
- accept as done when the goal is verifiably reached (a verified merged pull request, or tests green and reported:
  decisions.auto_accept_guard_violation), else one "verify" instruction back to the thread;
- verify when the thread asks nothing (empty needs text) or only asks a routine question (allow / continue / verify);
- permission cards that only read, or that write inside the thread's own folder or push its own branch;
- the review limit (accept when verified, else one more fix round: reviewgate.decide_limit);
- stale Codex cloud requests are retired (cloudturns.abandon in the decision engine's name).

Kept for the owner, with one question: merges to main or production, deploys, spending, new credentials or
permission grants outside the policy, deleting data, anything outward-facing (OWNER_CLASSES on cards, OWNER_WORDS
in the needs text), a hold the user put on, and questions that are not routine.

Each thread is settled at most MAX_SETTLES times within SETTLE_WINDOW_S; past that it stays with the user, whose
needs line then says why (no loop of automatic continues). The board setting "settle_routine" (default true)
turns the watch off.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from . import config, holds, orders, permissions, policy, status, store, textrules

DECIDER = "decision engine"
ORCHESTRATOR = "orchestrator"
USER = "user"

MAX_SETTLES = 3                    # automatic settles per thread within the window
SETTLE_WINDOW_S = 24 * 3600
STALE_CLOUD_S = 2 * 3600           # a cloud request unresolved this long (watcher gone) is retired
CHAIN_COOLDOWN_S = 30 * 60         # every engine failed: the engine switch waits this long after the last failure
GRACE_S = 10 * 60                  # a rest or outage wait that ran out: the board's own resume goes first
MARK = "settled"

# Card classes that only the owner decides (policy.CLASSES ids): main/production, deploys, money, keys and grants,
# deleting data, anything outward-facing, direction.
OWNER_CLASSES = frozenset({
    "push-default", "merge-pr", "new-repo", "rewrite-history", "skip-checks",
    "deploy-test", "production", "production-read", "publish",
    "provision", "remote-server", "spend-small", "spend-big",
    "external-ai", "external-send",
    "create-credentials", "change-credentials", "use-credentials", "machine-setup", "install-software",
    "real-people", "delete-data",
    "product-choice", "goal-change", "only-you", "thread-settings",
})
# Card classes a step inside the thread's own folder or branch may carry.
IN_FOLDER_CLASSES = frozenset({"local-work", "sandbox", "own-cleanup", "technical-choice", "dependencies",
                               "optional-extra", "review", "flagged-step", "push-feature"})
READ_TOOLS = frozenset({"Read", "NotebookRead", "Glob", "Grep", "LS"})

OWNER_WORDS = re.compile(
    r"(?i)\b(?:merg\w*|push\w*|promot\w*)\b[^.?!\n]{0,40}\b(?:main|master|production|prod)\b"
    r"|\bdeploy\w*|\bproduction\b|\bgo[- ]live\b|\brelease\s+(?:it|to|v?\d)"
    r"|\bspend\w*|\bpay(?:s|ing|ment)?\b|\bbilling\b|\bpurchas\w*|\bbuy\b|\bsubscri(?:be|ption)\b|\binvoice"
    r"|\bcredential|\bapi[- ]?keys?\b|\bsecrets?\b|\bpasswords?\b|\bnew\s+(?:token|key|account)s?\b"
    r"|\bgrant\w*\b[^.?!\n]{0,30}\b(?:access|permission|rights?)\b|\bpermission\s+grant"
    r"|\bdelet\w+\b[^.?!\n]{0,30}\b(?:data|database|records?|users?|tables?|bucket|backups?)\b|\bdrop\s+(?:table|database)\b"
    r"|\bwipe\b|\bpurge\b"
    r"|\bpublish\w*|\bannounc\w*|\bemail\w*|\bnewsletter|\btweet|\bpost\s+(?:it\s+)?(?:on|to)\b|\bcustomers?\b"
    r"|\bsend\b[^.?!\n]{0,30}\b(?:to|message)\b")
ROUTINE_WORDS = re.compile(
    r"(?i)\b(?:allow|continue|go\s+on|go\s+ahead|proceed|retry|try\s+again|restart|resume|verify|re-?check|"
    r"accept(?:ed)?\s+as\s+done|move\s+it\s+to\s+done|run\s+(?:it\s+)?again|another\s+engine|switch\s+(?:the\s+)?engine|"
    r"start\s+it\s+with\s+a\s+button)\b")

# class -> (who settles it, the code path that sent it to the user before this module)
PATHS: dict[str, tuple[str, str]] = {
    "permission-read": (DECIDER, "board/web.py /api/cards/answer: only ORCH's run answers, and "
                                 "permissions.orchestrator_may_answer keeps every non-policy card: 'this card stays the user's'"),
    "permission-own-folder": (DECIDER, "board/web.py /api/cards/answer + permissions.orchestrator_may_answer: "
                                       "'this card stays the user's'"),
    "permission-policy": (ORCHESTRATOR, "board/web.py /api/cards/answer: allowed for ORCH, but nothing calls it unless "
                                        "ORCH's run happens to look at the card"),
    "permission-owner": (USER, "permissions.orchestrator_may_answer: the policy keeps the step for the user"),
    "accept-done": (DECIDER, "decisions.mark_complete_if_ready: auto_accept_delay_seconds() is None by default, "
                             "so the close waits for the page-only POST /api/accept-done"),
    "cloud-request": (DECIDER, "cloudturns.abandon: page or verified relay only (POST /api/threads/cloud-request/abandon)"),
    "engine-switch": (DECIDER, "continuity.exhaust: chainExhausted, 'Retry it, or move it to done?'; nothing continues "
                               "it by itself"),
    "handoff": (DECIDER, "parked.HANDOFF_ASK: 'The orchestrator left this handoff unresolved'"),
    "continue-stopped": (DECIDER, "runs.py: a stopped message is answered 'stopped by you.' even when the board, a "
                                  "restart or the orchestrator stopped it, and nothing continues it"),
    "continue-outage": (DECIDER, "status.is_outside_limit: an outage limit with no engine left lands in need"),
    "continue-brake": (DECIDER, "status.is_continue_brake: the continue-streak brake lands in need"),
    "continue-parked": (DECIDER, "status.park: 'Not finished: … Start it with a button, or move it to done'"),
    "review-limit": (ORCHESTRATOR, "reviewgate review limit without a hand-over: stops.py names the orchestrator, but "
                                   "status.board_tab sends it to need and only POST /api/threads/review-limit clears it"),
    "verify-empty": (DECIDER, "status.board_tab: nothing running, nothing asked (empty needs text) falls through to need"),
    "verify-routine": (DECIDER, "status.asks_user: a routine needs line (allow / continue / verify) blocks the board's "
                                "own message in threads.enqueue ('ask-kept')"),
    "owner": (USER, "needs text names a step only the owner decides"),
    "start-blocked": (USER, "startWhen blocked: the start condition can never hold"),
    "question": (USER, "a question of the agent's that is not routine"),
    "settle-limit": (USER, f"settled {MAX_SETTLES} times within {SETTLE_WINDOW_S // 3600} h: left for the user"),
}
ROUTINE = frozenset(k for k, (who, _) in PATHS.items() if who != USER)


def enabled() -> bool:
    return bool(config.setting("settle_routine", True))


# ---- classification (pure: no lock taken, no I/O) -------------------------------------------------------------------

def _classes(card: dict[str, Any]) -> list[str]:
    return [str(c) for c in ((card.get("policy") or {}).get("classes") or [])]


def card_class(t: dict[str, Any], card: dict[str, Any], *, may_orch: bool | None = None) -> str:
    """Which permission class a waiting card is. may_orch: permissions.orchestrator_may_answer's verdict when the
    caller already has it (it may run git); None to work it out from the policy tiers only."""
    classes = _classes(card)
    if any(c in OWNER_CLASSES for c in classes):
        # the one owner class a card may carry by mistake: reading out keys, when it only reads files of the folder
        # (permissions.false_alarm checks git; settle_card passes its verdict as may_orch)
        if classes != ["change-credentials"] or may_orch is False:
            return "permission-owner"
    cwd = str(t.get("cwd") or "")
    tool = card.get("tool")
    raw = card.get("input")
    inp: dict[str, Any] = raw if isinstance(raw, dict) else {}
    if not cwd:
        return "permission-owner"

    def inside(p: Any) -> bool:
        return isinstance(p, str) and bool(p.strip()) and policy.inside_folder(p, cwd) and not policy.file_names_keys(p)

    if tool in READ_TOOLS:
        paths = [inp.get(k) for k in ("file_path", "notebook_path", "path") if inp.get(k)]
        if all(inside(p) for p in paths):           # no path: Glob/Grep from the thread's own folder
            return "permission-read"
    reads = permissions.read_paths(tool, inp)
    if reads and all(inside(p) for p in reads):
        return "permission-read"
    if tool in policy.FILE_TOOLS:
        if inside(inp.get(policy.FILE_TOOLS[str(tool)])) and set(classes) <= IN_FOLDER_CLASSES:
            return "permission-own-folder"
        return "permission-owner"
    if tool in ("Bash", "PowerShell") and isinstance(inp.get("command"), str):
        if classes and set(classes) <= IN_FOLDER_CLASSES and not policy.outside_io(inp["command"], cwd):
            return "permission-own-folder"
    if may_orch or (may_orch is None and classes == ["change-credentials"] and reads
                    and all(policy.inside_folder(p, cwd) for p in reads)):
        return "permission-policy"            # (settle_card asks permissions.false_alarm, which reads git)
    if classes and all(policy.tier(c) in (policy.T, policy.O) for c in classes):
        return "permission-policy"
    return "permission-owner"


def _last_msg(tid: str, messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((m for m in reversed(messages) if m.get("thread") == tid and m.get("state") != "deleted"
                 and not m.get("review") and not m.get("compact")), None)


def _age(at: Any, now_s: float) -> float:
    ts = store.ts(at)
    return now_s - ts if ts else 0.0


def recent_settles(t: dict[str, Any], now_s: float) -> int:
    raw = t.get(MARK)
    mark: dict[str, Any] = raw if isinstance(raw, dict) else {}
    return sum(1 for at in (mark.get("times") or []) if _age(at, now_s) < SETTLE_WINDOW_S)


def classify(tid: str, t: dict[str, Any], messages: list[dict[str, Any]], perms: list[dict[str, Any]],
             now_s: float | None = None, *, tab: str | None = None) -> str:
    """The class of a thread the page shows under "needs you" ('' for any other thread). Pure: reads only what it is
    given (callers pass store.state under the lock, or a read-only copy of board.db)."""
    now_s = time.time() if now_s is None else now_s
    if tid == "ORCH" or t.get("kind") in ("review", "probe"):
        return ""
    if (tab or status.board_tab(t, messages, perms, now_s)) != "need":
        return ""
    cards = [p for p in perms if p.get("thread") == tid and p.get("state") == "waiting"]
    if cards:
        kinds = {card_class(t, c) for c in cards}
        if "permission-owner" in kinds:
            return "permission-owner"
        return sorted(kinds)[0]
    routine = _routine_class(tid, t, messages, now_s)
    if routine and recent_settles(t, now_s) >= MAX_SETTLES:
        return "settle-limit"
    return routine or _user_class(t)


def _user_class(t: dict[str, Any]) -> str:
    if (t.get("startWhen") or {}).get("blocked"):
        return "start-blocked"
    if OWNER_WORDS.search(str(t.get("needs") or "")):
        return "owner"
    return "question"


def _routine_class(tid: str, t: dict[str, Any], messages: list[dict[str, Any]], now_s: float) -> str:
    needs = str(t.get("needs") or "")
    if status.cloud_blocked(t):
        return "cloud-request" if _age(t.get("updated"), now_s) >= STALE_CLOUD_S else ""
    if (t.get("startWhen") or {}).get("blocked"):
        return ""
    if OWNER_WORDS.search(needs) and not t.get("complete"):
        return ""
    if t.get("complete"):
        return "accept-done"
    if isinstance(t.get("chainExhausted"), dict):
        return "engine-switch"
    if needs.startswith("The orchestrator left this handoff unresolved"):
        return "handoff"
    if isinstance(t.get("limit"), dict):
        if status.is_continue_brake(t):
            return "continue-brake"
        if status.is_outside_limit(t):
            return "continue-outage"
    if isinstance(t.get("reviewLimit"), dict) and not t.get("handoff"):
        return "review-limit"
    if isinstance(t.get("parked"), dict) or needs.startswith("Not finished:"):
        return "continue-parked"
    last = _last_msg(tid, messages)
    if last and last.get("state") == "stopped" and not holds.hold_of(t) and not last.get("remoteAbandoned"):
        return "continue-stopped"
    if textrules.is_none(needs):
        return "verify-empty"
    if routine_ask(needs):
        return "verify-routine"
    return ""


def routine_ask(needs: str) -> bool:
    """The needs line only asks a routine step: it names one (allow, continue, verify, …) and every question in it
    names one too."""
    if not ROUTINE_WORDS.search(needs) or OWNER_WORDS.search(needs):
        return False
    questions = re.findall(r"[^.?!\n]*\?", needs)
    return all(ROUTINE_WORDS.search(q) for q in questions)


# ---- what the decider does ------------------------------------------------------------------------------------------

CONTINUE_TEXT = ("Continue where this thread stopped ({why}). Check what is already done, finish what is left, verify "
                 "it works (run the tests), and report with LEFT and GOAL REACHED.")
VERIFY_TEXT = ("Verify where this thread stands ({why}): run the tests and the checks that prove the goal, finish what "
               "is left if anything, and report the commands and their results with LEFT and GOAL REACHED.")


def _note(tid: str, t: dict[str, Any], cls: str, did: str, by: str, now: str) -> None:
    """Under the lock: the settle is marked on the thread (bounded by MAX_SETTLES) and logged."""
    raw = t.get(MARK)
    mark: dict[str, Any] = raw if isinstance(raw, dict) else {}
    times = [at for at in (mark.get("times") or []) if _age(at, time.time()) < SETTLE_WINDOW_S] + [now]
    t[MARK] = {"at": now, "class": cls, "did": did, "by": by, "times": times[-MAX_SETTLES:]}
    t["lastDecision"] = {"kind": "settle", "words": "decided", "short": textrules.short(did, 70),
                         "reason": f"routine ({cls}): {did}", "at": now, "source": by}


def _log(tid: str, cls: str, did: str, by: str, **extra: Any) -> None:
    store.log_decision({"thread": tid, "decision": "settled", "class": cls, "source": by, "by": by, "did": did,
                        "path": PATHS[cls][1], **extra})


def _send(tid: str, cls: str, text: str, by: str, did: str) -> bool:
    """One instruction to the thread in the decider's name (threads.enqueue keeps its user-only backstops)."""
    from . import threads
    now = store.now()
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or t.get("status") == "done" or tid in store.procs or t.get("run") == "running" or holds.hold_of(t):
            return False
        t["needs"] = ""
        t.pop("parked", None)
        t["status"] = "working"
        _note(tid, t, cls, did, by, now)
    flags: dict[str, Any] = {"by_orch": True, "orch_kind": "continue", "settled": cls}
    if by == ORCHESTRATOR:
        flags["decider"] = "orchestrator"
    else:
        flags["decider"] = orders.ENGINE
    msg = threads.enqueue(tid, text, **flags)
    if msg is None:
        with store.lock:
            t = store.state["threads"].get(tid)
            if t and t.get("status") == "working" and tid not in store.procs:
                t["status"] = "need"
        store.save_and_push()
        return False
    _log(tid, cls, did, by, message=msg.get("id"))
    return True


def _why(t: dict[str, Any], fallback: str) -> str:
    return textrules.short(" ".join(str(t.get("needs") or "").split()), 160).rstrip(" .?") or fallback


def settle_card(tid: str, card_id: str) -> str:
    """Allow one waiting card in the decision engine's name when it only reads, writes inside the thread's own folder
    or branch, or the policy gives it to the agent or the orchestrator. '' when done, else why not."""
    with store.lock:
        t = store.state["threads"].get(tid)
        card = next((p for p in store.state["permissions"] if p.get("id") == card_id and p.get("thread") == tid), None)
        if not t or not card or card.get("state") != "waiting":
            return "no waiting card"
        t_copy, card_copy = json.loads(json.dumps(t)), json.loads(json.dumps(card))
    may, why = permissions.orchestrator_may_answer(t_copy, card_copy)      # (may run git: outside the lock)
    cls = card_class(t_copy, card_copy, may_orch=may)
    if cls == "permission-owner":
        return "the card stays the owner's"
    by = ORCHESTRATOR if cls == "permission-policy" else DECIDER
    reason = why if may else {"permission-read": "it only reads files in the thread's own folder",
                              "permission-own-folder": "it only changes the thread's own folder or branch"}[cls]
    with store.lock:
        if card.get("state") != "waiting":
            return "already answered"
        card.update(state="allowed", by=by)
        legacy = not card.get("proof_sha256")
        permissions.orchestrator_answered(card, True)
        permissions.engine_step_ran(card)
        t = store.state["threads"].get(tid)
        if t is not None:
            _note(tid, t, cls, "allowed: " + reason, by, store.now())
    if legacy:
        (config.DECISIONS / f"{card['id']}.json").write_text(json.dumps({"allow": True, "message": None}),
                                                             encoding="utf-8")
    try:
        (config.PENDING / f"{card['id']}.json").unlink()
    except FileNotFoundError:
        pass
    _log(tid, cls, "allowed: " + reason, by, verdict="allow", card=card_id,
         classes=_classes(card), message=textrules.short(permissions.step_text(card, 400), 300))
    store.save_and_push()
    return ""


def settle_accept(tid: str) -> str:
    """Accept as done in the decision engine's name when the goal is verifiably reached; otherwise one verify
    instruction goes back to the thread. Returns what was done ('' when nothing)."""
    from . import cycle, decisions, grants
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or not t.get("complete") or t.get("status") != "need":
            return ""
        last = _last_msg(tid, store.state["messages"]) or {}
        snap, updated = json.loads(json.dumps(t)), str(t.get("updated") or "")
    answer, note = str(last.get("answer") or ""), textrules.note_of(last) if last else ""
    pr = snap.get("pr") if isinstance(snap.get("pr"), dict) else {}
    merged = str(pr.get("ref") or "").lower() if str(pr.get("state") or "").upper() == "MERGED" and pr.get("verified") else ""
    code, why = decisions.auto_accept_guard_violation(tid, snap, answer, note, textrules.parse_summary(answer),
                                                      pr_merged_ref=merged)
    if code == "unverified" and merged:
        code, why = "", ""                            # a verified merged pull request is the proof
    if code:
        if code == "user_pending":
            return ""
        return "verify" if _send(tid, "accept-done", decisions.auto_accept_bounce_message(why), DECIDER,
                                 f"sent back to verify: {why}") else ""
    reason = f"PR {merged} merged" if merged else "tests green and reported, nothing left"
    with store.lock:
        t = store.state["threads"].get(tid)
        if (not t or not t.get("complete") or t.get("status") != "need" or str(t.get("updated") or "") != updated
                or tid in store.procs or t.get("run") == "running"):
            return ""
        cycle.close(tid, t, "decider", False, actor=DECIDER)
        store.invalidate_decision(t)
        now = store.now()
        _note(tid, t, "accept-done", "accepted as done: " + reason, DECIDER, now)
        t.update(status="done", complete=False, needs="", updated=now)
        t["acceptedBy"] = {"by": DECIDER, "at": now, "reason": reason}
        for k in ("snoozeUntil", "parked", "completedAt"):
            t.pop(k, None)
        grants.closed(t)
    _log(tid, "accept-done", "accepted as done: " + reason, DECIDER, pr=merged)
    store.save_and_push()
    from . import orch
    orch.user_answered(tid, "accepted as done by the decision engine")
    return "accepted"


def settle_engine(tid: str, cls: str) -> str:
    """Every engine of the order failed, or a hand-over was left: the next engine of the order takes it (same engine
    when none other can), after CHAIN_COOLDOWN_S, and it continues."""
    from . import agents, continuity, threads
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t:
            return ""
        ce = t.get("chainExhausted") if isinstance(t.get("chainExhausted"), dict) else {}
        if ce and _age(ce.get("at"), time.time()) < CHAIN_COOLDOWN_S:
            return ""
        old = str(t.get("engine") or "claude")
        new = "" if t.get("cloud") else continuity.next_engine(t, old, "work", tid)
        moved = ""
        if new and new != old:
            engine, model, bad = agents.pick_engine(new, None)
            if not bad and not threads.change_engine(tid, engine, model, source=DECIDER):
                moved = engine
        t.pop("chainExhausted", None)
        t.pop("handoff", None)
        why = _why(t, "every engine of the order failed")
    did = f"restarted on {moved}" if moved else f"restarted on {old}"
    return did if _send(tid, cls, CONTINUE_TEXT.format(why=why), DECIDER, did) else ""


def settle_review_limit(tid: str) -> str:
    """The orchestrator decides the review limit: accept as it is when the last report proves the goal, else one more
    fix round."""
    from . import decisions, reviewgate
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t:
            return ""
        last = _last_msg(tid, store.state["messages"]) or {}
        answer = str(last.get("answer") or "")
        proven = decisions.has_live_verification_proof(answer, textrules.note_of(last) if last else "")
        choice = "accept" if proven else "fix"
        err, message = reviewgate.decide_limit(tid, t, choice, "", "routine: decided by the orchestrator", ORCHESTRATOR)
        if err:
            return ""
        _note(tid, t, "review-limit", f"review limit: {choice}", ORCHESTRATOR, store.now())
    _log(tid, "review-limit", f"review limit: {choice}", ORCHESTRATOR, choice=choice)
    store.save_and_push()
    if message:
        _send(tid, "review-limit", message, ORCHESTRATOR, "review limit: fix")
    return f"review limit: {choice}"


def settle_cloud(tid: str) -> str:
    """Retire a stale Codex cloud request in the decision engine's name (remote status stays unknown; the thread is
    held by the decision engine, never by the user)."""
    from . import cloudturns
    with store.lock:
        info = cloudturns.request_info(tid)
        if not info.get("can_abandon") or not info.get("run"):
            return ""
        why = cloudturns.abandon(tid, str(info["run"]), "stale cloud request retired by the decision engine",
                                 str(info.get("version") or ""), by=DECIDER)
        if why:
            return ""
        t = store.state["threads"].get(tid)
        if t is not None:
            _note(tid, t, "cloud-request", "stale cloud request retired", DECIDER, store.now())
    store.save_and_push()
    store.flush()
    with store.lock:
        cloudturns.finish_abandon(tid, str(info["run"]))
    _log(tid, "cloud-request", "stale cloud request retired", DECIDER, run=info["run"])
    return "retired"


def settle(tid: str, cls: str) -> str:
    """Carry out the decider's step for one routine class. Returns what was done ('' when nothing)."""
    if cls not in ROUTINE:
        return ""
    if cls.startswith("permission-"):
        with store.lock:
            ids = [str(p.get("id")) for p in store.state["permissions"] if p.get("thread") == tid
                   and p.get("state") == "waiting"]
        done = [i for i in ids if not settle_card(tid, i)]
        return f"allowed {len(done)} card(s)" if done else ""
    if cls == "accept-done":
        return settle_accept(tid)
    if cls in ("engine-switch", "handoff"):
        return settle_engine(tid, cls)
    if cls == "review-limit":
        return settle_review_limit(tid)
    if cls == "cloud-request":
        return settle_cloud(tid)
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t:
            return ""
        if cls in ("continue-outage", "continue-brake"):
            t.pop("limit", None)
        why = _why(t, "it stopped" if cls == "continue-stopped" else "nothing is asked")
    text = (VERIFY_TEXT if cls.startswith("verify") or cls == "continue-brake" else CONTINUE_TEXT).format(why=why)
    did = "verify" if text.startswith("Verify") else "continue"
    return did if _send(tid, cls, text, DECIDER, did) else ""


def due(t: dict[str, Any], cls: str, now_s: float) -> bool:
    """Whether the decider settles this routine class now. A rest, an outage wait or an outside park is the board's own
    wait first (limits.resume_due, continuity): the decider continues it only once that wait ran out and GRACE_S
    passed without the board's own resume, or, with no end known, CHAIN_COOLDOWN_S after it began."""
    ac = t.get("autoContinue")
    if isinstance(ac, dict):                          # the board's own promised continue (runs.auto_continue_due) first
        return now_s - store.ts(ac.get("due")) >= GRACE_S
    if cls in ("continue-outage", "continue-brake"):
        raw = t.get("limit")
        lim: dict[str, Any] = raw if isinstance(raw, dict) else {}
        until = store.ts(lim.get("until"))
        return now_s - until >= GRACE_S if until else _age(lim.get("at"), now_s) >= CHAIN_COOLDOWN_S
    if cls == "continue-parked":
        raw = t.get("parked")
        park: dict[str, Any] = raw if isinstance(raw, dict) else {}
        if park.get("on") in ("outside", "board"):
            return _age(park.get("at") or t.get("updated"), now_s) >= CHAIN_COOLDOWN_S
    return True


def sweep(now_s: float | None = None, *, limit: int = 16) -> list[str]:
    """The watch: every routine needs-you thread is settled by its decider. Returns 'tid: did' lines."""
    if not enabled():
        return []
    now_s = time.time() if now_s is None else now_s
    with store.lock:
        # board_tab checks for runnable work even on done threads. Keep message order
        # while avoiding a full history scan per thread on every orchestrator tick.
        by_thread: dict[str, list[dict[str, Any]]] = {}
        for msg in store.state["messages"]:
            by_thread.setdefault(msg.get("thread", ""), []).append(msg)
        perms = store.state["permissions"]
        found = [(tid, c) for tid, t in list(store.state["threads"].items())
                 if isinstance(t, dict) and (c := classify(tid, t, by_thread.get(tid, []), perms, now_s)) in ROUTINE
                 and due(t, c, now_s)][:limit]
    out = []
    for tid, cls in found:
        did = settle(tid, cls)
        if did:
            out.append(f"{tid}: {did}")
    return out


def owner_question(t: dict[str, Any], cls: str) -> str:
    """The one clear question an owner-only thread shows."""
    needs = " ".join(str(t.get("needs") or "").split())
    if cls == "permission-owner":
        return "A step only you may allow waits on its card: allow it, or say no?"
    if needs.endswith("?"):
        return needs
    return (needs.rstrip(" .") + ": yes, or no?") if needs else "Something only you decide waits here: what should happen?"


# ---- the read-only report (scripts/needs_you_report.py) ------------------------------------------------------------

DECISION_CLASS = {                     # decisions.jsonl rows that move a thread to needs-you, and their class
    "failover-exhausted": "engine-switch", "card-answer-refused": "permission-owner", "complete-reconciled": "accept-done",
    "ask-kept": "verify-routine", "review-limit": "review-limit", "intake-stopped": "continue-stopped",
    "cloud-request-abandoned": "cloud-request", "outage-wait": "continue-outage", "ask-user": "question",
    "park": "continue-parked",
}


def transition_class(row: dict[str, Any]) -> str:
    """The class of one decisions.jsonl row that put a thread in needs-you ('' for other rows)."""
    kind = str(row.get("decision") or "")
    if kind == "ask-user":
        text = " ".join(str(row.get(k) or "") for k in ("ask_user", "reason"))
        if OWNER_WORDS.search(text):
            return "owner"
        if row.get("source") == "guard":
            return "owner"
        if "handoff" in text and "unresolved" in text:
            return "handoff"
        return "verify-routine" if ROUTINE_WORDS.search(text) else "question"
    if kind == "park" and row.get("brake"):
        return "continue-brake"
    return DECISION_CLASS.get(kind, "")
