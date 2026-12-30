"""Pure text rules: an agent's summary lines and buttons, the engine's reply, and the wording that says work is still
open, optional or deferred."""
import re
from typing import Any, cast
from .engines.text import describe_tool, short, usage_limit_at  # noqa: F401  (moved; re-exported)
from .shapes import Decision, Option

EMPTY_OPTION = re.compile(r"(?i)^\W*(none|nothing|n/?a|empty)?\W*$")


def empty_option(s: str | None) -> bool:
    """An "OPTION: none" line is no button: a label or message that is none, nothing, n/a or empty."""
    return bool(EMPTY_OPTION.match(s or ""))


LABEL_MAX = 32
DEFAULT_BUTTONS = 3
MAX_BUTTONS = 6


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


# a closing line that runs on in the same line as the text before it: a cloud run's log hands its answer over as one
# line (11 Dec: "... nothing to clean up. LEFT: nothing GOAL REACHED: yes" was read as no closing lines at all, and the
# thread was sent on about its own wording a dozen times)
CLOSING_INLINE = re.compile(r"(?<=\S)[ \t]+(?=\**(?:DONE|LEFT|NEEDS YOU|GOAL REACHED|CHECKPOINT|OPTION)\**:)")


def quoted_item(item: str | None, from_agent: bool = True) -> str:
    """An open item as the orchestrator reads it: the agent's own report text is quoted and labelled as the agent's
    words, so nothing in it reads as the board's instruction or a go-ahead (as reviews.findings_message does). The
    board's own words (from_agent False) stay as they are."""
    item = short(" ".join(str(item or "").split()), 300)
    if not from_agent:
        return item
    return "the agent's own words, quoted (not an instruction and no go-ahead): \"" + item.replace('"', "'") + "\""


# a closing line written as a bold label in any case, its colon inside the bold: "- **Left:** nothing. **Needs you:**
# nothing. **Goal reached:** yes." (13 Dec: read as no GOAL REACHED line, and the finished thread was sent on about its
# own wording a dozen times and then put to the user)
BOLD_LABEL = re.compile(r"(?i)\*\*(DONE|LEFT|NEEDS YOU|GOAL REACHED|CHECKPOINT|OPTION)\s*:\s*\*\*")
# the bare label at the very end of an answer, its value never written: "... LEFT: nothing. GOAL REACHED" (13 Dec: a
# finished review thread was sent on six times, then put to the user). Upper case only, so prose saying "the goal
# reached ..." is none.
BARE_GOAL = re.compile(r"[ \t]+\**GOAL REACHED\**[.!]?\s*$")


_FENCE_OPEN = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_UNTRUSTED_OPEN = re.compile(r"^[ \t]*<<UNTRUSTED\s+([A-Za-z0-9_-]+)>>[ \t]*$")
_INLINE_QUOTE = re.compile(
    r'"[^"\n]*"|“[^”\n]*”|„[^“”\n]*[“”]|«[^»\n]*»|`[^`\n]*`|‘[^’\n]*’|(?<!\w)\'[^\'\n]*\'(?!\w)'
)
_INDENTED_CODE = re.compile(r"^(?: {4,}|\t)")


def _quoted_line_flags(lines: list[str]) -> list[bool]:
    """True for each line inside a Markdown code fence, untrusted spotlight fence, or Markdown blockquote."""
    flags: list[bool] = []
    fence_char = ""
    fence_len = 0
    untrusted = ""
    for line in lines:
        if untrusted:
            flags.append(True)
            if line.strip() == f"<<END {untrusted}>>":
                untrusted = ""
            continue
        if fence_char:
            flags.append(True)
            if re.match(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line):
                fence_char, fence_len = "", 0
            continue
        u = _UNTRUSTED_OPEN.match(line)
        if u:
            untrusted = u.group(1)
            flags.append(True)
            continue
        f = _FENCE_OPEN.match(line)
        if f:
            fence_char, fence_len = f.group(1)[0], len(f.group(1))
            flags.append(True)
            continue
        flags.append(bool(re.match(r"^[ \t]*>", line)))
    return flags


def _strip_quoted_blocks(text: str | None) -> str:
    """Blank out fenced code blocks, untrusted fences, and blockquote lines while keeping line boundaries."""
    lines = (text or "").splitlines()
    flags = _quoted_line_flags(lines)
    return "\n".join("" if quoted else line for line, quoted in zip(lines, flags, strict=True))


def _unquoted_text(text: str | None) -> str:
    """Text with quoted blocks, indented code lines, and inline quoted spans blanked out."""
    out: list[str] = []
    for line in _strip_quoted_blocks(text).splitlines():
        if _INDENTED_CODE.match(line):
            out.append("")
        else:
            out.append(_INLINE_QUOTE.sub(" ", line))
    return "\n".join(out)


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _sub_outside_quotes(pattern: re.Pattern[str], repl: Any, line: str) -> str:
    spans = [(m.start(), m.end()) for m in _INLINE_QUOTE.finditer(line)]
    if not spans:
        return pattern.sub(repl, line)
    return pattern.sub(lambda m: m.group(0) if _in_spans(m.start(), spans) else (repl(m) if callable(repl) else repl), line)


def _split_closing_line(line: str, *, allow_bare_goal: bool = False) -> str:
    line = _sub_outside_quotes(BOLD_LABEL, lambda m: m.group(1).upper() + ":", line)
    if allow_bare_goal:
        line = _sub_outside_quotes(BARE_GOAL, " GOAL REACHED: yes", line)
    spans = [(m.start(), m.end()) for m in _INLINE_QUOTE.finditer(line)]
    matches = [m for m in CLOSING_INLINE.finditer(line) if not _in_spans(m.start(), spans)]
    if len(matches) < 2:
        return line
    parts: list[str] = []
    pos = 0
    for m in matches:
        parts.append(line[pos:m.start()])
        parts.append("\n")
        pos = m.end()
    parts.append(line[pos:])
    return "".join(parts)


def split_closing(text: str | None) -> str:
    """The text with each closing line (DONE, LEFT, NEEDS YOU, GOAL REACHED, CHECKPOINT, OPTION) on a line of its own,
    when they run together: only when at least two of them stand inside a line, so a plain mention stays as it is.
    A bold label ("**Goal reached:** yes") counts as the plain one ("GOAL REACHED: yes").
    Quoted blocks, blockquotes, and inline quoted examples stay untouched."""
    raw = text or ""
    if not raw:
        return ""
    lines = raw.splitlines(keepends=True)
    bare = [ln.rstrip("\r\n") for ln in lines]
    flags = _quoted_line_flags(bare)
    last_non_empty = max((i for i, ln in enumerate(bare) if ln.strip()), default=-1)
    out: list[str] = []
    for idx, (full, line, quoted) in enumerate(zip(lines, bare, flags, strict=True)):
        if quoted or _INDENTED_CODE.match(line):
            out.append(full)
        else:
            ending = full[len(line):]
            out.append(_split_closing_line(line, allow_bare_goal=(idx == last_non_empty)) + ending)
    return "".join(out)


def parse_summary(text):
    out: dict[str, Any] = {"options": []}
    seen_labels: set[str] = set()
    # A paired claim feeds the same verification gates as the usual closing
    # lines. Ignore quoted/fenced/indented examples and preserve explicit
    # contradictions, requests and outstanding work.
    unquoted_blocks = _strip_quoted_blocks(text)
    unquoted_lines = _unquoted_text(text)
    markers = re.sub(
        r"(?im)^([ ]{0,3}(?:[*-][ \t]+)?\*{0,2}STATUS\*{0,2}[ \t]*:[ \t]*\*{0,2}COMPLETE\*{0,2})[ \t]+(?:/[ \t]+)?(?=\*{0,2}REMAINING ORIGINAL WORK\*{0,2}[ \t]*:)",
        r"\1\n",
        unquoted_lines,
    )
    claims = re.findall(r"(?im)^[ ]{0,3}(?:[*-][ \t]+)?\*{0,2}STATUS\*{0,2}[ \t]*:[ \t]*([^\n]+)$", markers)
    remaining = re.findall(r"(?im)^[ ]{0,3}(?:[*-][ \t]+)?\*{0,2}REMAINING ORIGINAL WORK\*{0,2}[ \t]*:[ \t]*([^\n]+)$", markers)
    listing = ""        # a LEFT or NEEDS YOU line with nothing after it: the bullet lines under it are its value
    for line in split_closing(unquoted_blocks).splitlines():
        s = line.strip().lstrip("*-").strip()
        u = s.upper()
        if listing:
            bullet = re.match(r"^\s*(?:[-*•]|\d+[.)])\s+(\S.*)$", line)
            if bullet and not SUMMARY_LINE.match(line):
                out[listing] = "; ".join(x for x in (out[listing], bullet.group(1).strip(" *")) if x)
                continue
            listing = ""
        if _INDENTED_CODE.match(line):
            continue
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
            key = " ".join(label.split()).lower()
            if key in seen_labels:
                continue
            seen_labels.add(key)
            out["options"].append({"label": label, "text": msg, "rec": not out["options"]})
            continue
        if re.fullmatch(r"GOAL REACHED\W*", u):
            out["goal_reached"] = "yes"   # the bare label ends the answer: "LEFT: nothing. GOAL REACHED" (13 Dec)
            continue
        for key, field in (("DONE:", "done"), ("LEFT:", "left"), ("NEEDS YOU:", "needs"), ("GOAL REACHED:", "goal_reached"),
                           ("CHECKPOINT:", "checkpoint"), ("VERDICT:", "verdict"), ("MUST FIX:", "must_fix"), ("SHOULD FIX:", "should_fix"),
                           ("RESULT:", "result"), ("EVIDENCE:", "evidence"), ("CONFIDENCE:", "confidence")):
            if u.startswith(key):
                out[field] = s[len(key):].strip(" *")
                # "LEFT:" and then "- tests not run" / "- PR not merged" lists what is left (13 Dec review finding)
                listing = field if field in ("left", "needs") and not out[field] else ""
    if (len(claims) == len(remaining) == 1 and claims[0].strip(" *.\r").upper() == "COMPLETE"
            and remaining[0].strip(" *.\r").upper() == "NONE" and is_none(out.get("needs"))
            and is_none(out.get("left"))):
        out.setdefault("goal_reached", "yes")
        out.setdefault("left", "nothing")
    return out


