"""Go-aheads: which action classes a thread may act on right now, and who gave the yes.

A class the policy gives to the orchestrator or to the user needs a go-ahead before the thread's agent acts on it:
  by the user          their own message to the thread names the step; or they said yes to a question that asked about
                       it (a firm yes of any length, or one of the question's own buttons, word for word, that is not
                       a no; never for a step the same message rules out or puts off); or they allowed a permission card for it; or the decision engine points to their own words
                       (checked: the quote must be theirs). One yes covers the whole outcome: every command the step
                       takes, in the run that carries it out. For a class only the user decides, the yes is spent when
                       that run is over: the next time needs a new yes, or their words again. A no takes it back.
                       When the orchestrator sends the thread straight on with the same step (a fix, a second
                       try), the yes goes with it.
  by the orchestrator  the instruction that started the thread's current run names the step, or the orchestrator
                       allowed the step while the run was going. It holds for that run.
Runs are told apart by the run id the board gives each one (thread["runId"], the same id the permission bridge sends).
The board checks every shell command of an agent against these (permissions.py, through the command hook), and every
instruction the board itself writes before it is sent (decisions.py, threads.py).

A no works the same way round. When the user refuses a permission card, that is their no for the step and for every
other step of the classes the card named. It stands until they write to the thread again (any message of their own
that is not itself a no): until then the board refuses the step by itself, the orchestrator may not send the agent
to it, and nobody asks the user about it a second time (thread["refused"])."""
import re
import time
from typing import Any
from . import policy, store, textrules, useronly
from .shapes import Message, Thread

YES = re.compile(r"(?i)^\W*(yes|yep|yeah|ok(ay)?|approved?|agreed|confirmed?|go(\s+ahead)?|do\s+(it|that|so|both|all)|proceed|"
                 r"sure|fine|ship\s+it|run\s+it|push|merge|deploy)\b[\s\S]{0,60}$")
# a yes that stays a yes with a question after it ("Yes, why are you asking?"); "ok, but what does it cost?" is not one
FIRM_YES = re.compile(r"(?i)^\W*(yes|yep|yeah|approved?|agreed|confirmed?|go\s+ahead|do\s+(it|that|so|both|all)|proceed)\b")
# classes that are about the board or the thread's direction, not about a step an agent takes
NOT_STEPS = ("only-you", "close-thread", "thread-settings", "goal-change", "start-thread")


def _mine(m: Message) -> bool:
    """A message the user wrote or clicked themselves (not the board's, the orchestrator's or another agent's)."""
    return not (m.get("by_orch") or m.get("auto") or m.get("from_agent") or m.get("review") or m.get("event")
                or m.get("compact")) and m.get("state") != "deleted"


def run_now(t: Thread | None) -> str:
    """The id of the thread's run in progress, or of its last one."""
    return str((t or {}).get("runId") or "")


def _user(t: Thread) -> dict[str, dict[str, Any]]:
    ga = t.setdefault("goAheads", {})
    u = ga.get("user")
    if not isinstance(u, dict) or "classes" in u:      # nothing yet, or the first shape this had
        u = ga["user"] = {}
    return u


def _tidy(t: Thread) -> None:
    ga = t.get("goAheads") or {}
    for k in [k for k, v in ga.items() if not v]:
        ga.pop(k)
    if not ga:
        t.pop("goAheads", None)


def _give(t: Thread, classes: list[str], why: str, at: str | None = None, used: str = "") -> None:
    u = _user(t)
    for c in classes:
        if c in policy.BY_ID:
            u[c] = {"at": at or store.now(), "why": why, **({"used": used} if used else {})}


