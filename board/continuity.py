"""Continuity: when an engine's account runs out, the work moves on to the next engine instead of waiting.
The design is docs/continuity.md.

  classify(engine, text)   what the end of a run says: a usage limit, a spent quota (credits, balance), a sign-in that
                           no longer holds, a model the account refuses, or nothing. Only a short text counts (a report
                           that talks about limits is none), and every engine has its own signatures, read from real
                           notices (tests/fixtures/continuity)
  from_log(engine, log)    the same for the CLI's own error events at the end of a run's log (Codex)
  failover(tid, t, msg, sig)  the run that ended at one of them moves to the next engine of the user's order for its
                           kind of thread (work, orch, review, probe): the work in progress is committed on the thread's
                           own branch first, and the same message starts again there with a hand-over. A limit that
                           resets soon is waited for instead (limits.hold, as before)
  accounts                 board-wide: an engine found out stays out for every thread until its reset (is_out, mark_out);
                           a run that works on it again clears the mark
  decider_chain(failed)    the engines the decision engine tries next, by the user's "decider" order
  return_due()             with "return": "return" (and always for ORCH), a moved thread goes back once its first
                           engine is in again, at its next message
  model_before(...)        a Claude model the account refuses: the thread stays on Claude and the same message starts
                           again on the model before it; the account stays in for every other thread
  rehome_due()             an idle thread whose engine is out until later than another engine of the order is in (or
                           back) moves there and its waiting message runs once that engine is in ('next run on ...')

Off until the user turns it on in board-settings.json:
  "continuity": {"enabled": true, "order": {"work": [<engine>, ...], "orch": [...], "decider": [...], "review": [...],
                 "probe": [...]}, "wait_minutes": 45, "return": "stay", "rehome_max_age_hours": 24}
  (each order lists engine names, e.g. the work order Claude, Codex, Pi; the decider order starts with Codex)
  Set rehome_max_age_hours to 0 to disable the age cutoff for the background rehome scan."""
import json
import os
import pathlib
import re
import subprocess
import time
from typing import Any
from . import agents, cloud, config, engines, ownbranches, store, usage
from .engines import handover as plan
from .engines import limits as recognise
from .engines.handover import PAID_LAST as PAID_LAST, paid_last as paid_last  # (re-exported: engines/handover.py)
from .engines.limits import (  # (re-exported: the recognition moved to engines/limits.py)
    ACCOUNT as ACCOUNT, IN_MINUTES as IN_MINUTES, MAX_TEXT as MAX_TEXT, SESSION as SESSION, SESSION_LOST as SESSION_LOST,
    SIGNATURES as SIGNATURES, TRAILING_SIGNATURES as TRAILING_SIGNATURES, account as account, log_errors as log_errors)
from .shapes import Message, Thread

SIDS = engines.sid_fields()      # each engine's conversation id field (engines/caps.py)
KINDS = ("limit", "quota", "auth", "model", "capacity")   # what ends a run on an account or its setting, not the work
# what ends a run on the thread's own conversation or remote session, not on the account: the thread moves to the next
# engine with a hand-over, and the account stays in for every other thread
# a handoff the orchestrator left unresolved for three rounds: the thread's engine could not take it further
GAVE_UP = "handoff"
THREAD_SCOPE = "thread"             # a signal's "scope": the failure is the thread's own, the account is not marked out
THREAD_KINDS = (SESSION, GAVE_UP)   # the thread's own, never the account's: nothing is marked out for other threads
WHY = {"limit": "usage limit", "quota": "quota spent", "auth": "sign-in failed", "model": "model refused",
       "capacity": "running-environment limit", SESSION: "session lost", GAVE_UP: "handoff left unresolved"}
CHAIN_HOURS = 6        # failovers of one thread within this many hours count against its one pass along the order
# what an engine or its account runs out of for a while: a chain spent on one of these waits for an engine of the order
# to be in again instead of asking the user before routing an exhausted chain
OUTAGES = ("limit", "quota", "auth", "capacity", SESSION)
RESUMES_MAX = 3        # outage waits that started the thread's message again within CHAIN_HOURS; then it asks the user
RESUME_FLOOR_SECS = 300   # an outage wait lasts at least this long (a lost session marks no engine out)
OUT_SECS = {"limit": 1800, "quota": 6 * 3600, "auth": 6 * 3600, "model": 6 * 3600,
            "capacity": 900}   # environments free up as runs end: the engine is tried again soon   # out this long when no reset is named
WAIT_MINUTES = 45
REHOME_MAX_AGE_HOURS = 24
UNCLASSIFIED = "unclassified-endings.jsonl"


def _stamp(secs: float) -> str:
    return recognise.stamp(secs)


def _secs(stamp: str) -> float:
    return recognise.secs(stamp)


# ---- detection -----------------------------------------------------------------------------------------------------

def _known(engine: str) -> str:
    """When the engine's account is in again (back_at), read at the clock of the moment: what the recognition is given as
    known_reset."""
    return back_at(engine, _stamp(time.time()))


def classify_trailing(engine: str, text: str | None) -> dict[str, Any]:
    """Detect engine-specific quota/limit banners appended to the tail of a turn (see engines/limits.py)."""
    return recognise.classify_trailing(engine, text, known_reset=_known)


def classify(engine: str, text: str | None) -> dict[str, Any]:
    """{} when text is no account notice of this engine; else {"engine", "kind", "when", "until"}: kind one of KINDS,
    when the reset as the notice says it ('' when it names none), until when the board would try this engine again
    (engines/limits.py reads the notice; this account's known reset comes from back_at)."""
    return recognise.classify(engine, text, known_reset=_known)


def from_log(engine: str, log: str | None) -> dict[str, Any]:
    """The first account notice among the log's own error events, or {}."""
    return recognise.from_log(engine, log, known_reset=_known)


FAILS_TO_SWITCH = 2   # failed runs in a row on one engine, whatever their ending says, before the next engine takes over


def repeated_failure(tid: str, t: Thread, engine: str, run: str = "") -> dict[str, Any]:
    """A run failed with an ending no signature knew. The second such failure in a row on the same engine counts as
    that engine being out for a while (capacity): the thread fails over like on a known limit, and the next failure
    of any thread does not try that engine first (18-19 Dec: ORCH failed 95 runs in a row on an exhausted engine
    whose new wording the board did not know, and no orchestrator ran for 29 h). {} until then. Under the lock."""
    raw = t.get("failStreak")
    s: dict[str, Any] = raw if isinstance(raw, dict) else {}
    if run and s.get("run") == run:
        return {}                     # this run is counted already
    n = int(s.get("n") or 0) + 1 if s.get("engine") == engine else 1
    need = max(1, int(settings().get("fails_to_switch") or FAILS_TO_SWITCH))
    if n < need:
        t["failStreak"] = {"engine": engine, "n": n, "at": store.now(), "run": run}
        return {}
    t.pop("failStreak", None)
    store.log_decision({"thread": tid, "decision": "engine-failing", "engine": engine, "fails": n, "source": "rule",
                        "reason": f"{engine} failed {n} runs in a row with an ending the board does not know: "
                                  f"it counts as out for {OUT_SECS['capacity'] // 60} min and the next engine takes over"})
    # Only the orchestrator's failures count against the engine for everyone (it must always have an engine to run on).
    # A work thread's own unknown endings are that thread's: it moves on, no other thread is held back for them.
    return {"engine": engine, "kind": "capacity", "when": "", "until": _stamp(time.time() + OUT_SECS["capacity"]),
            **({} if tid == "ORCH" else {"scope": THREAD_SCOPE})}


def note_unclassified(tid: str, engine: str, text: str) -> None:
    """A failed run's ending that no signature knew: kept, so a new wording is seen and becomes a fixture."""
    try:
        with open(config.LOGS / UNCLASSIFIED, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": store.now(), "thread": tid, "engine": engine,
                                "text": " ".join(str(text or "").split())[-600:]}) + "\n")
    except OSError:
        pass


# ---- policy --------------------------------------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    s = config.setting("continuity", {})
    return s if isinstance(s, dict) else {}


