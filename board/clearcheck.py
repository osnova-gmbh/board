"""The board's own check of a finished report before it reaches the user (docs/research/button-clarity.md, section 7).
Pure text rules: what in the report's closing lines the user would not follow. The decision engine sends a report with a
problem back to its agent once, with these words (decisions.nudge_clear).

A problem is a fact about the lines, never a judgment of the work:
- NEEDS YOU asks something, and no OPTION line gives the answers;
- a button's label is only "Continue", "Yes", "Merge" or another bare word: it names no object;
- a button states something that is not true yet ("Board restarted") while the step is still asked;
- the first line of the report is a status ("Goal reached", "Review closed"), not the result;
- the same question was already shown twice before: a third time it is the agent's to decide."""
import re
from typing import Any

from . import textrules

# the steps a NEEDS YOU line can ask for, by the start of the word (merge, merged, merging ...). A button that answers
# such a request names the step in its label or its message
ACTIONS = {"merg": "merge", "push": "push", "deploy": "deploy", "restart": "restart", "publish": "publish", "releas": "release",
           "delet": "delete", "remov": "remove", "install": "install", "rebas": "rebase", "approv": "approve"}   # stem: the step
ACTION_WORD = re.compile(r"(?i)\b(" + "|".join(ACTIONS) + r")\w*")
# other words a button may use for the same step ("Land PR 12", "Ship it to staging", "Reboot the board", "Clean up the
# branch"): a button that says one of them answers the request as well as one that says the step's own word
SYNONYMS = {"merg": ("land", "squash", "rebas"), "push": ("upload", "send it up"),
            "deploy": ("ship", "roll out", "rollout", "releas", "go live", "publish"),
            "restart": ("reboot", "relaunch", "reload", "start the board again"), "publish": ("releas", "ship", "upload"),
            "releas": ("publish", "ship", "tag "), "delet": ("remov", "drop", "clean", "discard", "purge", "wipe"),
            "remov": ("delet", "drop", "clean", "discard", "purge", "wipe"), "install": ("add the", "set up", "setup"),
            "rebas": ("merg",)}
# a button that answers an approval whatever it says: a yes or a no to the step the text names
ANSWERS_APPROVAL = re.compile(r"(?i)\b(?:(?:merg|push|deploy|publish|releas|allow)\w*|go ahead|yes|no|not now|later)\b")

# a label that is a bare word of agreement or of an action with no object
BARE = re.compile(r"(?i)^\W*(?:yes|no|ok(?:ay)?|sure|continue|go on|go ahead|proceed|approve|approved|merge|merged|deploy|"
                  r"do it|confirm|accept|allow|done|next|retry|fix|run)\W*$")

# a label that says the step already happened: it is asked because it has not
PAST = re.compile(r"(?i)^\W*(?:the |board |server |app |service )?(?:restarted|approved|merged|deployed|published|pushed|"
                  r"released|done|finished|allowed|installed|updated)\W*$")

# a report whose first line is one of the board's own status labels, not the result (a plain "Done." is left alone:
# the check must not send back every short report)
STATUS = re.compile(r"(?i)^\W*(?:goal reached|your call|review closed|needs you)\W*$")


def norm(s: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split())


def problems(summ: dict[str, Any], answer: str = "", earlier_needs: list[str] | None = None) -> list[str]:
    """The reasons the report's closing lines are not clear to the user, in plain words ([] when none).
    summ: textrules.parse_summary of the answer; earlier_needs: the NEEDS YOU lines of the thread's earlier reports."""
    out: list[str] = []
    needs = (summ.get("needs") or "").strip()
    opts = summ.get("options") or []
    asking = not textrules.is_none(needs)
    if asking and not opts:
        out.append("NEEDS YOU asks the user for something but you gave no OPTION lines: one button for each real answer, "
                   "\"not now\" and \"I'll do it myself\" too")
    elif asking:
        blob = " ".join(f"{o.get('label') or ''} {o.get('text') or ''}" for o in opts).lower()
        stems = {m.group(1).lower() for m in ACTION_WORD.finditer(needs)}
        if ANSWERS_APPROVAL.search(blob):
            stems.discard("approv")                  # a yes or a no, or the step itself, answers "approve ..."
        missing = sorted(ACTIONS[st] for st in stems if not any(w in blob for w in (st, *SYNONYMS.get(st, ()))))
        if missing:
            out.append("NEEDS YOU asks the user to " + " and ".join(missing) + " but no OPTION button does that: "
                       "a button whose label and message name the step, and one for \"not now\"")
    for o in opts:
        label = (o.get("label") or "").strip()
        if BARE.match(label):
            out.append(f"the button \"{label}\" names no object: say what it does, like \"Merge PR 413\"")
        elif asking and PAST.match(label):
            out.append(f"the button \"{label}\" says something that is not true yet: before the step the pair is "
                       "\"I did it, check\" and \"Later, report as is\"")
    first = next((ln.strip() for ln in (answer or "").splitlines() if ln.strip()
                  and not textrules.SUMMARY_LINE.match(ln)), "")
    if first and STATUS.match(first):
        out.append(f"the report starts with the status \"{first.strip(' *#')}\": start with the task and the result in plain words")
    if asking and needs and sum(1 for e in (earlier_needs or []) if norm(e) == norm(needs)) >= 2:
        out.append("the user was already shown this same question twice: decide it yourself, write "
                   "\"Assumption: ...\" and go on")
    return out
