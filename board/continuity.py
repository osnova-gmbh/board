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

Off until the user turns it on in board-settings.json:
  "continuity": {"enabled": true, "order": {"work": ["claude", "codex", "pi"], "orch": ["claude", "codex"],
                 "decider": ["codex", "claude", "pi"], "review": ["claude", "codex"], "probe": ["claude", "codex"]},
                 "wait_minutes": 45, "return": "stay"}"""
import json
import os
import pathlib
import re
import subprocess
import time
from typing import Any
from . import agents, cloud, config, ownbranches, store, usage
from .shapes import Message, Thread

SIDS = {"claude": "ccid", "codex": "codex_sid", "pi": "pi_sid", "antigravity": "agy_sid"}   # (threads.ENGINE_SID)
ACCOUNT = {"cloud": "claude"}        # a cloud session spends the Claude account
MAX_TEXT = 600                       # a longer text is a report, not the CLI's notice
KINDS = ("limit", "quota", "auth", "model")   # what ends a run on an account or its setting, not on the work
WHY = {"limit": "usage limit", "quota": "quota spent", "auth": "sign-in failed", "model": "model refused"}
OUT_SECS = {"limit": 1800, "quota": 6 * 3600, "auth": 6 * 3600, "model": 6 * 3600}   # out this long when no reset is named
WAIT_MINUTES = 45
UNCLASSIFIED = "unclassified-endings.jsonl"

# (kind, signature) per engine. Real samples, each with a fixture: tests/fixtures/continuity/<engine>-<kind>*.json
SIGNATURES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "claude": [
        # limits.NOTICE (the same pattern; limits imports runs, which imports this module): "You've hit your 5-hour limit"
        ("limit", re.compile(r"(?i)\b(?:hit|reached)\s+(?:your|the)\s+(?:[\w-]+\s+){0,3}limit\b|"
                             r"\b(?:usage|session|weekly|[\w-]+-hour)\s+limit\s+(?:reached|hit|exceeded)\b")),
        ("limit", re.compile(r"(?i)\bout of usage credits\b.{0,40}\brate_limit\b")),
        ("quota", re.compile(r"(?i)\bcredit balance is too low\b")),
        ("auth", re.compile(r"(?i)\b(?:invalid api key|please run /login|oauth token (?:has )?expired|"
                            r"not logged in|authentication_error)\b")),
        ("model", re.compile(r"(?i)\b(?:issue with the selected model|not_found_error\b.{0,60}\bmodel)\b")),
    ],
    "codex": [
        ("limit", re.compile(r"(?i)\bhit your usage limit\b")),       # "... try again at Dec 10th, 2026 10:40 AM."
        ("quota", re.compile(r"(?i)\b(?:insufficient_quota|exceeded your current quota)\b")),
        ("auth", re.compile(r"(?i)\b(?:provided authentication token is expired|401 unauthorized|"
                            r"not logged in|please (?:run )?codex login|refresh token (?:was )?(?:already used|expired))\b")),
        ("model", re.compile(r"(?i)\b(?:model is not supported when using codex|model_not_in_accessible_catalog)\b|"
                             r"'[\w.-]+' model is not supported")),
    ],
    "pi": [   # Pi passes the provider's error on as "<status>: {json}" (OpenRouter for DeepSeek on this PC)
        ("limit", re.compile(r"(?i)\bhit your (?:[\w-]+\s+){0,2}usage limit\b")),     # its ChatGPT provider
        ("quota", re.compile(r"(?i)^402:|\b(?:insufficient (?:credits|balance)|exceed your available credits)\b")),
        ("auth", re.compile(r"(?i)^401:|\b(?:provided authentication token is expired|no auth credentials found|"
                            r"invalid api key|authentication fails)\b")),
        ("model", re.compile(r"(?i)^404:.{0,40}\b(?:no allowed providers are available for the selected model|"
                             r"model .{0,40}not found)")),
    ],
    "antigravity": [   # the agy CLI's own wording (its engine's runner and tests), and codes named in its binary
        ("quota", re.compile(r"(?i)\b(?:quota exceeded for quota metric|\w*user_quota_exhausted)\b")),
        ("limit", re.compile(r"(?i)\b(?:reached your (?:[\w-]+\s+)?quota limit|exhausted (?:your|the) quota|"
                             r"out of quota|resource_exhausted|model_capacity_exhausted|exhausted your capacity|"
                             r"quota (?:will )?reset)\b")),
        ("auth", re.compile(r"(?i)\b(?:authentication required|unauthenticated|please (?:sign|log) ?in|"
                            r"login required)\b")),
    ],
}
SIGNATURES["cloud"] = SIGNATURES["claude"]       # a cloud session is Claude: the runner writes its lines as Claude's

IN_MINUTES = re.compile(r"(?i)\b(?:try again|reset)s?\s+(?:in|after)\s+~?(?:(?P<h>\d+)\s*h)?\s*(?:(?P<m>\d+)\s*(?:m|min))?")


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def _secs(stamp: str) -> float:
    try:
        return time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except (TypeError, ValueError):
        return 0.0


# ---- detection -----------------------------------------------------------------------------------------------------

def classify(engine: str, text: str | None) -> dict[str, Any]:
    """{} when text is no account notice of this engine; else {"engine", "kind", "when", "until"}: kind one of KINDS,
    when the reset as the notice says it ('' when it names none), until when the board would try this engine again."""
    from . import limits                        # (limits imports runs, which imports this module)
    text = " ".join((text or "").split())
    text = re.sub(r"^the run ended with an error:\s*", "", text)        # how the Pi runner reports a model error
    if not text or len(text) > MAX_TEXT:
        return {}
    for kind, sig in SIGNATURES.get(engine, []):
        if sig.search(text):
            rel = IN_MINUTES.search(text)
            if rel and (rel.group("h") or rel.group("m")):
                secs = int(rel.group("h") or 0) * 3600 + int(rel.group("m") or 0) * 60
                return {"engine": engine, "kind": kind, "when": rel.group(0).strip(), "until": _stamp(time.time() + secs)}
            when = limits.notice(text) if kind == "limit" else ""
            when = "" if when == "unknown time" else when
            return {"engine": engine, "kind": kind, "when": when, "until": limits.until(when) if when else ""}
    return {}


def log_errors(log: str | None) -> list[str]:
    """The CLI's own error messages at the end of a run's log ({"type": "error"} and turn.failed lines), last first.
    A message that is itself JSON (Codex passes the API's error on) gives its inner message too."""
    if not log:
        return []
    try:
        with open(log, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 16000))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    out: list[str] = []
    for line in tail.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        m = ev.get("message") if ev.get("type") == "error" else \
            (ev.get("error") or {}).get("message") if ev.get("type") == "turn.failed" and isinstance(ev.get("error"), dict) else None
        if isinstance(m, str) and m:
            out.append(m)
            try:
                inner = json.loads(m)
                im = ((inner.get("error") or {}) if isinstance(inner, dict) else {}).get("message")
                if isinstance(im, str) and im:
                    out.append(im)
            except ValueError:
                pass
    return list(reversed(out))


