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

# Each tier on each engine: (model, effort). "" model: the engine's (or thread's) own default. board-settings.json
# "review_tiers" overrides any of these, e.g. {"codex": {"light": {"model": "gpt-6-luna", "effort": "low"}}}.
TIERS: dict[str, dict[str, dict[str, str]]] = {
    "claude": {"light": {"model": "sonnet", "effort": "low"}, "deep": {"model": "opus", "effort": "high"}},
    "codex":  {"light": {"model": "gpt-6-luna", "effort": "low"}, "deep": {"model": "", "effort": "high"}},
    "pi":     {"light": {"model": "", "effort": "low"}, "deep": {"model": "", "effort": "high"}},
}

SENSITIVE = re.compile(
    r"(?i)(\bauth|\blog ?in\b|sign-?in|passw|secret|\btoken|credential|api[_ -]?key|private[_ -]?key|\bssh\b|oauth|"
    r"\bsession\b|cookie|\bcsrf|\bcors\b|permission|\bacl\b|\brbac\b|\bsudo\b|privilege|\bchmod\b|"
    r"\bsubprocess\b|shell\s*=\s*true|\beval\(|\bexec\(|os\.system|\binjection|sanitiz|escape|"
    r"\bupload|webhook|request\.(?:form|args|json|body)|\bbody\.get\(|"
    r"0\.0\.0\.0|\bbind\(|\blisten\(|firewall|\bport\s*=|"
    r"\bdelete\b|\brm -rf|\bunlink\(|rmtree|drop table|\btruncate\b)")
# what in a report says the checks did not pass, or did not run
NOT_GREEN = re.compile(
    r"(?i)(\b[1-9]\d* (?:tests? )?(?:failed|failing|errors?)\b|\btests? (?:failed|fail|failing|are red)\b|"
    r"\bchecks? (?:failed|fail|failing|are red)\b|\bred\b(?: checks?| ci| build)|\bbuild (?:failed|fails|broke)|"
    r"\bnot (?:yet )?(?:tested|run|proven|verified)\b|\buntested\b|\bunproven\b|\bcould ?n[o']t (?:run|test))")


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
            base["model"] = config.codex_model(t)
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
    # files not yet added to git count too: their lines, their text, and their content in the fingerprint
    for p in [p for p in _git(cwd, "ls-files", "--others", "--exclude-standard").splitlines() if p.strip()]:
        files += 1
        paths.append(p)
        try:
            data = (pathlib.Path(cwd) / p).read_bytes()[:UNTRACKED_MAX]
        except OSError:
            data = b""
        sig.update(b"\0" + p.encode("utf-8", "replace") + b"\0" + data)
        if b"\0" not in data:                     # text, not a binary file
            lines += data.count(b"\n")
            if len(added) < DIFF_TEXT_MAX:
                added += "\n" + data.decode("utf-8", "replace")
    return {"files": files, "lines": lines, "paths": paths, "added": added[:DIFF_TEXT_MAX], "sig": sig.hexdigest()}


def size_of_diff(d: dict[str, Any]) -> str:
    if not d:
        return ""
    if d["files"] > LARGE_DIFF[0] or d["lines"] > LARGE_DIFF[1]:
        return "large"
    if d["files"] <= SMALL_DIFF[0] and d["lines"] <= SMALL_DIFF[1]:
        return "small"
    return "medium"


def last_work(tid: str) -> dict[str, Any] | None:
    """The thread's latest finished run of its own (not a review). Under the lock or with a stable list."""
    return next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("state") == "answered"
                 and not m.get("review") and m.get("answer")), None)