def user_spoke(t: Thread, text: str, at: str | None = None) -> list[str]:
    """The user's own message to a thread. The steps it names are their go-ahead; a plain yes covers what the board
    last asked them about; a no takes back what was asked and what it names. Anything else leaves earlier go-aheads
    as they are. Returns the classes this message gave. Under the lock."""
    asked = [c for c in (t.pop("askedClasses", None) or []) if c in policy.BY_ID]
    text = text or ""
    (t.get("goAheads") or {}).pop("orch", None)      # the user took over: the orchestrator's go-ahead ended with its run
    if useronly.REFUSAL.match(text.replace("’", "'")):
        u = _user(t)
        for c in {*asked, *useronly.named_classes(text)}:
            u.pop(c, None)
        _tidy(t)
        return []
    t.pop("refused", None)                           # they wrote again: their message decides now, not an earlier no on a card
    classes = useronly.go_ahead_classes(text)
    plain_yes = FIRM_YES.match(text) or (YES.match(text) and "?" not in text) or _their_button(t, text)
    # a yes or a button that puts the step off ("Yes, but later") is no yes to what was asked: the asked kinds are
    # often not named by its words, so holding back the named ones is not enough
    if asked and not _puts_off(text) and (plain_yes or set(classes) & set(asked)):
        classes += [c for c in asked if c not in classes]
    held = _held_back(text)
    classes = [c for c in classes if c not in held]
    _give(t, classes, "your message: " + textrules.short(text, 120), at)
    _tidy(t)
    return classes


def _their_button(t: Thread, text: str) -> bool:
    """The message is, word for word, one of the buttons the thread offered with its question, and not a no. (5 Dec:
    a button whose text began with a long "Yes: ..." was clicked, and the step it named still got a card.)"""
    flat = " ".join(text.split())
    if not flat or useronly.REFUSAL.match(flat.replace("’", "'")):
        return False
    return any(isinstance(o, dict) and " ".join(str(o.get("text") or "").split()) == flat for o in t.get("options") or [])


def _held_back(text: str) -> set[str]:
    """The classes a yes names only to rule them out or put them off ("Yes, but leave publishing for later"): the yes
    does not cover those, however long or firm it is. A sentence that names a step and puts it off holds it back too,
    as it does for words the engine quotes (_says_yes)."""
    held = set(useronly.named_classes(text)) - set(useronly.go_ahead_classes(text))
    for s in re.finditer(r"[^.;!?\n]+[.;!?]*", _flat(text)):
        if _puts_off(s.group()):
            held |= set(useronly.named_classes(s.group()))
    return held


def _puts_off(text: str) -> bool:
    """The words put a step off ("later", "not now", "for now" ...: textrules.PUT_OFF), not counting a wait for the
    step's own result."""
    flat = _flat(text)
    return any(not WAIT_FOR.match(flat, m.start()) for m in textrules.PUT_OFF.finditer(flat))


# "restart it and wait until it answers" waits for the step's result: it does not put the step off
WAIT_FOR = re.compile(r"(?i)wait(s|ing)?\s+(until|till|for\s+(it|the|its|them|every|all))\b")


SAID = "your words: "
# a quote that starts by ruling the step out, or stands right behind words that do: "do not | replace the container"
NEGATED_START = re.compile(r"(?i)^\W*(no|not|never|don't|do\s+not|won't|cannot|can't|without|nor|neither)\b")
NEGATED_BEFORE = re.compile(r"(?i)\b(no|not|never|don't|won't|cannot|can't|without|nor|neither|unless)\s+(?:[\w'-]+\s+){0,2}$")


def _flat(text: object) -> str:
    return " ".join(str(text or "").replace("’", "'").replace("‘", "'").lower().split())


def _said_in(t: Thread, want: str, msgs: list[Message]) -> Message | None:
    """The user's own message to this thread that holds these words (their latest one)."""
    return next((m for m in reversed(msgs) if m.get("thread") == t.get("id") and _mine(m) and want in _flat(m.get("text"))),
                None)


def _says_yes(text: str, want: str, c: str) -> bool:
    """The sentence of the user's that the quoted words stand in reads as a yes to this class: it does not put the
    step off, rule it out or ask about it. The engine picks the words; whether they are a yes is not left to it."""
    flat = _flat(text)
    at = flat.find(want)
    if at < 0 or NEGATED_START.match(want):
        return False
    for s in re.finditer(r"[^.!?]+[.!?]*", flat):
        if not (s.start() < at + len(want) and at < s.end()):
            continue
        sent = s.group()
        if sent.rstrip().endswith("?") or textrules.PUT_OFF.search(sent) or useronly.REFUSAL.match(sent):
            return False
        if NEGATED_BEFORE.search(flat[s.start():max(at, s.start())]):
            return False
        if c in useronly.named_classes(sent) and c not in useronly.go_ahead_classes(sent):
            return False                           # the sentence names the step and does not ask for it
    return True