def from_log(engine: str, log: str | None) -> dict[str, Any]:
    """The first account notice among the log's own error events, or {}."""
    for m in log_errors(log):
        s = classify(engine, m)
        if s:
            return s
    return {}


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
    """The user's failover order for this kind of thread; only engines the board knows."""
    o = (settings().get("order") or {}).get(kind) or []
    return [e for e in o if isinstance(e, str) and e in agents.ENGINES] if isinstance(o, list) else []


def wait_instead(sig: dict[str, Any], now: float | None = None) -> bool:
    """A limit that resets within wait_minutes is waited for: the thread stays on its engine (and its conversation)."""
    if sig.get("kind") != "limit" or not sig.get("until"):
        return False
    at = _secs(sig["until"])
    if not at:
        return False
    mins = float(settings().get("wait_minutes", WAIT_MINUTES) or 0)
    return at - (time.time() if now is None else now) <= mins * 60


def account(engine: str) -> str:
    return ACCOUNT.get(engine, engine)


def mark_out(sig: dict[str, Any], tid: str = "") -> bool:
    """The engine's account is out for every thread until its reset (or OUT_SECS when the notice names none). The
    orchestrator's row hears about it once per engine going out, not once per thread (limits.flush_rest_events).
    True when it was in until now. Under the lock."""
    eng = account(str(sig.get("engine") or ""))
    if not eng:
        return False
    new = not is_out(eng)
    # a notice that names no reset (the decision engine's "usage limit" with no time) never pushes out a reset an earlier
    # notice named: the engine was marked out until that time, and a guess of 30 minutes from now could be later
    held = str(((store.state.get("accounts") or {}).get(eng) or {}).get("until") or "") if not new else ""
    until = sig.get("until") or held or _stamp(time.time() + OUT_SECS.get(str(sig.get("kind")), 1800))
    store.state.setdefault("accounts", {})[eng] = {"kind": sig.get("kind"), "until": until, "at": store.now(),
                                                   "when": sig.get("when", "")}
    if new and tid and tid != "ORCH":
        at = time.strftime("%H:%M", time.localtime(_secs(until))) if _secs(until) else "its reset"
        store.state.setdefault("restEvents", []).append(
            {"thread": tid, "kind": "rest",
             "line": f"{eng} is out ({WHY.get(str(sig.get('kind')), 'usage limit')}) until {at}: its threads move to "
                     "the next engine of the user's order, or wait for the reset. Nothing for the user to do"
                     + (" unless it is a sign-in or a model setting" if sig.get("kind") in ("auth", "model") else "")})
    return new