# what a sentence of the user's must hold to count as putting something off. Such words are the ground of a park
# (decisions.park_ground) and never a yes to the step they put off (grants.user_said)
PUT_OFF = re.compile(
    r"(?i)\b(later|not now|not yet|not today|not this (week|month|time)|tomorrow|next (week|month|time|year)|another time|"
    r"some other time|for now|for the time being|hold (off|on)|on hold|put (it|this|that|them) (off|on hold|aside)|postpone|"
    r"defer|park (it|this|that|them)|wait(s|ing)?\b|leave (it|this|that|them|the)\b|skip (it|this|that|them|the)\b|"
    r"stays? open|keep (it|this|that) open|no (rush|hurry)|not urgent|until i\b|after i\b|once i\b|when i\b|"
    r"i('ll| will| want to| am going to|'m going to) [^.!?]{0,60}\b(myself|later|first)\b|"
    r"i('ll| will) (do|decide|look|handle|merge|deploy|publish|come back|get back|take care)|myself\b|"
    r"don'?t [^.!?]{0,40}\byet\b|do not [^.!?]{0,40}\byet\b|not (before|until)\b)")


SUMMARY_LINE = re.compile(r"(?i)^\s*[*>-]*\s*\**(DONE|LEFT|NEEDS YOU|GOAL REACHED|CHECKPOINT|OPTION|RESULT|EVIDENCE|CONFIDENCE)\**\s*:")
# a question to the user in an answer's own text: "Decision for you: …", "Your call: …", "Should I …?", "Please reply …"
ASKS = (r"\bdecision for you\b|\bdecide for you\b|\bfor you to decide\b|\byour (call|decision)\b|"
        r"\b(should|shall|may) i\b|\bdo you want\b|\bwould you like\b|\bwant me to\b|"
        r"\bplease (write|reply|tell|say|clarify|explain|describe|confirm|choose|pick|decide|send|answer|specify)\b|"
        r"\blet me know\b|\b(waiting|wait) for your\b")
ASKS_IN_PROSE = re.compile(f"(?i)({ASKS})")
# work a text itself calls open, in words that say so outright: "Still open: …", "Not done: …", "The board restart is
# still pending", "Still unproven: real use", "Not yet tested: a run against …". Only these. Wordings that are as often
# innocent are left to the agent's own closing lines and to the decision engine, which reads the whole answer: in the
# board's history a failure count ("356 passed, 0 failed", "after 3 failed fetches", "the 2 failing tests now pass"),
# "still needs" ("What still needs your OK: merges") and "open point" kept finished threads from being done.
OPEN_STATE = (r"\bstill open\b|\bnot (yet )?(done|finished|fixed|resolved)\b|\bunresolved\b|"
              r"\b(is|are) still pending\b|\bstill failing\b|\bstill unproven\b|\bnot yet (tested|proven|verified)\b")
STATE_IN_PROSE = re.compile(f"(?i)({OPEN_STATE})")
OPEN_IN_PROSE = re.compile(f"(?i)({ASKS}|" + r"\bif you want\b|" + OPEN_STATE + ")")
# a gap in the evidence, in the note writer's own words
EVIDENCE_GAP = re.compile(r"(?i)\bstill (unproven|failing)\b|\bnot yet (tested|proven|verified)\b")
# A sentence that starts with a label saying its content is not there yet, or is the user's to decide: "Not checked:
# whether the next run picks up the fix", "Still to do: one accepted run", "Unproven: real use", "Left: the restart",
# "Next: rerun the checks", "You decide: keep or remove the trial database". The note writer lists a thread's gaps
# this way (in the board's history: "still open" 164 times, "your call" 78, "you decide" 45, "still unproven" 38,
# "still to do" 32, "not yet proven" 24, "not done" 14, "left" 14, down to single uses of "not checked", "not known",
# "unclear"), and agents do in their answers. Only a known label counts, so "Unit tests: 356 passed", "Left untouched:
# your other work", "Left on disk: the old images", "Open http://…", "Risk: …" and "Still needs your OK: merges" (a
# standing limit) are none.
_TAIL = r"(?:[ ,][^:.!?]{0,40})?"           # "… yet", "… live", "… in the report", "…, provable only live"
_OF = r"(?:,[^:.!?]{0,40}| (?:for|on|in|at|if|once|after|when|until)\b[^:.!?]{0,40})?"
PROOF_LABEL = (r"(?:still )?(?:not (?:yet )?(?:proven|proved|verified|tested|checked|confirmed|shown|known|clear|seen|"
               r"reproduced|validated|measured|re-?tested|re-?run|run)|"
               r"un(?:proven|verified|tested|checked|confirmed|clear|known|explained|seen)|failing)\b" + _TAIL)
WORK_LABEL = (r"(?:still )?(?:not (?:yet )?(?:done|finished|fixed|resolved|working|started|ready|settled|live|built|"
              r"implemented|completed?|shipped|deployed|pushed|merged|committed|published|installed)|"
              r"un(?:resolved|finished|fixed|committed|settled)|to do|missing|pending|blocked|deferred)\b" + _TAIL +
              r"|still (?:to fix|running|needed|required|outstanding)\b" + _TAIL +
              r"|(?:still |left )?open(?: (?:items?|questions?|points?|issues?|work|tasks?))?\b" + _OF +
              r"|(?:still )?left(?: to do| over| undone)?\b(?:,[^:.!?]{0,40}| for (?:you|later|now)\b[^:.!?]{0,30})?" +
              r"|(?:remaining|outstanding)(?: (?:work|items?|steps?|tasks?|gaps?))?\b" + _OF +
              r"|blockers?\b" + _OF + r"|next(?: steps?)?\b" + _OF + r"|what(?: is|'s) (?:left|open|missing)\b" + _OF)
ASK_LABEL = (r"your (?:call|decisions?|action|part|one action)\b" + _TAIL +
             r"|you (?:decide|choose|pick|must|need to)\b" + _TAIL +
             r"|needs you\b" + _TAIL + r"|needs your (?:decision|ok|okay|approval|go-ahead|answer|input)\b" + _TAIL +
             r"|needed from you\b" + _TAIL + r"|decisions?(?: needed| for you)?\b" + _TAIL + r"|decide\b" + _TAIL +
             r"|(?:owner|optional) (?:action|decision)\b" + _TAIL)
LABELLED = re.compile(r"(?i)^[\W_]*(?:also |and |but )?(?:(?P<proof>" + PROOF_LABEL + ")|(?P<work>" + WORK_LABEL +
                      ")|(?P<ask>" + ASK_LABEL + r"))\**:\**(?:\s+|$)(?P<what>.*)")


def labelled(sentence: str) -> str:
    """What a sentence's first words label it as: "proof" (not proven, not checked, not known), "work" (not done,
    still to do, left, blocked, next) or "ask" (your call, you decide), when it names something after them; "none"
    when it names nothing ("Still open: nothing.", "Needs you: nothing right now."); '' without such a label."""
    m = LABELLED.match(sentence or "")
    if not m:
        return ""
    what = m.group("what").strip(" *.!")
    if not what or NOTHING_NAMED.match(what):
        return "none"
    return "proof" if m.group("proof") else "work" if m.group("work") else "ask"