def enabled() -> bool:
    return bool(settings().get("enabled"))


def kind_of(tid: str, t: Thread) -> str:
    """Which order a thread follows: the orchestrator's, a review's, a probe's, or a work thread's."""
    if tid == "ORCH":
        return "orch"
    return str(t.get("kind")) if t.get("kind") in ("review", "probe") else "work"


def order(kind: str = "work") -> list[str]:
    """The user's failover order for this kind of thread; only engines the board knows.

    When board-settings.json explicitly configures a primary `"agents"` engine, it leads `"work"`
    and `"probe"` failovers ahead of any stale `"continuity.order"` list so `"continuity.order"`
    never silently overrides `"agents"`.
    """
    by_kind = settings().get("order")
    o = (by_kind.get(kind) if isinstance(by_kind, dict) else None) or []
    # the fixture engine (zero cost, scratch boards) counts only while it is explicitly enabled
    known = set(agents.ENGINES) | ({engines.FIXTURE} if agents.fixture_enabled() else set())
    result = [e for e in o if isinstance(e, str) and e in known] if isinstance(o, list) else []
    if kind in ("work", "probe") and result and config.SETTINGS_FILE.exists():
        try:
            raw = json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8")).get("agents")
        except Exception:
            raw = None
        if isinstance(raw, str) and raw in agents.ENGINES:
            result = [raw, *[e for e in result if e != raw]]
    return paid_last(result)


def wait_instead(sig: dict[str, Any], now: float | None = None) -> bool:
    """A limit that resets within wait_minutes is waited for: the thread stays on its engine (and its conversation)."""
    if sig.get("kind") != "limit" or not sig.get("until"):
        return False
    at = _secs(sig["until"])
    if not at:
        return False
    mins = float(settings().get("wait_minutes", WAIT_MINUTES) or 0)
    return at - (time.time() if now is None else now) <= mins * 60


_account_gen = 0


def account_generation(engine: str) -> int:
    """Monotonic outage generation for an engine's account; 0 when no outage is recorded."""
    a = (store.state.get("accounts") or {}).get(account(engine))
    if not isinstance(a, dict):
        return 0
    gen = a.get("gen")
    return int(gen) if isinstance(gen, int) else 0


def mark_out(sig: dict[str, Any], tid: str = "") -> bool:
    """The engine's account is out for every thread until its reset (or OUT_SECS when the notice names none). The
    orchestrator's row hears about it once per engine going out, not once per thread (limits.flush_rest_events).
    A Claude model the account refuses is no outage of the account: its other models work (refuse_claude).
    True when it was in until now. Under the lock."""
    global _account_gen
    eng = account(str(sig.get("engine") or ""))
    if not eng or (eng == engines.CLAUDE and sig.get("kind") == "model"):
        return False
    new = not is_out(eng)
    # a notice that names no reset (the decision engine's "usage limit" with no time) never pushes out a reset an earlier
    # notice named: the engine was marked out until that time, and a guess of 30 minutes from now could be later
    prev = (store.state.get("accounts") or {}).get(eng)
    held = str((prev or {}).get("until") or "") if not new and isinstance(prev, dict) else ""
    raw_gen = prev.get("gen") if isinstance(prev, dict) else None
    prev_gen = raw_gen if isinstance(raw_gen, int) else 0
    _account_gen = max(_account_gen, prev_gen) + 1
    until = sig.get("until") or held or _stamp(time.time() + OUT_SECS.get(str(sig.get("kind")), 1800))
    store.state.setdefault("accounts", {})[eng] = {"kind": sig.get("kind"), "until": until, "at": store.now(),
                                                   "when": sig.get("when", ""), "gen": _account_gen}
    if new and tid and tid != "ORCH":
        at = time.strftime("%H:%M", time.localtime(_secs(until))) if _secs(until) else "its reset"
        store.state.setdefault("restEvents", []).append(
            {"thread": tid, "kind": "rest",
             "line": f"{eng} is out ({WHY.get(str(sig.get('kind')), 'usage limit')}) until {at}: its threads move to "
                     "the next engine of the user's order, or wait for the reset. Nothing for the user to do"
                     + (" unless it is a sign-in or a model setting" if sig.get("kind") in ("auth", "model") else "")})
    return new


def refuse_claude(model: str, tid: str = "") -> None:
    """The account refuses this Claude model: no run asks for it for a while (config.refuse_claude_model). The
    orchestrator's row hears it once, not once per thread. Under the lock."""
    if not model or not config.refuse_claude_model(model):
        return
    use = config.claude_in(model)
    until = time.strftime("%H:%M", time.localtime(time.time() + config.REFUSED_SECS))
    store.state.setdefault("restEvents", []).append(
        {"thread": tid if tid and tid != "ORCH" else "BOARD", "kind": "rest",
         "line": f"the Claude account refuses {model} (asked again after {until}): "
                 + (f"its threads go on on {use}" if use != model else "its thread follows the user's order")
                 + ". Claude itself stays in"})


def unknown_until(now: float | None = None) -> str:
    """When an engine whose limit names no reset is tried again: after the user's wait_minutes."""
    mins = float(settings().get("wait_minutes", WAIT_MINUTES) or WAIT_MINUTES)
    return _stamp((time.time() if now is None else now) + mins * 60)


session_lost = recognise.session_lost


def _moves(t: Thread) -> list[dict[str, Any]]:
    """The thread's failover records that are records: a hand-edited or half-written store may hold a non-list, or
    entries that are not objects, and one of them must not stop the scans that read every thread."""
    moves = t.get("failovers")
    return [f for f in moves if isinstance(f, dict)] if isinstance(moves, list) else []


def _moved(t: Thread) -> dict[str, Any]:
    """The thread's movedFrom record ({} when it is missing or not an object)."""
    moved = t.get("movedFrom")
    return moved if isinstance(moved, dict) else {}


def _record_move(t: Thread, move: dict[str, Any]) -> None:
    """Appends a failover record; a failovers field that is not a list (a corrupt store) is replaced by one holding the
    records that are still readable."""
    if not isinstance(t.get("failovers"), list):
        t["failovers"] = _moves(t)
    t["failovers"].append(move)


def reset_chain(t: Thread) -> None:
    """An explicit move starts a new pass for this thread. Keep branch history and shared account marks."""
    from . import retries
    now = store.now()
    for move in _moves(t):
        if not move.get("clearedAt"):
            move["clearedAt"] = now
    for field in ("movedFrom", "chainExhausted", "outageResumes", "failStreak", "handoverNote"):
        t.pop(field, None)
    for scope in ("failover", "outage", "queue"):
        retries.reset(t, scope)


def chain_spent(t: Thread, kind: str) -> bool:
    """The thread already went once along the user's order for its kind within CHAIN_HOURS: no engine is left to try."""
    cut = _stamp(time.time() - CHAIN_HOURS * 3600)
    recent = [f for f in _moves(t) if not f.get("clearedAt") and str(f.get("at") or "") >= cut]
    return len(recent) >= max(1, len(order(kind)) - 1)


def resumes(t: Thread, now: float | None = None) -> int:
    """How often an outage wait started the thread's message again within CHAIN_HOURS (t["outageResumes"])."""
    cut = _stamp((time.time() if now is None else now) - CHAIN_HOURS * 3600)
    return len([s for s in t.get("outageResumes") or [] if str(s) >= cut])


def outage_engines(tid: str, t: Thread) -> list[str]:
    """The engines whose return ends an outage wait: the thread's order (by its kind), else its own engine."""
    return order(kind_of(tid, t)) or [engine_of(t)]


def outage_back(lim: dict[str, Any], now: str | None = None) -> str:
    """The engine of an outage wait (t["limit"] with "outage") that is in again, '' while every one is out or the wait's
    floor has not passed. Pure state: no probe, safe under the lock."""
    now = now or store.now()
    if not lim.get("outage") or str(lim.get("notBefore") or "") > now:
        return ""
    return next((e for e in lim.get("engines") or [] if isinstance(e, str) and not is_out(e, now)), "")


