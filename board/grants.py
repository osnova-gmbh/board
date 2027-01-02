"""Go-aheads: which action classes a thread may act on right now, and who gave the yes.

A class the policy gives to the orchestrator or to the user needs a go-ahead before the thread's agent acts on it:
  by the user          their own message to the thread names the step; or they said yes to a question that asked about
                       it (a firm yes of any length, or one of the question's own buttons, word for word, that is not
                       a no; never for a step the same message rules out or puts off); or they allowed a permission card for it; or the decision engine points to their own words
                       (checked: the quote must be theirs, must not be a step the same message rules out, and must
                       be more than a wish for a look at the result). One yes covers the whole outcome: every
                       command the step takes. It also covers further steps of the same kind in this thread, for the
                       rest of its goal (13 Dec: a yes was taken for one step, the agent refused to stretch it to the
                       next, and the same question went round three times). Only a kind that is always the user's
                       per step (PER_STEP: production, shared history, money, messages to real people, keys and sign-ins) is spent when the run that
                       used it is over, or when nobody acted on it for a day: the next time needs a new yes. A no takes
                       any of them back, and so does closing the thread. The orchestrator cannot renew a per-step yes.
                       One message gives its yes for a class once: pointing to the same words again books nothing new
                       (6 Dec: one sentence that asked for a check served as the yes for seven changes of a live system).
  by the orchestrator  the instruction that started the thread's current run names the step, or the orchestrator
                       allowed the step while the run was going. It holds for that run and the runs after it, for
                       the kinds of step it gave (never one the user keeps), until the user writes to the thread.
  by an approver       the orchestrator (ORCH) or a named supervisor (a sender that signs with the board's relay
                       credential: "supervisor:<via>") answers yes to a step the board held back and asked about
                       (askedClasses), in its own name: approve_held. It counts like the user's yes for that step's
                       kinds, and is recorded as the approver's, never as the user's (goAheads["approved"], the
                       decision log's "held-approved"). Never for a kind that stays the user's alone (USER_ALONE:
                       production, merging or pushing to the main branch, rewriting shared history or skipping its
                       checks, credentials, money, deleting data, this PC's setup, and what only the user has or decides).
                       A signed supervisor's relay counts as the user's for the kinds the user keeps for themselves in
                       that one thread (the owner's call, 22 Dec): keys and sign-ins, deleting data, this PC's setup,
                       reading production, and their questions to the thread. It stays attributed to the supervisor.
                       What the owner keeps for themselves alone stays so for a supervisor too (SUPERVISOR_NEVER:
                       production of their systems, pushing or merging to the main branch, money, secrets in clear,
                       and the thread's goal, settings and closing).
                       A held card that named no kind of step (the agent's own safety check stopped it) is approved as
                       that exact command (FLAGGED), never as a kind.
Runs are told apart by the run id the board gives each one (thread["runId"], the same id the permission bridge sends).
The board checks every shell command of an agent against these (permissions.py, through the command hook), and every
instruction the board itself writes before it is sent (decisions.py, threads.py).

A no works the same way round. When the user refuses a permission card, that is their no for the step and for every
other step of the classes the card named. It stands until they write to the thread again (any message of their own
that is not itself a no): until then the board refuses the step by itself, the orchestrator may not send the agent
to it, and nobody asks the user about it a second time (thread["refused"])."""
from copy import deepcopy
import hashlib
import re
import time
from typing import Any
from . import policy, store, taint, textrules, useronly
from .shapes import Message, Thread

YES = re.compile(r"(?i)^\W*(yes|yep|yeah|ok(ay)?|approved?|agreed|confirmed?|go(\s+ahead)?|do\s+(it|that|so|both|all)|proceed|"
                 r"sure|fine|ship\s+it|run\s+it|push|merge|deploy)\b[\s\S]{0,60}$")
# a yes that stays a yes with a question after it ("Yes, why are you asking?"); "ok, but what does it cost?" is not one
FIRM_YES = re.compile(r"(?i)^\W*(yes|yep|yeah|approved?|agreed|confirmed?|go\s+ahead|do\s+(it|that|so|both|all)|proceed)\b")
# kinds of step that are always the user's, one step at a time: a yes for one is spent with the run that used it. Every
# other kind of the user's, once said yes to, stands for the thread's whole goal
PER_STEP = ("production", "rewrite-history", "spend-small", "spend-big", "real-people",
            "create-credentials", "change-credentials", "use-credentials")