def is_out(engine: str, now: str | None = None) -> bool:
    a = (store.state.get("accounts") or {}).get(account(engine))
    return isinstance(a, dict) and str(a.get("until") or "") > (now or store.now())


def clear(engine: str) -> None:
    """A run on the engine worked: its account is in again. Under the lock."""
    acc = store.state.get("accounts") or {}
    if account(engine) in acc:
        acc.pop(account(engine), None)


PAID = ("pi", "antigravity")        # billed per token: they get the user's cost caps


def spent(engine: str, tid: str = "", runs: dict[str, dict[str, Any]] | None = None,
          now: float | None = None) -> tuple[float, float]:
    """(USD this engine spent on the thread, USD it spent in the last 24 hours), from the usage ledger."""
    if runs is None:
        runs, _ = usage.load()
    now = time.time() if now is None else now
    mine = day = 0.0
    for r in runs.values():
        if r.get("engine") != engine or not isinstance(r.get("cost"), (int, float)):
            continue
        if tid and r.get("thread") == tid:
            mine += float(r["cost"])
        if isinstance(r.get("at"), (int, float)) and now - float(r["at"]) < 86400:
            day += float(r["cost"])
    return mine, day


def over_cap(engine: str, tid: str = "") -> str:
    """Why a paid engine may not take this thread ('' when it may): its cost cap for the thread or the day is reached."""
    if engine not in PAID:
        return ""
    caps = ((settings().get("cost_caps_usd") or {}).get(engine) or {})
    if not isinstance(caps, dict) or not caps:
        return ""
    try:
        mine, day = spent(engine, tid)
    except Exception:
        return ""
    for key, have in (("per_thread", mine), ("per_day", day)):
        cap = caps.get(key)
        if isinstance(cap, (int, float)) and have >= cap:
            return f"{engine} reached its cost cap {key.replace('_', ' ')} (USD {have:.2f} of {cap:.2f})"
    return ""


CODEX_MODELS = pathlib.Path.home() / ".codex" / "models_cache.json"   # the models this account may use, as Codex last fetched them
PI_AUTH = pathlib.Path.home() / ".pi" / "agent" / "auth.json"        # the providers Pi is signed in to (names only are read)
_checked: dict[tuple[str, str], tuple[float, str]] = {}
CHECK_SECS = 600


def model_unavailable(engine: str, model: str = "") -> str:
    """Why the engine's model can't run here ('' when it can, or when nothing says otherwise). Cheap and without a
    model call: Codex's own list of the account's models (a model missing from it is refused, 11 Dec: gpt-6-astra),
    and for Pi whether it is signed in to the model's provider (its auth file's names, or the provider's API key in
    the environment). Kept CHECK_SECS."""
    if engine == "codex":
        model = model or config.codex_model()
    elif engine == "pi":
        model = model or config.pi_model()
    else:
        return ""
    key, now = (engine, model), time.time()
    hit = _checked.get(key)
    if hit and now - hit[0] < CHECK_SECS:
        return hit[1]
    why = ""
    try:
        if engine == "codex" and CODEX_MODELS.is_file():
            slugs = {m.get("slug") for m in json.loads(CODEX_MODELS.read_text(encoding="utf-8")).get("models") or []
                     if isinstance(m, dict)}
            if slugs and model not in slugs:
                why = f"codex: the account's model list has no {model} (it has {', '.join(sorted(s for s in slugs if s))})"
        elif engine == "pi" and "/" in model:
            provider = model.split("/", 1)[0]
            names = set(json.loads(PI_AUTH.read_text(encoding="utf-8"))) if PI_AUTH.is_file() else set()
            env = re.sub(r"[^A-Z0-9]", "_", provider.upper()) + "_API_KEY"
            if provider not in names and not os.environ.get(env):
                why = f"pi isn't signed in to {provider} (no {env} either)"
    except (OSError, ValueError, AttributeError, TypeError):
        why = ""
    _checked[key] = (now, why)
    return why