def wait_out(tid: str, t: Thread, msg: Message, why: str, kind: str, floor_secs: float = RESUME_FLOOR_SECS) -> None:
    """Every engine of the order failed for this thread on an outage (a limit, a spent quota, a sign-in, a capacity cap,
    a lost session): nobody's question. The thread waits, as for a usage limit (t["limit"], what "run", "outage"), until
    the first engine of its order is in again (its reset passed, or a run marked it in), at least RESUME_FLOOR_SECS;
    then limits.resume_due starts the same message once. floor_secs: 0 for a thread that has waited long enough
    already (parked.recover). Under the lock."""
    from . import status
    now_s = time.time()
    engs = outage_engines(tid, t)
    backs = [back_at(e) for e in engs]
    back = min(backs) if backs and all(backs) else ""
    floor = _stamp(now_s + floor_secs)
    until = max(back, floor) if back else floor
    eng = engine_of(t)
    if kind == SESSION:
        # the conversation is gone: the restart is a fresh one on whichever engine is in, with a hand-over
        if t.get("cloud"):
            prov = cloud.provider(t)
            for k in cloud.KEYS:
                t.pop(k, None)
            t.update(cloud=True, cloudProvider=prov)
        t.pop(SIDS.get(str(t.get("engine") or ""), ""), None)
        t["handoverNote"] = handover_note(tid, t, eng, eng, WHY[SESSION], "", _cloud_branch(tid, t) if t.get("cloud") else "",
                                          from_cloud=bool(t.get("cloud")), to_cloud=bool(t.get("cloud")))
    t.pop("autoContinue", None)
    t["limit"] = {"until": until, "when": "", "msg": msg.get("id"), "what": "run", "at": store.now(), "outage": kind,
                  "engines": engs, "notBefore": floor, "why": why[:240], **({"engine": account(eng)} if eng else {})}
    from . import retries
    retries.record(t, "outage", kind, resumes(t, now_s) + 1, until)
    at = _when_text(until, store.now())
    ground = (f"{why[:1].upper()}{why[1:]}. The board starts the same message again once an engine of the order is "
              f"back (by {at} at the latest). Nothing for you to do")
    status.park(tid, t, msg, f"an engine of the order to be back (by {at})", check_latest=False,
                ground={"on": "outside", "why": ground}, ask=False)
    t.update(run="idle", needs="", updated=store.now())
    t["now"] = f"waits for {' / '.join(engs)} to be back (by {at}); the same message starts again then"
    t["lastDecision"] = {"kind": "park", "words": "waits", "short": "an engine of the order has to be back",
                         "reason": ground, "at": store.now(), "source": "rule"}
    store.log_decision({"thread": tid, "decision": "outage-wait", "source": "rule", "reason": why, "kind": kind,
                        "until": until, "engines": engs, "resumes": resumes(t, now_s), "inputs": {"run": msg.get("id")}})


def exhaust(tid: str, t: Thread, msg: Message, why: str, kind: str = "") -> None:
    """Every engine of the user's order failed for this thread. On an outage (OUTAGES) it waits for an engine to be in
    again and the same message starts again by itself (wait_out), up to RESUMES_MAX times within CHAIN_HOURS. Otherwise,
    or past that, route the failure to the orchestrator under the lock."""
    if t.get("chainExhausted") or tid == "ORCH" or t.get("kind") in ("probe", "review"):
        return                               # (the orchestrator, reviews and probes have fallbacks of their own)
    lim = t.get("limit")
    if isinstance(lim, dict) and lim.get("outage") and lim.get("msg") == msg.get("id"):
        return                               # this run's outage wait is already set
    if kind in OUTAGES:
        if resumes(t) < RESUMES_MAX:
            wait_out(tid, t, msg, why, kind)
            return
    from . import retries
    if kind == GAVE_UP:
        return  # already with the orchestrator, handled by rounds.reconcile_handoffs
    scope = "outage" if kind in OUTAGES else "failover"
    attempts = resumes(t) if scope == "outage" else retries.count(t, scope)
    t["run"], t["updated"] = "idle", store.now()
    retries.exhaust(tid, t, msg, scope, kind or scope, attempts + 1,
                    f"{why}. Check availability and route this thread.", f"{scope} retries exhausted")
    store.log_decision({"thread": tid, "decision": "failover-exhausted", "source": "rule", "reason": why,
                        "inputs": {"run": msg.get("id")}})


def is_out(engine: str, now: str | None = None) -> bool:
    a = (store.state.get("accounts") or {}).get(account(engine))
    return isinstance(a, dict) and str(a.get("until") or "") > (now or store.now())


def proven_in(engine: str) -> bool:
    """The engine's mark is gone (clear): a run or a probe on it worked, or the user said it is back. A mark whose reset
    only passed is still there."""
    return bool(engine) and account(engine) not in (store.state.get("accounts") or {})


def clear(engine: str, *, started_gen: int | None = None, started_at: str | None = None,
          confirmed: bool = False) -> bool:
    """Retire an outage on success or explicit operator confirmation. Under the lock."""
    acc = store.state.get("accounts") or {}
    key = account(engine)
    entry = acc.get(key)
    # Older stores can retain a thread exclusion after the account mark is gone.
    # Require fresh proof before touching such history, even on a repeated clear.
    marked = key in acc
    if not marked and not (confirmed or started_at):
        return False
    entry = entry if isinstance(entry, dict) else {}
    entry_gen = entry.get("gen")
    if started_gen is not None and isinstance(entry_gen, int) and entry_gen > started_gen:
        return False
    entry_at = str(entry.get("at") or "")
    if started_at and entry_at and started_at < entry_at:
        return False
    acc.pop(key, None)
    # Without the account generation, a same-second success cannot prove which came first.
    now = store.now()
    changed = marked
    for t in store.state.get("threads", {}).values():
        for f in _moves(t):
            if f.get("clearedAt") or str(f.get("until") or "") <= now or account(str(f.get("from") or "")) != key:
                continue
            if not marked and not confirmed:
                at = str(f.get("at") or "")
                if not at or not started_at or at >= started_at:
                    continue
            f["clearedAt"] = now
            changed = True
    return changed


PAID = engines.names(paid=True)        # billed per token: they get the user's cost caps


def spent(engine: str, tid: str = "", runs: dict[str, dict[str, Any]] | None = None,
          now: float | None = None) -> tuple[float, float]:
    """(USD this engine spent on the thread, USD it spent in the last 24 hours), from the usage ledger."""
    if runs is None:
        runs, _ = usage.load()
        runs = {**runs, **{f"call-{i}": r for i, r in enumerate(usage.paid_calls())}}
    now = time.time() if now is None else now
    mine = day = 0.0
    for r in runs.values():
        # a paid engine's dollars are its reported cost; a subscription engine's are the API-equivalent estimate (spend)
        amount = r.get("cost") if engine in PAID else r.get("spend")
        if r.get("engine") != engine or not isinstance(amount, (int, float)):
            continue
        if tid and r.get("budget_thread", r.get("thread")) == tid:
            mine += float(amount)
        if isinstance(r.get("at"), (int, float)) and now - float(r["at"]) < 86400:
            day += float(amount)
    return mine, day


def over_cap(engine: str, tid: str = "") -> str:
    """Why a paid engine may not take this thread ('' when it may): its cost cap for the thread or the day is reached."""
    configured = (settings().get("cost_caps_usd") or {}).get(engine)
    if engine not in PAID and not (isinstance(configured, dict) and any(isinstance(configured.get(k), (int, float)) and configured[k] > 0
                                                                        for k in ("per_thread", "per_day"))):
        return ""            # a subscription engine is capped only by a cap the user set (its dollars are API-equivalent estimates)
    caps = ((settings().get("cost_caps_usd") or {}).get(engine) or ({"per_thread": 5, "per_day": 20} if engine == engines.PI else {}))
    if not isinstance(caps, dict):
        return ""
    if engine == engines.PI:
        caps = {"per_thread": 5, "per_day": 20, **caps}
    try:
        mine, day = spent(engine, tid)
    except Exception:
        return f"{engine} cannot start: its cost ledger could not be read"
    for key, have in (("per_thread", mine), ("per_day", day)):
        cap = caps.get(key)
        if isinstance(cap, (int, float)) and (cap > 0 or engine in PAID) and have >= cap:
            return f"{engine} reached its cost cap {key.replace('_', ' ')} (USD {have:.2f} of {cap:.2f})"
    return ""


