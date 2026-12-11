"""Continuity: when an engine's account runs out, the thread moves on to the next engine instead of waiting.
The design is docs/continuity.md; this is its first slice: detection per engine, and the failover of a work thread's run.

  classify(engine, text)   what the end of a run says: a usage limit, a spent quota (credits, balance), a sign-in that
                           no longer holds, or nothing. Only a short text counts (a report that talks about limits is
                           none), and every engine has its own signatures, read from real notices (tests/fixtures/continuity)
  failover(tid, t, msg, sig)  the run that ended at one of them moves to the next engine of the user's order: the same
                           message starts again there, with a hand-over (where the thread stands, where the earlier
                           history is). A limit that resets soon is waited for instead (limits.hold, as before)

Off until the user turns it on in board-settings.json:
  "continuity": {"enabled": true, "order": {"work": ["claude", "codex", "pi"]}, "wait_minutes": 45}
ORCH, reviews and probes are left out here (docs/continuity.md has their part)."""
import re
import time
from typing import Any
from . import agents, config, store
from .shapes import Message, Thread

SIDS = {"claude": "ccid", "codex": "codex_sid", "pi": "pi_sid", "antigravity": "agy_sid"}   # (threads.ENGINE_SID)
MAX_TEXT = 600                     # a longer text is a report, not the CLI's notice
KINDS = ("limit", "quota", "auth")  # what ends a run on an account, not on the work

# (kind, signature) per engine. Real samples, each with a fixture: tests/fixtures/continuity/<engine>-<kind>*.txt
SIGNATURES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "claude": [
        ("limit", re.compile(r"(?i)\b(?:hit|reached)\s+(?:your|the)\s+(?:[\w-]+\s+){0,3}limit\b|"    # limits.NOTICE:
                             r"\b(?:usage|session|weekly|[\w-]+-hour)\s+limit\s+(?:reached|hit|exceeded)\b")),  # "You've hit your 5-hour limit"
        ("limit", re.compile(r"(?i)\bout of usage credits\b.{0,40}\brate_limit\b")),
        ("quota", re.compile(r"(?i)\bcredit balance is too low\b")),
        ("auth", re.compile(r"(?i)\b(?:invalid api key|please run /login|oauth token (?:has )?expired|"
                            r"not logged in|authentication_error)\b")),
    ],
    "codex": [
        ("limit", re.compile(r"(?i)\bhit your usage limit\b")),       # "... try again at Dec 10th, 2026 10:40 AM."
        ("quota", re.compile(r"(?i)\b(?:insufficient_quota|exceeded your current quota)\b")),
        ("auth", re.compile(r"(?i)\b(?:provided authentication token is expired|401 unauthorized|"
                            r"not logged in|please (?:run )?codex login|refresh token (?:was )?(?:already used|expired))\b")),
    ],
    "pi": [   # Pi passes the provider's error on as "<status>: {json}" (OpenRouter for DeepSeek on this PC)
        ("limit", re.compile(r"(?i)\bhit your (?:[\w-]+\s+){0,2}usage limit\b")),     # its ChatGPT provider
        ("quota", re.compile(r"(?i)^402:|\b(?:insufficient (?:credits|balance)|exceed your available credits)\b")),
        ("auth", re.compile(r"(?i)^401:|\b(?:provided authentication token is expired|no auth credentials found|"
                            r"invalid api key|authentication fails)\b")),
    ],
    "antigravity": [   # Gemini-style errors and the codes named in its binary: to be confirmed on real samples
        ("quota", re.compile(r"(?i)\b(?:quota exceeded for quota metric|\w*user_quota_exhausted)\b")),
        ("limit", re.compile(r"(?i)\b(?:resource_exhausted|model_capacity_exhausted|exhausted your capacity|"
                             r"quota (?:will )?reset)\b")),
        ("auth", re.compile(r"(?i)\b(?:unauthenticated|please (?:sign|log) ?in|login required)\b")),
    ],
}
SIGNATURES["cloud"] = SIGNATURES["claude"]       # a cloud session is Claude: the runner writes its lines as Claude's

