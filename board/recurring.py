"""Rule proposals for questions that keep coming back (docs/levers.md levers 3 and 6).

It groups the ask-user and pause decisions in data/decisions.jsonl, and the permission cards the user answered, by policy
class (the CLASS: field of a decision, "classes" / "asked_classes" in the log) and by the user's answer (yes, no or other,
read from the user's next message in the thread, or from the card's state). One kind that repeats N times (default 3)
inside a window (default 14 days) makes one proposal: the class, the answer, the count, example question ids and a short
rule line. A class the user answered differently is "mixed" and has no rule line. Proposals hold no message text. Unsafe
or malformed log lines are skipped. A proposal is only ever listed: nothing here changes a policy."""
import json
import re
import time
from typing import Any
from . import config, store

N_DEFAULT = 3
WINDOW_DAYS = 14
KINDS = ("ask-user", "pause")
CLASS_OK = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,39}$")
ID_OK = re.compile(r"^[\w.:@-]{1,60}$")
EXAMPLES = 3
YES = re.compile(r"\b(yes|yep|ok|okay|sure|go ahead|approved?|allow(ed)?|do it|proceed|fine)\b", re.I)
NO = re.compile(r"\b(no|nope|don'?t|do not|deny|denied|stop|never|refuse)\b", re.I)


def verdict(text: Any) -> str:
    """yes, no or other for the user's words. The words themselves are not kept."""
    s = str(text or "")[:400]
    y, n = bool(YES.search(s)), bool(NO.search(s))
    return "yes" if y and not n else "no" if n and not y else "other"


def classes_of(d: dict[str, Any]) -> list[str]:
    raw = d.get("asked_classes") or d.get("classes") or []
    parts = raw if isinstance(raw, list) else re.split(r"[,\s]+", str(raw))
    out: list[str] = []
    for p in parts:
        p = str(p).strip().lower()
        if CLASS_OK.match(p) and p not in out:
            out.append(p)
    return out


def read_log(path: Any = None) -> list[dict[str, Any]]:
    """The ask-user and pause lines of the decision log; a line that is not a JSON object is skipped."""
    p = path or config.DATA / "decisions.jsonl"
    out: list[dict[str, Any]] = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not any(f'"{k}"' in line for k in KINDS):
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("decision") in KINDS:
                    out.append(d)
    except OSError:
        pass
    return out


def questions(log: list[dict[str, Any]], messages: list[dict[str, Any]], cards: list[dict[str, Any]],
              since: float) -> list[dict[str, Any]]:
    """{"id", "class", "answer", "at"} per answered question inside the window."""
    out: list[dict[str, Any]] = []
    users: dict[str, list[tuple[int, str]]] = {}
    for m in messages:
        if isinstance(m, dict) and m.get("thread") and m.get("text") and m.get("state") != "deleted" \
                and not (m.get("by_orch") or m.get("event") or m.get("review") or m.get("auto")):
            users.setdefault(str(m["thread"]), []).append((store.ts(m.get("at")), str(m["text"])))
    for d in log:
        at, tid = store.ts(d.get("at")), str(d.get("thread") or "")
        if at < since or not ID_OK.fullmatch(tid):
            continue
        nxt = next((t for a, t in sorted(users.get(tid, [])) if a > at), None)
        if nxt is None:
            continue                                  # not answered yet
        for c in classes_of(d)[:1]:
            out.append({"id": f"{tid}@{d.get('at')}", "class": c, "answer": verdict(nxt), "at": at})
    for p in cards:
        if not isinstance(p, dict) or p.get("auto") or p.get("state") not in ("allowed", "denied"):
            continue
        pol: dict[str, Any] = p["policy"] if isinstance(p.get("policy"), dict) else {}
        at = store.ts(p.get("at"))
        pid = str(p.get("id") or "")
        if at < since or not ID_OK.fullmatch(pid):
            continue
        for c in classes_of({"classes": pol.get("classes")})[:1]:
            out.append({"id": pid, "class": c, "answer": "yes" if p["state"] == "allowed" else "no", "at": at})
    return out


def proposals(n: int = N_DEFAULT, window_days: float = WINDOW_DAYS, now_s: float | None = None,
              log: list[dict[str, Any]] | None = None, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One proposal per class asked n or more times in the window. Answers all alike: a rule line. Otherwise "mixed"."""
    now_s = time.time() if now_s is None else now_s
    n = max(2, int(n))
    if state is None:
        with store.lock:
            state = {"messages": list(store.state.get("messages") or []), "permissions": list(store.state.get("permissions") or [])}
    qs = questions(read_log() if log is None else log, state.get("messages") or [], state.get("permissions") or [],
                   now_s - window_days * 86400)
    by: dict[str, list[dict[str, Any]]] = {}
    for q in qs:
        by.setdefault(q["class"], []).append(q)
    out = []
    for c, items in sorted(by.items()):
        if len(items) < n:
            continue
        answers = {q["answer"] for q in items}
        ex = [q["id"] for q in sorted(items, key=lambda q: -q["at"])[:EXAMPLES]]
        if len(answers) == 1 and "other" not in answers:
            a = answers.pop()
            rule = f"Treat {c} as {'allowed' if a == 'yes' else 'refused'}: asked {len(items)} times, always answered {a}."
            out.append({"class": c, "answer": a, "mixed": False, "count": len(items), "examples": ex, "rule": rule})
        else:
            out.append({"class": c, "answer": "mixed", "mixed": True, "count": len(items), "examples": ex,
                        "rule": "", "note": "answers differ: no rule is suggested"})
    return out


def fresh(props: list[dict[str, Any]], listed: dict[str, int]) -> list[dict[str, Any]]:
    """The rule proposals not yet listed, or whose count has grown since. Marks them listed in `listed`."""
    new = [p for p in props if not p["mixed"] and p["count"] > listed.get(f"{p['class']}|{p['answer']}", 0)]
    for p in new:
        listed[f"{p['class']}|{p['answer']}"] = p["count"]
    return new


def lines(new: list[dict[str, Any]]) -> list[str]:
    return [f"rule proposal ({p['class']}, {p['count']}x answered {p['answer']}; e.g. {', '.join(p['examples'])}): {p['rule']} "
            f"Only the user applies it." for p in new]