# kinds of step only the user may ever approve: an approver's yes (approve_held) never covers them. Production deploys,
# merges and pushes to the main branch (and what reaches it another way: rewriting shared history, skipping its checks),
# credentials and secrets, money; this PC's own setup and security settings, and what only the user has or decides
USER_ALONE = ("own-cleanup", "production", "production-read", "push-default", "merge-pr", "rewrite-history", "skip-checks",
              "use-credentials", "create-credentials", "change-credentials", "spend-small", "spend-big", "delete-data",
              "machine-setup", "only-you", "thread-settings", "goal-change", "close-thread")
# what a signed supervisor's relay never approves, though it counts as the user's for the rest of USER_ALONE in its
# thread: production of the user's systems, pushing or merging to the main branch and what reaches it another way,
# money, and the thread's goal, settings and closing. Secrets in clear (IN_CLEAR) stay the user's as well
SUPERVISOR_NEVER = ("production", "push-default", "merge-pr", "rewrite-history", "skip-checks", "spend-small",
                    "spend-big", "thread-settings", "goal-change", "close-thread")
# a credentials step that shows a secret's value: reading it out, printing it, sending it in plain text
IN_CLEAR = re.compile(r"(?i)\b(?:read(?:s|ing)?\s+(?:\w+\s+){0,3}out|print(?:s|ing|ed)?|echo(?:es|ing)?|show(?:s|ing)?\s+"
                      r"(?:\w+\s+){0,3}(?:value|secret|token|key|password)|reveal(?:s|ing)?|in\s+(?:the\s+)?clear|"
                      r"plain\s*-?text|cat)\b")
# the kind an approval of a held card without kinds is booked under: it covers that card's exact command only
FLAGGED = "flagged-step"
# classes that are about the board or the thread's direction, not about a step an agent takes
NOT_STEPS = ("only-you", "close-thread", "thread-settings", "goal-change", "start-thread")


