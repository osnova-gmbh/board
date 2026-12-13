"""Buttons for the user decisions a text names (push, merge, deploy, publish, release), and the git checks for
whether they are possible at all."""
import os
import re
import subprocess
import time
from typing import Any
from . import config, status, store, textrules, useronly

# a user decision the board can match to a button: the action asked about, used as a verb ("whether to push it",
# "or merge to staging"), not a fact ("nothing was pushed") and not a noun ("the merge conflict", "release notes")
DECISION_ACTIONS = {"push": r"push(?:ing)?", "merge": r"merg(?:e|ing)", "deploy": r"deploy(?:ing)?",
                    "publish": r"publish(?:ing)?", "release": r"releas(?:e|ing)"}
ACTION_WORD = re.compile(r"(?i)\b(" + "|".join(DECISION_ACTIONS.values()) + r")\b")
DECISION_CUE = re.compile(textrules.OPEN_IN_PROSE.pattern + r"|\bwhether\b|\bapprov\w*|\bgo-?ahead\b|\bconfirm\b|\?\s*$", re.I)
NOT_THE_ACTION = re.compile(r"(?i)\b(before|after|prior to|ahead of|until|without|no|(?<!or )not|never|don'?t|won'?t|nothing|"
                            r"instead of|skip)\W+(?:\w+\W+){0,2}$")
NOUN_BEFORE = re.compile(r"(?i)\b(the|a|an|this|that|these|those|its|your|my|our|their|any|each|which|what|whose|of|"
                         r"first|last|failed|rejected|broken)\s+$")
NOUN_AFTER = re.compile(r"(?i)^[\s-]+(conflicts?|notes?|notifications?|builds?|targets?|requests?|rights?|permissions?|"
                        r"access|hooks?|polic(?:y|ies)|rules?|windows?|buttons?|jobs?|pipelines?|steps?|process(?:es)?|"
                        r"scripts?|candidates?|logs?|queues?|checks?|strateg(?:y|ies)|tools?|keys?|tokens?|errors?|"
                        r"failures?|status|plans?|dates?|markers?|methods?|options?|settings?|config\w*|protection|"
                        r"train|cadence|schedules?|channels?|workflows?|events?|services?|messages?|limits?|urls?|"
                        r"endpoints?|times?)\b")
ACTION_LABEL = {"push": "Push", "merge": "Merge", "deploy": "Deploy", "publish": "Publish", "release": "Release"}
COMMIT_TOO = re.compile(r"(?i)\bcommit\w*\b")


def _action_of(word: str) -> str:
    return next(a for a, p in DECISION_ACTIONS.items() if re.fullmatch(p, word, re.I))


def _sentences(text: str) -> list[str]:
    return [s.strip() for line in (text or "").splitlines() for s in re.split(r"(?<=[.!?])\s+", line) if s.strip()]


def _is_action(s: str, m: re.Match) -> bool:
    """The word at m is the action itself, asked for: not negated or put after something, and not a noun."""
    before, after = s[:m.start()], s[m.end():]
    return not NOT_THE_ACTION.search(before) and not NOUN_BEFORE.search(before) and not NOUN_AFTER.match(after)


def _actions_in(s: str) -> list[str]:
    out: list[str] = []
    for m in ACTION_WORD.finditer(s):
        a = _action_of(m.group(1))
        if a == "push" and useronly._feature_step(s, m):
            continue                          # a feature-branch push is the thread's own step, not the user's
        if _is_action(s, m) and a not in out:
            out.append(a)
    return out


def decision_actions(text: str) -> list[tuple[str, str]]:
    """(action, sentence) for each push / merge / deploy / publish / release the text puts to the user as a decision
    ("Your call: whether to push it now", "check environment rules next, or merge to staging?")."""
    return [(a, s) for s in _sentences(text) if DECISION_CUE.search(s) for a in _actions_in(s)]


def button_carries(options: list[dict[str, Any]], action: str) -> bool:
    """A button does the action itself: "Final review before merge", "Keep local, don't push" or "Check push
    permissions" don't carry it."""
    return any(action in _actions_in(o.get(f) or "") for o in options or [] for f in ("label", "text"))


