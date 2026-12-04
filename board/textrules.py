"""Pure text rules: an agent's summary lines and buttons, the engine's reply, and the wording that says work is still
open, optional or deferred."""
import pathlib
import re
from typing import Any, cast
from .shapes import Decision

EMPTY_OPTION = re.compile(r"(?i)^\W*(none|nothing|n/?a|empty)?\W*$")


def empty_option(s: str | None) -> bool:
    """An "OPTION: none" line is no button: a label or message that is none, nothing, n/a or empty."""
    return bool(EMPTY_OPTION.match(s or ""))


LABEL_MAX = 32


def button_label(raw: str) -> str:
    """A button's label: a short, whole phrase the user can read on the button, never cut off mid-word with "…"
    (4 Dec: "yes: (1) When the thread's folder is n…"). A long one keeps its first clause, at most 5 words."""
    s = " ".join(str(raw or "").replace("`", "").split()).strip(" *")
    if len(s) <= LABEL_MAX:
        return s
    head = re.split(r":\s+|\s*[(;—]\s*|,\s+|\s+-\s+", s)[0].strip()
    words: list[str] = []
    for w in (head if len(head) >= 3 else s).split()[:5]:
        if len(words) > 1 and len(" ".join([*words, w])) > LABEL_MAX:   # a verb keeps its object, even a long one
            break
        words.append(w)
    while len(words) > 1 and re.fullmatch(r"(?i)(and|or|the|a|an|to|into|of|for|with|on|in|at|after|before|then|from)", words[-1]):
        words.pop()                                    # end on a whole phrase, not "Merge #400 into"
    return " ".join(words).rstrip(".,") or s


def parse_summary(text):
    out: dict[str, Any] = {"options": []}
    for line in (text or "").splitlines():
        s = line.strip().lstrip("*-").strip()
        u = s.upper()
        if u.startswith("OPTION:"):
            body = s[7:].strip(" *")
            parts = body.split("|", 1)
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                label, msg = button_label(parts[0]), parts[1].strip(" *")
            elif body:
                # agents often write the option as one sentence: use it as the message, and a short form as the label
                msg = body
                m = re.match(r'(?i)(?:reply|say|send|answer)\s+["“](.+?)["”]', body)
                if m:
                    msg = re.sub(r"^T\d+:\s*", "", m.group(1))
                    core = msg
                else:
                    core = re.sub(r"(?i)^(on your (yes|ok|go-ahead)|as a next step|if you want|next|optionally)[,:]?\s*", "", body)
                    core = re.sub(r"^I(?:'ll| will)?\s+", "", core)
                    core = re.split(r"[,(;:—]| and I'll| so that | so ", core)[0]
                label = button_label(core).rstrip(".,") or "do this"
            else:
                continue
            if empty_option(label) or empty_option(msg):
                continue
            out["options"].append({"label": label, "text": msg, "rec": not out["options"]})
            continue
        for key, field in (("DONE:", "done"), ("LEFT:", "left"), ("NEEDS YOU:", "needs"), ("GOAL REACHED:", "goal_reached"),
                           ("CHECKPOINT:", "checkpoint"), ("VERDICT:", "verdict"), ("MUST FIX:", "must_fix"),
                           ("RESULT:", "result"), ("EVIDENCE:", "evidence"), ("CONFIDENCE:", "confidence")):
            if u.startswith(key):
                out[field] = s[len(key):].strip(" *")
    return out


def short(x, n=90):
    x = " ".join(str(x or "").split())
    return x if len(x) <= n else x[:n - 1] + "…"


def describe_tool(c):
    """What the agent is doing, in plain words, for the live view."""
    name, i = c.get("name") or "", c.get("input") or {}
    fn = lambda k="file_path": pathlib.Path(str(i.get(k) or i.get("notebook_path") or "")).name or "a file"
    if name in ("Bash", "PowerShell", "BashOutput"):
        return "running: " + short(i.get("description") or i.get("command") or "a command")
    if name in ("Read", "NotebookRead"):
        return "reading " + fn()
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return "changing " + fn()
    if name == "Write":
        return "writing " + fn()
    if name in ("Grep", "Glob"):
        return "searching for " + short(i.get("pattern"), 60)
    if name == "WebSearch":
        return "searching the web for " + short(i.get("query"), 60)
    if name == "WebFetch":
        return "reading " + short(i.get("url"), 70)
    if name in ("Task", "Agent"):
        return "handing off: " + short(i.get("description") or "a sub-task", 60)
    if name == "TodoWrite":
        return "updating its to-do list"
    return "thinking…"