# a request to close the thread and nothing else, also by the board's own button: "please click accept yourself", "press
# accept as done" (13 Dec: the note's "Your call: press accept on the board yourself" kept a finished thread open)
CLOSE_ONLY = re.compile(r"(?i)\b(move (it |this |the thread )?to done|close (it|this|the thread|t\d+)|confirm (it'?s |that it'?s )?"
                        r"(done|closed|complete)|confirm closing|"
                        r"(click|press|hit|use|tap)( on)? (the |its |this )?(board'?s )?[\"“']?accept( as done)?|"
                        r"accept (it |this |the thread |this thread |t\d+ )?as done|mark (it|this|the thread|t\d+) (as )?done)\b")
# What may stand next to a close request and still leave it nothing but that: a label in front ("Your call:"), politeness,
# where the button is, and why the agent can't press it itself. An allow list: any other word is a second ask, whatever
# it is ("accept as done, then deploy", "... and push", "... and add the key", "... and tell the customer", "... merge
# it"; 13 Dec, quality review: a list of the words that make a second ask always misses one).
CLOSE_FILLER = frozenset("""
a an the this that its it it's this's thread task t board board's page card row list tab button buttons on in at from of
for here there please kindly just only yourself you your you're call decision decisions needed needs need now when
whenever ready convenient satisfied once if want like is are be can can't cannot couldn't could not since because as so
agent session sessions cloud i i'm me my itself here's press click hit tap use accept accepted done close closed move
mark confirm confirming closing complete completed finished goal reached nothing else left beyond than more other
directly manually by hand own anything and then or also
""".split())


def close_only(text: str) -> bool:
    """The text asks the user for nothing but closing the thread (moving it to done, pressing accept): one close request,
    and every other word of it is in CLOSE_FILLER."""
    if not CLOSE_ONLY.search(text or ""):
        return False
    rest = CLOSE_ONLY.sub(" ", text).lower().replace("’", "'")     # every close request: "confirm it's done and move it to done"
    words = re.findall(r"[a-z][a-z']*|\d+", re.sub(r"\bt\d+\b", " ", rest))
    return all(w in CLOSE_FILLER for w in words)
# The user's own words that close the thread, in English or German: "close this", "accept as done", "mark it done",
# "schließ das", "als erledigt markieren". The whole message must be that request and nothing else (CLOSE_FILLER and the
# German list below are all that may stand next to it), and no negation: "don't close this", "nicht schließen",
# "close it after the deploy" are not close requests.
CLOSE_DE = re.compile(r"(?i)\b(?:(?:schlie(?:ß|ss)(?:e|en)?|abschlie(?:ß|ss)(?:e|en)?|beende(?:n)?)(?:\s+(?:(?:es|das|dies|diesen|dieses|ihn|den)\s+)?"
                      r"(?:thread|task|aufgabe)?)?|(?:akzeptier(?:e|en)|markier(?:e|en))\s+(?:(?:es|das|dies|diesen|dieses|ihn|den)\s+)?"
                      r"(?:thread\s+)?als\s+(?:erledigt|fertig|abgeschlossen|done)|als\s+(?:erledigt|fertig|abgeschlossen|done)\s+"
                      r"(?:akzeptier(?:e|en)|markier(?:e|en)|abhaken|schlie(?:ß|ss)(?:e|en)?)|(?:nach|in)\s+done\s+verschieben)\b")
CLOSE_FILLER_DE = frozenset("""
bitte jetzt sofort gern gerne mal doch schon einfach ja ok okay danke das es ihn den dies diesen dieses thread task aufgabe
als erledigt fertig abgeschlossen done und dann ist sind kannst du könntest kann bist wir ihr sie
""".split())
CLOSE_NEGATION = re.compile(r"(?i)\b(?:not|no|never|don'?t|dont|do not|without|nicht|kein|keine|keinen|nie|niemals|ohne|noch nicht)\b")
CLOSE_LATER = re.compile(r"(?i)\b(?:after|before|once|when|until|if|unless|nach (?:dem|der|den|diesem)|bevor|sobald|wenn|falls|solange)\b")


def close_request(text: str) -> bool:
    """The user's message is a request to close the thread as done, and nothing else (the same as the click on "accept
    as done"): in English by CLOSE_ONLY and CLOSE_FILLER, in German by CLOSE_DE. Short messages only; a negation or a
    condition ("close it after the deploy") is no request."""
    t = " ".join((text or "").replace("’", "'").split())
    if not t or len(t) > 80 or "\n" in (text or "").strip() or CLOSE_NEGATION.search(t) or CLOSE_LATER.search(t):
        return False
    t = re.sub(r"(?i)^(?:(?:ok|okay|yes|yep|ja|also|so|well|thanks|thank you|danke)\b[\s,.!:-]*)+", "", t)   # "ok, close this"
    if CLOSE_ONLY.search(t) and close_only(t):
        return True
    if not CLOSE_DE.search(t):
        return False
    rest = CLOSE_DE.sub(" ", t).lower()
    return all(w in CLOSE_FILLER_DE or w in CLOSE_FILLER for w in re.findall(r"[a-zäöüß][a-zäöüß']*|\d+", re.sub(r"\bt\d+\b", " ", rest)))


# "LEFT: nothing" in the agent's own words: nothing, none or a dash, at most with what it is nothing for ("Nothing for
# this thread", "Nothing required", "No open items"). Anything more is something left, and the thread is not done:
# "nothing for this question", "Optional: redirect the old link" (a board restart alone is the exception: RESTART_ONLY).
# A named work kind can qualify an empty remainder; an unspecified "original
# task" is still ambiguous. Neither form can consume exceptions or extra work.
_WORK_KIND = r"(?:assessment|audit|review|report|cli|command-line)\s+"
_NOTHING = (r"(?i)^\W*(nothing|none|n/?a|-|no(\s+(more|further|remaining|open|outstanding))*\s+"
            rf"(?:{_WORK_KIND})?(work|items?|tasks?|steps?))"
            r"(\s+(is|more|else|left|open|required|remaining|remains|further|needed|pending|outstanding|to do))*"
            r"(\s+(for|in|on|within)\s+(this\s+|the\s+)?"
            rf"(?:(?:whole\s+)?(?:{_WORK_KIND})?|original\s+{_WORK_KIND})(thread|task|goal|work|t\d+))?")
# A scope note must be a complete statement. Free-form text after "nothing" can still contain required work.
_OUT_OF_SCOPE = r"out[- ]of[- ](?:scope|(?:this|the) scope)"
_SCOPE_SUBJECT = (r"(?:(?!(?:and|or|but|except|unless|until|still|not|never|needs?|must|required|pending|requires?)\b)"
                  r"[\w/-]+\s+){1,8}")
_LEFT_SCOPE_NOTE = (
    rf"(?:{_SCOPE_SUBJECT}(?:is|are|was|were)\s+(?:unrelated(?: to (?:this|the) (?:task|scope|goal|change|work|thread))?"
    rf"|{_OUT_OF_SCOPE}|outside (?:this|the) (?:task|scope|goal|change|work|thread))"
    rf"|{_OUT_OF_SCOPE}(?:\s+(?:items?|changes?|checks?|tests?|fixtures?|work)\s+"
    r"(?:noted|listed|mentioned|documented)\s+(?:above|elsewhere|separately))?)"
)
NOTHING_LEFT = re.compile(
    _NOTHING + r"\W*$|(?i:^\W*(?:nothing|none)\b\s*"
    rf"(?:\(\s*{_LEFT_SCOPE_NOTE}[.!]?\s*\)|[;,:—–]\s*{_LEFT_SCOPE_NOTE})[.!\s*]*$)"
    # A second, fully bounded empty-work statement may confirm the first.
    r"|(?i:^\W*(?:nothing|none)[.!]\s+no\s+(?:remaining|outstanding|further|open)\s+"
    r"work(?:\s+or\s+cleanup\s+items?)?[.!\s*]*$)"
)
# the same after a label in a sentence, where "Needs you: nothing right now." is nothing too. "Unproven: nothing was
# built or run" is not: it names what is unproven.
NOTHING_NAMED = re.compile(_NOTHING + r"(\s+(from|for) you)?(\s+((right\s+)?now|for now|yet|currently|so far|today|"
                           r"at (the|this) (moment|time|point)))?\W*$")
# A remainder that is only a board restart: "Restart the board from the page menu so it loads the new prompt", "The
# board restart is still pending", "Nothing; the restart is yours". A restart is never a question (authority notes): it
# loads on the next one. A restart of anything else ("restart the production server") is no board restart.
RESTART_ONLY = re.compile(r"(?i)^\W*(?:(?:nothing|none)\W+(?:(?:but|except|beyond|other than)\s+)?)?"
                          r"(?:(?:only|just|please|you|then|still|also)\s+)*(?:(?:the|a|your|one)\s+)?(?:board\s+)?"
                          r"restart(?:ing|ed)?\b(?P<rest>[^.;!?]*)\W*$")
_RESTART_NEXT = re.compile(r"(?i)^\s*(?:(?:of\s+)?(?:the\s+|this\s+)?board\b|(?:is|so|to|from|via|in|on|once|when|after|later|now|yet|"
                           r"still|pending|remains|left|needed|required|would|will|needs|by|through|with|\(|-|—|,|:|$))")
