"""Before "accept as done": does this thread need an independent review, which one, and how deep?

A quick, cheap assessment when a thread looks complete (the user, 11 Dec: "Independent reviews are important, but
they're not always needed. Most of the stuff can be caught by the tests and the checks."):
- size: the orchestrator's triage (small / medium / large / hierarchical, given when it made the thread) and the
  diff's files and lines; the larger of the two counts;
- checks: whether the agent's own report says tests or checks failed or were not run;
- sensitive: whether the work touches auth, secrets, permissions, outside input, network exposure or deletion.

Small and green: no review, the thread completes. Small with failing or unrun checks, and medium: a quality review
on a small model with low effort. Large: a quality review on a large model with high effort. Sensitive at any size:
also a security review, large model, high effort. A review that comes back ok is recorded against the thread's
latest work; new work afterwards needs it again. Must-fix items go back to the thread (reviews.deliver_review).
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import subprocess
from typing import Any

from . import config, status, store, textrules

SIZES = ("small", "medium", "large")
# the orchestrator's "hierarchical" is large work split further: reviewed as large
SIZE_WORDS = {"small": "small", "medium": "medium", "large": "large", "hierarchical": "large"}
# the diff alone: at most this many files / changed lines is small, more than the second pair is large
SMALL_DIFF = (3, 150)
LARGE_DIFF = (15, 800)
MAX_ROUNDS = 3              # gated reviews of one kind per thread before the board stops and asks the user
DIFF_TEXT_MAX = 400_000     # added lines read for sensitive words
UNTRACKED_MAX = 1_000_000   # of each file not yet in git: read at most this much
UNTRACKED_FILES_MAX = 50    # files not yet in git counted as the thread's work, at most
UNTRACKED_TOTAL = 4_000_000  # of all those files together: read at most this much
PR_REF = re.compile(r"(?i)(?:\bPR\s*#|\bpull request\s*#|/pull/)(\d+)")
FILE_REF = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.(?:py|ts|tsx|js|jsx|mjs|css|html|md|json|toml|ya?ml|ps1|sh|sql|go|rs|java|cs|rb|php)\b")

# Each tier on each engine: (model, effort). "" model: the engine's (or thread's) own default. board-settings.json
# "review_tiers" overrides any of these, e.g. {"codex": {"light": {"model": "gpt-6-luna", "effort": "low"}}}.
# Claude has a smaller and a larger model for the two levels. Codex and Pi share one model between them by default,
# and only the effort differs: the ChatGPT account Codex runs on takes one current model family (config.CODEX_MODEL;
# 12 Dec: the larger gpt-6-astra is refused), and Pi's default is one model too (config.PI_MODEL). The deep level
# takes the thread's or the setting's model, so a larger one set there is used; "review_tiers" names others.
TIERS: dict[str, dict[str, dict[str, str]]] = {
    "claude": {"light": {"model": "sonnet", "effort": "low"}, "deep": {"model": "opus", "effort": "high"}},
    "codex":  {"light": {"model": "", "effort": "low"}, "deep": {"model": "", "effort": "high"}},
    "pi":     {"light": {"model": "", "effort": "low"}, "deep": {"model": "", "effort": "high"}},
}

# Sensitive areas (the task: auth, secrets, permissions, outside input, network exposure, deletion): only words and
# paths that really name one. Not everyday code words ("author", "session", "escape(", "import subprocess",
# "delete" in prose, "port = 8080"): with them nearly every change got a deep security review.
SENSITIVE = re.compile(
    r"(?i)("
    # auth and secrets
    r"\b(?:un)?auth(?:n|z|entic(?:ate|ated|ates|ating|ation|ator)|oriz(?:e|ed|es|ing|ation)|_?token|_?header)?\b|\blog[ _-]?in\b|\bsign[ _-]?in\b|"
    r"passw(?:or)?d|\bsecrets?\b|\bcredentials?\b|\bapi[_ -]?keys?\b|private[_ -]?key|\bssh[_ -]?keys?\b|"
    r"\b(?:access|refresh|bearer|session|api|auth)[_ -]?tokens?\b|\boauth\b|\bcsrf\b|\bjwt\b|set-cookie|"
    # permissions
    r"\bpermissions?\b|\bprivileges?\b|\bsudo\b|\bchmod\b|\brbac\b|\bacls?\b|"
    # outside input reaching code or a shell
    r"shell\s*=\s*true|\beval\(|\bexec\(|os\.system\(|sql injection|\binjection\b|request\.(?:form|args|json|body|files)\b|"
    r"\bwebhooks?\b|file uploads?|\bupload[_ ]?file|"
    # network exposure
    r"0\.0\.0\.0|\.bind\(|\.listen\(|\bfirewall\b|\bcors\b|access-control-allow|"
    # deletion
    r"\brm -rf\b|\brmtree\(|\bunlink\(|drop (?:table|database)|truncate table|delete from\b|push --force|--force-with-lease"
    r")")
def as_words(text: str) -> str:
    """Identifiers split into words, so the patterns' word boundaries see them: SECRET_KEY -> SECRET KEY,
    has_permission -> has permission, getApiKey -> get Api Key, OPENAIKey -> OPENAI Key. Paths and other text stay.
    Linear in the text's length: only zero-width, fixed-length lookarounds and single runs (a pattern with a
    variable-length group took seconds on a long run of capitals or underscores)."""
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text or "")       # getApiKey -> get Api Key
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)            # OPENAIKey -> OPENAI Key
    return re.sub(r"_+", " ", text)                                   # SECRET_KEY -> SECRET KEY


def sensitive(text: str) -> re.Match[str] | None:
    """The first sensitive area named in text (a diff's paths and added lines, or a task and report), in its own
    words or in identifiers (snake_case, camelCase, CONSTANT_CASE)."""
    return SENSITIVE.search(text) or SENSITIVE.search(as_words(text))


# what in a report says the checks did not pass, or did not run
NOT_GREEN = re.compile(
    r"(?i)(\b[1-9]\d* (?:tests? )?(?:failed|failing|errors?)\b|\btests? (?:failed|fail|failing|are red)\b|"
    r"\bchecks? (?:failed|fail|failing|are red)\b|\bred\b(?: checks?| ci| build)|\bbuild (?:failed|fails|broke)|"
    r"\bnot (?:yet )?(?:tested|run|proven|verified)\b|\buntested\b|\bunproven\b|\bcould ?n[o']t (?:run|test))")


# a report that says something about tests or checks at all (passed, ran, green ...): else they count as unknown
CHECKS_MENTIONED = re.compile(r"(?i)\b(?:tests?|tested|testing|pytest|unittest|jest|vitest|checks?|ci|lint(?:er|ing)?|ruff|mypy|tsc|"
                              r"type ?check(?:s|ed)?|build(?:s)?|suite|passed|green)\b")


def setting_on() -> bool:
    """board-settings.json "review_gate": false switches the gate off (reviews stay buttons only)."""
    return config.setting("review_gate", True) is not False


def tier(engine: str, level: str, t: dict[str, Any] | None = None) -> dict[str, str]:
    """The model and effort a review of this level runs with on this engine. A deep review on an engine without a
    named model takes the thread's (or the setting's) own model: the large one the user runs their work on."""
    base = dict(TIERS.get(engine, TIERS["claude"]).get(level) or TIERS["claude"]["deep"])
    over = config.setting("review_tiers", {})
    if isinstance(over, dict):
        mine = (over.get(engine) or {}).get(level) if isinstance(over.get(engine), dict) else None
        if isinstance(mine, dict):
            base.update({k: str(v) for k, v in mine.items() if k in ("model", "effort") and isinstance(v, str)})
    if not base["model"]:
        if engine == "codex":
            base["model"] = config.codex_model(t) if level == "deep" else config.codex_model()
        elif engine == "pi":
            base["model"] = config.pi_model(t) if level == "deep" else config.pi_model()
    return base


def _git(cwd: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def diff_of(cwd: str) -> dict[str, Any]:
    """What the thread changed in its folder: against the branch it came from (origin's default branch, main or
    master), committed and not. {} when the folder is not a git repository or nothing can be compared."""
    if not cwd or not _git(cwd, "rev-parse", "--is-inside-work-tree").strip():
        return {}
    base = ""
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        base = _git(cwd, "merge-base", "HEAD", ref).strip()
        if base:
            break
    if not base:
        return {}
    files, lines, paths = 0, 0, []
    numstat = _git(cwd, "diff", "--numstat", base)
    for row in numstat.splitlines():
        parts = row.split("\t")
        if len(parts) == 3:
            files += 1
            paths.append(parts[2])
            lines += sum(int(x) for x in parts[:2] if x.isdigit())
    raw_added = _git(cwd, "diff", "-U0", base)
    added = "\n".join(x[1:] for x in raw_added[:DIFF_TEXT_MAX].splitlines()
                      if x.startswith("+") and not x.startswith("+++"))
    sig = hashlib.sha256(numstat.encode("utf-8", "replace") + b"\0" + raw_added.encode("utf-8", "replace"))
    # files not yet added to git count too: their lines, their text, and their content in the fingerprint. Not
    # another worktree's (.worktrees/..., a nested worktree or repository: git lists those as "dir/"), and at most
    # UNTRACKED_FILES_MAX of them: a folder full of scratch files is not the thread's work
    root = _git(cwd, "rev-parse", "--show-toplevel").strip() or cwd
    skip = tuple(d.lower() for d in other_worktree_dirs(cwd))
    new = [p for p in _git(cwd, "ls-files", "--others", "--exclude-standard", "--full-name", ":/").splitlines()
           if p.strip() and not p.endswith("/") and not p.replace("\\", "/").lower().startswith(skip)]
    budget = UNTRACKED_TOTAL
    for p in new[:UNTRACKED_FILES_MAX]:
        files += 1
        paths.append(p)
        f = pathlib.Path(root) / p
        data, stamp = b"", b""
        try:
            if budget > 0:
                with open(f, "rb") as fh:
                    data = fh.read(min(UNTRACKED_MAX, budget))
                budget -= len(data)
            else:
                st = f.stat()          # past the budget: a change still shows in the fingerprint, unread
                stamp = f"{st.st_size}:{st.st_mtime_ns}".encode()
        except OSError:
            pass
        sig.update(b"\0" + p.encode("utf-8", "replace") + b"\0" + data + stamp)
        if b"\0" not in data:                     # text, not a binary file
            lines += data.count(b"\n")
            if len(added) < DIFF_TEXT_MAX:
                added += "\n" + data.decode("utf-8", "replace")
    return {"files": files, "lines": lines, "paths": paths, "added": added[:DIFF_TEXT_MAX], "sig": sig.hexdigest()}


def worktrees(cwd: str) -> list[tuple[str, str]]:
    """The repository's worktrees other than the main one: (path with forward slashes, branch)."""
    out, path, branch, first = [], "", "", True
    for ln in [*_git(cwd, "worktree", "list", "--porcelain").splitlines(), ""]:
        if ln.startswith("worktree "):
            path = ln[9:].strip().replace("\\", "/")
        elif ln.startswith("branch "):
            branch = ln[7:].strip().removeprefix("refs/heads/")
        elif not ln.strip() and path:
            if not first:
                out.append((path, branch))
            path, branch, first = "", "", False
    return out