CODEX_NAME = engines.CODEX
CODEX_MODELS = pathlib.Path.home() / ".codex" / "models_cache.json"   # the models this account may use, as Codex last fetched them
PI_AUTH = pathlib.Path.home() / ".pi" / "agent" / "auth.json"        # the providers Pi is signed in to (names only are read)
_checked: dict[tuple[str, str], tuple[float, str]] = {}
CHECK_SECS = 600


def model_unavailable(engine: str, model: str = "") -> str:
    """Why the engine's model can't run here ('' when it can, or when nothing says otherwise). Cheap and without a
    model call: Codex's own list of the account's models (a model missing from it is refused, 11 Dec: gpt-6-astra),
    and for Pi whether it is signed in to the model's provider (its auth file's names, or the provider's API key in
    the environment). Kept CHECK_SECS."""
    if engine == engines.CODEX:
        model = model or model_for(CODEX_NAME, {})
    elif engine == engines.PI:
        model = model or config.pi_model()
    else:
        return ""
    if engine == CODEX_NAME and model in config.codex_mapped_models():
        # the list is the last client's (it may be older than the Codex run): only a real refusal rules the model out
        return f"codex: the account refused {model}" if config._refused.get(model, 0) > time.time() else ""
    key, now = (engine, model), time.time()
    hit = _checked.get(key)
    if hit and now - hit[0] < CHECK_SECS:
        return hit[1]
    why = ""
    try:
        if engine == engines.CODEX and CODEX_MODELS.is_file():
            slugs = {m.get("slug") for m in json.loads(CODEX_MODELS.read_text(encoding="utf-8")).get("models") or []
                     if isinstance(m, dict)}
            if slugs and model not in slugs:
                why = f"codex: the account's model list has no {model} (it has {', '.join(sorted(s for s in slugs if s))})"
        elif engine == engines.PI and "/" in model:
            provider = model.split("/", 1)[0]
            names = set(json.loads(PI_AUTH.read_text(encoding="utf-8"))) if PI_AUTH.is_file() else set()
            env = re.sub(r"[^A-Z0-9]", "_", provider.upper()) + "_API_KEY"
            if provider not in names and not os.environ.get(env):
                why = f"pi isn't signed in to {provider} (no {env} either)"
    except (OSError, ValueError, AttributeError, TypeError):
        why = ""
    _checked[key] = (now, why)
    return why


def next_engine(t: Thread, failed: str, kind: str = "work", tid: str = "", *, cloud_only: bool = False,
                available_cloud: frozenset[str] | set[str] | None = None) -> str:
    """The next engine after the failed one in the user's order (then from its start) that this PC can run, that
    isn't out itself, whose model is available and that is within its cost cap; '' when none is left.
    With cloud_only=True, only eligible subscription cloud providers (claude, codex, antigravity) are returned:
    never paid/metered pi and never a local fallback. Callers holding store.lock pass pre-probed `available_cloud`.
    Work and reviews skip a supervisor engine kept for supervision (quota.reserved), unless it is the last one left
    and continuity.supervisor_allow_work_fallback lets build work onto it."""
    out = plan.out_accounts(_moves(t), store.now(), account)
    ro = agents.read_only(t)

    def usable(e: str) -> bool:
        if cloud_only and e not in cloud.PROVIDERS:
            return False                             # a cloud thread never fails over onto paid/metered pi
        if ro and e not in READ_ONLY_ENGINES:
            return False                             # a read-only thread never moves where it could write
        if e in out or is_out(e) or over_cap(e, tid):
            return False
        if cloud_only:
            return (e in available_cloud) if available_cloud is not None else cloud.available(e)
        return not (agents.engine_missing(e) or model_unavailable(e, model_for(e, t)))

    return plan.pick_next(order(kind), failed, usable, kept=lambda e: _kept_for_supervision(e, kind),
                          spare_ok=_supervisor_fallback)


def _kept_for_supervision(engine: str, kind: str) -> bool:
    """Build work (a work thread or a review) stays off the protected supervisor engine while its reserve holds."""
    from . import quota                          # (quota imports continuity)
    return kind in quota.BUILD_KINDS and quota.reserved(engine)


def _supervisor_fallback() -> bool:
    from . import quota
    return quota.work_fallback()


def back_at(engine: str, now: str | None = None) -> str:
    """When the engine's account is in again, as the board stamps time: its recorded reset; '' when it is in now."""
    a = (store.state.get("accounts") or {}).get(account(engine))
    until = str(a.get("until") or "") if isinstance(a, dict) else ""
    return until if until > (now or store.now()) else ""


def rehome_target(t: Thread, failed: str, kind: str = "work", tid: str = "", *, before: str,
                  cloud_only: bool = False, available_cloud: frozenset[str] | set[str] | None = None,
                  now: str | None = None) -> tuple[str, str]:
    """(engine, when it is in) for a thread stuck on an engine that is out until `before`: the first engine of the
    user's order (after the failed one, then from its start) that is in now; else the one of them that is back
    soonest, when that is before `before`. ('', '') when none is. The same rules as next_engine: read-only threads,
    cloud_only (never paid pi, never local), cost caps, a model the account has and an engine this PC can run.
    When it is in: ''. Under the lock: callers pass pre-probed `available_cloud` for cloud threads. A supervisor engine
    kept for supervision is skipped for work and reviews as in next_engine."""
    now = now or store.now()
    gone = plan.gone_until(_moves(t), now, account)
    ro = agents.read_only(t)

    def usable(e: str) -> bool:
        if cloud_only and e not in cloud.PROVIDERS:
            return False
        if ro and e not in READ_ONLY_ENGINES:
            return False
        if over_cap(e, tid):
            return False
        if cloud_only:
            return (e in available_cloud) if available_cloud is not None else cloud.available(e)
        return not (agents.engine_missing(e) or model_unavailable(e, model_for(e, t)))

    return plan.pick_rehome(order(kind), failed, usable, lambda e: max(back_at(e, now), gone.get(account(e), "")),
                            before=before, account=account, kept=lambda e: _kept_for_supervision(e, kind),
                            spare_ok=_supervisor_fallback)


# the engines whose runs the board keeps read-only for plan mode and probes: Claude (plan mode, no edit tools), Codex
# (its read-only sandbox, agents.codex_exec_args), Pi (read tools only), Antigravity (its plan mode). An engine added
# later moves no read-only thread until it is named here
READ_ONLY_ENGINES = engines.names(work=True, read_only=True)


def named_claude(t: Thread) -> str | None:
    """The Claude model somebody named for a thread about to leave Claude ('' none), or None when it isn't on Claude.
    Read only: change_engine reads it while the cloud keys still say what was picked, and keeps it once the move holds."""
    if account(engine_of(t)) != engines.CLAUDE:
        return None
    return (cloud.spelled(t.get("cloudPick")) if t.get("cloudNamed") else "") \
        or agents.claude_spelled(config.own_model(t, engines.CLAUDE))


def keep_named(t: Thread) -> None:
    """A thread is about to leave Claude: the model somebody named for it (the thread's own, or the one picked for its
    cloud session) waits for its way back (model_for). Under the lock."""
    hold_named(t, named_claude(t))


def hold_named(t: Thread, named: str | None) -> None:
    """Keep named_claude's result (None: the thread wasn't on Claude, nothing changes). Under the lock."""
    if named is None:
        return
    if named:
        t["claudeModel"] = named
    else:
        t.pop("claudeModel", None)


def model_for(engine: str, t: Thread) -> str:
    if engine == engines.CLAUDE:
        return str(t.get("claudeModel") or "")
    if engine == engines.CODEX:
        m = config.codex_model(t)
        last = config.codex_model_last()
        if m != last and not config.own_model(t, CODEX_NAME) and model_unavailable(CODEX_NAME, m) \
                and not model_unavailable(CODEX_NAME, last):
            return last                # the size's model is not on the account (its list, as read here): the last resort
        return m
    return ""