def user_said(t: Thread, classes: list[str], quote: str, msgs: list[Message]) -> list[str]:
    """The decision engine says the user already approved these classes and quotes them. The quote must stand in one
    of the user's own messages to this thread (word for word, spaces aside), be more than a bare word, and read as a
    yes: words that put the step off, rule it out or ask about it give nothing, whatever the engine makes of them.
    Then the classes count as the user's go-ahead. Returns the classes accepted. Under the lock."""
    want = _flat(quote).strip("\"'“”‘’ ")
    classes = [c for c in classes if c in policy.BY_ID]
    if len(want) < 12 or not classes:
        return []
    said = _said_in(t, want, msgs)
    if not said or useronly.REFUSAL.match(str(said.get("text") or "").replace("’", "'")):
        return []
    classes = [c for c in classes if _says_yes(str(said.get("text") or ""), want, c)]
    if classes:
        _give(t, classes, SAID + textrules.short(quote, 120))
    return classes


def recheck_said(t: Thread, msgs: list[Message]) -> list[str]:
    """At the board's start: a go-ahead that stands on words of the user's the engine quoted is read once more, by the
    rule in force now, and taken back when it no longer holds. (5 Dec: words that put publishing off had been booked
    as a yes to it.) Returns the classes taken back. Under the lock."""
    u = (t.get("goAheads") or {}).get("user")
    gone: list[str] = []
    if not isinstance(u, dict):
        return gone
    for c, g in list(u.items()):
        why = str(g.get("why") or "") if isinstance(g, dict) else ""
        if not why.startswith(SAID):
            continue
        want = _flat(why[len(SAID):].rstrip("…")).strip("\"'“”‘’ ")
        said = _said_in(t, want, msgs)
        if not said or not _says_yes(str(said.get("text") or ""), want, c):
            u.pop(c)
            gone.append(c)
    _tidy(t)
    return gone


def card_allowed(t: Thread, classes: list[str], run: str) -> None:
    """The user allowed a permission card that named these classes: their yes for this run. Under the lock."""
    classes = [c for c in classes if c in policy.BY_ID]
    _give(t, classes, "you allowed it on a card", used=run or run_now(t))
    left = [r for r in refused(t) if not set(r.get("classes") or []) & set(classes)]
    if left:
        t["refused"] = left
    else:
        t.pop("refused", None)


ALWAYS = "you allowed it for good on a card"


def everywhere() -> dict[str, Any]:
    """What the user allowed for good in every thread (state["alwaysAllowed"]): {"classes": {class: {...}}, "tools":
    [tool names]}. state.json is a file other programs can write: only known classes and plain tool names count.
    Under the lock."""
    raw = store.state.get("alwaysAllowed")
    raw = raw if isinstance(raw, dict) else {}
    kept, names = raw.get("classes"), raw.get("tools")
    cls = kept if isinstance(kept, dict) else {}
    tools = names if isinstance(names, list) else []
    return {"classes": {c: g for c, g in cls.items() if c in policy.BY_ID},
            "tools": [x for x in tools if isinstance(x, str) and x.strip() and len(x) <= 200 and "," not in x]}


def card_always(t: Thread, classes: list[str], run: str, every_thread: bool = False) -> list[str]:
    """The user chose "always" on a permission card that named these classes: their yes holds for good, in this thread
    (not only in this run), or in every thread when they chose that. Only a no on a card, or their own message saying
    no, takes it back. Returns the classes given. Under the lock."""
    classes = [c for c in classes if c in policy.BY_ID]
    card_allowed(t, classes, run)
    u = _user(t)
    for c in classes:
        u[c] = {"at": store.now(), "why": ALWAYS, "always": True, "title": policy.BY_ID[c].title}
    if every_thread and classes:
        allowed = everywhere()
        allowed["classes"].update({c: {"at": store.now(), "why": ALWAYS + ", for every thread", "from": t.get("id", ""),
                                       "title": policy.BY_ID[c].title}
                                   for c in classes})
        store.state["alwaysAllowed"] = allowed
    return classes


def tool_always(tool: str) -> None:
    """The user chose "always, in every thread" on a card for a tool the policy has no class for. Under the lock."""
    allowed = everywhere()
    if tool and "," not in tool and tool not in allowed["tools"]:
        allowed["tools"].append(tool)
    store.state["alwaysAllowed"] = allowed