def other_worktree_dirs(cwd: str) -> list[str]:
    """The folders inside cwd that hold other worktrees (relative, ending in "/"): never this thread's changes."""
    root = (_git(cwd, "rev-parse", "--show-toplevel").strip() or cwd).replace("\\", "/").rstrip("/").lower()
    dirs = [".worktrees/"]
    for path, _ in worktrees(cwd):
        if path.lower().startswith(root + "/"):
            dirs.append(path[len(root) + 1:].rstrip("/") + "/")
    return dirs


def thread_texts(tid: str) -> tuple[str, str]:
    """(everything said in the thread, the agent's own answers): where its worktree, branch or PR is named."""
    with store.lock:
        mine = [dict(m) for m in store.state["messages"] if m["thread"] == tid and not m.get("review") and m.get("state") != "deleted"]
    answers = "\n".join(m.get("answer") or "" for m in mine)
    return "\n".join(m.get("text") or "" for m in mine) + "\n" + answers, answers


def named_worktree(cwd: str, texts: str) -> tuple[str, str] | None:
    """The worktree the thread names (its path, its .worktrees/<name> or its branch), the one named last."""
    low, best, at = texts.replace("\\", "/").lower(), None, -1
    for path, branch in worktrees(cwd):
        keys = [path.lower(), "/".join(path.lower().split("/")[-2:])] + ([branch.lower()] if len(branch) > 3 else [])
        pos = max((low.rfind(k) for k in keys if k), default=-1)
        if pos > at:
            best, at = (path, branch), pos
    return best