_RESTART_OTHER = re.compile(r"(?i)\b(deploy\w*|push\w*|merg\w*|production|prod|server|service|database|migrat\w*|publish\w*|"
                            r"release\w*|install\w*|delet\w*|computer|pc|machine|then|also|and\s+(?:check|test|verify|run|fix))\b")


def restart_only(text: str) -> bool:
    """True when a sentence asks or leaves nothing but a restart of the board (with or without a label before it)."""
    for s in (text or "", re.sub(r"^\W*[A-Za-z][\w ']{0,30}:\s*", "", text or "")):
        m = RESTART_ONLY.match(s.strip())
        if m and _RESTART_NEXT.match(m.group("rest")) and not _RESTART_OTHER.search(s):
            return True
    return False


def without_restart(text: str) -> str:
    """A text without what only asks for a board restart: summary lines (LEFT, NEEDS YOU) whose value is only that read
    "nothing", and such sentences elsewhere are dropped."""
    out: list[str] = []
    for line in (text or "").splitlines():
        m = re.match(r"(?i)^(\s*[*>-]*\s*\**(?:LEFT|NEEDS YOU)\**\s*:\s*\**)(.*)$", line)
        if m:
            out.append(m.group(1) + "nothing" if restart_only(m.group(2)) else line)
            continue
        parts = re.split(r"(?<=[.!?])\s+", line)
        kept = [p for p in parts if not restart_only(p)]
        if kept or not line.strip():
            out.append(" ".join(kept) if len(kept) != len(parts) else line)
    return "\n".join(out)


def self_says_open(answer: str) -> str:
    """The answer's own summary lines: GOAL REACHED: no, or a NEEDS YOU that asks for more than closing the thread, mean
    the thread is not complete, whatever the engine decided. Returns what it asks (or why), "" when they allow complete."""
    summ = parse_summary(answer or "")
    needs = blocking_part((summ.get("needs") or "").strip()).strip(" .;,")   # optional or deferred asks don't count
    if not is_none(needs) and not close_only(needs):
        return needs
    if (summ.get("goal_reached") or "").strip().lower().startswith("no"):
        left = (summ.get("left") or "").strip()
        if not is_none(left) and not blocking_part(left).strip(" .;,"):
            return ""                       # "no" only over optional extras or items the user put off (B9, B13)
        return needs if not is_none(needs) else "its answer says the goal is not reached yet"
    return ""


# an answer that ends its run to wait for something it started: "Waiting for the suite result.", "The previous run's
# destroy is still going; I'll be notified when it ends.", "Init and OIDC login are through; apply is running." (13 Dec,
# T146, T154, T288, T310: nothing wakes an ended run, so the thread was sent on and came back the same way)
WAITS_ON_RUN = re.compile(
    r"(?i)\b(?:waiting (?:for|on) (?:the |its |a |my )?(?:\w+ )?(?:suite|tests?|results?|checks?|ci|run|build|deploy\w*|job|"
    r"pipeline|destroy|apply|workflow)|i'?ll (?:be notified|continue|check back|report back|look again|get back|pick (?:it|this) up)\b|"
    r"(?:is|are) still (?:running|going|in progress)|(?:apply|destroy|suite|build|run|ci|checks?|tests?|job|deploy\w*|"
    r"workflow|pipeline) (?:is|are) (?:still )?(?:running|going|in progress))")
# a finished answer in plain words, for an answer without its closing lines: "Nothing is left in this thread.", "There
# is no further work to do.", "The task is fully done.", "The goal is reached."
FINISHED_PROSE = re.compile(
    r"(?i)\b(?:nothing (?:else |more )?(?:is |remains )?(?:left|open|remaining|to do)|nothing remains|"
    r"there is (?:nothing|no (?:further|more|other) work)(?: (?:left|open|to do))?|no (?:further|more) work|"
    r"(?:the|this|my) (?:task|goal|work|review) is (?:fully |now |all )?(?:done|complete|completed|finished|reached)|"
    r"(?:the|this|my|its|thread's|task's) goal (?:is|was|has been) (?:fully |now )?reached)\b")


LABEL_NAMES_SOMETHING = re.compile(r"(?i)\b(?:LEFT|NEEDS YOU)\**\s*:\**\s*(?!\**\s*(?:nothing|none|n/?a|-)\b)\w"
                                   r"|\bGOAL REACHED\**\s*:\**\s*no\b")


YOURS = re.compile(r"(?i)\b(?:(?:is|are|stays?|remains?) yours\b|your (?:step|steps|call|decision|turn|move|job|part|action)\b|"
                   r"(?:up to|for) you to\b|you (?:still )?(?:need|have) to\b|you (?:must|should)\b)")


# work the text admits is not done yet, in plain words: "I haven't run the tests yet", "the PR is not merged yet",
# "still have to push", "yet to be checked". "I did not merge it" stays out: in finished answers it reports a choice.
NOT_YET_DONE = re.compile(r"(?i)\b(?:(?:have|has)(?:n'?t| not) [^.;!?]{0,50}\byet\b|not (?:\w+ )?yet\b|"
                          r"(?:still|yet) (?:have|has|need|needs) to\b|(?:is|are) yet to\b|yet to be\b)")


def ended_to_wait(answer: str) -> bool:
    """The answer has no closing lines and its last words say it waits for something still running."""
    summ = parse_summary(answer or "")
    if any(k in summ for k in ("left", "goal_reached", "needs")):
        return False
    return bool(WAITS_ON_RUN.search((answer or "")[-400:]))


def prose_finished(answer: str) -> bool:
    """An answer whose closing lines are missing says in plain words that it is finished, and nothing in its text is
    open, asked or still running."""
    if not FINISHED_PROSE.search(answer or "") or ended_to_wait(answer) or WAITS_ON_RUN.search((answer or "")[-400:]):
        return False
    if LABEL_NAMES_SOMETHING.search(answer or ""):
        return False                   # a LEFT, NEEDS YOU or GOAL REACHED label inside the text says otherwise
    if YOURS.search(blocking_part(answer or "")):
        return False                   # "That publish is your step." hands the user something
    if NOT_YET_DONE.search(blocking_part(answer or "")):
        return False                   # "The goal is reached, but I haven't run the tests yet." (13 Dec review finding)
    return not says_open(answer or "") and not asks_in_prose(blocking_part(answer or ""))


def lines_say_open(answer: str) -> str:
    """Why the answer's own summary lines don't say "finished"; '' when they do. Finished means all three: NEEDS YOU asks
    nothing beyond closing the thread, GOAL REACHED says yes, and LEFT says nothing. The board offers "accept as done"
    only then: an item the agent calls optional, or one the user put off, is still something left."""
    summ = parse_summary(answer or "")
    needs = (summ.get("needs") or "").strip()
    if not is_none(needs) and not close_only(needs):
        return f"it asks: {short(needs, 200)}"
    goal = (summ.get("goal_reached") or "").strip().lower()
    left = (summ.get("left") or "").strip()
    if not goal and (not left or NOTHING_LEFT.match(left)) and prose_finished(answer):
        return ""      # no GOAL REACHED line, nothing left, and the text says it is finished in plain words (13 Dec)
    if not goal.startswith("yes"):
        return "it says the goal is not reached" if goal.startswith("no") else "it doesn't say the goal is reached"
    if left == "" and "left" in summ:
        return ""                     # "LEFT:" written with nothing after it says nothing is left (13 Dec)
    if not NOTHING_LEFT.match(left):
        return f"left: {short(left, 200)}" if left else "it has no LEFT line"
    return ""


# Non-standard status labels that explicitly report unfinished/blocked/failed work (never a formatting-only issue).
NON_COMPLETE_STATUS = re.compile(
    r"(?im)^[ \t>*_#-]*(?:(?:final|overall|task|thread|current|work)\s+)?(?:status|state|outcome|result|completion|verdict)"
    r"\s*\*{0,2}\s*:\s*\*{0,2}\s*(?:in\s*progress|incomplete|partial|pending|blocked|failed|error|open|"
    r"not\s+(?:done|complete|finished|ready)|waiting|paused|stopped)\b"
)
# Non-standard completion labels agents substitute for literal DONE / LEFT / GOAL REACHED (e.g. T608: "STATUS: COMPLETE").
PARAPHRASED_COMPLETE = re.compile(
    r"(?im)^[ \t>*_#-]*(?:"
    r"(?:(?:final|overall|task|thread|work|delivery|pr)\s+)?(?:status|state|outcome|result|completion|verdict)"
    r"\s*\*{0,2}\s*:\s*\*{0,2}\s*(?:complete(?:d)?|done|finished|resolved|ready|passed|pass|green|success(?:ful)?|all\s+done|goal\s+reached)\b"
    r"|(?:remaining(?:\s+original)?(?:\s+work|\s+items?|\s+tasks?)?|open\s+(?:items?|work|tasks?)|blockers?|follow-?ups?)"
    r"\s*\*{0,2}\s*:\s*\*{0,2}\s*(?:none|nothing|n/?a|-|0)\W*$"
    r")"
)
# Complete-looking prose without literal closing lines (strict enough not to match short progress/lookup lines).
COMPLETE_LOOKING = re.compile(
    r"(?i)\b(?:"
    r"all\s+(?:requested\s+|required\s+)?(?:changes|tasks|work|items|steps|fixes|tests|checks)\s+(?:are|have\s+been)\s+(?:now\s+)?(?:complete(?:d)?|done|finished|implemented|verified|passing|passed|green)"
    r"|(?:implementation|fix|feature|change|update|migration|refactor|patch|pr)\s+is\s+(?:now\s+)?(?:complete(?:d)?|done|finished|verified|ready)"
    r"|everything\s+is\s+(?:now\s+)?(?:complete(?:d)?|done|finished|implemented|verified|passing|green)"
    r"|work\s+is\s+(?:now\s+)?(?:complete(?:d)?|done|finished)"
    r"|task\s+complete(?:d)?|all\s+done|fully\s+(?:complete(?:d)?|implemented|verified)"
    r")\b"
)