def drop_always(thread: Thread | None, what: str) -> bool:
    """Stop allowing a class or a tool for good: in that thread, or (thread None) in every thread. Under the lock."""
    if thread is None:
        allowed = everywhere()
        gone = allowed["classes"].pop(what, None) is not None
        if what in allowed["tools"]:
            allowed["tools"].remove(what)
            gone = True
        store.state["alwaysAllowed"] = allowed
        return gone
    u = (thread.get("goAheads") or {}).get("user") or {}
    if isinstance(u.get(what), dict) and u[what].get("always"):
        u.pop(what)
        _tidy(thread)
        return True
    return False


KEEP_REFUSALS = 6           # the last ones a thread keeps
STEP_CHARS = 400            # how much of a step is kept, and compared


def _step(text: object) -> str:
    return " ".join(str(text or "").split())[:STEP_CHARS]


def card_refused(t: Thread, classes: list[str], step: str, run: str, words: str = "", tool: str = "") -> None:
    """The user said no on a permission card. Their no covers this step and the classes the card named, takes back
    any go-ahead for them, and stands until the user writes to the thread again (user_spoke). Under the lock."""
    classes = [c for c in classes if c in policy.BY_ID]
    ga = t.get("goAheads") or {}
    for c in classes:
        (ga.get("user") or {}).pop(c, None)
    orch = ga.get("orch") or {}
    if orch.get("classes"):
        orch["classes"] = [c for c in orch["classes"] if c not in classes]
        if not orch["classes"]:
            ga.pop("orch", None)
    _tidy(t)
    no: dict[str, Any] = {"classes": classes, "step": _step(step), "tool": tool, "at": store.now(), "run": run or run_now(t)}
    if (words or "").strip():
        no["words"] = textrules.short(" ".join(words.split()), 300)
    t["refused"] = [*refused(t), no][-KEEP_REFUSALS:]


def refused(t: Thread | None) -> list[dict[str, Any]]:
    """The user's noes on cards that still stand for this thread, oldest first. Under the lock."""
    return [r for r in (t or {}).get("refused") or [] if isinstance(r, dict)]


def refusal_of(t: Thread | None, step: str = "", classes: list[str] | tuple[str, ...] = ()) -> dict[str, Any] | None:
    """The user's no that covers a step: the same step word for word, or a step of a class they refused. Under the lock."""
    want = _step(step)
    for r in reversed(refused(t)):
        if (want and want == r.get("step")) or set(classes) & set(r.get("classes") or []):
            return r
    return None


def refusal_in(t: Thread | None, text: str) -> dict[str, Any] | None:
    """The user's no that an instruction runs into because it carries the refused step itself, word for word.
    Under the lock."""
    flat = " ".join((text or "").split())
    for r in reversed(refused(t)):
        step = str(r.get("step") or "")
        if len(step) >= 12 and step in flat:
            return r
    return None


def refusal_words(r: dict[str, Any], you: bool = False) -> str:
    """One refusal in plain words: "the user said no to <step> on a card at 14:05 (changing production)"."""
    at = time.strftime("%H:%M", time.localtime(store.ts(r.get("at")))) if store.ts(r.get("at")) else "an unknown time"
    kinds = "; ".join(policy.BY_ID[c].title for c in r.get("classes") or [] if c in policy.BY_ID)
    who = "you said no to" if you else "the user said no to"
    return (f"{who} this step on a card at {at}: {textrules.short(r.get('step'), 160)}" + (f" ({kinds})" if kinds else "")
            + (f"; their words: \"{r['words']}\"" if r.get("words") and not you else ""))


def orchestrator_sent(t: Thread, msg_id: str, classes: list[str]) -> list[str]:
    """The orchestrator's instruction for the thread's next run: the classes it names hold for the run that message
    starts (run_started ties the two together). Only classes the policy does not keep for the user count. Returns
    the classes that count. Under the lock."""
    ok = [c for c in classes if c in policy.BY_ID and policy.tier(c) != policy.U]
    ga = t.setdefault("goAheads", {})
    if ok:
        ga["orch"] = {"classes": ok, "msg": msg_id, "at": store.now()}
    else:
        ga.pop("orch", None)
    _tidy(t)
    return ok