def _git_read(cwd: str, *args: str) -> str | None:
    """Output of a git command that only reads refs and config, with every program-running option off; None on error."""
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        r = subprocess.run(["git", "-C", cwd, *config.GIT_SAFE, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=20, stdin=subprocess.DEVNULL, env=env)
    except Exception:
        return None
    return None if r.returncode else (r.stdout or "").strip()


_RELEASE_CACHE: dict[tuple[str, str, bool], tuple[float, tuple[bool | None, str]]] = {}
RELEASE_CACHE_SECS = 30


def release_possible(cwd: str, action: str, sentence: str = "") -> tuple[bool | None, str]:
    """Whether the action can be done from the thread's folder: True, False, or None when the board can't tell (the
    folder isn't a repository, the work is in another one, a detached HEAD). Push: False only with no git remote,
    or a branch level with its upstream when the question isn't "commit and push". Merge: False only with no
    remote and a single branch. Deploy, publish and release can't be checked and count as possible. Only stored
    refs and config are read (no network, no working files); results are kept for 30 seconds."""
    if action not in ("push", "merge"):
        return True, "the board can't check this"
    key = (cwd or "", action, bool(COMMIT_TOO.search(sentence or "")))
    hit = _RELEASE_CACHE.get(key)
    if hit and time.time() - hit[0] < RELEASE_CACHE_SECS:
        return hit[1]
    res = _release_check(*key)
    _RELEASE_CACHE[key] = (time.time(), res)
    return res


def _release_check(cwd: str, action: str, commit_too: bool) -> tuple[bool | None, str]:
    if not cwd or _git_read(cwd, "rev-parse", "--git-dir") is None:
        return None, "the thread's folder is not a git repository"
    remotes = _git_read(cwd, "remote") or ""
    if action == "merge":
        branches = (_git_read(cwd, "branch", "--format=%(refname:short)") or "").split()
        if not remotes and len(branches) < 2:
            return False, "no git remote and only one branch: nothing to merge into"
        return True, "the repository has a remote or another branch"
    if not remotes:
        return False, "the repository has no git remote"
    if commit_too:
        return True, "work to commit first, then push"
    branch = _git_read(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":
        return None, "no branch checked out"
    if _git_read(cwd, "rev-parse", "--abbrev-ref", "@{upstream}") is None:
        return True, "the branch has no upstream yet"
    ahead = _git_read(cwd, "rev-list", "--count", "@{upstream}..HEAD")
    if not (ahead or "").isdigit():
        return None, "the board couldn't compare the branch with its upstream"
    if int(ahead or 0) == 0:
        return False, "the branch is level with its remote: nothing to push"
    return True, f"{ahead} local commit(s) not on the remote yet"


def release_facts(cwd: str) -> str:
    """One line for the summary writer: whether a push or a merge is possible in the thread's folder."""
    word = {True: "yes", False: "no", None: "can't tell"}
    return "; ".join(f"{a} possible: {word[ok]} ({why})" for a in ("push", "merge") for ok, why in [release_possible(cwd, a)])


def _drop_action(sentence: str, actions: set[str]) -> str:
    """The sentence without its choice of an impossible action: "check rules next, or merge to staging" keeps
    "check rules next"; '' when nothing else is left."""
    pieces = re.split(r",?\s+or\s+|;\s+", sentence)
    kept = [p for p in pieces if not any(a in actions for a in _actions_in(p))]
    if not kept or "".join(kept).strip(" .?!") == "":
        return ""
    if len(kept) == len(pieces):
        return sentence
    prefix = re.match(r"^([^:]{1,40}:\s*)", pieces[0])
    out = " or ".join(p.strip() for p in kept)
    if prefix and kept[0] is not pieces[0]:
        out = prefix.group(1) + out
    if out[-1] not in ".?!":
        out += sentence.rstrip()[-1] if sentence.rstrip()[-1:] in ".?!" else "."
    return out


def _drop_sentences(text: str, actions: set[str]) -> str:
    lines = []
    for line in (text or "").splitlines():
        keep = []
        for s in re.split(r"(?<=[.!?])\s+", line):
            if DECISION_CUE.search(s) and any(a in actions for a in _actions_in(s)):
                s = _drop_action(s, actions)
            if s.strip():
                keep.append(s.strip())
        if keep:
            lines.append(" ".join(keep))
    return "\n".join(lines)


# the board's own buttons: reviews, the batch compare, accept, continue, where are you. A button the summary writer
# makes never repeats one of them, and they are fallbacks only: a thread whose answer brings real next steps shows those
BOARD_LABEL = re.compile(r"(?i)^(accept as done|move to done|open the chat|check (quality|security|the architecture)|"
                         r"step back: right approach\??|compare with the batch|continue( here| with left| anyway)?|"
                         r"where (are you|did you stop)\??|allow for this thread|fix the findings)$")
FALLBACK_ONLY = re.compile(r"(?i)^(continue( with left)?|where (are you|did you stop)\??)$")
# a message that deletes or removes something: a generated button never carries one, whatever else it says (the
# review of the generated buttons: "Open the report" could end with "then remove the old feature branch and its
# tags"). static/board.js keeps the same list (DESTRUCTIVE): there an agent's own button that sends such a message shows
# its whole message on the card and is never preselected
DESTRUCTIVE = re.compile(r"(?i)\b(delet\w*|remov\w*|clean(?:s|ed|ing)?[\s-]*up|cleanup|purg\w*|drop(?:s|ped|ping)?|wip(?:e|es|"
                         r"ed|ing)|prun\w*|eras\w*|destroy\w*|discard\w*|truncat\w*|rm\s+\S+|rmdir|del\s+\/\w*|unlink\w*|"
                         r"uninstall\w*|overwrit\w*|revert\w*|roll(?:s|ed|ing)?[\s-]*back|rollback|reset\w*|git\s+clean|"
                         r"branch\s+-D|tag\s+-d|push\s+--delete|\s--force\w*|force[\s-]*push\w*|get(?:s|ting)?\s+rid\s+of|"
                         r"throw(?:s|ing|n)?\s+(?:away|out)|clear(?:s|ed|ing)?\s+(?:out|all|the|every)|"
                         r"empty(?:ing)?\s+the|tear(?:s|ing)?\s+down|teardown|deprovision\w*|decommission\w*|nuk(?:e|es|"
                         r"ed|ing)|trash\w*|kill\w*|archiv\w*|revok\w*|deactivat\w*|disabl\w*|unpublish\w*|"
                         r"close\s+(?:the\s+)?(?:pr|pull\s+requests?|issues?)|tags?|(?:branch(?:es)?|worktrees?|"
                         r"folders?|threads?|work)\s+of\s+other\s+threads)\b")


def destructive(text: str) -> bool:
    """The message deletes or removes something (a branch, a tag, a folder, data), or touches other threads' work."""
    return bool(DESTRUCTIVE.search(text or ""))


# the messages that steer the board itself, not the agent: only the user's click may send them (web.needs_user):
# a thread setting, a standing approval, a work thread made from a probe, starting or discarding a held or waiting
# thread. A generated button never carries one, wherever it sits in the message
CONTROL = re.compile(r"(?i)\b(allowed for this thread from now on|board settings|make a work thread for this)\s*:"
                     r"|\bboard:\s*(start|discard)\b")


def control_message(text: str) -> bool:
    """The message is one of the board's own control messages, or carries one."""
    from . import startwhen, threads          # late: both load most of the board
    t = " ".join((text or "").split()).lower()
    held = [str(o["text"]) for o in threads.HELD_OPTIONS] + [startwhen.START_TEXT, startwhen.DISCARD_TEXT]
    return bool(CONTROL.search(t)) or any(h.lower() in t for h in held)


def board_option(o: dict[str, Any]) -> bool:
    """The button is one of the board's own, not a next step the agent or its answer named."""
    label = " ".join(str(o.get("label") or "").split())
    return bool(o.get("review") or o.get("batch") or o.get("matched") or BOARD_LABEL.match(label))


def generated_buttons(raw: Any, existing: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The summary writer's buttons, checked: at most 3, each with a label and the message it sends; none that only
    closes the thread or repeats a board button or an existing label; none that puts a push, merge, deploy, publish
    or release to the user (the decision matcher adds those with the user's go-ahead wording, after the board has
    checked they are possible), none that names a step only the user may decide, none that deletes or removes
    anything (destructive), and none that carries a board control message (control_message). Never preselected."""
    if not isinstance(raw, list):
        return []
    have = {" ".join(str(o.get("label") or "").split()).lower() for o in existing or []}
    out: list[dict[str, Any]] = []
    for b in raw:
        if not isinstance(b, dict):
            continue
        label = " ".join(str(b.get("label") or "").split()).strip(" .")
        text = " ".join(str(b.get("text") or "").split())
        if not label or not text or len(label) > 40 or len(text) > 800 or label.lower() in have:
            continue
        if BOARD_LABEL.match(label) or status.close_label({"label": label}):
            continue
        if (_actions_in(f"{label}. {text}") or useronly.USER_ONLY.search(f"{label} {text}")
                or destructive(f"{label} {text}") or control_message(f"{label} {text}")):
            continue
        have.add(label.lower())
        out.append({"label": label, "text": text, "rec": False, "gen": True})
        if len(out) == 3:
            break
    return out


# A button that says the board was restarted. Before the restart it is not true, after it the board knows itself (its
# own start time): no honest answer is left for "I will restart it later" (11 and 13 Dec: the user typed it three times).
RESTART_CLAIM = re.compile(r"(?i)^\W*(?:(?:the\s+)?board\s+(?:is\s+|was\s+|has\s+been\s+)?restarted|restarted|"
                           r"i\s+(?:have\s+)?restarted(?:\s+(?:it|the\s+board))?)\W*$")
RESTART_CHECK = {"label": "I restarted it, check", "text": "I restarted the board from the page menu. Check that the fix is "
                                                           "live and report what is left."}
RESTART_LATER = {"label": "Later, report as is", "text": "I will restart the board later from the page menu. Report what is "
                                                         "left as it stands."}


def restart_claim(o: dict[str, Any]) -> bool:
    """The button's label says the board was restarted (and so is not true before it)."""
    return bool(RESTART_CLAIM.match(" ".join(str(o.get("label") or "").split())))


def honest_restart(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A restart claim becomes the honest pair: "I restarted it, check" (keeping the agent's own message when it names
    the check) and "Later, report as is". Everything else stays."""
    if not any(restart_claim(o) for o in options if isinstance(o, dict)):
        return options
    out: list[dict[str, Any]] = []
    later = any(re.search(r"(?i)\blater\b", str(o.get("label") or "")) for o in options if isinstance(o, dict))
    for o in options:
        if isinstance(o, dict) and restart_claim(o):
            keep = re.search(r"(?i)\b(check|verify|confirm)\b", str(o.get("text") or ""))
            out.append(dict(o, label=RESTART_CHECK["label"], text=o["text"] if keep else RESTART_CHECK["text"]))
            if not later:
                out.append(dict(RESTART_LATER, rec=False))
                later = True
        else:
            out.append(o)
    return out


def drop_seen_restart(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The restart claims and the honest pair's first button removed from a thread's buttons: the board has just
    started, so the step they ask about happened and the board saw it."""
    return [o for o in options if not (isinstance(o, dict) and (restart_claim(o) or o.get("label") == RESTART_CHECK["label"]))]


def vet(tid: str | None, options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The agent's own buttons, checked for what a click would grant. A click sends the button's text as the user's
    message, and the user's words are a go-ahead for the steps they name, so the label must not hide a step: a button
    whose text gives a go-ahead for a step only the user decides, and whose label does not name that step, is dropped
    (and logged). Every button that would give a go-ahead says which in "grants", which the page shows on the button.
    The board's own buttons and the generated ones pass as they are."""
    from . import policy                      # late: policy is loaded by everything that classifies steps
    out: list[dict[str, Any]] = []
    for o in options or []:
        if not isinstance(o, dict) or board_option(o) or o.get("gen"):
            out.append(o)
            continue
        gave = useronly.go_ahead_classes(str(o.get("text") or ""))
        if not gave:
            out.append(o)
            continue
        named = useronly.named_classes(str(o.get("label") or ""))
        hidden = [c for c in gave if policy.tier(c) == policy.U and c not in named]
        if hidden:
            store.log_decision({"thread": tid or "BOARD", "decision": "button-dropped", "source": "rule",
                                "reason": f"the button '{textrules.short(str(o.get('label') or ''), 40)}' would give the user's "
                                          f"go-ahead for {', '.join(policy.BY_ID[c].title for c in hidden)} and its label "
                                          "does not say so"})
            continue
        out.append(dict(o, grants=[policy.BY_ID[c].title for c in gave if c in policy.BY_ID]))
    return honest_restart(out)


def add_generated(tid: str | None, msg: dict[str, Any]) -> bool:
    """The answer's generated buttons (msg["buttons"]) go on its thread's row when the agent gave no button of its own:
    they come first, the board's reviews and batch compare after them, and the plain fallbacks (continue, where are
    you) go. The agent's own buttons always win. Under the lock; True if changed."""
    t = store.state["threads"].get(tid or "")
    gen = [dict(o) for o in msg.get("buttons") or [] if isinstance(o, dict)]
    if (not t or not gen or tid == "ORCH" or t.get("kind") in ("review", "probe") or t.get("run") == "running"
            or t.get("deciding") or t.get("status") == "done" or _latest_answer(tid or "") is not msg):
        return False
    opts = [o for o in t.get("options") or [] if isinstance(o, dict)]
    if any(not board_option(o) and not o.get("gen") for o in opts):
        return False                                  # the agent's own next steps stand
    board = [o for o in opts if not o.get("gen") and not FALLBACK_ONLY.match(" ".join(str(o.get("label") or "").split()))]
    new = generated_buttons(gen, board) + board
    if new == opts:
        return False
    t["options"] = new
    return True


def _latest_answer(tid: str) -> dict[str, Any] | None:
    return next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer")), None)


def match_decision_buttons(tid: str | None) -> bool:
    """Shown text that names a user decision (push, merge, deploy, publish, release) always has a button that carries
    it, with the exact message to send; when the board finds the action impossible (no remote, nothing to push), the
    text drops it instead (T58, T31, 4 Dec). When the board can't tell, the text stays and no button is added.
    Looks at the thread's NEEDS line and its latest note. The agent's own buttons always stay. True if changed."""
    with store.lock:
        t = store.state["threads"].get(tid or "")
        if not t or t.get("run") == "running" or t.get("deciding") or t.get("status") == "done":
            return False
        last = _latest_answer(tid or "")
        # a parked thread's line is the board's own "Not finished: ..." summary, not a decision put to the user:
        # a word in it ("the new parser release") must not become a button
        own: list[tuple[dict[str, Any], str]] = [] if t.get("parked") else [(t, "needs")]
        fields: list[tuple[dict[str, Any], str]] = own + ([(last, "subtitle"), (last, "summary")] if last else [])
        named: list[tuple[str, str]] = []
        for obj, key in fields:
            for a, s in decision_actions(obj.get(key) or ""):
                if not button_carries(t.get("options") or [], a) and a not in [x for x, _ in named]:
                    named.append((a, s))
        cwd = t.get("cwd") or ""
    if not named:
        return False
    verdicts = {a: release_possible(cwd, a, s) for a, s in named}       # git reads happen outside the lock
    stamp = time.strftime("%H:%M")
    with store.lock:
        # the thread moved on while git ran (a new run, a decision, move to done, a newer answer): leave it alone
        if (store.state["threads"].get(tid or "") is not t or t.get("run") == "running" or t.get("deciding")
                or t.get("status") == "done" or _latest_answer(tid or "") is not last):
            return False
        add: list[dict[str, Any]] = []
        drop: set[str] = set()
        for a, s in named:
            if verdicts[a][0] is False:
                drop.add(a)
            elif verdicts[a][0] and not button_carries((t.get("options") or []) + add, a):
                add.append({"label": ACTION_LABEL[a], "rec": False, "matched": a,
                            "text": f"Yes, {a} now, as proposed: \"{textrules.short(s, 160)}\" ({stamp}). "
                                    f"This message is my explicit go-ahead for this {a} only."})
        if not add and not drop:
            return False
        had_needs = not textrules.is_none(t.get("needs"))
        for obj, key in fields:
            if drop and obj.get(key):
                obj[key] = _drop_sentences(obj[key], drop)
        if drop and had_needs and not (t.get("needs") or "").strip():
            # never an empty "needs you" line: say why the question went, and that the buttons hold the next steps
            t["needs"] = "; ".join(f"no {a} possible here ({verdicts[a][1]})" for a in sorted(drop)) + \
                ". Nothing else is asked: pick a next step below."
        opts = list(t.get("options") or [])
        if add:
            opts += add                                  # the agent's own buttons all stay
        if not opts and t.get("status") == "need":
            opts = [dict(o) for o in status.fallback_options(t, stamp)]
        if opts and not any(o.get("rec") for o in opts):
            first = next((o for o in opts if not o.get("gen")), None)   # a generated button is never preselected
            if first is not None:
                first["rec"] = True
        t["options"] = opts
        if drop:
            store.log_decision({"thread": tid, "decision": "text-dropped", "source": "buttons",
                          "reason": "; ".join(f"{a}: {verdicts[a][1]}" for a in sorted(drop))})
    store.save_and_push()
    return True