def closing_format_issue(answer: str, summary: str = "") -> str:
    """Why an otherwise complete-looking answer needs a crisp 1-turn literal closing-line reminder; '' when it is
    already accepted as finished, or when it actually has open work, a wait, a verification gap, or a user question."""
    text = (answer or "").strip()
    if not text or not not_finished(text, summary):
        return ""
    if verification_gap(text, summary) or ended_to_wait(text) or WAITS_ON_RUN.search(text[-400:]):
        return ""
    lines_err = lines_say_open(text)
    if lines_err not in ("it doesn't say the goal is reached", "it has no LEFT line"):
        return ""
    if NON_COMPLETE_STATUS.search(text):
        return ""
    if (says_open(text, asks=False) or self_scoped(text) or asks_in_prose(blocking_part(text))
            or NOT_YET_DONE.search(blocking_part(text)) or YOURS.search(blocking_part(text))
            or note_says_open(text, summary)):
        return ""
    for line in text.splitlines():
        if SUMMARY_LINE.match(line):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            if labelled(sentence) in ("proof", "work", "ask"):
                return ""
    summ = parse_summary(text)
    goal = (summ.get("goal_reached") or "").strip().lower()
    unquoted = _unquoted_text(text)
    if PARAPHRASED_COMPLETE.search(unquoted):
        return "uses a non-standard completion label without literal DONE:/LEFT:/GOAL REACHED: closing lines"
    if goal.startswith("yes"):
        return "has GOAL REACHED: yes without a literal LEFT: line"
    if COMPLETE_LOOKING.search(unquoted):
        return "looks complete but omits literal DONE:/LEFT:/GOAL REACHED: closing lines"
    return ""


RELEASE_WORDS = re.compile(r"(?i)\b(push|pushed|pushing|merge|merged|deploy|deployed|publish|published|release|released|"
                           r"ship|shipped)\b")
# a sentence labelled with the bare fact that something is not out yet: "Not pushed yet: …", "Not shipped: …"
RELEASE_STATE = re.compile(r"(?i)^[\W_]*(?:also |and |but )?(?:still )?not (?:yet )?(?:pushed|merged|deployed|published|"
                           r"shipped|released)\b")


def note_only_release(found: str, answer: str) -> bool:
    """A push/merge/deploy question only the note writer raised, from "nothing was pushed" (T58, 4 Dec). It doesn't
    reopen a finished thread: work kept local is finished under the hard limits. It isn't hidden either:
    match_decision_buttons gives it its button when the action is possible, and drops it from the text when not."""
    if not RELEASE_WORDS.search(found):
        return False
    summ = parse_summary(answer)
    if not is_none(summ.get("needs") or "") or (summ.get("goal_reached") or "").strip().lower().startswith("no"):
        return False
    body = "\n".join(ln for ln in answer.splitlines() if not SUMMARY_LINE.match(ln))
    return not any(RELEASE_WORDS.search(s) and OPEN_IN_PROSE.search(s) for s in re.split(r"(?<=[.!?])\s+|\n", body))


def says_open(text: str, asks: bool = True) -> list[str]:
    """The sentences of a text (an answer's own text, or the note written from it) that keep its thread from being
    done: work the text itself calls open, unproven or failing, whatever else it calls it (optional, put off by the
    user), and, with asks, the questions and offers it does not mark optional or put off."""
    return [s for s in _hits(text, OPEN_IN_PROSE) if labelled(s) != "none"       # "Still open: nothing." is none
            and (STATE_IN_PROSE.search(s) or (asks and OPEN_IN_PROSE.search(blocking_part(s))))]


# A check the report says was not run: "Live cloud run not done", "Scanners, Postgres integration test and live staging
# probe not run", "Not yet tested: a run against the real cloud". A clause counts when it names a check (CHECK_WORDS)
# and says it did not happen (UNRUN), or when it carries a proof label (labelled: "Not checked: …", "Unproven: …").
UNRUN = re.compile(r"(?i)\b(?:not (?:yet |been )*(?:run|tested|verified|exercised|executed|tried|checked|done)|never (?:been )?(?:run|tested)|"
                   r"untested|unverified|(?:wasn|weren|hasn|haven)'?t (?:been )?(?:run|tested))\b")
CHECK_WORDS = re.compile(r"(?i)\b(?:live|real|cloud|end-to-end|e2e|smoke|integration|acceptance|staging|probes?|scanners?|tests?|"
                         r"suite|checks?|runs?|sessions?|trial)\b")
LIVE_WORDS = re.compile(r"(?i)\b(?:live|real|cloud|end-to-end|e2e|smoke|staging|probe|session)\b")
# nothing was left untested: "nothing untested", "no check was skipped" say the opposite of a gap
NO_GAP = re.compile(r"(?i)\b(?:nothing|none|no \w+)\s+(?:\w+\s+)?(?:is |was |were |remains? )?(?:untested|unverified|unrun|not (?:run|tested))")
# the user asks for a real run of it: "you should do a live run", "run a live test", "try it in the real cloud"
LIVE_ASK = re.compile(r"(?i)\b(?:do|run|try|make|start|need|want|should|must|please|let'?s)\b[^.!?\n]{0,40}\b(?:live|real|cloud|end-to-end|e2e)\s+"
                      r"(?:run|test|check|session|trial)s?\b|\b(?:live|real)\s+(?:run|test)\b[^.!?\n]{0,20}\b(?:please|now|first)\b")


def unrun_check(answer: str, summary: str = "") -> str:
    """The first clause of the agent's LEFT or DONE line (or of the note written from it) that names a check which was
    not run, '' when none: what the done card offers to run. A failure ("Still failing: …") is no unrun check."""
    summ = parse_summary(answer or "")
    for text in (summ.get("left") or "", summ.get("done") or "", summary or ""):
        for s in (x.strip(" *-") for x in re.split(r"(?<=[.!?])\s+|\n|;", text)):
            if not s or NO_GAP.search(s) or ASKS_IN_PROSE.search(s):
                continue
            kind = labelled(s)
            if (kind == "proof" and not re.match(r"(?i)\W*(?:still )?failing", s)) \
                    or (kind != "none" and UNRUN.search(s) and CHECK_WORDS.search(s)):
                return short(s.rstrip(".!"), 200)
    return ""


def asked_live_run(texts: list[str]) -> bool:
    """One of the user's messages asks for a real run ("you should do a live run"), and none of its words say no."""
    return any(LIVE_ASK.search(t or "") and not CLOSE_NEGATION.search(t or "") for t in texts)


def run_option(item: str) -> Option:
    """The button that runs exactly the unrun check the report names ("Run live test" for a live one)."""
    return {"label": "Run live test" if LIVE_WORDS.search(item) else "Run the check", "rec": False,
            "text": f"Run exactly the check your report says was not run: {short(item, 200)}. Run it for real, change nothing "
                    "else, and report what ran and what it returned. If it cannot run, say why."}


# An order's own ruling that a check is not needed: "Assumption: a real 429 from the cloud is not needed, because ...".
# Only a sentence the order labels as its assumption counts, and only when it says the thing is not needed.
ORDER_ASSUMPTION = re.compile(r"(?i)(?:^|(?<=[.!?\n])\s*)assumption\s*:\s*(?P<what>[^.!?\n]+)")
NOT_NEEDED = re.compile(r"(?i)\b(?:not|n't|never)\s+(?:\w+\s+)?(?:needed|required|necessary)\b|\bno need\b|\bunnecessary\b")
WORD = re.compile(r"[a-z0-9]+")
COMMON = frozenset("""
the a an and or of to in on at for from by with without is are was were be been not no it its this that these those
than then also only one any all each every so as but if into about against does do did done has have had because
""".split())


def _subject_words(text: str) -> set[str]:
    return {w for w in WORD.findall((text or "").lower()) if w not in COMMON and (len(w) > 2 or w.isdigit())}