def next_engine(t: Thread, failed: str, kind: str = "work", tid: str = "") -> str:
    """The next engine after the failed one in the user's order (then from its start) that this PC can run, that
    isn't out itself, whose model is available and that is within its cost cap; '' when none is left."""
    o = order(kind)
    out = {f.get("from") for f in t.get("failovers") or [] if str(f.get("until") or "") > store.now()}
    at = o.index(failed) if failed in o else -1
    if at < 0:
        return ""                                    # an engine the user didn't put in the order: wait for it
    ro = agents.read_only(t)
    for e in o[at + 1:] + o[:at]:
        if ro and e not in READ_ONLY_ENGINES:
            continue                                 # a read-only thread never moves where it could write
        if e != failed and e not in out and not is_out(e) and not agents.engine_missing(e) and not over_cap(e, tid) \
                and not model_unavailable(e, model_for(e, t)):
            return e
    return ""


# the engines whose runs the board keeps read-only for plan mode and probes: Claude (plan mode, no edit tools), Codex
# (its read-only sandbox, agents.codex_exec_args), Pi (read tools only), Antigravity (its plan mode). An engine added
# later moves no read-only thread until it is named here
READ_ONLY_ENGINES = ("claude", "codex", "pi", "antigravity")


def model_for(engine: str, t: Thread) -> str:
    if engine == "codex":
        return config.codex_model()
    return ""


# ---- the hand-over -------------------------------------------------------------------------------------------------

