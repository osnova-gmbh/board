"""Rule proposals for questions that keep coming back (docs/levers.md levers 3 and 6).

Sources, read-only: the ask-user and pause entries in data/decisions.jsonl that carry a policy class (CLASS:) and a
yes the user already gave (USER SAID:), and the permission cards the user answered (allowed or denied). One kind is a
policy class plus the user's answer. When one kind repeats MIN_COUNT times inside the window, it becomes one proposal:
{"key", "class", "answer", "count", "examples", "rule", "applied": False}. A class the user answered both ways gives
none (it is "mixed": there is no rule to propose). A proposal holds the class id, ids and a rule line the board wrote
from the class title, never a question's or an answer's text. Nothing here changes a policy: a proposal is only shown.
"""
import json
import re
import time
from typing import Any
from . import config, policy, store

MIN_COUNT = 3                   # one kind repeats this many times in the window: a proposal
WINDOW_DAYS = 14
EXAMPLES = 3                    # example question ids per proposal, at most
MAX_LINE = 20000                # a longer log line is skipped
SAFE_ID = re.compile(r"^[\w.-]{1,40}$")
ANSWERS = {"allowed": "yes", "denied": "no"}


def _safe_id(x: Any) -> str:
    s = str(x or "")
    return s if SAFE_ID.match(s) else ""


def _log_item(d: Any) -> tuple[str, str, str, int] | None:
    """(class, answer, question id, epoch seconds) of one ask-user or pause entry that holds a yes the user gave."""
    if not isinstance(d, dict) or d.get("decision") not in ("ask-user", "pause") or not d.get("user_said"):
        return None
    said = d["user_said"]
    said = " ".join(str(x) for x in said) if isinstance(said, list) else str(said)
    said_classes = policy.known(said.split("|", 1)[0])
    asked = policy.known(d.get("asked_classes")) or policy.known(d.get("classes"))
    both = [c for c in asked if c in said_classes]
    at = store.ts(d.get("at")) if isinstance(d.get("at"), str) else 0
    inputs: dict[str, Any] = d["inputs"] if isinstance(d.get("inputs"), dict) else {}
    qid = _safe_id(inputs.get("run")) or _safe_id(f"{d.get('thread')}@{d.get('at')}".replace(":", ""))
    if len(both) != 1 or not at or not qid:
        return None
    return both[0], "yes", qid, at


def _card_items(cards: Any) -> list[tuple[str, str, str, int]]:
    out = []
    for p in cards if isinstance(cards, list) else []:
        if not isinstance(p, dict) or p.get("state") not in ANSWERS or (p.get("auto") and p.get("by") != "no answer"):
            continue
        if p.get("by") in ("policy", "orchestrator", "no answer"):
            continue
        pol: dict[str, Any] = p["policy"] if isinstance(p.get("policy"), dict) else {}
        cls = policy.known(pol.get("classes"))
        at, qid = store.ts(p.get("at")) if isinstance(p.get("at"), str) else 0, _safe_id(p.get("id"))
        if len(cls) == 1 and at and qid:
            out.append((cls[0], ANSWERS[str(p["state"])], qid, at))
    return out


def _log_items() -> list[tuple[str, str, str, int]]:
    out: list[tuple[str, str, str, int]] = []
    p = config.DATA / "decisions.jsonl"
    try:
        f = open(p, encoding="utf-8", errors="replace")
    except OSError:
        return out
    with f:
        for line in f:
            if len(line) > MAX_LINE or ('"ask-user"' not in line and '"pause"' not in line):
                continue
            try:
                item = _log_item(json.loads(line))
            except ValueError:
                continue
            if item:
                out.append(item)
    return out


def proposals(min_count: int = MIN_COUNT, window_days: float = WINDOW_DAYS, now_s: float | None = None,
              cards: Any = None) -> list[dict[str, Any]]:
    """The rule proposals now, most repeated first. cards: the permission cards (default: the board's own)."""
    now_s = time.time() if now_s is None else now_s
    if cards is None:
        with store.lock:
            cards = [dict(p) for p in store.state.get("permissions") or [] if isinstance(p, dict)]
    items = _log_items() + _card_items(cards)
    by_class: dict[str, dict[str, dict[str, int]]] = {}       # class -> answer -> question id -> time
    for cls, ans, qid, at in items:
        if now_s - window_days * 86400 <= at <= now_s + 3600:
            by_class.setdefault(cls, {}).setdefault(ans, {})[qid] = at
    out = []
    for cls, answers in by_class.items():
        if len(answers) != 1:
            continue                                           # answered both ways: mixed, no proposal
        (ans, ids), = answers.items()
        if len(ids) < min_count:
            continue
        title = policy.BY_ID[cls].title
        rule = (f"Let the thread go ahead with {title} without asking the user" if ans == "yes"
                else f"Do not do {title}; keep the thread from asking about it again")
        out.append({"key": f"{cls}|{ans}", "class": cls, "answer": ans, "count": len(ids),
                    "examples": [q for q, _ in sorted(ids.items(), key=lambda kv: -kv[1])[:EXAMPLES]],
                    "rule": rule, "applied": False})
    return sorted(out, key=lambda x: (-x["count"], x["key"]))