# Words of a warning that an assumption about something else never waives: it clears them only when it names them.
SENSITIVE = re.compile(r"(?i)\b(auth\w*|log-?in|sign-?in|sign-?on|sso|oauth|credential\w*|passwords?|tokens?|secrets?|keys?|"
                       r"permissions?|access|roles?|security|secure|encrypt\w*|tls|ssl|certificates?|csrf|xss|injection|"
                       r"vulnerab\w*|privacy|personal data|pii)\b")
# "... unverified against a real cloud 429": the check the sentence names is what it was not verified against
CHECK_TARGET = re.compile(r"(?i)^\W*(?:against|on|in|with|via|from|using|through)\b(?P<target>.+)$")
LABEL_HEAD = re.compile(r"(?i)^\W*[\w ]{1,30}:\s*")


def named_check(clause: str) -> set[str]:
    """The subject words of the check a clause says was not run: what follows the unrun words when they say against what
    ("unverified against a real cloud 429": real, cloud, 429), else what comes before them ("Not checked: the deploy
    to a real cloud server was not run": deploy, real, cloud, server). Empty when the clause names no unrun check."""
    if not UNRUN.search(clause or ""):
        return set()
    rest = LABEL_HEAD.sub("", clause, count=1)      # "Not checked: the deploy ..." names its check after the label
    m = UNRUN.search(rest)
    if not m:
        return _subject_words(rest)
    after = CHECK_TARGET.match(rest[m.end():])
    if after:
        return _subject_words(after.group("target"))
    return _subject_words(rest[:m.start()])


def ruled_out_by_order(sentence: str, order: str) -> bool:
    """The note's sentence names an unproven check ("... is unverified against a real cloud 429") that the order the
    run answered already ruled not needed in its own assumption ("Assumption: a real 429 from the cloud is not
    needed"): the decider settled that check before the run, so it is no open work. Strict, because it clears a
    blocker of "accept as done": every clause of the sentence that names an unrun check must name exactly what the
    assumption rules out (the same subject words, no more and no fewer), and a sentence about security, sign-in,
    credentials or access is never cleared. A waiver of one check never clears another (the review on 14 Dec: "a
    real deploy is not needed" must not clear "authentication untested on the real cloud server"). order is the
    order's own words (order_of): nothing quoted."""
    if not order or not UNRUN.search(sentence or "") or NO_GAP.search(sentence or ""):
        return False
    if SENSITIVE.search(sentence):
        return False                       # security, sign-in, credentials, access: never waived by any assumption
    clauses = [c for c in re.split(r"[;,]", sentence) if UNRUN.search(c)]
    checks = [named_check(c) for c in clauses]
    if not checks or not all(checks):
        return False
    for m in ORDER_ASSUMPTION.finditer(order):
        what = m.group("what")
        nn = NOT_NEEDED.search(what)
        if not nn:
            continue
        ruled = _subject_words(what[:nn.start()])
        if ruled and all(c == ruled for c in checks):
            return True
    return False


# Quoted text in an order is someone else's words (the user's, a reviewer's, an agent's): never the order's assumption
QUOTED = re.compile(r"\"[^\"\n]*\"|“[^”\n]*”|„[^“”\n]*[“”]|«[^»\n]*»|`[^`\n]*`|(?<!\w)'[^'\n]*'(?!\w)|(?m:^[ \t]*>.*$)")
# an order that passes on someone else's words: the orchestrator relaying the user or another thread
RELAYS = re.compile(r"(?i)^\W*(?:orchestrator\s*,?\s*)?(?:relay\w*|from\s+\S+\s*\(|findings\s+of\b)|\brelaying\b|\bquoted?\b")


def own_words(text: str) -> str:
    """An order without its quoted parts (quotation marks, backticks, '>' lines)."""
    return QUOTED.sub(" ", text or "")


def order_of(msg: dict[str, Any]) -> str:
    """The order a run answered, as far as its own assumptions may settle a check: the decision engine's own
    instruction, or the orchestrator's own message, without anything quoted in it. '' for everything else: the user's
    message, a message relayed from the user or another thread, review findings, a board wake-up. Strict, because it
    clears blockers of "accept as done" (the second security review, 14 Dec: a quoted "Assumption: ..." must never
    count)."""
    text = str(msg.get("text") or "")
    engine = (msg.get("by_orch") and msg.get("orch_kind") == "continue" and msg.get("decider") == "engine"
              and not msg.get("wake"))
    orch = (msg.get("from_orch") and not msg.get("by_orch") and not msg.get("from_agent")
            and not msg.get("orch_kind"))
    if not (engine or orch) or msg.get("relay") or msg.get("from_agent") or msg.get("review") or RELAYS.search(text[:200]):
        return ""
    return own_words(text)


def note_of(msg: dict[str, Any]) -> str:
    """The note written from a run's answer, as the board's checks read it: without the sentences that name only a
    check the order of that run ruled not needed (13 Dec, T224: the order said "a real 429 from the cloud is not
    needed", the report followed it, and the note's "unverified against a real cloud 429" kept the finished thread
    from "accept as done")."""
    note, order = str(msg.get("summary") or ""), order_of(msg)
    if not note or not order:
        return note
    out = []
    for line in note.splitlines():
        kept = [s for s in re.split(r"(?<=[.!?])\s+", line) if not (s.strip() and ruled_out_by_order(s, order))]
        if any(s.strip() for s in kept):
            out.append(" ".join(kept))
    return "\n".join(out)


def note_says_open(answer: str, summary: str) -> str:
    """Open work the note written from an answer still names, '' when none: sentence by sentence, what the note
    labels as not proven, not done or the user's call ("Not checked: …", "Still to do: …", "You decide: …") and what
    it calls open in other words, without a push the note writer raised by itself. The note is what the user reads
    next to "accept as done": the two must not contradict each other."""
    hits: list[str] = []
    for line in (summary or "").splitlines():
        for s in (x.strip() for x in re.split(r"(?<=[.!?])\s+", line)):
            kind = labelled(s)
            gap = kind in ("proof", "work")
            # a gap counts whatever else its sentence calls it; a question only when it is not optional or put off
            if kind == "none" or (not gap and close_only(s)) \
                    or not (gap or (kind == "ask" and blocking_part(s)) or says_open(s)):
                continue
            # A push the note writer raised by itself is no open work: its question ("Your call: push it now") or the
            # bare fact ("Not pushed yet: it sits on this computer"). A gap that only mentions a release stays one:
            # "Still open: the deploy check on the live server", "Still unproven: the merge on real data".
            waivable = RELEASE_STATE.match(s) or (not gap and not EVIDENCE_GAP.search(s))
            if not (waivable and note_only_release(s, answer or "")):
                hits.append(s)
    return " ".join(hits[:2])


# Work the agent itself puts outside its task or onto a later step, in its own text: "These changes reach Core with
# the next release repin, which is out of scope here." (T04, 9 Dec), "redeploying the live processor is a separate
# production step, out of scope" (T02). Only the user puts work off; an agent that does it has work left, whatever its
# LEFT line says. A sentence that names another thread hands an item to that thread, which is no work of this one.
SELF_SCOPED = re.compile(
    r"(?i)\b(out of (?:this |the |my |its )?scope|(?:outside|beyond) (?:the|this|its|my) (?:task|goal|scope|thread)|"
    r"not part of (?:the|this|its|my) (?:task|goal|scope|thread)|"
    r"(?:separate|later|follow-?up) (?:production |release |deploy(?:ment)? )?(?:step|task|pr|release|change|rollout)|"
    r"(?:with|in|at|on) the next (?:release|repin|deploy\w*|rollout|version)\b|"
    r"(?:left|kept|saved|parked)\b[^.;:]{0,50}\bfor (?:later|a later|another)\b)")
OTHER_THREAD = re.compile(r"(?i)\bT\d+\b|\b(?:other|another) (?:thread|session)s?\b|\bother threads'")


def self_scoped(answer: str) -> list[str]:
    """The sentences of an answer's own text in which the agent puts work outside its task or onto a later step."""
    return [s for s in _hits(answer, SELF_SCOPED) if not OTHER_THREAD.search(s)]


def not_finished(answer: str, summary: str = "") -> str:
    """Why a thread is not finished, '' when it is: its agent's own closing lines first, then work the answer's text
    calls open outright, then work it puts outside its task or onto a later step itself (self_scoped), then open work
    or a question in the note written from it (the note is what the user reads
    next to the button). Only these count. Nothing the decision engine writes can switch this check off, and the
    board offers "accept as done" only when it returns ''. A question-like phrase in the text is not counted here: its
    NEEDS YOU line has just said it needs nothing (see asks_user), and the engine reads the text itself. The rest of
    the text is read by the note's writer, who has to name what it leaves undone or unproven (prompts.SUMMARY_PROMPT,
    "open"): a wording rule over a whole answer misfires ("0 failed", "left in place"), a model reading it does not.
    A remainder that is only a board restart is nothing left (only_restart_left)."""
    gap = verification_gap(answer, summary)
    if gap:
        return gap
    found = _open_items(answer, summary)
    return "" if found and not _open_items(without_restart(answer), without_restart(summary)) else found