def assess(tid: str, t: dict[str, Any], diff: dict[str, Any] | None = None) -> dict[str, Any]:
    """The quick assessment: size, checks, sensitive, and the reviews it calls for [(kind, level), ...]."""
    if diff is None:
        diff = diff_of(str(t.get("cwd") or ""))
    hint = SIZE_WORDS.get(str(t.get("size") or "").strip().lower(), "")
    by_diff = size_of_diff(diff)
    size = max([s for s in (hint, by_diff) if s] or ["small"], key=SIZES.index)
    work = last_work(tid)
    report = (work or {}).get("answer") or ""
    m = NOT_GREEN.search(report)
    green = not m
    # with a diff, what changed decides; without one (no repository), the task and the report
    if diff:
        hay = "\n".join([*diff.get("paths", []), diff.get("added", "")])
    else:
        hay = status.first_task(tid) + "\n" + report
    s = SENSITIVE.search(hay)
    reviews: list[tuple[str, str]] = []
    if size == "large":
        reviews.append(("quality", "deep"))
    elif size == "medium" or not green:
        reviews.append(("quality", "light"))
    if s:
        reviews.append(("security", "deep"))
    why = (f"size {size}" + (f" (the orchestrator said {t.get('size')})" if hint else "")
           + (f", diff {diff['files']} files / {diff['lines']} lines" if diff else ", no diff")
           + (", checks green" if green else f", checks not green (\"{m.group(0)}\")" if m else "")
           + (f", touches a sensitive area (\"{s.group(0).strip()}\")" if s else ""))
    return {"size": size, "hint": hint, "diff_size": by_diff, "files": diff.get("files", 0) if diff else 0,
            "lines": diff.get("lines", 0) if diff else 0, "green": green, "sensitive": bool(s),
            "reviews": reviews, "why": why, "work": (work or {}).get("id", ""), "sig": diff.get("sig", "") if diff else ""}


def passed(t: dict[str, Any], kind: str, work: str, sig: str = "") -> bool:
    """A review of this kind came back ok for the thread's latest work: no run of its own since, or the same changes
    (a run that only re-reported, with nothing changed, needs no new review)."""
    ok = (t.get("reviewOk") or {}).get(kind)
    if not isinstance(ok, dict):
        return False
    return bool(work and ok.get("work") == work) or bool(sig and ok.get("sig") == sig)


def gate(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """What stands before "accept as done": {"review": kind, "level": level, "why": ...} for the next review due,
    {"stop": why} when reviews keep finding must-fix items, or {} when nothing does. Always with the assessment."""
    if tid == "ORCH" or t.get("kind") in ("review", "probe") or not setting_on():
        return {}
    a = assess(tid, t)
    for kind, level in a["reviews"]:
        if passed(t, kind, a["work"], a["sig"]):
            continue
        rounds = (t.get("gateRounds") or {}).get(kind, 0)
        if rounds >= MAX_ROUNDS:
            return {"stop": f"{rounds} independent {kind} reviews still did not come back ok", "assessment": a}
        return {"review": kind, "level": level, "why": a["why"], "assessment": a}
    return {"assessment": a}


def started(t: dict[str, Any], kind: str) -> None:
    """A gated review of this kind starts: counted against MAX_ROUNDS. Under the lock."""
    rounds = t.setdefault("gateRounds", {})
    rounds[kind] = rounds.get(kind, 0) + 1


def signature(t: dict[str, Any]) -> str:
    """The thread's changes right now, as one fingerprint ('' without a repository). Not under the lock: it runs git."""
    return str(diff_of(str(t.get("cwd") or "")).get("sig") or "")


def record(tid: str, t: dict[str, Any], kind: str, verdict: str, must: str, sig: str = "") -> bool:
    """A review's verdict came back: ok (or concerns with nothing to fix) counts for the thread's latest work and
    its changes as they are (sig). Returns whether it passed. Under the lock."""
    ok = not verdict.startswith("stop") and (textrules.is_none(must) or not must.strip()) and bool(verdict)
    work = last_work(tid)
    if ok and (work or sig):
        t.setdefault("reviewOk", {})[kind] = {"work": (work or {}).get("id", ""), "sig": sig}
    return ok