def pr_diff(cwd: str, number: str) -> dict[str, Any]:
    """A pull request's changes as GitHub has them (open or merged): {} when gh can't tell."""
    try:
        r = subprocess.run(["gh", "pr", "view", number, "--json", "files,additions,deletions,headRefName,headRefOid,state"],
                           cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        j = json.loads(r.stdout) if r.returncode == 0 else None
        if not isinstance(j, dict):
            return {}
        d = subprocess.run(["gh", "pr", "diff", number], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    raw = d.stdout if d.returncode == 0 else ""
    paths = [str(f.get("path") or "") for f in j.get("files") or [] if isinstance(f, dict)]
    added = "\n".join(x[1:] for x in raw[:DIFF_TEXT_MAX].splitlines() if x.startswith("+") and not x.startswith("+++"))
    return {"files": len(paths), "lines": int(j.get("additions") or 0) + int(j.get("deletions") or 0), "paths": paths,
            "added": added, "sig": "pr:" + str(j.get("headRefOid") or ""), "branch": str(j.get("headRefName") or ""),
            "where": f"PR #{number}"}


def work_of(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """The thread's own changes, measured where its work is: the worktree it names, else the pull request it reports
    (also once merged, when the branch shows no difference any more), else its folder without other worktrees.
    {} or files 0 when nothing can be measured. Not under the lock: it runs git and gh."""
    cwd = str(t.get("cwd") or "")
    if not cwd:
        return {}
    texts, answers = thread_texts(tid)
    wt = named_worktree(cwd, texts)
    if wt:
        d = diff_of(wt[0])
        if d and d.get("files"):
            return {**d, "where": wt[0]}
    nums = list(dict.fromkeys(reversed(PR_REF.findall(answers))))[:3]     # named last first
    found = [d for d in (pr_diff(cwd, n) for n in nums) if d.get("files")]
    if found:
        branch = wt[1].lower() if wt else ""
        return next((d for d in found if branch and d["branch"].lower() == branch), None) or \
            next((d for d in found if d["branch"] and d["branch"].lower() in texts.lower()), found[0])
    d = diff_of(cwd)
    return {**d, "where": cwd} if d else {}


def size_of_text(text: str) -> str:
    """Without a measurable diff: the files the report names."""
    n = len(set(FILE_REF.findall(text or "")))
    return "large" if n > LARGE_DIFF[0] else "small" if n <= SMALL_DIFF[0] else "medium"


def size_of_diff(d: dict[str, Any]) -> str:
    if not d:
        return ""
    if d["files"] > LARGE_DIFF[0] or d["lines"] > LARGE_DIFF[1]:
        return "large"
    if d["files"] <= SMALL_DIFF[0] and d["lines"] <= SMALL_DIFF[1]:
        return "small"
    return "medium"


def last_work(tid: str) -> dict[str, Any] | None:
    """The thread's latest finished run of its own (not a review). Takes the lock (re-entrant) for the read."""
    with store.lock:
        return next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("state") == "answered"
                     and not m.get("review") and m.get("answer")), None)


def assess(tid: str, t: dict[str, Any], diff: dict[str, Any] | None = None) -> dict[str, Any]:
    """The quick assessment: size, checks, sensitive, and the reviews it calls for [(kind, level), ...]."""
    if diff is None:
        diff = work_of(tid, t)
    measured = bool(diff and diff.get("files"))
    hint = SIZE_WORDS.get(str(t.get("size") or "").strip().lower(), "")
    work = last_work(tid)
    report = (work or {}).get("answer") or ""
    # with a measured diff, what changed decides; without one (no repository, or its work already merged and the
    # pull request not found), the task and the report
    by_diff = size_of_diff(diff) if measured else size_of_text(report)
    size = max([s for s in (hint, by_diff) if s] or ["small"], key=SIZES.index)
    m = NOT_GREEN.search(report)
    # a report that never mentions tests or checks says nothing about them: unknown, not green
    unknown = not m and not CHECKS_MENTIONED.search(report)
    green = not m and not unknown
    if measured:
        hay = "\n".join([*diff.get("paths", []), diff.get("added", "")])
    else:
        hay = status.first_task(tid) + "\n" + report
    s = sensitive(hay)
    reviews: list[tuple[str, str]] = []
    if size == "large":
        reviews.append(("quality", "deep"))
    elif size == "medium" or not green:
        reviews.append(("quality", "light"))
    if s:
        reviews.append(("security", "deep"))
    why = (f"size {size}" + (f" (the orchestrator said {t.get('size')})" if hint else "")
           + (f", diff {diff['files']} files / {diff['lines']} lines" + (f" in {diff['where']}" if diff.get("where") else "")
              if measured else ", no measurable diff: sized by the task and report")
           + (", checks green" if green else f", checks not green (\"{m.group(0)}\")" if m
              else ", checks unknown (the report doesn't mention tests or checks)")
           + (f", touches a sensitive area (\"{s.group(0).strip()}\")" if s else ""))
    return {"size": size, "hint": hint, "diff_size": by_diff, "files": diff.get("files", 0) if measured else 0,
            "lines": diff.get("lines", 0) if measured else 0, "green": green, "sensitive": bool(s),
            "reviews": reviews, "why": why, "work": (work or {}).get("id", ""), "sig": diff.get("sig", "") if measured else "",
            "where": diff.get("where", "") if measured else ""}


def passed(t: dict[str, Any], kind: str, work: str, sig: str = "") -> bool:
    """A review of this kind came back ok for the thread's latest work: no run of its own since, or the same changes
    (a run that only re-reported, with nothing changed, needs no new review)."""
    ok = (t.get("reviewOk") or {}).get(kind)
    if not isinstance(ok, dict):
        return False
    return bool(work and ok.get("work") == work) or bool(sig and ok.get("sig") == sig)


def still_passed(tid: str, t: dict[str, Any]) -> set[str]:
    """The kinds of review that came back ok for the thread's changes as they are now (the same fingerprint): a run
    that changed nothing since (13 Dec: a run that only asked the orchestrator for something) is not offered that
    review again. Not under the lock: it measures the changes (git, gh), and only when a review passed at all."""
    oks = {k: str(v.get("sig") or "") for k, v in (t.get("reviewOk") or {}).items() if isinstance(v, dict)}
    if not any(oks.values()):
        return set()
    sig = signature(tid, t)
    return {k for k, s in oks.items() if sig and s == sig}


def gate(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """What stands before "accept as done": {"review": kind, "level": level, "why": ...} for the next review due,
    {"stop": why} when reviews keep finding must-fix items, or {} when nothing does. Always with the assessment."""
    if tid == "ORCH" or t.get("kind") in ("review", "probe") or not setting_on():
        return {}
    a = assess(tid, t)
    for kind, level in a["reviews"]:
        if passed(t, kind, a["work"], a["sig"]) or accepted(t, kind, a["work"]):
            continue
        rounds = (t.get("gateRounds") or {}).get(kind, 0)
        if rounds >= MAX_ROUNDS:
            return {"stop": f"{rounds} independent {kind} reviews still did not come back ok", "kind": kind, "assessment": a}
        return {"review": kind, "level": level, "why": a["why"], "assessment": a}
    return {"assessment": a}


def started(t: dict[str, Any], kind: str) -> None:
    """A gated review of this kind starts: counted against MAX_ROUNDS. Under the lock."""
    rounds = t.setdefault("gateRounds", {})
    rounds[kind] = rounds.get(kind, 0) + 1


def signature(tid: str, t: dict[str, Any]) -> str:
    """The thread's own changes right now, as one fingerprint ('' when nothing can be measured). Not under the lock."""
    d = work_of(tid, t)
    return str(d.get("sig") or "") if d.get("files") else ""


def snapshot(tid: str, t: dict[str, Any]) -> dict[str, str]:
    """What a review starting now looks at: the thread's latest work and its changes' fingerprint. Not under the
    lock (it runs git and gh)."""
    work = last_work(tid)
    return {"work": (work or {}).get("id", ""), "sig": signature(tid, t)}


def record(tid: str, t: dict[str, Any], kind: str, verdict: str, must: str, seen: dict[str, str] | None = None) -> bool:
    """A review's verdict came back: ok (or concerns with nothing to fix) counts for what the reviewer saw (seen:
    the work and fingerprint taken when it started), never for work the thread did while it ran. Without a snapshot
    (a review started before the board kept one) it counts for nothing. Returns whether it passed. Under the lock."""
    ok = not verdict.startswith("stop") and (textrules.is_none(must) or not must.strip()) and bool(verdict)
    if ok and seen and (seen.get("work") or seen.get("sig")):
        t.setdefault("reviewOk", {})[kind] = {"work": seen.get("work", ""), "sig": seen.get("sig", "")}
        (t.get("gateRounds") or {}).pop(kind, None)       # passed: later work starts with fresh rounds
    return ok


# The review limit (MAX_ROUNDS reviews of one kind that did not come back ok): the board stops and the orchestrator
# says how to go on. Its decision, by POST /api/threads/review-limit or by its message after which the thread reports
# the goal reached with nothing left, clears the stop; it is logged in the thread's history.
LIMIT_DECISIONS = {"accept": "accept as it is", "fix": "fix the must-fix items", "change": "change the task"}


def accepted(t: dict[str, Any], kind: str, work: str = "") -> bool:
    """The orchestrator (or the user) accepted the thread's work as it is for this kind of review: the work it had
    when accepted, or the first run that reported after that (a thread still running when accepted). New work after
    that is reviewed again. Without a work id to compare (work ''), any acceptance counts."""
    acc = (t.get("gateAccepted") or {}).get(kind)
    if not isinstance(acc, dict):
        return False
    if not work or "work" not in acc:
        return True
    if work == acc.get("work"):
        return True
    tid = str(t.get("id") or "")
    with store.lock:
        after = next((m.get("id") for m in store.state["messages"] if m["thread"] == tid and m.get("state") == "answered"
                      and not m.get("review") and m.get("answer") and m.get("id") != acc.get("work")
                      and store.ts(m.get("answeredAt")) >= store.ts(acc.get("at"))),
                     None)
    return bool(after) and after == work


def at_limit(t: dict[str, Any]) -> list[str]:
    """The kinds of review whose rounds are used up and not accepted, with the one the board stopped on first."""
    kinds = [k for k, n in (t.get("gateRounds") or {}).items() if int(n or 0) >= MAX_ROUNDS and not accepted(t, k)]
    lim = (t.get("reviewLimit") or {}).get("kind")
    return list(dict.fromkeys([*([lim] if lim else []), *kinds]))


def mark_limit(t: dict[str, Any], kind: str) -> None:
    """The board stopped on the review limit for this kind: the orchestrator's decision clears it. Under the lock."""
    t["reviewLimit"] = {"kind": kind, "at": store.now()}


def answers_limit(t: dict[str, Any], msg: dict[str, Any]) -> bool:
    """msg, the run that just reported, is the orchestrator's message to the thread sent after the board stopped on
    the review limit (its relay by /api/send, or the decision engine's instruction)."""
    lim = t.get("reviewLimit")
    if not isinstance(lim, dict) or msg.get("review"):
        return False
    return bool(msg.get("from_orch") or msg.get("by_orch")) and str(msg.get("at") or "") >= str(lim.get("at") or "")


def last_must_fix(tid: str, kind: str) -> str:
    """The must-fix items of the thread's latest review of this kind ('' when none is logged)."""
    d = next((x for x in reversed(store.recent_decisions(tid, n=200))
              if x.get("decision") == "review-result" and x.get("review") == kind), None)
    must = str((d or {}).get("must_fix") or "")
    return "" if textrules.is_none(must) else must


def accept(tid: str, t: dict[str, Any], by: str, why: str) -> list[str]:
    """Accept the work as it is for every review kind at its limit: the gate lets "complete" through. Logged. Under
    the lock (re-entrant)."""
    with store.lock:
        kinds = at_limit(t)
        for k in kinds:
            t.setdefault("gateAccepted", {})[k] = {"by": by, "at": store.now(), "why": textrules.short(why, 200),
                                                   "work": (last_work(tid) or {}).get("id", "")}
        t.pop("reviewLimit", None)
    store.log_decision({"thread": tid, "decision": "review-limit", "choice": "accept", "kinds": kinds, "source": by,
                        "reason": textrules.short(why, 300)})
    return kinds


def decide_limit(tid: str, t: dict[str, Any], choice: str, text: str, why: str, by: str) -> tuple[str, str]:
    """The orchestrator's (or the user's) decision on a review-limit stop: ("", message for the thread or '') or
    (error, ''). accept: the thread completes as it is ("accept as done" for the user); fix: one more review round of
    each kind at its limit, and the thread is sent to fix the must-fix items (text, else the last review's items);
    change: the task changes to text, with fresh review rounds. Clears the stop and the hand-over. Under the lock."""
    choice = {"accept as it is": "accept", "accept-as-is": "accept", "change-task": "change", "change the task": "change"
              }.get(choice, choice)
    if choice not in LIMIT_DECISIONS:
        return 'decision is "accept", "fix" or "change"', ""
    kinds = at_limit(t)
    if not kinds:
        return f"{tid} is not stopped on the review limit", ""
    if choice == "change" and not text:
        return 'a "change" decision needs the new task in "text"', ""
    if choice in ("fix", "change") and (tid in store.procs or t.get("run") == "running"):
        return f"{tid} is running: send the decision when its run has ended", ""
    t.pop("handoff", None)
    t.pop("parked", None)
    t["needs"] = ""
    reason = why or LIMIT_DECISIONS[choice]
    if choice == "accept":
        accept(tid, t, by, reason)
        if tid in store.procs or t.get("run") == "running":
            return "", ""                    # its run's report decides: the gate lets "complete" through
        t["complete"] = True
        t["needs"] = "the goal looks reached: accept as done"
        t["options"] = status.without_close([o for o in t.get("options") or [] if isinstance(o, dict)])
        if tid not in store.procs:
            t["status"] = "need"
        t["lastDecision"] = {"kind": "complete", "words": "goal reached", "short": "accepted as it is after the review limit",
                             "reason": f"the {by} accepted it as it is: {textrules.short(reason, 160)}", "at": store.now(),
                             "source": by}
        return "", ""
    rounds = t.setdefault("gateRounds", {})
    message = text
    for k in kinds:
        rounds[k] = MAX_ROUNDS - 1 if choice == "fix" else 0     # fix: one more review; a new task: fresh rounds
        (t.get("gateAccepted") or {}).pop(k, None)
    if choice == "fix" and not message:
        items = "; ".join(f"{k}: {m}" for k in kinds if (m := last_must_fix(tid, k)))
        message = ("Fix the must-fix items of the last independent review" + (f" ({items})" if items else "")
                   + ". Test the fix, then report again. The board runs one more review before accept as done.")
    t.pop("reviewLimit", None)
    t["complete"] = False
    store.log_decision({"thread": tid, "decision": "review-limit", "choice": choice, "kinds": kinds, "source": by,
                        "reason": textrules.short(reason, 300), "message": textrules.short(message, 300)})
    return "", message