UNPROVEN = re.compile(r"(?i)\b(defer(red|s)?|pending|unproven|not (yet )?(proven|rerun|re-run|run|tested|verified|built|done)|"
                      r"remain(s|ing)?|missing|blocked|still open|todo|outstanding|live\b.*\b(check|validation|acceptance)|"
                      # T70, T65 (4 Dec): failing tests, an outstanding restart and uncommitted work are not done either
                      r"fail(s|ed|ing|ures?)?|restart|reload|uncommitted|not (yet )?(committed|pushed|merged|loaded))")


SUMMARY_LINE = re.compile(r"(?i)^\s*[*>-]*\s*\**(DONE|LEFT|NEEDS YOU|GOAL REACHED|CHECKPOINT|OPTION|RESULT|EVIDENCE|CONFIDENCE)\**\s*:")
OPEN_IN_PROSE = re.compile(
    r"(?i)(\bstill open\b|\bdecision for you\b|\bdecide for you\b|\bfor you to decide\b|\byour (call|decision)\b|"
    r"\b(should|shall|may) i\b|\bdo you want\b|\bwould you like\b|\bwant me to\b|\bif you want\b|"
    r"\bnot (yet )?(done|finished|fixed|resolved)\b|\bunresolved\b|\bopen (item|question|point)s?\b|"
    # a request for the user's reply: "Please write it out", "Please reply with which test you mean", "let me know"
    r"\bplease (write|reply|tell|say|clarify|explain|describe|confirm|choose|pick|decide|send|answer|specify)\b|"
    r"\blet me know\b|\b(waiting|wait) for your\b|"
    # "The board restart is still pending", "245 pass, 2 fail" (T70, 4 Dec)
    r"\b(is|are) still pending\b|\bstill (needs?|requires?|waits?|failing)\b|\b\d+ (tests? )?fail(s|ed|ing)?\b)")
CLOSE_ONLY = re.compile(r"(?i)\b(move (it |this |the thread )?to done|close (it|this|the thread|t\d+)|confirm (it'?s |that it'?s )?"
                        r"(done|closed|complete)|confirm closing)\b")


def self_says_open(answer: str) -> str:
    """The answer's own summary lines: GOAL REACHED: no, or a NEEDS YOU that asks for more than closing the thread, mean
    the thread is not complete, whatever the engine decided. Returns what it asks (or why), "" when they allow complete."""
    summ = parse_summary(answer or "")
    needs = blocking_part((summ.get("needs") or "").strip()).strip(" .;,")   # optional or deferred asks don't count
    if not is_none(needs) and not CLOSE_ONLY.search(needs):
        return needs
    if (summ.get("goal_reached") or "").strip().lower().startswith("no"):
        left = (summ.get("left") or "").strip()
        if not is_none(left) and not blocking_part(left).strip(" .;,"):
            return ""                       # "no" only over optional extras or items the user put off (B9, B13)
        return needs if not is_none(needs) else "its answer says the goal is not reached yet"
    return ""


# Open items that never keep a thread from being complete: optional extras the goal doesn't need, and items the user
# already put off ("deferred by you", "waits for your inputs"). They become extra buttons on the finished thread.
NOT_BLOCKING = re.compile(
    r"(?i)\b(optional(ly)?|nice[- ]to[- ]have|not required|isn'?t required|(task|goal) (doesn'?t|does not) (need|require)|"
    r"not part of (the|this|its|my) (task|goal|scope|thread)|out of scope|"
    r"(outside|beyond) (the|this|its) (task|goal|scope)|as an extra|an extra\b|"
    r"(if|whether) you (want|like|wish)|if you'?d like|would you like|"
    r"left (it|that|this|them) (alone|as is)|new work|separate (task|thread)|"
    r"(deferred|on hold|parked|postponed|put off|held back)\b[^.;]{0,50}\b(you|your|the user|the owner|until)\b|"
    r"(you|the user|the owner) (deferred|put (it|them|that) off|said (to )?wait|asked (me )?to wait|parked)|"
    r"(keeps?|stays?|remains?|kept) deferred|"
    r"(as|like) you (asked|said|decided)|per your (request|instruction|message|decision))")