def _mine(m: Message) -> bool:
    """A message the user wrote or clicked themselves (not the board's, the orchestrator's or another agent's)."""
    return m.get("principal") == "user" and not (m.get("by_orch") or m.get("auto") or m.get("from_agent") or m.get("review") or m.get("event")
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
            (t["goAheads"].get("approved") or {}).pop(c, None)
            u[c] = {"at": at or store.now(), "why": why, **({"used": used} if used else {})}


KEEP_SAID = 60              # how many "this message gave its yes for this class" marks a thread keeps


def _key(msg_id: object, text: object) -> str:
    """What one message of the user's is known by: its id, or its words when it has none."""
    return str(msg_id or "") or "w" + hashlib.sha256(_flat(text).encode("utf-8")).hexdigest()[:12]


def _gave_once(t: Thread, key: str, c: str) -> bool:
    return f"{key}:{c}" in [k for k in t.get("saidOnce") or [] if isinstance(k, str)]


def _mark(t: Thread, key: str, classes: list[str]) -> None:
    """This message of the user's gave its yes for these classes. It gives each of them once: the engine pointing to
    the same words later books nothing new (user_said)."""
    seen = [k for k in t.get("saidOnce") or [] if isinstance(k, str)]
    new = [f"{key}:{c}" for c in classes if f"{key}:{c}" not in seen]
    if new:
        t["saidOnce"] = [*seen, *new][-KEEP_SAID:]


def user_spoke(t: Thread, text: str, at: str | None = None, msg_id: str = "") -> list[str]:
    """The user's own message to a thread. The steps it names are their go-ahead; a plain yes covers what the board
    last asked them about; a no takes back what was asked and what it names. Anything else leaves earlier go-aheads
    as they are. Returns the classes this message gave. Under the lock."""
    # Any owner reply ends automatic retry, including a quoted step that grants nothing.
    t.pop("retry", None)
    if (t.get("askedStep") or {}).get("cards") and not _answers_step(text or "", _asked_text(t)):
        from . import permissions
        if not useronly.REFUSAL.match((text or "").replace("’", "'")):
            permissions.restore_cards(t)
            if QUOTED_STEP.search(text or ""):
                return []
    asked = [c for c in (t.pop("askedClasses", None) or []) if c in policy.BY_ID]
    t.pop("askedStep", None)
    text = text or ""
    (t.get("goAheads") or {}).pop("orch", None)      # the user took over: the orchestrator's go-ahead ended with its run
    if useronly.REFUSAL.match(text.replace("’", "'")):
        u = _user(t)
        ap = (t.get("goAheads") or {}).get("approved") or {}
        for c in {*asked, *useronly.named_classes(text)}:
            u.pop(c, None)
            ap.pop(c, None)                          # the user's no also takes back an approver's yes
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
    _mark(t, _key(msg_id, text), classes)
    _tidy(t)
    return classes


APPROVER = re.compile(r"^(ORCH|supervisor:[a-z0-9][a-z0-9-]{0,31})$")
# the step a question's own button quotes: "Yes, go ahead (12:00): <the step>"
QUOTED_STEP = re.compile(r"\(\d{1,2}:\d{2}\):\s*(.+)$", re.S)


def _asked_text(t: Thread) -> str:
    target = t.get("askedStep") or {}
    step = str(target.get("step") or t.get("needs") or "")
    if not target:
        step = step.removeprefix("The orchestrator's next step needs your yes: ").removesuffix(" Go ahead?")
    return step


def _answers_step(text: str, step: str) -> bool:
    """Accept an unqualified yes or the entire step, never a class match or a partial quotation."""
    quoted = QUOTED_STEP.search(text)
    if quoted:
        if quoted.group(1) != step:
            return False
        text = text[:quoted.start()]
    return bool(re.fullmatch(r"(?i)\s*(?:yes|yep|yeah|ok(?:ay)?|approved?|agreed|confirmed?|sure|fine|"
                             r"go\s+ahead|do\s+(?:it|that|so|both|all)|proceed)(?:,?\s+go\s+ahead)?[.!\s]*", text))


def _approval_spent(g: object, run: str, onward: bool) -> bool:
    """An approver's yes is for the held step it answered: it ends with the run that used it (and an instruction
    starting another run needs a new one), and when nobody acted on it for a day."""
    if not isinstance(g, dict):
        return False
    if not g.get("used"):
        given = store.ts(g.get("at"))
        return bool(given) and time.time() - given > UNUSED_FOR
    return g["used"] != run or onward


def _yes_to_asked(text: str, asked: list[str]) -> bool:
    """The message is a yes to what the board asked about: a firm or plain yes, or
    words that name an asked kind as a go-ahead; never a no or a yes that puts the step off."""
    if useronly.REFUSAL.match(text.replace("’", "'")) or _puts_off(text):
        return False
    return _answers_step(text, "") or set(asked).issubset(useronly.go_ahead_classes(text))


def is_supervisor(by: object) -> bool:
    """A named supervisor: a sender that signs with the board's relay credential ("supervisor:<via>")."""
    return str(by or "").startswith("supervisor:") and bool(APPROVER.fullmatch(str(by)))


def alone_for(by: str, classes: list[str] | tuple[str, ...], step: object = "") -> list[str]:
    """The kinds of these that this approver may not approve: for the orchestrator every kind that stays the user's
    alone (USER_ALONE); for a signed supervisor, whose relay counts as the user's in its thread, only what the owner
    keeps for themselves alone (SUPERVISOR_NEVER, and a credentials step that shows a secret in clear)."""
    if is_supervisor(by):
        return [c for c in classes if c in SUPERVISOR_NEVER
                or (c == "change-credentials" and IN_CLEAR.search(" ".join(str(step or "").split())))]
    return [c for c in classes if c in USER_ALONE]


def _card_kinds(card: dict[str, Any]) -> list[str]:
    """The kinds a held card is approved as: its classes, or FLAGGED (its exact command) when it named none."""
    return [c for c in card.get("classes") or [] if c in policy.BY_ID] or [FLAGGED]


def _supervisor_yes(text: str, asked: list[str]) -> bool:
    """A supervisor's answer reads as a yes to what was asked, as the user's own words would: a firm yes, a plain yes
    without a question, or words that name the asked kinds as a go-ahead; never a no or a yes that puts it off."""
    if useronly.REFUSAL.match(text.replace("’", "'")) or _puts_off(text) or set(asked) & _held_back(text):
        return False
    return bool(FIRM_YES.match(text) or (YES.match(text) and "?" not in text)) or _yes_to_asked(text, asked)


def approve_held(t: Thread, text: str, by: str, at: str | None = None) -> tuple[list[str], list[str]]:
    """The orchestrator ("ORCH") or a named supervisor ("supervisor:<via>") answers the step the board held back and
    asked about (askedClasses, and the cards of askedStep). A yes covers the asked kinds in the approver's own name, as
    long as none of them stays the user's alone for that approver (alone_for): returns (the kinds it approved, []).
    When one does, nothing is approved and the question stays the user's: ([], the kinds only the user may approve).
    Anything that is no yes to a held step: ([], []). The orchestrator's yes must answer the held step itself; a
    supervisor's, which counts as the user's, may be any yes the user's own would be. Under the lock."""
    target = t.get("askedStep") or {}
    cards = [k for k in target.get("cards") or [] if isinstance(k, dict) and k.get("command")]
    asked = [c for c in t.get("askedClasses") or [] if c in policy.BY_ID]
    if any(not [c for c in k.get("classes") or [] if c in policy.BY_ID] for k in cards) and FLAGGED not in asked:
        asked.append(FLAGGED)                        # a card without kinds: approved as its exact command
    if not APPROVER.fullmatch(by or "") or not asked or not text:
        return [], []
    step = _asked_text(t)
    yes = _answers_step(text, step) or (is_supervisor(by) and _supervisor_yes(text, asked))
    alone = alone_for(by, asked, step)
    if not is_supervisor(by):
        non_flagged = [c for c in asked if c != FLAGGED]
        if target.get("taintDowngraded"):
            alone = list(dict.fromkeys([*alone, *non_flagged]))
        else:
            tainted = taint.downgrade_for_classes(t, non_flagged, have=for_next(t))
            if tainted:
                alone = list(dict.fromkeys([*alone, *tainted]))
    if not yes and not (alone and _yes_to_asked(text, asked)):
        return [], []
    if alone:
        return [], alone
    if refusal_of(t, classes=[c for c in asked if c != FLAGGED]) or any(refusal_of(t, step=str(k["command"])) for k in cards):
        return [], asked
    if cards and any(not set(_card_kinds(card)).issubset(asked) for card in cards):
        return [], []
    ap = t.setdefault("goAheads", {}).setdefault("approved", {})
    for c in asked:
        # A spent per-step grant must not mask the fresh approval in describe() or used().
        user = t["goAheads"].get("user") or {}
        if _spent(c, user.get(c), run_now(t), True):
            user.pop(c, None)
        # a held command (an unanswered card) is approved as that command, never as every step of its kind
        commands = [str(k["command"]) for k in cards if c in _card_kinds(k)]
        if not cards and step:
            commands = [step[5:-1] if step.startswith("run `") and step.endswith("`") else step]
        ap[c] = {"at": at or store.now(), "by": by, "step": step, "why": f"{by}: " + textrules.short(text, 120),
                 "commands": commands}
    t.pop("askedClasses", None)
    t.pop("askedStep", None)
    return asked, []


def by_words(by: str) -> str:
    """Who gave a go-ahead (describe()'s "by"), in words: an approver's yes is said as theirs, never as the user's."""
    if by == "user":
        return "the user"
    if by == "ORCH":
        return "the orchestrator, approving a held step in its own name"
    if by.startswith("supervisor:"):
        return f"supervisor {by.removeprefix('supervisor:')}, approving a held step in its own name"
    return "the orchestrator"


def approved_command(t: Thread | None, command: str, run: str | None = None) -> str:
    """Who approved this exact command on a held card that named no kind of step (FLAGGED), while that yes stands, or
    ''. Under the lock."""
    g = (((t or {}).get("goAheads") or {}).get("approved") or {}).get(FLAGGED)
    if not isinstance(g, dict) or command not in [str(c) for c in g.get("commands") or []]:
        return ""
    return "" if _approval_spent(g, run or run_now(t), False) else str(g.get("by") or "")


def approved_by(t: Thread | None, c: str) -> str:
    """Who approved a held step of this kind in their own name ("ORCH", "supervisor:<via>"), or ''. Under the lock."""
    g = (((t or {}).get("goAheads") or {}).get("approved") or {}).get(c)
    return str(g.get("by") or "") if isinstance(g, dict) else ""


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
    if "push-feature" in held:          # "do not push" rules out every push, not only the thread's own branch
        held.add("push-default")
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


# a sentence that asks for a look at the result, not for a change: "Then confirm the importer runs with the fix."
LOOK_FIRST = re.compile(r"(?i)^\W*(?:(?:and|then|afterwards|after\s+that|next|finally|also|please|now|first|lastly)\b[\s,]*)*"
                        r"(?:confirm|verify|check|make\s+sure|ensure|see\s+(?:whether|if|that)|find\s+out|"
                        r"look\s+(?:at|into|whether|if)|report|tell\s+me|show\s+me|prove|validate|"
                        r"test\s+(?:whether|if|that))\b")
# where the next part of a sentence starts ("check the build, then deploy it"), and a part that only goes on with
# what is looked at ("... and that order 17 lands as one row")
NEXT_PART = re.compile(r"(?i)\s*[,;:]\s*(?:and\s+)?(?:then\s+)?|\s+(?:and\s+then|and|then)\s+")
GOES_ON = re.compile(r"(?i)^\W*(?:that|whether|if|what|how|why|which|where|when)\b")
LOOKS = ("production-read",)     # what a wish for a look is a yes to: reading, nothing else


def _only_a_look(sent: str, c: str) -> bool:
    """The sentence asks for a look ("then confirm the importer runs with the fix and that order 17 lands as one
    row"), and no further part of it asks for a step of this class ("check the build, then deploy it"): a wish
    for the result, no yes to changing anything."""
    if c in LOOKS or not LOOK_FIRST.match(sent):
        return False
    parts = [p for p in NEXT_PART.split(sent) if p and p.strip()]
    return not any(c in useronly.go_ahead_classes(p) for p in parts[1:] if not LOOK_FIRST.match(p) and not GOES_ON.match(p))


def _flat(text: object) -> str:
    return " ".join(str(text or "").replace("’", "'").replace("‘", "'").lower().split())


def _said_in(t: Thread, want: str, msgs: list[Message]) -> Message | None:
    """The user's own message to this thread that holds these words (their latest one)."""
    return next((m for m in reversed(msgs) if m.get("thread") == t.get("id") and _mine(m) and want in _flat(m.get("text"))),
                None)


def _positive_step(sent: str, words: str, c: str) -> bool:
    """The quote must name the step and the surrounding sentence must authorize it."""
    if c == "publish":
        # Explicit approval can name the release without a destination ("release ... to ...").
        sent = re.sub(r"\bapprove releasing\b", "approve publishing", sent)
        words = re.sub(r"\bapprove releasing\b", "approve publishing", words)
    if c not in useronly.go_ahead_classes(sent):
        return False
    if c in useronly.go_ahead_classes(words):
        return True
    # In "ssh into prod, replace the container", the deployment target
    # qualifies the quoted replacement even if it falls outside the span.
    return bool(c == "production" and re.search(r"\bssh into prod(?:uction)?[, ]+(?:then )?replace (?:the |a )?container\b", sent)
                and re.match(r"replace (?:the |a )?container\b", words))


def _says_yes(text: str, want: str, c: str) -> bool:
    """The sentence of the user's that the quoted words stand in reads as a yes to this class: it does not put the
    step off, rule it out or ask about it, the message does not rule the step out elsewhere ("... and do not
    deploy"), and the words are more than a wish for a look at the result. The engine picks the words; whether they
    are a yes is not left to it."""
    flat = _flat(text)
    at = flat.find(want)
    if at < 0 or NEGATED_START.match(want) or c in _held_back(text):
        return False
    positive = False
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
        words = flat[max(at, s.start()):min(at + len(want), s.end())].strip()
        if not _only_a_look(sent, c) and _positive_step(sent.strip(), words, c):
            positive = True
    return positive


def preview_said(t: Thread, classes: list[str], quote: str, msgs: list[Message]) -> tuple[Thread, list[str]]:
    """Check proposed grants without booking consent or spending the message on the live thread."""
    preview = deepcopy(t)
    return preview, user_said(preview, classes, quote, msgs)


def user_said(t: Thread, classes: list[str], quote: str, msgs: list[Message]) -> list[str]:
    """The decision engine says the user already approved these classes and quotes them. The quote must stand in one
    of the user's own messages to this thread (word for word, spaces aside), be more than a bare word, and read as a
    yes: words that put the step off, rule it out, ask about it or only wish for a look at the result give nothing,
    whatever the engine makes of them. Then the classes count as the user's go-ahead.
    One message gives its yes for a class once. Pointing to it again books nothing new: the yes it gave still stands
    (then the class is accepted as it is), or it is used up (then it is not, and the step is asked).
    Returns the classes accepted. Under the lock."""
    want = _flat(quote).strip("\"'“”‘’ ")
    classes = [c for c in classes if c in policy.BY_ID]
    if len(want) < 12 or not classes:
        return []
    said = _said_in(t, want, msgs)
    if not said or useronly.REFUSAL.match(str(said.get("text") or "").replace("’", "'")):
        return []
    text = str(said.get("text") or "")
    key = _key(said.get("id"), text)
    classes = [c for c in classes if not refusal_of(t, classes=[c]) and _says_yes(text, want, c)]
    new = [c for c in classes if not _gave_once(t, key, c)]
    stands = for_next(t)
    again = [c for c in classes if _gave_once(t, key, c) and stands.get(c) == "user"]
    if new:
        _give(t, new, SAID + textrules.short(quote, 120))
        _mark(t, key, new)
    return [c for c in classes if c in new or c in again]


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
    """The user allowed these classes: a standing yes, except for PER_STEP kinds in this run. Under the lock."""
    classes = [c for c in classes if c in policy.BY_ID]
    _give(t, classes, "you allowed it on a card", used=run or run_now(t))
    left = [r for r in refused(t) if not set(r.get("classes") or []) & set(classes)]
    if left:
        t["refused"] = left
    else:
        t.pop("refused", None)


ALWAYS = "you allowed it for good on a card"


# Never accept these as standing permissions across threads, including from old state files.
NO_ALWAYS = frozenset(PER_STEP) | frozenset({"change-credentials", "skip-checks", "production", "delete-data", "rewrite-history",
                       "machine-setup", "real-people", "spend-big"})


def everywhere() -> dict[str, Any]:
    """What the user allowed for good in every thread (state["alwaysAllowed"]): {"classes": {class: {...}}, "tools":
    [tool names]}. state.json is a file other programs can write: only known classes and plain tool names count.
    Under the lock."""
    raw = store.state.get("alwaysAllowed")
    raw = raw if isinstance(raw, dict) else {}
    kept, names = raw.get("classes"), raw.get("tools")
    cls = kept if isinstance(kept, dict) else {}
    tools = names if isinstance(names, list) else []
    return {"classes": {c: g for c, g in cls.items() if c in policy.BY_ID and c not in NO_ALWAYS},
            "tools": [x for x in tools if isinstance(x, str) and x.strip() and len(x) <= 200 and "," not in x]}


def card_always(t: Thread, classes: list[str], run: str, every_thread: bool = False) -> list[str]:
    """The user chose "always" on a permission card that named these classes: their yes holds for good, in this thread
    (not only in this run), or in every thread when they chose that. Only a no on a card, or their own message saying
    no, takes it back. Returns the classes given. Under the lock."""
    classes = [c for c in classes if c in policy.BY_ID]
    card_allowed(t, classes, run)
    u = _user(t)
    for c in classes:
        if c not in PER_STEP:
            u[c] = {"at": store.now(), "why": ALWAYS, "always": True, "title": policy.BY_ID[c].title}
    if every_thread and classes:
        allowed = everywhere()
        allowed["classes"].update({c: {"at": store.now(), "why": ALWAYS + ", for every thread", "from": t.get("id", ""),
                                       "title": policy.BY_ID[c].title}
                                   for c in classes if c not in NO_ALWAYS})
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
    from .plugins.core.orchestration import decisions                          # a recorded approval of that kind stops standing too
    decisions.records_end(thread, what)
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
        (ga.get("approved") or {}).pop(c, None)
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
    old = ga.get("orch") or {}
    if ok:
        # what it gave before stands with it (until the user writes to the thread); all of it holds once the run this
        # instruction starts has begun (run_started), not before
        ga["orch"] = {"classes": [*old.get("classes", []), *[c for c in ok if c not in old.get("classes", [])]],
                      "msg": msg_id, "at": store.now()}
    _tidy(t)
    return ok


def step_allowed(t: Thread, run: str, classes: list[str]) -> list[str]:
    """The orchestrator allowed one step while the run was going: its classes hold from now on, in this run and the
    next ones (until the user writes to the thread). Under the lock."""
    ok = [c for c in classes if c in policy.BY_ID and policy.tier(c) != policy.U]
    ga = t.setdefault("goAheads", {})
    old = ga.get("orch") or {}
    ok = [*old.get("classes", []), *[c for c in ok if c not in old.get("classes", [])]]
    if ok:
        ga["orch"] = {"classes": ok, "run": run, "at": store.now(), **({"msg": old["msg"]} if old.get("msg") else {})}
    _tidy(t)
    return ok


def continue_message(t: Thread, previous: str, current: str) -> None:
    """Retarget existing bindings for an explicitly authorized retry, without granting or renewing anything."""
    orch = (t.get("goAheads") or {}).get("orch") or {}
    if orch.get("msg") == previous:
        orch["msg"] = current


def run_started(t: Thread, msg: Message, run: str) -> None:
    """A run begins: when the orchestrator's instruction started it, its go-ahead is this run's. Under the lock."""
    orch = (t.get("goAheads") or {}).get("orch") or {}
    if orch.get("msg") and orch["msg"] == msg.get("id"):
        orch["run"] = run


def renew(t: Thread, classes: list[str]) -> None:
    """Compatibility for callers: standing approvals already extend; per-step approvals cannot be renewed by agents."""


UNUSED_FOR = 24 * 3600      # a yes nobody acted on for this long is asked again


def _spent(c: str, g: object, run: str, onward: bool) -> bool:
    """A yes of the user's for a kind that is always theirs per step (PER_STEP) is spent when the run that used it is
    over (including old "always" cards), and when nobody acted on it for a day (6 Dec: a yes to a question the board had
    worded wrongly stood for a step that never came, with no end). Every other kind stands for the thread's goal.
    onward: an instruction starting another run requires a fresh yes for a per-step kind."""
    if not isinstance(g, dict) or c not in PER_STEP or policy.tier(c) != policy.U:
        return False
    if not g.get("used"):
        given = store.ts(g.get("at"))
        return bool(given) and time.time() - given > UNUSED_FOR
    return g["used"] != run or onward


def current(t: Thread | None, run: str | None = None, onward: bool = False,
            command: str | None = None) -> dict[str, str]:
    """class -> who gave the go-ahead ("user" or "orchestrator") for the thread as it stands. onward: for an
    instruction the board is about to send (see for_next). command: the command being checked; an approver's yes to a
    held command counts for that command only (None: no command is checked, as for a description). Under the lock."""
    ga = (t or {}).get("goAheads") or {}
    run = run or run_now(t)
    out: dict[str, str] = {}
    orch = ga.get("orch") or {}
    if orch.get("classes") and orch.get("run"):          # given in a run that has started: it stands until the user writes
        out.update({c: "orchestrator" for c in orch["classes"]})
    u = ga.get("user") or {}
    if "classes" in u:                               # the first shape this had: a plain list
        u = {c: {} for c in u.get("classes") or []}
    for c, g in u.items():
        if c in policy.BY_ID and not _spent(c, g, run, onward):
            out[c] = "user"
    # a held step an approver said yes to in its own name stands like the user's yes for its kinds ("user" here is the
    # level of the go-ahead; who gave it is approved_by), never for a kind that stays the user's alone for that approver
    for c, g in (ga.get("approved") or {}).items():
        if not isinstance(g, dict) or c not in policy.BY_ID or out.get(c) == "user" or _approval_spent(g, run, onward):
            continue
        if alone_for(str(g.get("by") or "ORCH"), [c], g.get("step")):
            continue                                 # a kind this approver may never approve
        cmds = g.get("commands")
        if command is not None and (not cmds or command not in cmds):
            continue                                 # approved as another command: not this one
        out[c] = "user"
    said_no = {c for r in refused(t) for c in r.get("classes") or []}
    for c in everywhere()["classes"]:                # "always, in every thread" on a card; a no here still stands
        if c not in said_no:
            out[c] = "user"
    if out.get("production") == "user":             # whoever may change production may read it and may deploy to
        out["deploy-test"] = out["production-read"] = "user"       # a test environment
    return out


def for_next(t: Thread | None) -> dict[str, str]:
    """current(), for the next run: used per-step approvals require a fresh user yes. Under the lock."""
    return current(t, onward=True)


def untouched(t: Thread | None) -> dict[str, str]:
    """for_next(), without a yes of the user's for a per-step kind (PER_STEP) that a run has already acted on: for those
    the engine asking again means a further step, and the question is the user's. Every other kind of yes stands for
    the whole goal of the thread, so a question about it is answered with that yes (13 Dec: it used to be given back
    for one step only, and the agent refused to stretch it). Under the lock."""
    out = for_next(t)
    u = ((t or {}).get("goAheads") or {}).get("user") or {}
    acted = {c for c, g in u.items() if c in PER_STEP and isinstance(g, dict)
             and policy.tier(c) == policy.U and g.get("used")}
    for_good = everywhere()["classes"]
    return {c: by for c, by in out.items() if not (by == "user" and c in acted and c not in for_good)}


def used_up(t: Thread | None) -> list[dict[str, str]]:
    """The user's go-aheads that no longer hold for the thread's next run, for the engine's prompt: class, title and
    what they stood on. Under the lock."""
    u = ((t or {}).get("goAheads") or {}).get("user") or {}
    run, stands = run_now(t), for_next(t)            # (a class allowed for good in every thread still stands)
    return [{"class": c, "title": policy.BY_ID[c].title, "why": str(g.get("why") or "")}
            for c, g in u.items()
            if c in policy.BY_ID and isinstance(g, dict) and _spent(c, g, run, True) and stands.get(c) != "user"]


def used(t: Thread | None, classes: list[str], run: str) -> None:
    """A command went through on the user's go-ahead for these classes: it is this run's now. A read of production
    or a test deploy that stood on their yes to production uses that yes (see current()). Under the lock."""
    u = ((t or {}).get("goAheads") or {}).get("user") or {}
    for c in classes:
        g = u.get(c)
        if g is None and c in ("deploy-test", "production-read"):
            g = u.get("production")
        if g is None:
            g = (((t or {}).get("goAheads") or {}).get("approved") or {}).get(c)
        if isinstance(g, dict) and not g.get("used") and run:
            g["used"] = run


def missing(t: Thread | None, text: str, declared: tuple[str, ...] | list[str] = ()) -> dict[str, str]:
    """The steps a board-written instruction tells a thread to take that still need the user's own yes: class -> the
    sentence that names it ('' for a class its writer only declared). Empty: it may be sent. Under the lock."""
    pol = policy.load()
    if useronly.legacy(pol):                         # the strict preset as shipped: the old word guard, as it was
        return {"only-you": textrules.short(text, 300)} if useronly.affirms_user_only(text) else {}
    have = for_next(t)                               # the instruction starts the next run: what holds for that one
    need = {c: s for c, s in useronly.user_classes(text, pol, declared).items() if have.get(c) != "user"}
    for c in declared:
        if c in policy.BY_ID and c not in NOT_STEPS and policy.tier(c, pol) == policy.U and have.get(c) != "user":
            need.setdefault(c, "")
    return need


def closed(t: Thread) -> None:
    """The thread was closed (moved to done): every go-ahead ends with it. Under the lock."""
    from .plugins.core.orchestration import decisions                          # and its recorded decisions stop standing
    decisions.records_end(t)
    t.pop("goAheads", None)
    t.pop("askedClasses", None)
    t.pop("askedStep", None)
    t.pop("refused", None)
    t.pop("saidOnce", None)


def describe(t: Thread | None, onward: bool = False) -> list[dict[str, Any]]:
    """The go-aheads in force, for the page and the engine's prompt. onward: the ones that hold for the thread's
    next run (for the decision engine, which writes the instruction that starts it). Under the lock."""
    u = ((t or {}).get("goAheads") or {}).get("user") or {}
    ap = ((t or {}).get("goAheads") or {}).get("approved") or {}
    out = []
    for c, by in current(t, onward=onward).items():
        if c not in policy.BY_ID:
            continue
        g = u.get(c) if by == "user" and isinstance(u.get(c), dict) else None
        if by == "user" and g is None and isinstance(ap.get(c), dict):
            g, by = ap[c], str(ap[c].get("by") or "user")     # an approver's yes: shown as theirs, never the user's
        out.append({"class": c, "title": policy.BY_ID[c].title, "by": by, "why": (g or {}).get("why", "") if g else ""})
    from .plugins.core.orchestration import decisions                          # the thread's recorded approvals that stand until it closes
    have = {g["class"] for g in out}
    return out + [g for g in decisions.standing_go_aheads(t) if g["class"] not in have]


def repo_rule_words(body: dict[str, Any], msgs: list[Message], pol: dict[str, Any] | None = None) -> tuple[str, str]:
    """The orchestrator asks for a repository rule that lets agents take a step in one repository. The board adds it only
    for what the user said: body["words"] must stand word for word in one of the user's own messages to the orchestrator,
    that message must name the repository and the sentence must read as a yes, and the repository must be one of the
    user's own (own_orgs) and not on their production list. Returns (the user's words, '') or ('', why not). Under the lock."""
    pol = pol or policy.load()
    repo = str(body.get("repo") or "").strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if not policy.REPO_NAME.match(repo):
        return "", "the repository is owner/name, e.g. osnova-gmbh/board"
    owner = repo.lower().split("/", 1)[0]
    if owner not in {str(o).lower() for o in pol.get("own_orgs") or []}:
        return "", f"{repo} is not a repository of the user's own (own_orgs): only the user adds a rule for it, on the page"
    if policy._prod(repo, pol):
        return "", f"{repo} is on the production list: only the user adds a rule for it, on the page"
    want = _flat(body.get("words")).strip("\"'“”‘’ ")
    if len(want) < 12:
        return "", "words: the user's own words that ask for the rule, copied word for word from their message"
    if body.get("allow", ["admin-merge"]) != ["admin-merge"]:
        return "", "Specify only admin-merge, or change the rule on the page"
    target = re.escape(repo.lower())
    consent = rf"(?:you may merge green (?:pull requests|prs) in {target} with the admin bypass|allow admin-merge for {target})"
    if re.fullmatch(consent, want):
        for m in reversed(msgs):
            if m.get("thread") == "ORCH" and _mine(m):
                if re.fullmatch(r"(?:yes[:,]? )?" + re.escape(want) + r"[.!]?", _flat(m.get("text"))):
                    return textrules.short(body.get("words"), 300), ""
                break  # never reuse an old instruction after a newer message
    return "", ("words: none of the user's messages to you holds those words, names the repository and asks for it: "
                "the user adds the rule on the page, or says it to you in their own words")