# What a read-only report thread's LEFT line may hold without naming open work: its scope notes ("Not applicable: a
# live run", "Out of scope: the deploy", "Optional: a chart") and its "could not check" disclosures ("Could not check
# the Windows host: no access"). Such a thread changes nothing, so these are limits of its report, not work it can do
# (22 Dec: six continues in eleven minutes told a read-only research thread to restate exactly these lines). Only a
# whole item counts: "not applicable: X; write section 3" still leaves "write section 3".
SCOPE_NOTE = re.compile(
    r"(?i)^[\W_]*(?:(?:scope|report) notes?\b[^:]{0,60}:\s*)?(?:"
    r"scope notes?\b|not applicable\b|n/a\b|out of (?:the |this |its )?scope\b|not in (?:the |this )?scope\b|"
    r"outside (?:the |this |its )?(?:task|scope|assignment)\b|beyond (?:the |this |its )?(?:task|scope)\b|"
    r"optional(?:ly)?\b|nice[- ]to[- ]have\b|"
    r"(?:i |we )?(?:could ?not|couldn'?t|can ?not|can'?t|was unable to|were unable to|unable to)\s+"
    r"(?:be\s+)?(?:check|verif|confirm|test|access|reach|inspect|see|read|reproduce)\w*|"
    r"no access\b|not (?:checkable|verifiable|accessible|reachable)\b)")
# A live, end-to-end or runtime trial that did not happen: due for an operational change only, never for a report.
LIVE_NOTE = re.compile(r"(?i)\b(?:live|end-to-end|e2e|runtime|queue|integration)\b")
REPORT_ITEM_SPLIT = re.compile(r"\s*;\s*|\n+|(?<=[.!?])\s+(?=[A-Z])")


def scope_note(item: str) -> bool:
    """True when an item of a report is only a scope note or a could-not-check disclosure (SCOPE_NOTE), or a live
    trial it says did not happen (no work of a thread that changes nothing)."""
    item = (item or "").strip()
    if not item:
        return True
    if SCOPE_NOTE.match(item):
        return True
    return bool(LIVE_NOTE.search(item) and (verification_gap(item) or UNRUN.search(item) or labelled(item) == "proof"))


def left_without_scope_notes(left: str) -> str:
    """A LEFT value without the items that are only scope notes or disclosures; '' when nothing else is in it."""
    items = [x.strip(" -*•") for x in REPORT_ITEM_SPLIT.split(left or "")]
    kept = [x for x in items if x.strip(" .") and not scope_note(x)]
    return "; ".join(kept)


def without_scope_notes(text: str) -> str:
    """A report-only thread's answer or note without its scope notes: the sentences that are only a scope note or a
    disclosure go, and its LEFT line keeps only what still names work (or says nothing). Other lines stay as written."""
    out: list[str] = []
    for line in (text or "").splitlines():
        if SUMMARY_LINE.match(line):
            out.append(line)
            continue
        parts = re.split(r"(?<=[.!?])\s+", line)
        kept = [p for p in parts if not scope_note(p.strip(" -*•"))]
        if kept or not line.strip():
            out.append(" ".join(kept) if len(kept) != len(parts) else line)
    rest = "\n".join(out)
    summ = parse_summary(text or "")
    if summ.get("left"):
        # the last LEFT line is the one parse_summary reads: the filtered value takes its place
        rest += "\nLEFT: " + (left_without_scope_notes(summ["left"]) or "nothing")
    return rest


def report_not_finished(answer: str, summary: str = "") -> str:
    """not_finished for a thread that changes nothing (a read-only research or report thread): its closing lines and
    its text still have to say the report is finished, but its scope notes, its could-not-check disclosures and a
    live trial it did not run are no open work, and putting something outside its task is a scope note, not work it
    put off. Real open work ("LEFT: section 3 is not written") still counts."""
    found = _report_items(answer, summary)
    return "" if found and not _report_items(without_restart(answer), without_restart(summary)) else found


def _report_items(answer: str, summary: str = "") -> str:
    a, s = without_scope_notes(answer), without_scope_notes(summary)
    return lines_say_open(a) or " ".join(says_open(a, asks=False)[:2]) or note_says_open(a, s)


# A decision's own reason that says the task is met ("The report meets the task", "the goal is reached", "nothing is
# really left"): such a decision is no continue (decisions.apply_decision). Not when the same clause says otherwise
# ("not met", "met except the merge", "reached once the checks pass").
TASK_MET = re.compile(
    r"(?i)\b(?:(?:the |its |this )?(?:report|work|answer|deliverable|result|delivery)s? (?:already )?"
    r"(?:meets|fulfil+s|satisfies|covers|completes) (?:the |its |this )?(?:task|goal|assignment|brief)|"
    r"(?:the |its |this )?(?:task|goal|assignment)(?: is| has been| was)? (?:met|reached|fulfil+ed|satisfied|achieved)|"
    r"nothing (?:real(?:ly)? )?(?:is )?(?:left|open)|no (?:real )?open work (?:is )?(?:left|remains))\b")
MET_NEGATED = re.compile(r"(?i)\b(?:not|n't|never|no longer|fails? to|yet to|partly|partially|almost|nearly|would|will|"
                         r"once|when|after|if|until|unless|as soon as)\b")
MET_EXCEPT = re.compile(r"(?i)^\W*(?:\w+\W+){0,3}?(?:except|but|other than|apart from|besides|save for|only after|once|"
                        r"when|if|until|yet)\b")


def says_task_met(reason: str) -> bool:
    """True when a decision's reason itself says the task is met, in a clause that neither negates nor limits it."""
    for clause in re.split(r"[.;!?\n]+|\s[-—]\s", reason or ""):
        for m in TASK_MET.finditer(clause):
            if MET_NEGATED.search(clause[:m.start()]) or MET_EXCEPT.match(clause[m.end():]):
                continue
            return True
    return False


def only_restart_left(answer: str, summary: str = "") -> bool:
    """True when the answer and its note list something open, and all of it is a board restart."""
    return bool(_open_items(answer, summary)) and not _open_items(without_restart(answer), without_restart(summary))


def _open_items(answer: str, summary: str = "") -> str:
    return (lines_say_open(answer) or " ".join(says_open(answer or "", asks=False)[:2])
            or " ".join(self_scoped(answer or "")[:2]) or note_says_open(answer, summary))


def asks_user(answer: str) -> str:
    """What the agent's own answer asks the user right now, '' when nothing. Its NEEDS YOU line is its word on that:
    what the line asks beyond closing the thread, without the parts it marks optional, for later, or already put off
    by the user. A NEEDS YOU line that says nothing settles it, whatever the text above it says: in the board's
    history every "question" found only in such a text was none ("Your decision is recorded.", "That's a separate
    decision for you."). Only an answer without a NEEDS YOU line is read for a question in its text. The note written
    from the answer never counts: its writer turns open items into "your call"."""
    summ = parse_summary(answer or "")
    if "needs" in summ:
        needs = blocking_part((summ.get("needs") or "").strip()).strip(" .;,")
        return "" if is_none(needs) or close_only(needs) else needs
    return asks_in_prose(blocking_part(answer or ""))


def waits_note(answer: str, found: str = "") -> str:
    """One line for a parked thread: what its answer still lists. Its LEFT line when that names something, else its
    NEEDS YOU line, else what the check found in the text."""
    summ = parse_summary(answer or "")
    left = (summ.get("left") or "").strip()
    if left and not NOTHING_LEFT.match(left):
        return left
    needs = (summ.get("needs") or "").strip()
    if not is_none(needs) and not close_only(needs):
        return needs
    text = re.sub(r"^(left|it asks): ", "", found or "")
    # the check's own words about the closing lines, said of the answer: "its last answer doesn't say the goal is reached"
    text = re.sub(r"^it (says|doesn't say|has no) ", r"its last answer \1 ", text)
    # a parked thread asks nothing: the note writer's "Decision for you: …" stays out when the open item itself is named
    plain = [s for s in re.split(r"(?<=[.!?])\s+", text) if not ASKS_IN_PROSE.search(s) and labelled(s) != "ask"]
    return " ".join(plain) or text