DEFER_FIRST = re.compile(r"(?i)^\W*(deferred|on hold|parked|postponed|put off|held back|kept deferred|stays deferred)\b")


def blocking_part(text: str) -> str:
    """The text without its optional or user-deferred items, line by line: each sentence, and each ';' part of one,
    that is marked optional or deferred goes; a part right before a part that starts with a deferral ("X; deferred
    until your inputs") goes with it. '' when nothing required is left."""
    out = []
    for line in (text or "").splitlines():
        keep = []
        for s in re.split(r"(?<=[.!?])\s+", line):
            parts = s.split(";")
            for i, p in enumerate(parts):
                nxt = parts[i + 1].strip() if i + 1 < len(parts) else ""
                if p.strip() and not NOT_BLOCKING.search(p) and not (NOT_BLOCKING.search(nxt) and DEFER_FIRST.match(nxt)):
                    keep.append(p.strip())
        out.append("; ".join(keep))
    return "\n".join(out).strip()


# an engine "complete" whose REASON itself says what is left is optional or put off by the user: the board takes
# that judgment (authority: the orchestrator decides within it) instead of reopening over those items
WAIVES_OPEN = re.compile(r"(?i)\b(optional|nice[- ]to[- ]have|not required|(doesn'?t|does not) require|not part of the (task|goal)|"
                         r"(outside|beyond) the (task|goal|scope)|(deferred|put off|on hold) by (you|the user|the owner)|"
                         r"(you|the user|the owner) (deferred|put (it|them|this|that) off)|new work)\b")


def open_in_prose(answer: str) -> str:
    """The first sentences of an answer's own text (not its summary lines) that still list open work or ask the
    user something; '' when there are none. Catches answers whose LEFT / NEEDS YOU lines say 'nothing' while the
    text above them says 'Still open: …' or 'Decision for you: …'."""
    body = " ".join(ln.strip() for ln in (answer or "").splitlines() if ln.strip() and not SUMMARY_LINE.match(ln))
    hits = []
    for s in re.split(r"(?<=[.!?])\s+", body):
        if OPEN_IN_PROSE.search(s) and not re.match(r"(?i)^\W*(no|nothing|none|there is nothing|nothing is)\b", s):
            hits.append(s.strip())
    return " ".join(hits[:2])


def is_none(x: str | None) -> bool:
    """'nothing', 'none', '-' or empty: the agent has nothing for the user."""
    return bool(re.match(r"(?i)^\s*(nothing|none|no decision|-|$)", x or ""))


def parse_decision(text: str | None) -> Decision:
    d: dict[str, Any] = {"options": [], "notify": []}     # keys come from the reply's line names; checked by Types tests
    for line in (text or "").splitlines():
        s = line.strip().lstrip("*-").strip()
        u = s.upper()
        for key in ("DECISION", "REASON", "MESSAGE", "REVIEW", "ASK USER", "IMPORTANCE"):
            if u.startswith(key + ":"):
                d[key.lower().replace(" ", "_")] = s[len(key) + 1:].strip()
        if u.startswith("OPTION:") and "|" in s:
            a, b = s[7:].split("|", 1)
            if not empty_option(a) and not empty_option(b):
                d["options"].append({"label": button_label(a), "text": b.strip()})
        if u.startswith("SPAWN:") and "|" in s:
            parts = [p.strip() for p in s[6:].split("|", 3)]
            if len(parts) == 4 and parts[0] and parts[2]:
                d["spawn"] = {"title": parts[0], "folder": parts[1], "question": parts[2], "evidence": parts[3]}
        if u.startswith("NOTIFY:") and "|" in s:
            a, b = s[7:].split("|", 1)
            d["notify"].append((a.strip().upper(), b.strip()))
    return cast(Decision, d)


def usage_limit_at(text: str) -> str:
    """The 'try again at ...' time from Codex's usage-limit error in text, else ''."""
    m = re.findall(r"usage limit[^\"]*?try again at ([A-Z][a-z]{2} \d+\w*, \d{4} \d+:\d+ [AP]M)", text or "")
    return m[-1] if m else ""