def _cloud_default_model(tid: str, t: Thread, provider: str) -> str:
    """Appropriate default model for a subscription cloud provider after failover, without leaking the old model."""
    clean = {k: v for k, v in t.items() if k != "model"}
    clean["engine"] = provider
    if provider == engines.CLAUDE:
        return cloud.spelled(model_for(provider, t)) or cloud.spelled(agents.claude_route(tid, clean)) or cloud.MODEL
    if provider == engines.CODEX:
        return config.codex_model(clean)
    if provider == engines.ANTIGRAVITY:
        return config.agy_model(clean)
    return ""


# ---- the hand-over -------------------------------------------------------------------------------------------------

def _git(cwd: str, *args: str, timeout: float = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", *config.GIT_SAFE, "-C", cwd, *args], capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return p.returncode, (p.stdout or "").rstrip("\r\n")


PROTECTED = re.compile(r"^(?:main|master|staging|production|prod|release(?:[/-].*)?)$", re.I)


def wip_commit(tid: str, t: Thread, why: str, *, run_hooks: bool = False) -> str:
    """The run was cut off mid-change: its work in progress is committed on the thread's own branch (never main,
    master, staging or a release branch, never a branch the thread didn't make), naming only the files git lists as
    changed. Returns the commit's short sha, or '' when nothing was committed."""
    cwd = str(t.get("cwd") or "")
    if not cwd:
        return ""
    rc, branch = _git(cwd, "branch", "--show-current")
    if rc or not branch or PROTECTED.match(branch) or branch not in ownbranches.of(tid):
        return ""
    # NUL-delimited paths preserve leading spaces, tabs and quotes. A rename is a deletion plus an addition.
    rc, status = _git(cwd, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")
    if rc or not status:
        return ""
    entries = [entry for entry in status.split("\0") if entry]
    if any("U" in entry[:2] or entry[:2] in ("AA", "DD") for entry in entries):
        return ""  # never stage an unresolved merge
    files = [":(top,literal)" + entry[3:] for entry in entries if entry[:2] != "D "]
    if files and _git(cwd, "add", "--", *files)[0]:
        return ""
    title = " ".join(str(t.get("title") or "work in progress").split())[:60]
    options = [] if run_hooks else ["--no-verify"]
    if _git(cwd, "commit", *options, "-q", "-m", f"wip: {title} (cut off: {why})", timeout=60)[0]:
        return ""
    return _git(cwd, "rev-parse", "--short", "HEAD")[1]


def red_wip(tid: str, t: Thread, why: str) -> str | None:
    """Return a saved revision, '' for no work to save, or None to block a Red transfer. Outside store.lock."""
    cwd = str(t.get("cwd") or "")
    if not cwd:
        return ""
    folder = pathlib.Path(cwd).resolve()
    if not folder.is_dir():
        return None
    if not any((parent / ".git").exists() for parent in (folder, *folder.parents)):
        return ""  # plain folders share their files directly
    rc, status = _git(cwd, "status", "--porcelain", "--untracked-files=all")
    if rc or not status:
        return None if rc else ""
    from . import policy
    if agents.read_only(t) or any(policy.command_verdict(cmd, cwd).action not in ("allow", "none", "pass")
                                  for cmd in ("git add -A", "git commit -m wip")):
        return None
    sha = wip_commit(tid, t, why, run_hooks=True)
    rc, remaining = _git(cwd, "status", "--porcelain", "--untracked-files=all")
    return sha if sha and not rc and not remaining else None


TRANSCRIPT_MAX = 2_000_000         # bytes per thread; older lines are dropped from the front
TURNS = 8                          # turns the hand-over carries


def transcript_file(tid: str) -> Any:
    return config.DATA / "transcripts" / f"{re.sub(r'[^A-Za-z0-9_-]', '_', tid)}.jsonl"


def _clean_text(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


def record_turn(tid: str, msg: Message, engine: str, run: str) -> None:
    """The thread's portable transcript: one engine-neutral line per finished run (who asked what, what the agent
    answered, on which engine), so any engine can continue the thread from it."""
    if msg.get("state") not in ("answered", "failed") or msg.get("review"):
        return
    who = msg.get("principal") or "unknown"
    row = {"at": store.now(), "run": run, "engine": engine, "who": who, "message": str(msg.get("text") or "")[:4000],
           "answer": str(msg.get("answer") or "")[-6000:], "state": msg.get("state"),
           **({"account": msg.get("account") or "limit"} if msg.get("account") or msg.get("limit") else {})}
    f = transcript_file(tid)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(_clean_text(json.dumps(row, ensure_ascii=False)) + "\n")
        if f.stat().st_size > TRANSCRIPT_MAX:
            lines = f.read_text(encoding="utf-8").splitlines()
            f.write_text("\n".join(lines[len(lines) // 3:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def transcript(tid: str, n: int = TURNS) -> list[dict[str, Any]]:
    try:
        lines = transcript_file(tid).read_text(encoding="utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def history(tid: str) -> str:
    """The condensed history the next engine gets: the user's own messages in full (the newest 12), then the last
    turns of the transcript, whatever engine ran them."""
    mine = [m for m in store.state.get("messages") or [] if m.get("thread") == tid and m.get("principal") == "user"
            and not m.get("from_agent") and not m.get("auto") and not m.get("review") and m.get("state") != "deleted"]
    return plan.history_text(mine, transcript(tid), str(transcript_file(tid)))


def handover_note(tid: str, t: Thread, old: str, new: str, why: str, wip: str = "", branch: str = "",
                  *, from_cloud: bool = False, to_cloud: bool = False) -> str:
    """What the next engine reads before the message: why it took over, where the work stands, and the history."""
    return plan.note_text(old=old, new=new, why=why, clock=time.strftime("%H:%M"), goal=str(t.get("goal") or t.get("title") or ""),
                          cwd=str(t.get("cwd") or ""), done=str(t.get("done") or ""), left=str(t.get("left") or ""),
                          history=history(tid), wip=wip, branch=branch, to_cloud=to_cloud)


def take_note(t: Thread) -> str:
    """The note for the next run, once (runs.opening). Under the lock or in the run's start."""
    return str(t.pop("handoverNote", "") or "")


def _valid_branch(name: Any) -> str:
    b = str(name or "").strip().removeprefix("refs/heads/")
    if not b or PROTECTED.match(b) or any(c.isspace() for c in b):
        return ""
    return b


def _pr_branch(item: Any) -> str:
    if not isinstance(item, dict) or item.get("verified") is False:
        return ""
    return _valid_branch(item.get("headRefName") or item.get("branch"))


def _cloud_branch(tid: str, t: Thread) -> str:
    pushed = [b for b in ownbranches.pushed_newest(tid, n=ownbranches.MAX) if not PROTECTED.match(b)]
    if pushed:
        return pushed[0]
    # Fallback when no successful push was recorded on disk: check verified PR head ref / branch fields on the thread.
    candidates: list[str] = [
        _valid_branch(t.get("branch")),
        _valid_branch(t.get("prHeadRef")),
        _valid_branch(t.get("headRefName")),
        _pr_branch(t.get("pr")),
    ]
    for key in ("prs", "verifiedPrs"):
        items = t.get(key)
        if isinstance(items, list):
            for item in reversed(items):
                candidates.append(_pr_branch(item))
    candidates.append(_valid_branch(_moved(t).get("branch")))
    for f in reversed(_moves(t)):
        candidates.append(_valid_branch(f.get("branch")))
    picked = next((b for b in candidates if b), "")
    if picked:
        return picked
    # When no disk record exists for this thread (e.g. unit tests stubbing ownbranches.of directly), honor ownbranches.of.
    if not ownbranches.has_record(tid):
        own = sorted(b for b in ownbranches.of(tid) if not PROTECTED.match(b))
        if own:
            return own[-1]
    return ""


# ---- the move ------------------------------------------------------------------------------------------------------

def _start_again(t: Thread, msg: Message) -> None:
    """The account refuses the run's model, not its engine: the same message starts again there on another one."""
    from . import retries
    store.preserve_finished(msg, carry_authority=True)
    for key in ("limit", "account", "answer", "answeredAt", "cost", "live", "brokeOff", "incomplete"):
        msg.pop(key, None)
    msg.update(state="queued", now=True)
    retries.record(t, "failover", "model", retries.count(t, "failover") + 1, store.now())
    t["run"], t["needs"] = "idle", ""


def _asked_model(t: Thread) -> str:
    """The model the thread's last run asked for: its log's first line says it (usage.header)."""
    try:
        with open(str(t.get("log") or ""), encoding="utf-8", errors="replace") as f:
            head = json.loads(f.readline())
    except (OSError, ValueError):
        return ""
    return str(head.get("model") or "") if isinstance(head, dict) and head.get("type") == "board.run" else ""


def model_before(tid: str, t: Thread, msg: Message, sig: dict[str, Any]) -> bool:
    """msg's run ended because the account refuses its Claude model: the thread stays on Claude and the same message
    starts again on the model before it (config.CLAUDE_BEFORE). False for any other ending, and when no model is before
    it: then the thread follows its order. The account stays in either way. Under the lock."""
    if sig.get("kind") != "model" or account(str(sig.get("engine") or "")) != engines.CLAUDE or msg.get("state") != "failed":
        return False
    asked = _asked_model(t) or str(sig.get("model") or "")
    refuse_claude(str(sig.get("model") or asked), tid)
    use = config.claude_in(asked)
    if use == asked or t.get("hold"):
        return False
    if t.get("cloud"):
        cloud.off_refused(t)
    _start_again(t, msg)
    t["now"] = f"goes on on {use}: the account refuses {asked}"
    store.log_decision({"thread": tid, "decision": "model-refused", "from": asked, "to": use, "source": "rule",
                        **({"cloud": True} if t.get("cloud") else {}), "reason": t["now"], "inputs": {"run": msg.get("id")}})
    return True


def vm_parked(sig: dict[str, Any]) -> bool:
    """An Antigravity cloud VM limit (daily_compute or concurrent_env) while the operator's overflow policy is park:
    the thread waits for the reset or cooldown on its own engine and is never moved to another engine."""
    if not isinstance(sig, dict) or not sig.get("vmLimit"):
        return False
    from . import agy_vm_limit
    return agy_vm_limit.operator_settings()["overflow_policy"] == "park"


DAILY_WHY = "daily cloud VM limit"


def why_of(sig: dict[str, Any], default: str = "native history unavailable") -> str:
    """The ground of a signal in plain words: the daily cloud VM limit and the running-environment cap share a kind."""
    if sig.get("vmLimit") == "daily_compute":
        return DAILY_WHY
    return WHY.get(str(sig.get("kind")), default)


def vm_hold(tid: str, t: Thread, msg: Message, sig: dict[str, Any], answer: str = "") -> None:
    """A VM limit the thread waits out on its own engine: held until the signal's exact reset (daily_compute) or
    cooldown end (concurrent_env), never retried every few minutes, never marking the antigravity account out.
    Under the lock."""
    from . import limits
    msg["state"] = "failed"
    if answer:
        msg["answer"] = answer
    msg.pop("account", None)
    limits.hold(tid, t, msg, "run", when=str(sig.get("until") or ""))


def vm_refused(tid: str, t: Thread, msg: Message, err: Any, *,
               available_cloud: frozenset[str] | set[str] | None = None) -> bool:
    """plan_run refused a new cloud VM (agy_vm_limit.AgyVmLimitError). cloud_fallback and local_agy decisions move the
    thread on by its order (a thread in the cloud never goes to the local PC); otherwise, or when nothing takes it,
    it is held until the reset or cooldown with the whole refusal text. True when it moved. Under the lock."""
    d = err.decision
    kind = recognise.VM_DAILY if d.get("limitKind") == recognise.VM_DAILY else recognise.VM_CONCURRENT
    sig = {"engine": engines.ANTIGRAVITY, "kind": "capacity", "when": "", "scope": THREAD_SCOPE, "vmLimit": kind,
           "until": recognise.stamp(float(d.get("resetEpoch") or 0))}
    msg["state"], msg["answer"] = "failed", err.message
    if d.get("target") in ("cloud_fallback", "local_agy") and failover(tid, t, msg, sig, available_cloud=available_cloud):
        return True
    vm_hold(tid, t, msg, sig)
    return False


def failover(tid: str, t: Thread, msg: Message, sig: dict[str, Any], *,
             available_cloud: frozenset[str] | set[str] | None = None) -> bool:
    """msg's run ended at sig: when the user turned continuity on and an engine is next in line for the thread's kind,
    the thread moves there and the same message starts again (True). False leaves it to the wait for the reset.
    Under the lock. Callers holding store.lock pass pre-probed `available_cloud`."""
    if os.environ.get("BOARD_NO_FAILOVER", "").strip().lower() in ("1", "true", "yes", "on") or t.get("no_failover") is True or config.setting("failover_disabled") is True:
        return False
    if sig and model_before(tid, t, msg, sig):
        return True
    if t.get("adoptedPr") and not t.get("cloud"):
        return False  # Local repair threads keep their existing engine.
    from . import comeback, retries
    from_cloud = bool(t.get("cloud"))
    if sig and sig.get("kind") == "model" and sig.get("engine") == CODEX_NAME and not from_cloud \
            and not t.get("hold") and t.get("engine") == CODEX_NAME \
            and not config.own_model(t, CODEX_NAME):
        picked = config.codex_model(t)
        if picked != config.codex_model_last():
            # the account refuses the model chosen by size, not Codex: the same message starts again on the last-resort one
            config.refuse_codex_model(picked)
            _checked.clear()
            _start_again(t, msg)
            return True
    if not enabled() or not sig or (sig.get("kind") not in (*KINDS, *THREAD_KINDS) and not (from_cloud and sig.get("kind") == "observation")) or t.get("hold"):
        return False
    if sig["kind"] in KINDS and msg.get("state") not in ("failed", "answered", "stopped") and comeback.awaited(engine_of(t)):
        return False                       # before a start, on an old mark: the probe answers first whether it still holds
    if vm_parked(sig):
        return False                       # overflow policy park: a VM limit is waited out, even with failover on
    src_cloud = cloud.provider(t) if from_cloud else ""
    mark_sig = {**sig, "engine": src_cloud} if from_cloud and src_cloud else sig
    if sig["kind"] not in ("observation", *THREAD_KINDS) and sig.get("scope") != THREAD_SCOPE:  # a lost session or a given-up handoff is the thread's
        mark_out(mark_sig, tid)
    kind = kind_of(tid, t)
    if chain_spent(t, kind):
        exhaust(tid, t, msg, f"every engine in your {kind} order failed within {CHAIN_HOURS} h, the last with "
                             f"{why_of(sig)} on {src_cloud or t.get('engine') or engines.CLAUDE}",
                str(sig["kind"]))
        return False
    old = str(t.get("engine") or engines.CLAUDE)
    if wait_instead(sig):
        return False
    branch = _cloud_branch(tid, t) if from_cloud else ""
    cloud_only = from_cloud
    failed = src_cloud if from_cloud else old
    new = next_engine(t, failed, kind, tid, cloud_only=cloud_only, available_cloud=available_cloud)
    if not new:
        return False
    # Hard safety boundary: subscription cloud threads (including legacy Claude cloud sessions) never fall back onto
    # paid/metered pi or local PC.
    if cloud_only and (new not in cloud.PROVIDERS or new == src_cloud):
        return False
    why = "native history unavailable" if sig["kind"] == "observation" else why_of(sig)
    t.pop("chainExhausted", None)
    wip = "" if from_cloud else wip_commit(tid, t, why)
    keep_named(t)
    to_cloud = False
    if from_cloud:
        for k in cloud.KEYS:
            t.pop(k, None)
        t.update(cloud=True, cloudProvider=new)
        to_cloud = True
        old = src_cloud
    # a conversation can't move between engines (threads.change_engine): the new one starts fresh with a hand-over;
    # the old engine's conversation id stays, so a return can resume it
    t.pop(SIDS[new], None)
    new_model = _cloud_default_model(tid, t, new) if to_cloud else ("" if new == CODEX_NAME else model_for(new, t))
    t["engine"], t["model"], t["run"] = new, new_model, "idle"   # (local Codex: by size, config.codex_pick)
    t["handoverNote"] = handover_note(tid, t, old, new, why, wip, branch, from_cloud=from_cloud, to_cloud=to_cloud)
    moved = {"from": old, "to": new, "why": why, "kind": sig["kind"], "when": sig.get("when", ""),
             "until": sig.get("until", ""), "at": store.now(), "msg": msg.get("id"),
             **({"cloud": True} if to_cloud else {}),
             **({"wip": wip} if wip else {}), **({"branch": branch} if branch else {})}
    _record_move(t, moved)
    t["movedFrom"] = moved
    store.preserve_finished(msg, carry_authority=True)
    for key in ("limit", "account", "answer", "answeredAt", "cost", "live", "brokeOff", "incomplete"):
        msg.pop(key, None)
    retries.record(t, "failover", sig["kind"], retries.count(t, "failover") + 1, store.now())
    msg.update(state="queued", now=True, failoverFrom=old)
    t["needs"] = ""
    t["now"] = row_note(t)
    store.log_decision({"thread": tid, "decision": "failover", "from": old, "to": new, "kind": sig["kind"],
                        "order": kind, "resets": sig.get("when", ""), "source": "rule",
                        **({"cloud": True} if to_cloud else {}),
                        **({"wip": wip} if wip else {}), **({"branch": branch} if branch else {}),
                        "reason": f"{old} ended at its {why}; the user's {kind} order goes on with {new}",
                        "inputs": {"run": msg.get("id")}})
    return True


def orch_realign(t: Thread) -> bool:
    """The orchestrator's engine is not one the settings name (agents, continuity.order): it moves to the first engine
    of the configured list that is in and installed (else the first that is in; else it stays). True when moved. Under
    the lock, between runs."""
    from . import threads
    listed = agents.orch_engines()
    cur = engine_of(t)
    if not listed or t.get("orchListed") == listed or t.get("cloud"):
        return False                     # nothing is named, or the settings are as when this engine was chosen
    t["orchListed"] = listed
    if cur in listed:
        return False
    pick = next((e for e in listed if not is_out(e) and not agents.engine_missing(e)), "") \
        or next((e for e in listed if not is_out(e)), "")
    if not pick:
        return False
    engine, model, bad = agents.pick_engine(pick, None)
    tid = str(t.get("id") or "ORCH")     # ORCH, or Super (config.ORCH_LIKE), which runs on the same engines
    if bad or threads.change_engine(tid, engine, model, source="rule"):
        return False
    store.log_decision({"thread": tid, "decision": "orch-engine", "from": cur, "to": engine, "source": "rule",
                        "reason": f"the settings do not list {cur} for the orchestrator: it runs on {engine}"})
    return True


def decider_chain(failed: str) -> list[str]:
    """The engines the decision engine asks after `failed` ended at its limit: the user's "decider" order as written,
    without the one that failed (so its last engine is asked last, whichever one ran out), skipping engines that are
    out, over their cap or without their model; else Claude after Codex, as before."""
    if enabled() and order("decider"):
        return plan.decider_order(order("decider"), failed,
                                  lambda e: not is_out(e) and not over_cap(e) and not model_unavailable(e))
    return plan.decider_default(failed)


def review_engine(reviewed: str, want: str) -> str:
    """The engine an independent review runs on: never the one whose work it reviews when another can run here.
    want is the board's choice (the "review_engine" setting, or the board's own engine); when it is the reviewed
    engine, the next one of the user's "review" order (then Claude, Codex, Pi) that this PC can run, that isn't out
    and whose model is available."""
    reviewed = account(reviewed or engines.CLAUDE)
    if want != reviewed:
        return want
    for e in plan.review_candidates(order("review")):
        if e != reviewed and e in agents.ENGINES and not agents.engine_missing(e) and not is_out(e) \
                and not model_unavailable(e):
            return e
    return want


# ---- back again ----------------------------------------------------------------------------------------------------

def return_due(now: str | None = None) -> list[str]:
    """A moved thread goes back to the engine it came from once that engine is in again (its reset has passed and no
    other thread found it out since): always the orchestrator, other threads with "return": "return". Only between
    runs: the next message runs there, resuming its old conversation, told what happened meanwhile."""
    if not enabled():
        return []
    now = now or store.now()
    back: list[str] = []
    with store.lock:
        for tid, t in store.state["threads"].items():
            m = _moved(t)
            if not m.get("from") or not m.get("to") or m.get("from") == "cloud" or m.get("cloud") or t.get("cloud") or t.get("engine") != m.get("to"):
                continue
            if tid != "ORCH" and settings().get("return") != "return":
                continue
            if tid in store.procs or t.get("run") == "running" or t.get("status") == "done":
                continue
            if str(m.get("until") or _stamp(_secs(m.get("at") or now) + OUT_SECS.get(str(m.get("kind")), 1800))) > now \
                    or is_out(str(m["from"]), now):
                continue
            src = str(m["from"])
            listed = order(kind_of(tid, t))
            if listed and src not in listed:
                continue                         # the user took that engine out of the order since: it stays where it is
            if _kept_for_supervision(src, kind_of(tid, t)):
                continue                         # work never goes back to the supervisor while its reserve holds
            last = next((x for x in reversed(store.state["messages"]) if x["thread"] == tid and x.get("answer")
                         and x.get("state") == "answered" and not x.get("review")), None)
            t["engine"], t["model"] = src, model_for(src, t)
            t["handoverNote"] = (f"(board: while {src} was out, {m['to']} worked on this thread. Its last answer: "
                                 + (" ".join((last.get("answer") or "").split())[-1500:] if last else "none") +
                                 " Check the files before you go on.)")
            _record_move(t, {"from": m["to"], "to": src, "why": "back after the reset", "kind": "return", "at": now})
            t.pop("movedFrom", None)
            t["now"] = f"back on {src} after its reset"
            store.log_decision({"thread": tid, "decision": "failback", "from": m["to"], "to": src, "source": "rule",
                                "reason": f"{src} is in again after its reset"})
            back.append(tid)
    if back:
        store.save_and_push()
    return back


# ---- re-home: an engine that is back takes the threads stuck on one that is still out ----------------------------

def engine_of(t: Thread) -> str:
    """The engine whose account the thread's next run spends (a cloud thread: its provider's)."""
    return cloud.provider(t) if t.get("cloud") else str(t.get("engine") or engines.CLAUDE)


def _local(stamp: str, fmt: str = "%H:%M") -> str:
    return plan.local_clock(stamp, fmt)


def _when_text(stamp: str, now: str) -> str:
    """'11:01' for a time within the next day; '23 Dec' for a later one."""
    return plan.when_text(stamp, now)


def pending_message(tid: str, t: Thread) -> Message | None:
    """The message the thread's next run is for: the one its usage-limit wait would start again, else its next queued
    message, else its last run when that ended on an account notice. None when nothing waits to run."""
    lim = t.get("limit")
    mine = [m for m in store.state["messages"] if m.get("thread") == tid and m.get("state") != "deleted"
            and not m.get("review")]
    if isinstance(lim, dict) and lim.get("msg"):
        return next((m for m in mine if m.get("id") == lim.get("msg")), None)
    queued = [m for m in mine if m.get("state") == "queued"]
    if queued:
        return next((m for m in queued if m.get("now")), queued[0])
    last = mine[-1] if mine else None
    if last and last.get("state") == "failed" and (last.get("limit") or last.get("account")):
        return last
    return None


def rehome_one(tid: str, t: Thread, *, available_cloud: frozenset[str] | set[str] | None = None,
               now: str | None = None, pending_since: float | None = None) -> dict[str, Any]:
    """Moves one idle thread whose engine is out to the engine of the user's order that is in (or back) sooner. {}
    when it stays; else {"engine", "from", "back", "msg", "start"}: start is True when its message may start now,
    False when it waits (a usage-limit wait) for the new engine's reset. The background scan can supply a cutoff
    for pending work. Under the lock."""
    now = now or store.now()
    if not enabled() or tid == "ORCH" or t.get("kind") in ("probe", "review"):
        return {}                                    # the orchestrator, reviews and probes have their own fallbacks
    if t.get("adoptedPr") and not t.get("cloud"):
        return {}                                    # local repair threads keep their existing engine
    if t.get("status") == "done" or tid in store.procs or t.get("run") == "running" or t.get("deciding") \
            or t.get("hold"):
        return {}
    old = engine_of(t)
    if not is_out(old, now):
        return {}
    from . import comeback
    if comeback.awaited(old):
        return {}                                    # a mark from before this start: the probe answers first
    lim = t.get("limit")
    if isinstance(lim, dict) and (lim.get("rest") or lim.get("what") != "run" or lim.get("outage")):
        return {}                                    # a rest of the board's own, the decision engine's limit, or an
    #                                                  outage wait (limits.resume_due starts it, counted)
    msg = pending_message(tid, t)
    if not msg or msg.get("state") not in ("queued", "failed"):
        return {}
    if pending_since is not None:
        failed_at = _secs(msg.get("answeredAt") or "") if msg["state"] == "failed" else 0
        pending_at = failed_at or _secs(msg.get("at") or "")
        if not pending_at or pending_at < pending_since:
            return {}
    reset = max(back_at(old, now), str((lim or {}).get("until") or "") if isinstance(lim, dict) else "")
    if wait_instead({"kind": "limit", "until": reset}, _secs(now)):
        return {}                                    # it resets within the user's wait: it stays (and keeps its conversation)
    from_cloud = bool(t.get("cloud"))
    new, back = rehome_target(t, old, kind_of(tid, t), tid, before=reset, cloud_only=from_cloud,
                              available_cloud=available_cloud, now=now)
    if not new or (from_cloud and new not in cloud.PROVIDERS):
        return {}
    acc = (store.state.get("accounts") or {}).get(account(old)) or {}
    why = WHY.get(str(acc.get("kind") or "limit"), "usage limit")
    branch = _cloud_branch(tid, t) if from_cloud else ""
    keep_named(t)
    if from_cloud:
        for k in cloud.KEYS:
            t.pop(k, None)
        t.update(cloud=True, cloudProvider=new)
    t.pop(SIDS.get(new, ""), None)                   # a fresh conversation on the new engine, with the hand-over
    t["engine"] = new
    t["model"] = _cloud_default_model(tid, t, new) if from_cloud else ("" if new == CODEX_NAME else model_for(new, t))
    t["run"], t["needs"] = "idle", ""
    t.pop("limit", None)                             # the old engine's wait: it belongs to that account, not this one
    t["handoverNote"] = handover_note(tid, t, old, new, why, "", branch, from_cloud=from_cloud, to_cloud=from_cloud)
    note = f"next run on {new} at {_local(back or now)} ({old} out until {_when_text(reset, now)})"
    moved = {"from": old, "to": new, "why": why, "kind": "rehome", "when": str(acc.get("when") or ""),
             "until": reset, "at": now, "msg": msg.get("id"), "note": note, **({"back": back} if back else {}),
             **({"cloud": True} if from_cloud else {}), **({"branch": branch} if branch else {})}
    _record_move(t, moved)
    t["movedFrom"] = moved
    store.preserve_finished(msg, carry_authority=True)
    for key in ("limit", "account", "answer", "answeredAt", "cost", "live", "brokeOff", "incomplete"):
        msg.pop(key, None)
    msg.update(state="queued", now=True, failoverFrom=old)
    if back:
        # the new engine is out itself, but back sooner: the message waits for ITS reset (and a margin), not the old one's
        from . import limits
        t["limit"] = {"until": _stamp(_secs(back) + limits.MARGIN_SECS), "when": "", "msg": msg.get("id"), "what": "run",
                      "at": now, "engine": account(new), "prestart": True}
        t["parked"] = {"note": note, "at": now, "on": "outside",
                       "why": f"{old} is out until {_when_text(reset, now)}; {new} takes the thread once it is in. "
                              "Nothing for you to do"}
    else:
        t.pop("parked", None)
    from . import retries
    retries.record(t, "failover", "rehome", retries.count(t, "failover") + 1, t["limit"]["until"] if back else now)
    t["now"] = note
    store.log_decision({"thread": tid, "decision": "rehome", "from": old, "to": new, "source": "rule",
                        "resets": reset, "back": back, **({"cloud": True} if from_cloud else {}),
                        "reason": f"{old} is out until {reset}; {new} is " + (f"back at {back}" if back else "in now")
                                  + ": the thread moves on instead of waiting", "inputs": {"run": msg.get("id")}})
    return {"engine": new, "from": old, "back": back, "msg": msg, "start": not back}


def rehome_due(now: str | None = None) -> list[str]:
    """Called every few seconds by the board: every idle thread whose engine is out until later than another engine
    of the user's order is in (or back) moves there (rehome_one), with the hand-over note and a row note 'next run on
    claude at 11:01 (antigravity out until 23 Dec)'. failover() only picks an engine when a run ends; on 18 Dec every
    engine was out then, and when Claude came back nothing looked at the waiting threads again. The orchestrator's
    row hears 'claude is back: N threads moved to it' once per round and engine. Returns the threads moved."""
    if not enabled():
        return []
    now = now or store.now()
    try:
        max_age = float(settings().get("rehome_max_age_hours", REHOME_MAX_AGE_HOURS))
    except (TypeError, ValueError, OverflowError):
        max_age = REHOME_MAX_AGE_HOURS
    if not 0 <= max_age < float("inf"):
        max_age = REHOME_MAX_AGE_HOURS
    pending_since = _secs(now) - max_age * 3600 if max_age else None
    with store.lock:
        candidates = [tid for tid, t in store.state["threads"].items()
                      if t.get("cloud") and t.get("status") != "done" and is_out(engine_of(t), now)]
    ready = cloud.available_providers() if candidates else frozenset()     # (probed outside the lock)
    moved: list[tuple[str, dict[str, Any]]] = []
    with store.lock:
        for tid, t in list(store.state["threads"].items()):
            r = rehome_one(tid, t, available_cloud=ready, now=now, pending_since=pending_since)
            if r:
                moved.append((tid, r))
        by: dict[str, list[str]] = {}
        for tid, r in moved:
            by.setdefault(r["engine"], []).append(tid)
        for eng, tids in by.items():
            back = next((r["back"] for tid, r in moved if r["engine"] == eng), "")
            n = len(tids)
            head = f"{eng} is back: {n} thread{'s' if n != 1 else ''} moved to it" if not back else \
                f"{n} thread{'s' if n != 1 else ''} moved to {eng}: their next run is at {_local(back)}, once it is back"
            store.state.setdefault("restEvents", []).append(
                {"thread": tids[0], "kind": "rest",
                 "line": f"{head} ({', '.join(tids[:8])}{', …' if n > 8 else ''}), from engines that are still out. "
                         "Nothing for the user to do"})
    if not moved:
        return []
    store.save_and_push()
    from . import limits, runs
    limits.flush_rest_events()
    for tid, r in moved:
        if r["start"]:
            runs.start_run(tid, r["msg"])
    return [tid for tid, _ in moved]


# ---- visibility ----------------------------------------------------------------------------------------------------

def row_note(t: Thread) -> str:
    """What the thread's row shows after a move: 'moved from claude to codex: usage limit'."""
    m = _moved(t)
    return plan.row_note({**m, "to": m.get("to") or "", "why": m.get("why") or ""})


def count(state: dict[str, Any]) -> dict[str, int]:
    """Failovers per 'from>to', for the stats."""
    out: dict[str, int] = {}
    for t in (state.get("threads") or {}).values():
        for f in _moves(t) if isinstance(t, dict) else []:
            if f.get("kind") == "return":
                continue
            k = f"{f.get('from')}>{f.get('to')}"
            out[k] = out.get(k, 0) + 1
    return out