IN_MINUTES = re.compile(r"(?i)\b(?:try again|reset)s?\s+(?:in|after)\s+~?(?:(?P<h>\d+)\s*h)?\s*(?:(?P<m>\d+)\s*(?:m|min))?")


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
                return {"engine": engine, "kind": kind, "when": rel.group(0).strip(),
                        "until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + secs))}
            when = limits.notice(text) if kind == "limit" else ""
            when = "" if when == "unknown time" else when
            return {"engine": engine, "kind": kind, "when": when, "until": limits.until(when) if when else ""}
    return {}


def settings() -> dict[str, Any]:
    s = config.setting("continuity", {})
    return s if isinstance(s, dict) else {}


def order(kind: str = "work") -> list[str]:
    """The user's failover order for this kind of thread; only engines the board knows."""
    o = (settings().get("order") or {}).get(kind) or []
    return [e for e in o if isinstance(e, str) and e in agents.ENGINES] if isinstance(o, list) else []


def wait_instead(sig: dict[str, Any], now: float | None = None) -> bool:
    """A limit that resets within wait_minutes is waited for: the thread stays on its engine (and its conversation)."""
    if sig.get("kind") != "limit" or not sig.get("until"):
        return False
    try:
        at = time.mktime(time.strptime(sig["until"], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except ValueError:
        return False
    mins = float(settings().get("wait_minutes", 45) or 0)
    return at - (time.time() if now is None else now) <= mins * 60


def next_engine(t: Thread, failed: str) -> str:
    """The first engine after the failed one in the user's order that this PC can run and that isn't out itself."""
    o = order("work")
    out = {f.get("from") for f in t.get("failovers") or [] if str(f.get("until") or "9") > store.now()}
    rest = o[o.index(failed) + 1:] if failed in o else []
    return next((e for e in rest if e not in out and e != failed and not agents.engine_missing(e)), "")


def failover(tid: str, t: Thread, msg: Message, sig: dict[str, Any]) -> bool:
    """msg's run ended at sig: when the user turned continuity on and an engine is next in line, the thread moves
    there and the same message starts again (True). False leaves it to the wait for the reset. Under the lock."""
    if not settings().get("enabled") or not sig or tid == "ORCH" or t.get("kind") in ("probe", "review") \
            or msg.get("review") or t.get("cloud") or t.get("hold") or t.get("held"):
        return False
    old = str(t.get("engine") or "claude")
    if wait_instead(sig):
        return False
    new = next_engine(t, old)
    if not new:
        return False
    model = config.codex_model() if new == "codex" else ""
    # as threads.change_engine does (threads imports runs, which imports this module): a conversation can't move
    # between engines, so the new one starts fresh and gets the hand-over (runs.start_run)
    t.pop(SIDS[new], None)
    t["engine"], t["model"], t["run"] = new, model, "idle"
    why = {"limit": "usage limit", "quota": "quota spent", "auth": "sign-in failed"}[sig["kind"]]
    moved = {"from": old, "to": new, "why": why, "kind": sig["kind"], "when": sig.get("when", ""),
             "until": sig.get("until", ""), "at": store.now(), "msg": msg.get("id")}
    t.setdefault("failovers", []).append(moved)
    t["movedFrom"] = moved
    for key in ("limit", "answer", "answeredAt", "cost", "live", "brokeOff"):
        msg.pop(key, None)
    msg.update(state="queued", now=True, failoverFrom=old)
    t["needs"] = ""
    t["now"] = f"moved from {old} to {new}: {why}"
    store.log_decision({"thread": tid, "decision": "failover", "from": old, "to": new, "kind": sig["kind"],
                        "resets": sig.get("when", ""), "source": "rule",
                        "reason": f"{old} ended at its {why}; the user's order goes on with {new}",
                        "inputs": {"run": msg.get("id")}})
    return True


def row_note(t: Thread) -> str:
    """What the thread's row shows after a move: 'moved from claude to codex: usage limit'."""
    m = t.get("movedFrom") or {}
    return f"moved from {m['from']} to {m['to']}: {m['why']}" if m.get("from") else ""


def count(state: dict[str, Any]) -> dict[str, int]:
    """Failovers per 'from>to', for the stats."""
    out: dict[str, int] = {}
    for t in (state.get("threads") or {}).values():
        for f in t.get("failovers") or []:
            k = f"{f.get('from')}>{f.get('to')}"
            out[k] = out.get(k, 0) + 1
    return out