def step_allowed(t: Thread, run: str, classes: list[str]) -> list[str]:
    """The orchestrator allowed one step while the run was going: its classes hold for the rest of that run.
    Under the lock."""
    ok = [c for c in classes if c in policy.BY_ID and policy.tier(c) != policy.U]
    ga = t.setdefault("goAheads", {})
    old = ga.get("orch") or {}
    if old.get("run") == run:
        ok = [*old.get("classes", []), *[c for c in ok if c not in old.get("classes", [])]]
    if ok:
        ga["orch"] = {"classes": ok, "run": run, "at": store.now()}
    _tidy(t)
    return ok


def run_started(t: Thread, msg: Message, run: str) -> None:
    """A run begins: when the orchestrator's instruction started it, its go-ahead is this run's. Under the lock."""
    orch = (t.get("goAheads") or {}).get("orch") or {}
    if orch.get("msg") and orch["msg"] == msg.get("id"):
        orch["run"] = run


def renew(t: Thread, classes: list[str]) -> None:
    """The orchestrator sends the thread on with a step the user already said yes to: the yes goes with it into the
    next run. Under the lock."""
    u = ((t.get("goAheads") or {}).get("user")) or {}
    for c in classes:
        if isinstance(u.get(c), dict):
            u[c].pop("used", None)


def current(t: Thread | None, run: str | None = None) -> dict[str, str]:
    """class -> who gave the go-ahead ("user" or "orchestrator") for the thread as it stands. Under the lock."""
    ga = (t or {}).get("goAheads") or {}
    run = run or run_now(t)
    out: dict[str, str] = {}
    orch = ga.get("orch") or {}
    if orch.get("classes") and orch.get("run") == run:
        out.update({c: "orchestrator" for c in orch["classes"]})
    u = ga.get("user") or {}
    if "classes" in u:                               # the first shape this had: a plain list
        u = {c: {} for c in u.get("classes") or []}
    for c, g in u.items():
        spent = isinstance(g, dict) and g.get("used") and g["used"] != run and policy.tier(c) == policy.U             and not g.get("always")                  # "always" on a card: not spent when the run ends
        if c in policy.BY_ID and not spent:
            out[c] = "user"
    said_no = {c for r in refused(t) for c in r.get("classes") or []}
    for c in everywhere()["classes"]:                # "always, in every thread" on a card; a no here still stands
        if c not in said_no:
            out[c] = "user"
    if out.get("production") == "user":             # whoever may change production may read it and may deploy to
        out["deploy-test"] = out["production-read"] = "user"       # a test environment
    return out


def used(t: Thread | None, classes: list[str], run: str) -> None:
    """A command went through on the user's go-ahead for these classes: it is this run's now. Under the lock."""
    u = ((t or {}).get("goAheads") or {}).get("user") or {}
    for c in classes:
        g = u.get(c)
        if isinstance(g, dict) and not g.get("used") and run:
            g["used"] = run


def missing(t: Thread | None, text: str, declared: tuple[str, ...] | list[str] = ()) -> dict[str, str]:
    """The steps a board-written instruction tells a thread to take that still need the user's own yes: class -> the
    sentence that names it ('' for a class its writer only declared). Empty: it may be sent. Under the lock."""
    pol = policy.load()
    if useronly.legacy(pol):                         # the strict preset as shipped: the old word guard, as it was
        return {"only-you": textrules.short(text, 300)} if useronly.affirms_user_only(text) else {}
    have = current(t)
    need = {c: s for c, s in useronly.user_classes(text, pol, declared).items() if have.get(c) != "user"}
    for c in declared:
        if c in policy.BY_ID and c not in NOT_STEPS and policy.tier(c, pol) == policy.U and have.get(c) != "user":
            need.setdefault(c, "")
    return need


def closed(t: Thread) -> None:
    """The thread was closed (moved to done): every go-ahead ends with it. Under the lock."""
    t.pop("goAheads", None)
    t.pop("askedClasses", None)
    t.pop("refused", None)


def describe(t: Thread | None) -> list[dict[str, Any]]:
    """The go-aheads in force, for the page and the engine's prompt. Under the lock."""
    u = ((t or {}).get("goAheads") or {}).get("user") or {}
    return [{"class": c, "title": policy.BY_ID[c].title, "by": by,
             "why": (u.get(c) or {}).get("why", "") if by == "user" and isinstance(u.get(c), dict) else ""}
            for c, by in current(t).items() if c in policy.BY_ID]