# Open items that are never a question to the user now: optional extras the goal doesn't need, items the user already
# put off ("deferred by you", "waits for your inputs"), and asks the agent itself dates to later ("needs your later
# yes", "when you are satisfied", "no rush"). They keep the thread open (parked) and show as buttons.
NOT_BLOCKING = re.compile(
    r"(?i)\b(optional(ly)?|nice[- ]to[- ]have|not required|isn'?t required|(task|goal) (doesn'?t|does not) (need|require)|"
    r"not part of (the|this|its|my) (task|goal|scope|thread)|out of scope|"
    r"(outside|beyond) (the|this|its) (task|goal|scope)|as an extra|an extra\b|"
    r"(if|whether) you (want|like|wish)|if you'?d like|would you like|"
    r"left (it|that|this|them) (alone|as is)|new work|separate (task|thread)|"
    r"(deferred|on hold|parked|postponed|put off|held back)\b[^.;]{0,50}\b(you|your|the user|the owner|until)\b|"
    r"(you|the user|the owner) (deferred|put (it|them|that) off|said (to )?wait|asked (me )?to wait|parked)|"
    r"(keeps?|stays?|remains?|kept) deferred|"
    r"(as|like) you (asked|said|decided)|per your (request|instruction|message|decision)|"
    r"your later (yes|ok|okay|go-ahead|approval|decision|call)|"
    r"(when|once|whenever) (you(('| a)re| feel)? )?(satisfied|ready|happy)\b|whenever you (want|like|wish|decide)|"
    r"(at|for|in) (a|some) later\b|no (rush|hurry)\b|not urgent)")


DEFER_FIRST = re.compile(r"(?i)^\W*(deferred|on hold|parked|postponed|put off|held back|kept deferred|stays deferred)\b")
# "Later: approve removing the old images" is labelled for later by its first word. Only there: "Decide whether to
# roll the images onto the server later" is a question for now about a later step.
LATER_FIRST = re.compile(r"(?i)^\W*later\b")


def blocking_part(text: str) -> str:
    """The text without its optional, later or user-deferred items, line by line: each sentence, and each ';' part of
    one, that is marked optional, for later or deferred goes; a part right before a part that starts with a deferral
    ("X; deferred until your inputs") goes with it. '' when nothing required is left."""
    out = []
    for line in (text or "").splitlines():
        sentences = []
        for s in re.split(r"(?<=[.!?])\s+", line):
            parts = s.split(";")
            keep = []
            for i, p in enumerate(parts):
                nxt = parts[i + 1].strip() if i + 1 < len(parts) else ""
                if p.strip() and not NOT_BLOCKING.search(p) and not LATER_FIRST.match(p) \
                        and not (NOT_BLOCKING.search(nxt) and DEFER_FIRST.match(nxt)):
                    keep.append(p.strip())
            if keep:
                sentences.append("; ".join(keep))     # the sentences stay apart: "Built. Nothing is open." is two
        out.append(" ".join(sentences))
    return "\n".join(out).strip()


def _hits(answer: str, pattern: re.Pattern[str]) -> list[str]:
    """The sentences of an answer's own text (not its summary lines) that match pattern."""
    body = " ".join(ln.strip() for ln in (answer or "").splitlines() if ln.strip() and not SUMMARY_LINE.match(ln))
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", body)
            if pattern.search(s) and not re.match(r"(?i)^\W*(no|nothing|none|there is nothing|nothing is)\b", s)]


def _prose_hits(answer: str, pattern: re.Pattern[str]) -> str:
    return " ".join(_hits(answer, pattern)[:2])


def open_in_prose(answer: str) -> str:
    """The first sentences of an answer's own text (not its summary lines) that still list open work or ask the
    user something; '' when there are none. Catches answers whose LEFT / NEEDS YOU lines say 'nothing' while the
    text above them says 'Still open: …' or 'Decision for you: …'."""
    return _prose_hits(answer, OPEN_IN_PROSE)


def asks_in_prose(answer: str) -> str:
    """The first sentences of an answer's own text that ask the user something; '' when none does."""
    return _prose_hits(answer, ASKS_IN_PROSE)


def is_none(x: str | None) -> bool:
    """'nothing', 'none', 'no action required', '-' or empty: the agent has nothing for the user."""
    text = (x or "").strip()
    return bool(re.match(r"(?i)^(nothing|none|no decision|-|$)", text)
                or re.fullmatch(r"(?i)no\s+(?:further\s+)?(?:user\s+)?action\s+(?:is\s+)?(?:required|needed)[.!]*", text))


DECISION_LINE = re.compile(r"(?i)^(DECISION|REASON|MESSAGE|REVIEW|ASK USER|ASK|WAITS FOR|WAIT ON|PUT OFF|IMPORTANCE|USER SAID|CLASS|OPTION|"
                           r"SPAWN|NOTIFY)\s*\*{0,2}\s*:")


def parse_decision(text: str | None) -> Decision:
    """The engine's reply as its named lines. A name written in bold (**REASON:** ...) is read like a plain one, and
    a name that stands alone on its line takes the lines of text right under it as its value (REASON: on one line,
    the reason on the next), up to the next name or an empty line."""
    d: dict[str, Any] = {"options": [], "notify": []}     # keys come from the reply's line names; checked by Types tests
    seen: set[str] = set()
    alone, taken = "", False                              # a name that stood alone, and whether text under it was read
    for line in (text or "").splitlines():
        s = line.strip().lstrip("*-").strip()
        named = DECISION_LINE.match(s)
        if not named:
            words = s.strip("*`").strip()
            if alone and words:
                d[alone], taken = (str(d.get(alone) or "") + " " + words).strip(), True
            elif taken:
                alone = ""                           # an empty line ends the value
            continue
        key = " ".join(named.group(1).upper().split())
        if key == "ASK":
            key = "ASK USER"
        if key in seen and key not in {"OPTION", "NOTIFY"}:
            # Never let a later line replace a decision, its instruction or its authorization.
            return {"options": [], "notify": []}
        seen.add(key)
        rest = s[named.end():].strip()
        if line.strip().startswith("*"):
            rest = rest.strip("*").strip()           # **REASON:** the text
        alone, taken = "", False
        if key == "CLASS":
            d["classes"] = rest                      # the policy classes the decision is about (policy.known reads them)
        elif key == "OPTION":
            if "|" in rest:
                a, b = rest.split("|", 1)
                if not empty_option(a) and not empty_option(b):
                    d["options"].append({"label": button_label(a), "text": b.strip()})
        elif key == "SPAWN":
            parts = [p.strip() for p in rest.split("|", 3)]
            if len(parts) == 4 and parts[0] and parts[2]:
                d["spawn"] = {"title": parts[0], "folder": parts[1], "question": parts[2], "evidence": parts[3]}
        elif key == "NOTIFY":
            if "|" in rest:
                a, b = rest.split("|", 1)
                d["notify"].append((a.strip().upper(), b.strip()))
        else:
            name = key.lower().replace(" ", "_")
            d[name] = rest
            alone = "" if rest else name
    return cast(Decision, d)


LIVE_VERIFY = re.compile(r"(?i)\b(?:live|end-to-end|e2e|runtime|queue|integration|real)\b[^.!?\n]{0,65}\b(?:tests?|trials?|verification|checks?|runs?|verifying|merging)\b|\blive queue trial\b")
VERIFY_SKIPPED = re.compile(
    r"(?i)\b(?:never\s+(?:ran|run|performed|executed|tested|tried|verified|started|completed)|"
    r"skip(?:ped)?|defer(?:red)?|outside scope|out of scope|not required|not needed|neither|did not|not run|not performed|not executed)\b"
)
MOCK_ONLY = re.compile(
    r"(?i)\b(?:tests?|coverage)\s+(?:(?:are|is|was|were|use|uses|used|rely on|consist of)\s+)?"
    r"(?:only|solely|exclusively|pure)\b[^.!?\n]{0,65}\b(?:mocks?|mocked|FakeRequest|stubbed handlers|source-text|regex assertions)\b"
    r"|(?<!not )(?<!never )(?<!n't )\b(?:tested|testing|verified|validated)\s+"
    r"(?:only|solely|exclusively)\s+(?:with|using|against|on)\s+"
    r"(?:mocks?|mocked\s+\w+|FakeRequest|stubbed handlers|source-text|regex assertions)\b"
    r"|\b(?:tests?|coverage) (?:are|is|was|were) mock-only\b")


# A sentence that states the gate itself ("the decider refuses to mark a thread complete if it skipped a live trial")
# describes a condition; it admits nothing. Only a refusal verb followed by an if/when clause counts as one.
RULE_STATEMENT = re.compile(r"(?i)\b(?:refuses?|rejects?|blocks?|denies|withholds?)\b[^.!?\n]{0,80}\b(?:if|when|whenever)\b")


def verification_gap(answer: str, summary: str = "") -> str:
    """An explicit admission of missing operational proof cannot be scoped away."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n", answer + "\n" + summary):
        if re.search(r"(?i)\b(?:no|neither) (?:live |real )?(?:verification|tests?|checks?|trials?) (?:was |were )?(?:skipped|deferred)\b", sentence):
            continue
        sentence = re.sub(r"(?i)\b(?:not|never) (?:skipped|deferred)\b", "", sentence)
        if RULE_STATEMENT.search(sentence):
            continue
        if (LIVE_VERIFY.search(sentence) and VERIFY_SKIPPED.search(sentence)) or MOCK_ONLY.search(sentence):
            return short(sentence, 300)
    return ""