def _git(cwd: str, *args: str, timeout: float = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return p.returncode, (p.stdout or "").strip()


PROTECTED = re.compile(r"^(?:main|master|staging|production|prod|release(?:[/-].*)?)$")


def wip_commit(tid: str, t: Thread, why: str) -> str:
    """The run was cut off mid-change: its work in progress is committed on the thread's own branch (never main,
    master, staging or a release branch, never a branch the thread didn't make), naming only the files git lists as
    changed. Returns the commit's short sha, or '' when nothing was committed."""
    cwd = str(t.get("cwd") or "")
    if not cwd:
        return ""
    rc, branch = _git(cwd, "branch", "--show-current")
    if rc or not branch or PROTECTED.match(branch) or branch not in ownbranches.of(tid):
        return ""
    rc, status = _git(cwd, "status", "--porcelain", "--untracked-files=all")
    if rc or not status:
        return ""
    files = []
    for line in status.splitlines():
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        files.append(path.strip().strip('"'))
    if not files or _git(cwd, "add", "--", *files)[0]:
        return ""
    title = " ".join(str(t.get("title") or "work in progress").split())[:60]
    if _git(cwd, "commit", "-q", "-m", f"wip: {title} (cut off: {why})", timeout=60)[0]:
        return ""
    return _git(cwd, "rev-parse", "--short", "HEAD")[1]


TRANSCRIPT_MAX = 2_000_000         # bytes per thread; older lines are dropped from the front
TURNS = 8                          # turns the hand-over carries


def transcript_file(tid: str) -> Any:
    return config.DATA / "transcripts" / f"{re.sub(r'[^A-Za-z0-9_-]', '_', tid)}.jsonl"


def record_turn(tid: str, msg: Message, engine: str, run: str) -> None:
    """The thread's portable transcript: one engine-neutral line per finished run (who asked what, what the agent
    answered, on which engine), so any engine can continue the thread from it."""
    if msg.get("state") not in ("answered", "failed") or msg.get("review"):
        return
    who = "board" if msg.get("by_orch") or msg.get("auto") else "agent" if msg.get("from_agent") else "user"
    row = {"at": store.now(), "run": run, "engine": engine, "who": who, "message": str(msg.get("text") or "")[:4000],
           "answer": str(msg.get("answer") or "")[-6000:], "state": msg.get("state"),
           **({"account": msg.get("account") or "limit"} if msg.get("account") or msg.get("limit") else {})}
    f = transcript_file(tid)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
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
    mine = [m for m in store.state.get("messages") or [] if m.get("thread") == tid and not m.get("by_orch")
            and not m.get("from_agent") and not m.get("auto") and not m.get("review") and m.get("state") != "deleted"]
    parts = []
    if mine:
        parts.append("THE USER'S MESSAGES IN THIS THREAD (oldest first):\n" + "\n".join(
            f"- {str(m.get('at') or '')[:16]}: {' '.join(str(m.get('text') or '').split())[:1500]}" for m in mine[-12:]))
    turns = transcript(tid)
    if turns:
        parts.append(f"THE LAST {len(turns)} TURNS (the board's transcript, {transcript_file(tid)}):\n" + "\n".join(
            f"- [{r.get('engine')}, {str(r.get('at') or '')[:16]}] {r.get('who')}: "
            f"{' '.join(str(r.get('message') or '').split())[:300]}\n  answer: "
            f"{' '.join(str(r.get('answer') or '').split())[-800:]}" for r in turns))
    return "\n\n".join(parts)


def handover_note(tid: str, t: Thread, old: str, new: str, why: str, wip: str = "", branch: str = "") -> str:
    """What the next engine reads before the message: why it took over, where the work stands, and the history."""
    parts = [f"(board: {old} ended at its {why} at {time.strftime('%H:%M')}; you continue the same thread on {new}. "
             "Don't redo or undo what is done: check the files and the history first.)",
             f"GOAL: {t.get('goal') or t.get('title') or ''}",
             f"WHERE: {t.get('cwd') or ''}" + (f" · done so far: {t.get('done')}" if t.get("done") else "")
             + (f" · left: {t.get('left')}" if t.get("left") else "")]
    h = history(tid)
    if h:
        parts.append(h)
    if wip:
        parts.append(f"(board: the work in progress was committed on the thread's branch as {wip}.)")
    if branch:
        parts.append(f"(board: the thread ran in a cloud session; its work is pushed to branch {branch} on origin. "
                     f"Fetch it first (git fetch origin {branch}) and continue on it in a worktree of its own; anything "
                     "after its last push is lost.)")
    return "\n".join(parts)


def take_note(t: Thread) -> str:
    """The note for the next run, once (runs.opening). Under the lock or in the run's start."""
    return str(t.pop("handoverNote", "") or "")


def _cloud_branch(tid: str, t: Thread) -> str:
    own = sorted(b for b in ownbranches.of(tid) if not PROTECTED.match(b))
    return own[-1] if own else ""


# ---- the move ------------------------------------------------------------------------------------------------------

def failover(tid: str, t: Thread, msg: Message, sig: dict[str, Any]) -> bool:
    """msg's run ended at sig: when the user turned continuity on and an engine is next in line for the thread's kind,
    the thread moves there and the same message starts again (True). False leaves it to the wait for the reset.
    Under the lock."""
    if not enabled() or not sig or sig.get("kind") not in KINDS or t.get("hold") or t.get("held"):
        return False
    mark_out(sig, tid)
    kind = kind_of(tid, t)
    old = str(t.get("engine") or "claude")
    if wait_instead(sig):
        return False
    from_cloud = bool(t.get("cloud"))
    new = next_engine(t, "claude" if from_cloud else old, kind, tid)
    if not new:
        return False
    why = WHY[str(sig["kind"])]
    wip = "" if from_cloud else wip_commit(tid, t, why)
    branch = ""
    if from_cloud:
        branch = _cloud_branch(tid, t)
        for k in cloud.KEYS:
            t.pop(k, None)                       # on this PC from now on (cloud.set_cloud, off)
        old = "cloud"
    # a conversation can't move between engines (threads.change_engine): the new one starts fresh with a hand-over;
    # the old engine's conversation id stays, so a return can resume it
    t.pop(SIDS[new], None)
    t["engine"], t["model"], t["run"] = new, model_for(new, t), "idle"
    t["handoverNote"] = handover_note(tid, t, old, new, why, wip, branch)
    moved = {"from": old, "to": new, "why": why, "kind": sig["kind"], "when": sig.get("when", ""),
             "until": sig.get("until", ""), "at": store.now(), "msg": msg.get("id"),
             **({"wip": wip} if wip else {}), **({"branch": branch} if branch else {})}
    t.setdefault("failovers", []).append(moved)
    t["movedFrom"] = moved
    for key in ("limit", "account", "answer", "answeredAt", "cost", "live", "brokeOff"):
        msg.pop(key, None)
    msg.update(state="queued", now=True, failoverFrom=old)
    t["needs"] = ""
    t["now"] = row_note(t)
    store.log_decision({"thread": tid, "decision": "failover", "from": old, "to": new, "kind": sig["kind"],
                        "order": kind, "resets": sig.get("when", ""), "source": "rule",
                        **({"wip": wip} if wip else {}), **({"branch": branch} if branch else {}),
                        "reason": f"{old} ended at its {why}; the user's {kind} order goes on with {new}",
                        "inputs": {"run": msg.get("id")}})
    return True


def decider_chain(failed: str) -> list[str]:
    """The engines the decision engine asks after `failed` ended at its limit: the user's "decider" order as written,
    without the one that failed (so its last engine is asked last, whichever one ran out), skipping engines that are
    out, over their cap or without their model; else Claude after Codex, as before."""
    if enabled() and order("decider"):
        return [e for e in order("decider") if e != failed and not is_out(e) and not over_cap(e)
                and not model_unavailable(e)]
    return ["claude"] if failed == "codex" else []


def review_engine(reviewed: str, want: str) -> str:
    """The engine an independent review runs on: never the one whose work it reviews when another can run here.
    want is the board's choice (the "review_engine" setting, or the board's own engine); when it is the reviewed
    engine, the next one of the user's "review" order (then claude, codex, pi) that this PC can run, that isn't out
    and whose model is available."""
    reviewed = account(reviewed or "claude")
    if want != reviewed:
        return want
    for e in [*order("review"), "claude", "codex", "pi"]:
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
            m = t.get("movedFrom") or {}
            if not m.get("from") or m.get("from") == "cloud" or t.get("engine") != m.get("to"):
                continue
            if tid != "ORCH" and settings().get("return") != "return":
                continue
            if tid in store.procs or t.get("run") == "running" or t.get("status") == "done":
                continue
            if str(m.get("until") or _stamp(_secs(m.get("at") or now) + OUT_SECS.get(str(m.get("kind")), 1800))) > now \
                    or is_out(str(m["from"]), now):
                continue
            src = str(m["from"])
            last = next((x for x in reversed(store.state["messages"]) if x["thread"] == tid and x.get("answer")
                         and x.get("state") == "answered" and not x.get("review")), None)
            t["engine"], t["model"] = src, model_for(src, t)
            t["handoverNote"] = (f"(board: while {src} was out, {m['to']} worked on this thread. Its last answer: "
                                 + (" ".join((last.get("answer") or "").split())[-1500:] if last else "none") +
                                 " Check the files before you go on.)")
            t.setdefault("failovers", []).append({"from": m["to"], "to": src, "why": "back after the reset",
                                                  "kind": "return", "at": now})
            t.pop("movedFrom", None)
            t["now"] = f"back on {src} after its reset"
            store.log_decision({"thread": tid, "decision": "failback", "from": m["to"], "to": src, "source": "rule",
                                "reason": f"{src} is in again after its reset"})
            back.append(tid)
    if back:
        store.save_and_push()
    return back


# ---- visibility ----------------------------------------------------------------------------------------------------

def row_note(t: Thread) -> str:
    """What the thread's row shows after a move: 'moved from claude to codex: usage limit'."""
    m = t.get("movedFrom") or {}
    return f"moved from {m['from']} to {m['to']}: {m['why']}" if m.get("from") else ""


def count(state: dict[str, Any]) -> dict[str, int]:
    """Failovers per 'from>to', for the stats."""
    out: dict[str, int] = {}
    for t in (state.get("threads") or {}).values():
        for f in t.get("failovers") or []:
            if f.get("kind") == "return":
                continue
            k = f"{f.get('from')}>{f.get('to')}"
            out[k] = out.get(k, 0) + 1
    return out
