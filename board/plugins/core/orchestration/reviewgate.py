"""Before "accept as done": does this thread need an independent review, which one, and what does the reviewer look at?

Reviews run where they pay off (the user, 13 Dec, after the night of 12 Dec: 94 reviews, 63 of them found nothing):
- what changed decides, measured on the thread's own work: its worktree against the merge-base, else the pull request
  its latest answer names, else what it changed in its folder since it started. The orchestrator's size word counts
  only when nothing can be measured;
- the first review: none for documentation, tests or data alone, none for a report without code, none for small work
  (at most 3 code files and 150 changed code lines, checks green, no risk category or UI changes). Anything else gets one thorough
  quality review (the coding tier and effort). There is no light level any more: light reviews found nothing;
- the security review: once per thread, at the end (after the quality review passed or was not needed), on the whole
  diff, and only when the change touches a risk category (RISKS: board authority, outside text reaching prompts or
  decisions, download and artifact integrity, customer or confidential data, secrets, network exposure, deleting data);
- passes are kept per kind: a run that fixes one kind's finding never clears the other kind's pass. A review that
  found must-fix items is followed by a re-check of those items only (the reviewer gets them and the fix's diff); a
  full re-review only when the fix is over FULL_RECHECK lines or touches code outside the reviewed work. A test or
  documentation fix under TRIVIAL_FIX lines needs none. Work that follows findings (should-fix items too) after a pass
  is never reviewed again by the gate;
- at most MAX_REVIEWS gated reviews per thread, all kinds together, counted when they start: then the orchestrator
  decides (accept as it is, fix, or change the task).
Must-fix items go back to the thread (reviews.deliver_review).
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess
from typing import Any

from .... import config, engines, ownbranches, status, store, textrules, visual_review

SIZES = ("small", "medium", "large")
# the orchestrator's "hierarchical" is large work split further: reviewed as large
SIZE_WORDS = {"tiny": "small", "small": "small", "medium": "medium", "large": "large", "hierarchical": "large"}
# code files / changed code lines: at most the first pair is small, more than the second pair is large
SMALL_DIFF = (3, 150)
LARGE_DIFF = (15, 800)
MAX_REVIEWS = 3             # gated reviews per thread, all kinds, counted on starts: then the orchestrator decides
MAX_ROUNDS = MAX_REVIEWS    # the older name
FULL_RECHECK = 150          # a fix larger than this (changed lines) gets a full re-review, not a re-check
TRIVIAL_FIX = 20            # a fix of tests or documentation only, under this many lines: no re-review
KINDS = ("quality", "security")
RECHECK_DIFF_MAX = 30_000   # of a fix's diff, this much goes to the reviewer (it can read the rest with git)
DIFF_TEXT_MAX = 400_000     # added lines read for risk categories
UNTRACKED_MAX = 1_000_000   # of each file not yet in git: read at most this much
UNTRACKED_FILES_MAX = 50    # files not yet in git counted as the thread's work, at most
UNTRACKED_TOTAL = 4_000_000  # of all those files together: read at most this much
PRS_MAX = 6                 # pull requests of the latest answer measured together, at most
_PR_OWNER = r"[A-Za-z0-9][A-Za-z0-9_-]*"
_PR_REPO = r"[A-Za-z0-9_.-]+"
_PR_SLUG = rf"{_PR_OWNER}/{_PR_REPO}"
PR_REF = re.compile(
    rf"(?i)(?:(?:https?://)?(?:www\.)?github\.com/(?P<url_repo>{_PR_SLUG})/pull/(?P<url_num>\d+)\b"
    rf"|(?<![\w/.-])(?P<slug_repo>{_PR_SLUG})#(?P<slug_num>\d+)\b"
    rf"|(?:\bPR\s*#|\bpull\s+request\s*#|/pull/)(?P<bare_num>\d+)\b)"
)
_BARE_HASH_REF = re.compile(r"(?<![\w/])#(\d+)\b")
FILE_REF = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.(?:py|ts|tsx|js|jsx|mjs|css|html|md|json|toml|ya?ml|ps1|sh|sql|go|rs|java|cs|rb|php)\b")

# Each engine's review model and effort. "" model: the engine's (or the thread's) own default. board-settings.json
# "review_tiers" overrides it, e.g. {"codex": {"deep": {"model": "gpt-6-luna", "effort": "high"}}}. Codex and Pi take
# the thread's or the setting's model (config.codex_model / config.pi_model). One level: "deep"; an older "light"
# (a setting, a queued message) runs as deep.
TIERS: dict[str, dict[str, dict[str, str]]] = {
    engines.CLAUDE: {"deep": {"model": "opus", "effort": "high"}},
    engines.CODEX:  {"deep": {"model": "", "effort": "high"}},
    engines.ANTIGRAVITY: {"deep": {"model": "", "effort": "high"}},
    engines.PI:     {"deep": {"model": "", "effort": "high"}},
}

# What a change is, by its path: documentation, tests and data need no quality review of their own
DOC_PATH = re.compile(r"(?i)(\.(md|markdown|mdx|rst|txt|adoc)$|(^|/)(docs?|documentation)/|(^|/)(readme|changelog|changes|"
                      r"license|notice|authors|contributing)[^/]*$)")
TEST_PATH = re.compile(r"(?i)((^|/)(tests?|__tests__|spec|specs|fixtures?|testdata)/|(^|/)test_[^/]*$|_tests?\.\w+$|"
                       r"\.(test|spec)\.\w+$|(^|/)conftest\.py$)")
DATA_PATH = re.compile(r"(?i)\.(json|jsonl|ndjson|csv|tsv|xml|parquet|png|jpe?g|gif|svg|webp|ico|bmp|tiff?|pdf|xlsx?|"
                       r"lock|log|snap|bin|dat)$")
# ... except files that are code or configuration in data's clothes
CODE_LIKE = re.compile(r"(?i)(^|/)(package(-lock)?\.json|tsconfig[^/]*\.json|jsconfig\.json|composer\.json|deno\.json|"
                       r"[^/]*\.config\.json|\.?eslintrc[^/]*|policy\.json|settings[^/]*\.json)$")


def is_code(path: str) -> bool:
    p = path.replace("\\", "/")
    return bool(CODE_LIKE.search(p)) or not (DOC_PATH.search(p) or TEST_PATH.search(p) or DATA_PATH.search(p))


def is_doc_or_test(path: str) -> bool:
    p = path.replace("\\", "/")
    return not CODE_LIKE.search(p) and bool(DOC_PATH.search(p) or TEST_PATH.search(p))


# Risk categories: a security review runs only for these (the user, 13 Dec). Each matches code, never prose: paths,
# and added lines of code files that look like code (an identifier with an underscore, a call, a command line), not
# comments. Bare words ("session", "delete" in prose, "token", "cookie", "port =", "subprocess", "Escape") triggered 28
# of 39 security reviews on 12 Dec and are not on this list. (id, what it is, path pattern, code pattern)
RISKS: list[tuple[str, str, str, str]] = [
    ("authority", "who may send, grant, discard or release: the rules that decide what an agent or a message may do",
     r"(^|/)[^/]*(polic(y|ies)|permissions?|grants?|authori[sz]\w*|useronly|user_only|authority|approvals?|acl|rbac|roles?)"
     r"[^/]*\.\w+$",
     r"\b\w*(grant|approv|authori[sz]|permission(?!error)|privileg|user_only|useronly|close_only|discard|from_orch|by_orch|"
     r"go_ahead|is_admin|allowed_for|may_(send|run|merge|push|deploy|release|discard))\w*(?:[\"']?\]?\s*[=:](?!=)|[(\[])"),
    ("outside-text", "text from outside (CI logs, fork pull requests, issue or comment bodies, usage lines, web pages) "
     "reaching a prompt or a decision",
     r"(^|/)[^/]*(ci_?watch|webhook|ingest|inbox|scrap)[^/]*\.\w+$",
     r"--log(-failed)?\b|\b(isCrossRepository|headRepositoryOwner|head_repository|is_fork|from_fork)\b|"
     r"\b\w*(ci_log|run_log|log_lines|pr_body|issue_body|comment_body|usage_line|untrusted)\w*\s*[(=\[]|"
     r"\brequest\.(form|args|json|body|files)\b|\brequests\.(get|post)\(|\burlopen\(|\bfetch\(|"
     r"shell\s*=\s*True|(?<![.\w])eval\(|(?<![.\w])exec\(|\bos\.system\("),
    ("artifact-integrity", "downloads, artifacts and their checksums",
     r"(^|/)[^/]*(download|artifact|update|install)[^/]*\.\w+$",
     r"\b\w*(download|artifact)\w*\s*[(=\[]|\b(urlretrieve|Invoke-WebRequest)\b|\bcurl\b[^\n]*\s-[a-zA-Z]*[oO]\b|\bwget\s"),
    ("confidential-data", "customer or confidential data in files",
     r"(customer|kunde|client[_-]?data|invoice|rechnung|supplier|lieferant|payroll|salary|iban|personal[_-]?data|\bpii\b|"
     r"gdpr|confidential)|\.(eml|msg|mbox)$",
     r"(?-i:\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}\b)|\brot_?13\b|codecs\.(en|de)code\([^)]*rot"),
    ("secrets", "secrets, tokens, keys and credentials",
     r"(^|/)(\.env(\.[\w-]+)?|[^/]*\.(pem|key|p12|pfx)|id_(rsa|ed25519)[^/]*|[^/]*(secret|credential|password)s?[^/]*|"
     r"[^/]*(auth(?!or)|login|sign_?in|oauth)[^/]*\.\w+)$",
     r"\b\w*(passw(or)?d|secret|credential|api_?key|api_?token|private_?key|access_?token|refresh_?token|bearer|auth_?token|"
     r"session_?token|ssh_?key)\w*\s*[(=\[:]|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|"
     r"\bsk-[A-Za-z0-9_-]{20,}|\bxox[bpas]-|[\"']Authorization[\"']\s*[\]:,)]"),
    ("network", "network exposure: listening addresses, endpoints, CORS, tunnels, published ports",
     r"(^|/)(docker-compose[^/]*\.ya?ml|compose\.ya?ml|nginx[^/]*\.conf|Caddyfile)$",
     r"0\.0\.0\.0|\.bind\(|\.listen\(|\bhost\s*=\s*[\"']0|\bcors\w*\s*[(=]|[Aa]ccess-[Cc]ontrol-[Aa]llow|\bfirewall\w*\s*[(=]|"
     r"\bngrok\b|\bcloudflared\b|@\w+\.(route|get|post|put|delete|patch)\(|\bdef do_(GET|POST|PUT|DELETE)\b|"
     r"[\"']/api/[\w/-]+[\"']|-p\s+\d+:\d+"),
    ("deletion", "deleting data or history the agent did not create",
     r"$^",
     r"\brm\s+-[a-zA-Z]*[rR][a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*[rR]|\brmtree\(|\bRemove-Item\b[^\n]*-Recurse|"
     r"\bdrop\s+(table|database|schema)\b|\btruncate\s+table\b|\bdelete\s+from\b|push\s+(-f\b|--force)|--force-with-lease|"
     r"reset\s+--hard|branch\s+-D\b|\bclean\s+-[a-z]*f|worktree\s+(remove|prune)|\bgc\s+--prune|\bdocker\s+(rm|volume\s+rm|system\s+prune)"),
]
_RISK_RE = [(rid, what, re.compile(p, re.I), re.compile(c, re.I)) for rid, what, p, c in RISKS]
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|--\s|<!--|\"\"\"|''')")


def risks(d: dict[str, Any]) -> list[tuple[str, str]]:
    """The risk categories a measured change touches: [(category, what matched)], at most one per category: by the
    paths of code files and their added lines (never comment lines); tests and documents never count."""
    paths = [str(p).replace("\\", "/") for p in d.get("paths") or []]
    by = d.get("added_by")
    if by is None:                       # only the added text: it counts as code when the change has code
        by = {"": d.get("added") or ""} if any(is_code(p) for p in paths) else {}
    code = "\n".join(ln for p, text in by.items() if is_code(p) for ln in str(text).splitlines() if not COMMENT.match(ln))
    out = []
    folder = str(d.get("where") or "").replace("\\", "/")
    code_paths = [p for p in paths if is_code(p)]
    data_paths = [p for p in paths if not is_doc_or_test(p)]          # data files too: they may hold customer data
    for rid, _, pre, cre in _RISK_RE:
        # paths of code only (a test or a document about a risk is none); for confidential data also data files and
        # the folder's own name: an invoice or customer folder holds such data
        where = [*data_paths, *([folder] if folder else [])] if rid == "confidential-data" else code_paths
        hit = next((p for p in where if pre.search(p)), None)
        m = None if hit else cre.search(code)
        if hit:
            out.append((rid, hit))
        elif m:
            out.append((rid, m.group(0).strip()[:60]))
    return out


# what in a report says the checks did not pass, or did not run
NOT_GREEN = re.compile(
    r"(?i)(\b[1-9]\d* (?:tests? )?(?:failed|failing)\b|\b[1-9]\d* tests? (?:errors?|errored)\b|\btests? (?:failed|fail|failing|are red)\b|"
    r"\bchecks? (?:failed|fail|failing|are red)\b|\bred\b(?: checks?| ci| build)|\bbuild (?:failed|fails|broke)|"
    r"\bnot (?:yet )?(?:tested|run|proven|verified)\b|\buntested\b|\bunproven\b|\bcould ?n[o']t (?:run|test))")


# Require a result tied to checks. A mention, a plan to run them, or an unrelated "green" is insufficient.
_CHECK = (r"\b(?:tests?|testing|pytest|unittest|jest|vitest|checks?|ci|lint(?:er|ing)?|ruff|mypy|tsc|"
          r"type ?checks?|builds?|suite)\b")
_LINK = r"(?:\s*[:=-]\s*|\s+)(?:(?:all|are|is|have|has|were|was|still|now)\s+)*"
POSITIVE = re.compile(rf"(?i)(?:{_CHECK}{_LINK}(?:pass(?:ed|es)?|green|clean|succeeded|successful|ok)"
                      r"|\bmain (?:is )?green|\b[1-9]\d* passed)\b")
INCOMPLETE = re.compile(
    rf"(?i)(?:{_CHECK}{_LINK}(?:not|pending|running|skipped|queued|in progress|unknown|cancelled|red|fail(?:ed|ing|s)?)"
    rf"|\b(?:pending|running|skipped|failed|failing|red) {_CHECK})\b")


def setting_on() -> bool:
    """board-settings.json "review_gate": false switches the gate off (reviews stay buttons only)."""
    return config.setting("review_gate", True) is not False


def tier(engine: str, level: str = "deep", t: dict[str, Any] | None = None) -> dict[str, str]:
    """Match a parent's coding tier and effort across vendors; legacy calls without a parent use deep defaults."""
    if t is not None:
        big = t.get("size") not in ("tiny", "small", "medium", "normal")
        authored_model = str(t.get("model") or "").lower()
        if t.get("engine") == engines.CLAUDE and authored_model:
            if "sonnet" in authored_model or "haiku" in authored_model:
                big = False
            elif "opus" in authored_model:
                big = True
        if t.get("engine") == engines.CODEX and authored_model:
            if authored_model == config.setting("codex_model_large", config.CODEX_MODEL_LARGE):
                big = True
            elif authored_model == config.setting("codex_model_small", config.CODEX_MODEL_SMALL):
                big = False
        if engine == engines.CLAUDE:
            models = config.setting("models", {})
            key = "large" if big else "small"
            model = (models.get(key) if isinstance(models, dict) else None) or ("opus" if big else "sonnet")
            effort = str(t.get("effort") or ("high" if big else "medium"))
        elif engine == engines.CODEX:
            model = config.own_model(t, engines.CODEX) or config.setting("codex_model_large" if big else "codex_model_small", config.CODEX_MODEL_LARGE if big else config.CODEX_MODEL_SMALL)
            effort = str(t.get("effort") or (config.setting("codex_effort_large", "medium") if big else "medium"))
        elif engine == engines.ANTIGRAVITY:
            model, effort = config.agy_model({"size": "large" if big else "small"}), str(t.get("effort") or ("high" if big else "medium"))
        else:
            model, effort = config.pi_model(t), str(t.get("effort") or ("high" if big else "medium"))
        return {"model": str(model), "effort": effort}
    base = dict(TIERS.get(engine, TIERS[engines.CLAUDE])["deep"])
    over = config.setting("review_tiers", {})
    named = isinstance(over, dict) and isinstance(over.get(engine), dict) and isinstance(over[engine].get("deep"), dict)
    if isinstance(over, dict) and isinstance(over.get(engine), dict):
        mine = over[engine].get("deep")
        if isinstance(mine, dict):
            base.update({k: str(v) for k, v in mine.items() if k in ("model", "effort") and isinstance(v, str)})
    if not base["model"]:
        if engine == engines.CODEX:
            if config.own_model(t, engines.CODEX):
                base["model"] = config.codex_model(t)
            else:                                  # Claude reviews on Opus: Codex's counterpart of it
                base["model"], eff = config.codex_pick({"kind": "review"})
                if eff and not (named and "effort" in over[engine]["deep"]):
                    base["effort"] = eff
        elif engine == engines.PI:
            base["model"] = config.pi_model(t)
    return base


def _git(cwd: str, *args: str, timeout: int = 20) -> str:
    if args and args[0] == "diff":
        # Request Git's built-in diff even when an external driver is configured.
        args = ("diff", "--no-ext-diff", "--no-textconv", *args[1:])
    try:
        r = subprocess.run(["git", *config.GIT_SAFE, "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def added_by_file(raw: str) -> dict[str, str]:
    """The added lines of a unified diff, per file (the new path). Read up to DIFF_TEXT_MAX characters."""
    out: dict[str, list[str]] = {}
    cur = None
    for ln in raw[:DIFF_TEXT_MAX].splitlines():
        if ln.startswith("+++ "):
            p = ln[4:].strip()
            cur = None if p == "/dev/null" else p[2:] if p.startswith(("b/", "w/")) else p
            if cur is not None:
                out.setdefault(cur, [])
        elif ln.startswith("+") and cur is not None:
            out[cur].append(ln[1:])
    return {p: "\n".join(v) for p, v in out.items()}


def _numstat(text: str) -> tuple[dict[str, int], list[str]]:
    per: dict[str, int] = {}
    paths: list[str] = []
    for row in text.splitlines():
        parts = row.split("\t")
        if len(parts) == 3:
            p = parts[2]
            if " => " in p:                       # a rename: {old => new} or old => new
                p = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", p) if "{" in p else p.split(" => ")[-1]
                p = p.replace("//", "/")
            paths.append(p)
            per[p] = per.get(p, 0) + sum(int(x) for x in parts[:2] if x.isdigit())
    return per, paths


def merge_base(cwd: str) -> str:
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        base = _git(cwd, "merge-base", "HEAD", ref).strip()
        if base:
            return base
    return ""


def diff_of(cwd: str, base: str = "", only: list[str] | None = None) -> dict[str, Any]:
    """What changed in a folder: against base (default: the merge-base with origin's default branch), committed and
    not, plus files not yet in git. only: just these paths. {} when the folder is not a git repository or nothing can
    be compared."""
    if not cwd or not _git(cwd, "rev-parse", "--is-inside-work-tree").strip():
        return {}
    base = base or merge_base(cwd)
    if not base:
        return {}
    spec = ["--", *only] if only else []
    numstat = _git(cwd, "diff", "--numstat", base, *spec)
    per, paths = _numstat(numstat)
    raw_added = _git(cwd, "diff", "-U0", base, *spec)
    by = added_by_file(raw_added)
    added = "\n".join(by.values())
    sig = hashlib.sha256(numstat.encode("utf-8", "replace") + b"\0" + raw_added.encode("utf-8", "replace"))
    # files not yet added to git count too: their lines, their text, and their content in the fingerprint. Not
    # another worktree's (.worktrees/..., a nested worktree or repository: git lists those as "dir/"), and at most
    # UNTRACKED_FILES_MAX of them: a folder full of scratch files is not the thread's work
    root = _git(cwd, "rev-parse", "--show-toplevel").strip() or cwd
    skip = tuple(d.lower() for d in other_worktree_dirs(cwd))
    new = [p for p in _git(cwd, "ls-files", "--others", "--exclude-standard", "--full-name", ":/").splitlines()
           if p.strip() and not p.endswith("/") and not p.replace("\\", "/").lower().startswith(skip)]
    if only is not None:
        keep = {o.replace("\\", "/") for o in only}
        new = [p for p in new if p in keep]
    budget = UNTRACKED_TOTAL
    for p in new[:UNTRACKED_FILES_MAX]:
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
        per[p] = 0
        if b"\0" not in data:                     # text, not a binary file
            per[p] = data.count(b"\n")
            if len(added) < DIFF_TEXT_MAX:
                text = data.decode("utf-8", "replace")
                by[p] = text
                added += "\n" + text
    return {"files": len(per), "lines": sum(per.values()), "paths": paths, "per_file": per, "added": added[:DIFF_TEXT_MAX],
            "added_by": by, "sig": sig.hexdigest(), "head": _git(cwd, "rev-parse", "HEAD").strip(), "base": base}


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


def thread_texts(tid: str) -> tuple[str, list[str]]:
    """(everything said in the thread, the agent's own answers, oldest first): where its worktree or PR is named."""
    with store.lock:
        mine = [dict(m) for m in store.state["messages"] if m["thread"] == tid and not m.get("review") and m.get("state") != "deleted"]
    answers = [m.get("answer") or "" for m in mine if m.get("answer")]
    return "\n".join(m.get("text") or "" for m in mine) + "\n" + "\n".join(answers), answers


def named_worktree(cwd: str, texts: str, trees: list[tuple[str, str]] | None = None) -> tuple[str, str] | None:
    """The worktree the thread names (its path, its .worktrees/<name> or its branch), the one named last."""
    low, best, at = texts.replace("\\", "/").lower(), None, -1
    for path, branch in worktrees(cwd) if trees is None else trees:
        keys = [path.lower(), "/".join(path.lower().split("/")[-2:])] + ([branch.lower()] if len(branch) > 3 else [])
        pos = max((low.rfind(k) for k in keys if k), default=-1)
        if pos > at:
            best, at = (path, branch), pos
    return best


def parse_pr_ref(ref: str) -> tuple[str, str]:
    """Split a pull request reference ('12', '#12', 'owner/repo#12', or a GitHub PR URL) into (repo, number)."""
    s = str(ref or "").strip()
    if not s:
        return "", ""
    m = PR_REF.search(s)
    if m:
        if m.group("url_num"):
            return m.group("url_repo"), m.group("url_num")
        if m.group("slug_num"):
            return m.group("slug_repo"), m.group("slug_num")
        if m.group("bare_num"):
            return "", m.group("bare_num")
    bare = s.lstrip("#")
    return ("", bare) if bare.isdigit() else ("", s)


def _find_pr_refs(text: str) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    for m in PR_REF.finditer(text or ""):
        if m.group("url_num"):
            refs.append((m.group("url_repo"), m.group("url_num")))
        elif m.group("slug_num"):
            refs.append((m.group("slug_repo"), m.group("slug_num")))
        elif m.group("bare_num"):
            refs.append(("", m.group("bare_num")))
    return refs


def _repo_map(texts: list[str]) -> dict[str, dict[str, str]]:
    by_num: dict[str, dict[str, str]] = {}
    for text in texts:
        for repo, num in _find_pr_refs(text):
            if repo:
                by_num.setdefault(num, {}).setdefault(repo.lower(), repo)
    return by_num


def resolve_pr_repo(number: str, current: dict[str, dict[str, str]], previous: dict[str, dict[str, str]],
                    fallback: str = "", *, verified: dict[str, dict[str, str]] | None = None) -> str:
    """Explicit references and verified delivery bindings precede checkout defaults."""
    candidates = current.get(number) or (verified or {}).get(number) or previous.get(number)
    if candidates:
        return next(iter(candidates)) if len(candidates) == 1 else ""
    return fallback


def latest_pr_refs(answers: list[str], *, verified: list[str] | None = None,
                   task_repo: str | None = None) -> list[tuple[str, str]]:
    """The pull requests of the latest answer as (repo, number) pairs (repo is '' when unresolved):
    the ones its DONE line names, else every one it names, in order, at most PRS_MAX. [] when no answer names one. No
    matching of branch names: that picked the wrong pull request (12 Dec: #170 for #195, #186 for #199).
    An explicit task_repo replaces historical guesses; None preserves legacy history resolution.
    """
    all_repos: dict[str, dict[str, str]] | None = None
    verified_repos = _repo_map(verified or [])
    for ans in reversed(answers):
        done = re.search(r"(?im)^\W*DONE\W*:(.*)$", ans or "")
        in_done = (_find_pr_refs(done.group(1)) or [("", n) for n in _BARE_HASH_REF.findall(done.group(1))]) if done else []
        raw_refs = in_done or _find_pr_refs(ans or "")
        if not raw_refs:
            continue
        ans_repos = _repo_map([ans or ""])
        out: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for repo, num in raw_refs:
            if not repo:
                if all_repos is None:
                    all_repos = _repo_map(answers)
                repo = resolve_pr_repo(num, ans_repos, all_repos if task_repo is None else {},
                                       task_repo or "", verified=verified_repos)
            key = (repo.lower(), num)
            if key not in seen:
                seen.add(key)
                out.append((repo, num))
                if len(out) >= PRS_MAX:
                    break
        return out
    return []


def latest_prs(answers: list[str]) -> list[str]:
    """The pull requests of the thread's latest answer that names any: 'owner/repo#number' when repo-qualified, else
    bare 'number' (resolved against cwd), in order, at most PRS_MAX. [] when no answer names one."""
    return [f"{repo}#{num}" if repo else num for repo, num in latest_pr_refs(answers)]


def latest_pr(answers: list[str]) -> str:
    """The first pull request of the thread's latest answer that names one ('' when none)."""
    return next(iter(latest_prs(answers)), "")


def pr_diff(cwd: str, number: str, repo: str = "") -> dict[str, Any]:
    """A pull request's changes as GitHub has them (open or merged): {} when gh can't tell."""
    parsed_repo, parsed_num = parse_pr_ref(number)
    target_repo = str(repo or "").strip() or parsed_repo
    pr_num = parsed_num or str(number).strip()
    if not pr_num:
        return {}
    from .... import ghcalls                            # counted with the board's other GitHub calls
    repo_args = ["-R", target_repo] if target_repo else []
    j = ghcalls.json_call("review", ["pr", "view", pr_num, *repo_args, "--json",
                                     "files,additions,deletions,headRefName,headRefOid,state,url,statusCheckRollup"],
                          cwd=cwd, timeout=30)
    if not isinstance(j, dict):
        return {}
    url_repo = "/".join(str(j.get("url") or "").split("/")[3:5])
    if target_repo and url_repo and url_repo.lower() != target_repo.lower():
        return {}
    raw = ghcalls.call("review", ["pr", "diff", pr_num, *repo_args], cwd=cwd, timeout=60) or ""
    files = [f for f in j.get("files") or [] if isinstance(f, dict)]
    per = {str(f.get("path") or ""): int(f.get("additions") or 0) + int(f.get("deletions") or 0) for f in files}
    by = added_by_file(raw)
    resolved_repo = url_repo or target_repo
    head = str(j.get("headRefOid") or "")
    where = f"PR #{pr_num} ({resolved_repo})" if target_repo else f"PR #{pr_num}"
    from .... import policy
    return {"files": len(per), "lines": int(j.get("additions") or 0) + int(j.get("deletions") or 0), "paths": list(per),
            "per_file": per, "added": "\n".join(by.values()), "added_by": by, "sig": "pr:" + head,
            "diffHash": hashlib.sha256(raw.encode()).hexdigest() if raw else "", "head": head,
            "branch": str(j.get("headRefName") or ""), "pr": str(pr_num), "repo": resolved_repo, "where": where,
            "ci": ci_of(policy.latest_checks(j.get("statusCheckRollup"))),
            "src": [{"kind": "pr", "pr": str(pr_num), "repo": resolved_repo, "head": head}]}


def ci_of(rollup: Any) -> str:
    """A pull request's checks (gh's statusCheckRollup): "red" when one failed, "green" when all passed, else pending or unknown."""
    from .... import policy
    states = [str(c.get("conclusion") or c.get("state") or "").upper() for c in rollup or []
              if isinstance(c, dict) and not policy.repair_status(c)]
    if any(x in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE") for x in states):
        return "red"
    if "SUCCESS" in states and all(x in ("SUCCESS", "NEUTRAL", "SKIPPED") for x in states):
        return "green"
    return "pending" if states else "unknown"


def linked_worktree(cwd: str) -> bool:
    """cwd is a worktree of its own (git worktree add), not a repository's main folder that threads share."""
    # both from git in the same absolute form: a path joined here could differ from git's by a short (8.3) name
    out = _git(cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").split("\n")
    if len(out) < 2 or not out[0].strip() or not out[1].strip():
        return False
    git_dir, common = out[0].strip(), out[1].strip()
    try:
        # the same folder, however it is written: a Windows short (8.3) name such as RUNNER~1, case, slashes
        return not os.path.samefile(git_dir, common)
    except OSError:
        return os.path.normcase(git_dir.replace("\\", "/")) != os.path.normcase(common.replace("\\", "/"))


SKIP_DIRS = {".git", ".worktrees", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".ruff_cache",
             ".pytest_cache", "dist", "build", ".next", ".cache"}
WALK_MAX = 20_000            # entries looked at in a folder that is no git repository


def files_since(cwd: str, since: int) -> dict[str, Any]:
    """A folder that is no git repository: the files changed since the thread started, read as added text."""
    root = pathlib.Path(cwd)
    if not since or not root.is_dir():
        return {}
    found, seen = [], 0
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for n in names:
            seen += 1
            p = pathlib.Path(dirpath) / n
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime >= since:
                found.append((p.relative_to(root).as_posix(), p, st))
        if seen > WALK_MAX or len(found) > UNTRACKED_FILES_MAX:
            break
    per: dict[str, int] = {}
    by: dict[str, str] = {}
    sig = hashlib.sha256()
    budget = UNTRACKED_TOTAL
    for rel, p, st in sorted(found)[:UNTRACKED_FILES_MAX]:
        data = b""
        if budget > 0:
            try:
                with open(p, "rb") as fh:
                    data = fh.read(min(UNTRACKED_MAX, budget))
            except OSError:
                pass
            budget -= len(data)
        sig.update(f"{rel}\0{st.st_size}:{st.st_mtime_ns}\0".encode())
        sig.update(data)
        per[rel] = data.count(b"\n") if b"\0" not in data else 0
        if data and b"\0" not in data:
            by[rel] = data.decode("utf-8", "replace")
    if not per:
        return {}
    return {"files": len(per), "lines": sum(per.values()), "paths": list(per), "per_file": per, "added_by": by,
            "added": "\n".join(by.values())[:DIFF_TEXT_MAX], "sig": "f:" + sig.hexdigest(), "where": cwd,
            "src": [{"kind": "files", "where": cwd}]}


def local_commits(cwd: str, since: int, until: int = 0) -> list[str]:
    """The commits made in this folder between since and until (newest first): its reflog says "commit", never a pull,
    a merge or a reset. A repository's main folder that is fast-forwarded to main holds every other thread's work too."""
    out = []
    for ln in _git(cwd, "reflog", "show", "--format=%H%x09%gd%x09%gs", "--date=unix", "HEAD").splitlines():
        parts = ln.split("\t")
        m = re.search(r"\{(\d+)\}", parts[1]) if len(parts) >= 3 else None
        if not m:
            continue
        when = int(m.group(1))
        if when < since:
            break
        if (not until or when <= until) and parts[2].startswith("commit") and not parts[2].startswith("commit (merge)"):
            out.append(parts[0])
    return out[:UNTRACKED_FILES_MAX]


def own_folder_diff(cwd: str, since: int) -> dict[str, Any]:
    """What the thread changed in a folder it shares with other threads (a repository's main folder): commits since it
    started, and files changed since then. A judge or report thread is measured on its own work, not on the folder's
    whole difference from main (12 Dec: two threads were both measured as one 148-file change). A folder that is no
    git repository: the files changed since the thread started."""
    if not since:
        return diff_of(cwd)
    if not _git(cwd, "rev-parse", "--is-inside-work-tree").strip():
        return files_since(cwd, since)
    if linked_worktree(cwd):
        return diff_of(cwd)
    commits = local_commits(cwd, since)
    base = (_git(cwd, "rev-parse", commits[-1] + "^").strip() if commits else "") or _git(cwd, "rev-parse", "HEAD").strip()
    if not base:
        return {}
    root = pathlib.Path(_git(cwd, "rev-parse", "--show-toplevel").strip() or cwd)
    committed = {p for c in commits for p in _git(cwd, "diff-tree", "--no-commit-id", "--name-only", "-r", c).splitlines() if p}

    def fresh(p: str) -> bool:
        try:
            return (root / p).stat().st_mtime >= since
        except OSError:
            return True                         # deleted since: part of the change
    skip = tuple(d.lower() for d in other_worktree_dirs(cwd))
    changed = [p for p in _git(cwd, "diff", "--name-only", base).splitlines() if p and (p in committed or fresh(p))]
    new = [p for p in _git(cwd, "ls-files", "--others", "--exclude-standard", "--full-name", ":/").splitlines()
           if p.strip() and not p.endswith("/") and not p.replace("\\", "/").lower().startswith(skip) and fresh(p)]
    only = [p for p in dict.fromkeys(changed + new) if p]
    if not only:
        return {"files": 0, "lines": 0, "paths": [], "per_file": {}, "added": "", "added_by": {}, "sig": "", "head": base}
    return diff_of(cwd, base, only)


def merge(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """One measured change from several (a worktree and the pull requests the thread names): a file in more than one
    counts once, with its largest change. Each part stays in "parts", for what changed since (delta_of)."""
    parts = [p for p in parts if p and p.get("files")]
    if not parts:
        return {}
    if len(parts) == 1:
        return {**parts[0], "parts": parts}
    per: dict[str, int] = {}
    by: dict[str, str] = {}
    for p in parts:
        paths = list(p.get("paths") or [])
        even = int(p.get("lines") or 0) // max(1, len(paths))           # only paths known: its lines spread evenly
        for f, n in (p.get("per_file") or {p2: even for p2 in paths}).items():
            per[f] = max(per.get(f, 0), int(n))
        for f, text in (p.get("added_by") or {}).items():
            by[f] = text if f not in by else by[f] + "\n" + text
    sig = hashlib.sha256("\0".join(str(p.get("sig") or "") for p in parts).encode()).hexdigest()
    prs = [str(p["pr"]) for p in parts if p.get("pr")]
    cis = [str(p.get("ci") or "") for p in parts if p.get("pr")]
    ci = next((state for state in ("red", "pending", "unknown") if state in cis),
              "green" if cis and all(c == "green" for c in cis) else "")
    return {"ci": ci, "files": len(per), "lines": sum(per.values()), "paths": list(per), "per_file": per, "added_by": by,
            "added": "\n".join(by.values())[:DIFF_TEXT_MAX], "sig": "m:" + sig, "where": ", ".join(str(p.get("where") or "") for p in parts),
            "pr": prs[0] if prs else "", "src": [s for p in parts for s in p.get("src") or []], "parts": parts}


def work_of(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """The thread's whole work: the worktree it names against the merge-base (committed, uncommitted and new files),
    together with the pull requests its latest answer names (also once merged); else what it changed in its folder
    since it started. {} or files 0 when nothing can be measured. Not under the lock: it runs git and gh."""
    cwd = str(t.get("cwd") or "")
    if not cwd:
        return {}
    texts, answers = thread_texts(tid)
    # Resolve recorded provenance against Git's own list before considering prose.
    path = str(t.get("worktree") or t.get("worktreePath") or "").replace("\\", "/").rstrip("/")
    branch = str(t.get("branch") or "").removeprefix("refs/heads/")
    trees = worktrees(cwd)
    wt = next((w for w in trees if path and w[0] == path), None)
    if not wt and branch:
        wt = next((w for w in trees if w[1] == branch), None)
    if not wt and not (path or branch):
        owned = ownbranches.of(tid)
        matches = [w for w in trees if w[1] in owned]
        wt = matches[0] if len(matches) == 1 else named_worktree(cwd, texts, trees)
    parts = []
    if wt:
        d = diff_of(wt[0])
        if d and d.get("files"):
            parts.append({**d, "where": wt[0], "src": [{"kind": "wt", "where": wt[0], "head": d.get("head", "")}]})
    from .... import pr_scope
    scope = pr_scope.of(tid, t)
    promotion_repos = pr_scope.promotion_repositories(tid)
    promotion_repo = next(iter(promotion_repos)) if len(promotion_repos) == 1 else "" if promotion_repos else None
    bound_pr = t.get("pr")
    bound_context: list[str] = []
    if isinstance(bound_pr, dict) and bound_pr.get("verified") is True:
        bnum = bound_pr.get("number") or bound_pr.get("pr")
        brepo = str(bound_pr.get("repo") or "").strip().lower()
        if brepo and isinstance(bnum, int) and bnum > 0:
            bound_context.append(f"{brepo}#{bnum}")
    pr_refs = [ref for ref in latest_pr_refs(answers, verified=bound_context, task_repo=promotion_repo)
               if not scope.is_reference(*ref)]
    if isinstance(bound_pr, dict) and bound_pr.get("verified") is True:
        bnum = bound_pr.get("number") or bound_pr.get("pr")
        brepo = str(bound_pr.get("repo") or "").strip().lower()
        if isinstance(bnum, int) and bnum > 0 and not scope.is_reference(brepo, str(bnum)):
            from .... import policy as _policy
            default_repo = _policy.repo_identity(cwd) if any(not repo for repo, _ in pr_refs) else ""
            if not any(n == str(bnum) and (repo.lower() or default_repo) == brepo for repo, n in pr_refs):
                pr_refs.append((brepo, str(bnum)))
    for repo, n in pr_refs:
        if not repo and promotion_repos:
            continue
        d = pr_diff(cwd, n, repo=repo) if repo else pr_diff(cwd, n)
        if d.get("files"):
            parts.append(d)
    if parts:
        return merge(parts)
    if wt:
        return {}
    d = own_folder_diff(cwd, store.ts(t.get("created")) if t.get("created") else 0)
    if d and "src" not in d:
        d["src"] = [{"kind": "wt", "where": cwd, "head": d.get("head", "")}]
    return {**d, "where": cwd} if d else {}


def code_size(d: dict[str, Any]) -> tuple[int, int]:
    """(code files, changed code lines) of a measured change: documentation, tests and data don't count."""
    per = d.get("per_file") or {p: 0 for p in d.get("paths") or []}
    code = {p: n for p, n in per.items() if is_code(p)}
    if not d.get("per_file") and code:               # only paths known: the total lines stand for the code
        return len(code), int(d.get("lines") or 0)
    return len(code), sum(code.values())


def size_of_text(text: str) -> str:
    """Without a measurable diff: the files the report names."""
    n = len(set(FILE_REF.findall(text or "")))
    return "large" if n > LARGE_DIFF[0] else "small" if n <= SMALL_DIFF[0] else "medium"


def size_of(files: int, lines: int) -> str:
    if files > LARGE_DIFF[0] or lines > LARGE_DIFF[1]:
        return "large"
    if files <= SMALL_DIFF[0] and lines <= SMALL_DIFF[1]:
        return "small"
    return "medium"


def size_of_diff(d: dict[str, Any]) -> str:
    return size_of(*code_size(d)) if d else ""


def last_work(tid: str) -> dict[str, Any] | None:
    """The thread's latest finished run of its own (not a review). Takes the lock (re-entrant) for the read."""
    with store.lock:
        return next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("state") == "answered"
                     and not m.get("review") and m.get("answer")), None)


def checks_of(report: str, ci: str = "") -> tuple[bool, re.Match[str] | None, bool]:
    """(green, what says they are not, unknown) of a report, and of the pull requests' own checks when known: green
    checks there count even when the report doesn't mention them; red ones always count."""
    if ci == "red":
        return False, re.search(r"(?s).+", "the pull request's checks are red"), False
    if ci in ("pending", "unknown"):
        return False, None, True
    m = NOT_GREEN.search(report or "") or INCOMPLETE.search(report or "")
    unknown = not m and not POSITIVE.search(report or "") and ci != "green"
    return (not m and not unknown), m, unknown


def first_review(code_files: int, code_lines: int, green: bool, risky: bool, measured: bool, size: str) -> str:
    """Why a first quality review is due ('' when none is): small, green, riskless work needs none."""
    if measured:
        if not code_files:
            return ""
        if code_files <= SMALL_DIFF[0] and code_lines <= SMALL_DIFF[1] and green and not risky:
            return ""
        return "not small" if size != "small" else "checks not green" if not green else "a risk category"
    if not code_files:
        return ""                          # a report without code (and nothing measurable): nothing to review
    if size == "small" and green and not risky:
        return ""
    return f"size {size}" if size != "small" else "checks not green" if not green else "a risk category"


def assess(tid: str, t: dict[str, Any], diff: dict[str, Any] | None = None) -> dict[str, Any]:
    """The quick assessment: size, checks, risk categories, and the reviews due on first sight [(kind, "deep")]."""
    if diff is None:
        diff = work_of(tid, t)
    work = last_work(tid)
    report = (work or {}).get("answer") or ""
    if not diff.get("files"):
        from .... import pr_scope
        report = pr_scope.of(tid, t).delivery_text(report)
    return {**judge(diff, report, str(t.get("size") or "")), "work": (work or {}).get("id", "")}


def judge(diff: dict[str, Any], report: str, size_word: str = "") -> dict[str, Any]:
    """assess() without the thread: a measured change (or {}), the agent's latest report and the orchestrator's size
    word. Pure: the history replay (tests/review_gate_on_history.py) uses it too."""
    measured = bool(diff and diff.get("files"))
    hint = SIZE_WORDS.get(size_word.strip().lower(), "")
    green, m, _unknown = checks_of(report, str((diff or {}).get("ci") or ""))
    if measured:
        cf, cl = code_size(diff)
        size, found = size_of(cf, cl), risks(diff)
    else:
        # nothing measurable (no repository, or its work merged and the pull request not found): the code files the
        # report names, and the orchestrator's size word only now
        named = sorted({p for p in FILE_REF.findall(report) if is_code(p)})
        cf, cl = len(named), 0
        size = (hint or size_of_text(" ".join(named))) if named else "small"
        found = risks({"paths": named})
    ui_files = visual_review.touches_ui(diff.get("paths") or []) if measured else []
    first = "UI changes" if ui_files else first_review(cf, cl, green, bool(found), measured, size)
    reviews = ([("quality", "deep")] if first else []) + ([("security", "deep")] if found else [])
    why = (f"size {size}"
           + (f", {cf} code files / {cl} code lines of {diff['files']} files / {diff['lines']} lines"
              + (f" in {diff['where']}" if diff.get("where") else "") if measured
              else f", no measurable diff: {cf} code files named in the report"
              + (f" (the orchestrator said {size_word})" if hint and cf else ""))
           + (", checks green" if green else f", checks not green (\"{m.group(0)}\")" if m
              else ", checks unknown (no positive result)")
           + (", risk: " + "; ".join(f"{r} (\"{e}\")" for r, e in found) if found else ", no risk category")
           + (", UI changes" if ui_files else "")
           + ("" if first else ", no quality review needed" if (cf or not measured) else ", no code changed"))
    return {"size": size, "hint": hint, "files": diff.get("files", 0) if measured else 0,
            "lines": diff.get("lines", 0) if measured else 0, "code_files": cf, "code_lines": cl, "green": green,
            "red": bool(m), "checks_pending": bool(INCOMPLETE.search(report or "")), "sensitive": bool(found), "risks": [r for r, _ in found], "reviews": reviews, "why": why,
            "sig": diff.get("sig", "") if measured else "",
            "where": diff.get("where", "") if measured else "", "measure": diff if measured else {}}


# ---- what a review saw, and what changed since ----

def seen_of(work: str, d: dict[str, Any]) -> dict[str, Any]:
    """The snapshot a review is judged against: the run, the fingerprint, and where and at which commit each part of
    the work was (src)."""
    out: dict[str, Any] = {"work": work, "sig": str(d.get("sig") or "") if d.get("files") else ""}
    for k in ("where", "pr", "head", "repo"):
        if d.get(k):
            out[k] = str(d[k])
    out["uiFiles"] = visual_review.touches_ui(d.get("paths") or [])
    if d.get("src"):
        out["src"] = [dict(s) for s in d["src"]]
    return out


def compare_prs(repo: str, a: str, b: str) -> dict[str, Any]:
    """The change between two commits of a GitHub repository (gh api compare): {} when gh can't tell."""
    if not (repo and a and b):
        return {}
    from .... import ghcalls                            # two commits compare the same for good: kept
    j = ghcalls.json_call("review", ["api", f"repos/{repo}/compare/{a}...{b}"], timeout=60,
                          final=lambda x: isinstance(x, dict) and len(a) == len(b) == 40)
    if not isinstance(j, dict):
        return {}
    per, by, text = {}, {}, []
    for f in j.get("files") or []:
        p = str(f.get("filename") or "")
        per[p] = int(f.get("additions") or 0) + int(f.get("deletions") or 0)
        patch = str(f.get("patch") or "")
        by[p] = "\n".join(x[1:] for x in patch.splitlines() if x.startswith("+") and not x.startswith("+++"))
        text.append(f"--- {p}\n{patch}")
    return {"files": len(per), "lines": sum(per.values()), "paths": list(per), "per_file": per, "added_by": by,
            "text": "\n".join(text)}


def worktree_since(where: str, old: str, new: str = "") -> dict[str, Any]:
    """A worktree now (committed, uncommitted and new files) against the commit a review saw."""
    if not os.path.isdir(where):
        return {}
    d = diff_of(where, old)
    return {**d, "text": _git(where, "diff", old)} if d else {}


def _whole(p: dict[str, Any]) -> dict[str, Any]:
    return {**p, "text": "\n\n".join(f"--- {f}\n{x}" for f, x in (p.get("added_by") or {}).items())}


def _src_key(s: dict[str, Any]) -> tuple[Any, ...]:
    if s.get("kind") == "pr":
        return ("pr", str(s.get("repo") or "").lower(), str(s.get("pr") or ""))
    return (s.get("kind"), s.get("pr") or s.get("where"))


def delta_of(seen: dict[str, Any], cur: dict[str, Any], compare=compare_prs, since=worktree_since) -> dict[str, Any] | None:
    """What changed since a review's snapshot, part by part: a pull request the review did not see counts whole, one
    with new commits by what they changed, a worktree by its difference from the commit the review saw. {files,
    lines, paths, per_file, text}, or None when it can't be told (then the caller reviews in full). Not under the
    lock: it runs git and gh."""
    if not cur or not cur.get("files"):
        return None
    if seen.get("sig") and cur.get("sig") == seen.get("sig"):
        return {"files": 0, "lines": 0, "paths": [], "per_file": {}, "text": ""}
    old_src = seen.get("src")
    if old_src is None and seen.get("pr"):        # a snapshot from before parts were kept: one pull request
        old_src = [{"kind": "pr", "pr": seen["pr"], "repo": seen.get("repo", ""), "head": seen.get("head", "")}]
    if not old_src:
        return None
    old = {_src_key(s): s for s in old_src}
    parts, texts = [], []
    for p in cur.get("parts") or [cur]:
        for s in p.get("src") or []:
            before = old.get(_src_key(s))
            if before is None and s.get("kind") == "pr":
                if s.get("repo"):
                    before = old.get(("pr", "", str(s.get("pr") or "")))
                else:
                    matches = [v for v in old_src if v.get("kind") == "pr" and str(v.get("pr") or "") == str(s.get("pr") or "")]
                    if len(matches) == 1:
                        before = matches[0]
            if s.get("kind") == "pr" and before and before.get("head") == s.get("head"):
                continue
            if before is None:
                d = _whole(p)                     # new since the review: all of it is the change
            elif s.get("kind") == "pr":
                d = compare(str(s.get("repo") or before.get("repo") or ""), str(before.get("head") or ""), str(s.get("head") or ""))
            elif s.get("kind") == "wt" and before.get("head"):
                d = since(str(s.get("where") or ""), str(before["head"]), str(s.get("head") or ""))
            else:
                d = {}
            if not d:
                return None
            parts.append(d)
            texts.append(str(d.get("text") or ""))
    if not parts:
        return {"files": 0, "lines": 0, "paths": [], "per_file": {}, "text": ""}
    m = merge(parts) if len(parts) > 1 else parts[0]
    return {**m, "text": "\n".join(texts)}


def outside(delta: dict[str, Any], seen_paths: list[str], must: str) -> list[str]:
    """Code files a fix touches that are neither in the work the review saw nor named in its findings."""
    named = set(FILE_REF.findall(must or ""))
    known = {p.replace("\\", "/") for p in seen_paths}
    return [p for p in delta.get("paths") or [] if is_code(p) and p not in known
            and pathlib.PurePosixPath(p).name not in {pathlib.PurePosixPath(n).name for n in named}]


def due(t: dict[str, Any], kind: str, a: dict[str, Any], delta=delta_of) -> dict[str, Any] | None:
    """Whether a review of this kind is due now: None, or {"mode": "full" | "recheck", "why": ..., "recheck": {...}}."""
    ok = (t.get("reviewOk") or {}).get(kind)
    fix = (t.get("reviewFix") or {}).get(kind)
    cur = a.get("measure") or {}
    if isinstance(fix, dict):
        seen = fix.get("seen") or {}
        dl = delta(seen, cur)
        if dl is None:
            return {"mode": "full", "why": f"a re-review of the {kind} findings: the fix can't be measured against what the review saw"}
        if dl["files"] and not any(is_code(p) for p in dl["paths"]) and dl["lines"] < TRIVIAL_FIX:
            return None                    # a small fix of tests or documentation only
        out = outside(dl, fix.get("paths") or [], str(fix.get("must") or ""))
        if dl["lines"] > FULL_RECHECK or out:
            why = (f"the fix is {dl['lines']} lines" if dl["lines"] > FULL_RECHECK
                   else f"the fix touches code outside the finding ({', '.join(out[:3])})")
            return {"mode": "full", "why": f"a full {kind} re-review: {why}"}
        text = str(dl.get("text") or "")
        return {"mode": "recheck", "why": f"a re-check of the {kind} must-fix items ({dl['files']} files / {dl['lines']} lines changed since)",
                "recheck": {"must": str(fix.get("must") or ""), "lines": dl["lines"], "files": dl["paths"][:30],
                            "diff": text[:RECHECK_DIFF_MAX], "cut": len(text) > RECHECK_DIFF_MAX,
                            "since": str(seen.get("head") or ""), "where": str(cur.get("where") or seen.get("where") or "")}}
    if isinstance(ok, dict):
        if kind == "security":
            return None                    # once per thread
        if store.ts(t.get("findingsAt")) >= store.ts(ok.get("at")) and t.get("findingsAt"):
            return None                    # work after findings (should-fix items too): no new gated review
        dl = delta(ok, cur)
        if dl is None:
            grown = a.get("code_lines", 0) - int(ok.get("code_lines") or 0)
            big = grown > FULL_RECHECK
        else:
            files = [p for p in dl["paths"] if is_code(p)]
            big = sum((dl.get("per_file") or {}).get(p, 0) for p in files) > FULL_RECHECK if dl.get("per_file") else dl["lines"] > FULL_RECHECK
        return {"mode": "full", "why": "new work since the quality review passed"} if big else None
    if kind == "quality" and ("quality", "deep") in a["reviews"]:
        return {"mode": "full", "why": a["why"]}
    if kind == "security" and a["risks"]:
        return {"mode": "full", "why": a["why"]}
    return None


def starts(t: dict[str, Any]) -> int:
    """Gated reviews started for this thread, all kinds (older states counted per kind)."""
    if "gateStarts" in t:
        return int(t.get("gateStarts") or 0)
    return sum(int(v or 0) for v in (t.get("gateRounds") or {}).values())


def covered(tid: str, kind: str, a: dict[str, Any]) -> str:
    """Only reuse a completed pass for the same worktree and fingerprint. A running review can still fail."""
    where = str(a.get("where") or "")
    if not where or where.startswith("PR #") or not a.get("sig"):
        return ""
    with store.lock:
        for k, v in store.state["threads"].items():
            if k == tid or v.get("kind") in ("review", "probe"):
                continue
            ok = (v.get("reviewOk") or {}).get(kind) or {}
            if ok.get("where") == where and ok.get("sig") == a["sig"]:
                return k
    return ""


def pending_checks(a: dict[str, Any], assessment: bool = False) -> bool:
    """Whether work still needs green checks; a green report PR is no operational change."""
    ci = str(a["measure"].get("ci") or "")
    return not a["green"] and bool(a["code_files"] or (ci and (ci != "green" or not assessment))
                                 or (a["checks_pending"] and not assessment))


def gate(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """What stands before "accept as done": {"review": kind, "level": "deep", "why": ..., "recheck": {...}?} for the
    next review due, {"checks_required": instruction} when check evidence is missing, {"stop": why} when MAX_REVIEWS gated reviews already started, or {} when nothing does. Always
    with the assessment. Quality comes first; security only once quality passed or was not needed."""
    if tid == "ORCH" or t.get("kind") in ("review", "probe") or not setting_on():
        return {}
    a = assess(tid, t)
    # Merged work may have no remaining diff. An exhausted review still needs its decision; an empty assessment
    # must not silently complete it. Keep the revision from the raw measurement, even when judge has no code to size.
    exhausted = list(dict.fromkeys(key.partition(":")[0] for key in t.get("reviewEmpty") or {}
                                   if empty_count(t, key) >= EMPTY_MAX))
    if exhausted:
        seen = snapshot(tid, t)
        for kind in exhausted:
            if empty_pending(t, kind, seen):
                return {"stop": empty_reason(kind), "kind": kind, "emptySeen": seen, "assessment": a}
    for kind in KINDS:
        d = due(t, kind, a)
        if not d or accepted(t, kind, a["work"]):
            continue
        other = covered(tid, kind, a)
        if other:
            a["why"] += f", the {kind} review of this worktree is {other}'s"
            continue
        n = starts(t)
        if n >= MAX_REVIEWS:
            return {"stop": f"{n} independent reviews already ran for this thread, the most the board starts by itself",
                    "kind": kind, "assessment": a}
        return {"review": kind, "level": "deep", "why": d["why"], "mode": d["mode"],
                **({"recheck": d["recheck"]} if d.get("recheck") else {}), "assessment": a}
    # A pass (including one borrowed from another thread) is not evidence that checks finished.
    # A documented adverse assessment result is not a pending implementation
    # check. Measured code/CI and all reviews above keep their existing gates.
    from .... import assessments
    report = last_work(tid) or {}
    assessment = assessments.delivered(tid, str(report.get("answer") or ""), textrules.note_of(report))
    if pending_checks(a, assessment):
        return {"checks_required": "Checks have not been confirmed green. Run or wait for the checks, "
                                  "resolve failures and report the final results.", "assessment": a}
    return {"assessment": a}


def started(t: dict[str, Any], kind: str) -> None:
    """A gated review starts: counted against MAX_REVIEWS, all kinds together, never reset by a pass. Under the lock."""
    t["gateStarts"] = starts(t) + 1
    t.pop("gateRounds", None)


def refund(t: dict[str, Any], most: int = 5) -> None:
    """A gated review broke off without a verdict (its engine failed): it is not counted against MAX_REVIEWS. At most
    `most` per thread, so reviews that keep breaking off still end at the limit. Under the lock."""
    n = int(t.get("reviewsBroken") or 0)
    if n >= most or starts(t) <= 0:
        return
    t["reviewsBroken"] = n + 1
    t["gateStarts"] = starts(t) - 1


EMPTY_MAX = 3               # reviews of one kind for one head that may end without a verdict: the first and two retries


def empty_reason(kind: str) -> str:
    return f"{EMPTY_MAX} {kind} reviews of this work ended without a verdict"


def empty_pending(t: dict[str, Any], kind: str, seen: dict[str, Any]) -> bool:
    """Exhausted on this revision and not resolved by a real pass or an explicit limit decision."""
    ok = (t.get("reviewOk") or {}).get(kind) or {}
    current_pass = (isinstance(ok, dict) and bool(ok) and empty_key(kind, ok) == empty_key(kind, seen)
                    and (ok.get("sig") == seen["sig"] if seen.get("sig") else ok.get("work") == seen.get("work")))
    return (empty_count(t, empty_key(kind, seen)) >= EMPTY_MAX
            and not accepted(t, kind, str(seen.get("work") or ""))
            and not current_pass)


def empty_key(kind: str, seen: dict[str, Any] | None) -> str:
    """What the reviews of one thread are counted under when they end without a verdict: the kind and the commit (or
    snapshot) they looked at, so new work gets a fresh count."""
    seen = seen or {}
    return f"{kind}:{seen.get('recoveryHead') or seen.get('head') or seen.get('snapshot_digest') or seen.get('sig') or ''}"


def empty_count(t: dict[str, Any], key: str) -> int:
    return int((t.get("reviewEmpty") or {}).get(key) or 0)


def empty_exhausted(t: dict[str, Any], kind: str, head: str) -> bool:
    """The reviews of this kind for this commit already ended EMPTY_MAX times without a verdict: no more are started."""
    return empty_count(t, f"{kind}:{head}") >= EMPTY_MAX


def empty_verdict(t: dict[str, Any], key: str) -> int:
    """A review ended without a verdict: counted for its kind and commit. Returns the count. Under the lock."""
    box = t.setdefault("reviewEmpty", {})
    from .... import retries
    scope = "verdict:" + key
    box[key] = retries.count(t, scope, int(box.get(key) or 0)) + 1
    retries.record(t, scope, "empty-verdict", box[key], store.now() if box[key] < EMPTY_MAX else "")
    return box[key]


def passed(t: dict[str, Any], kind: str, work: str, sig: str = "") -> bool:
    """A review of this kind came back ok for this work or these changes."""
    ok = (t.get("reviewOk") or {}).get(kind)
    if not isinstance(ok, dict):
        return False
    return bool(work and ok.get("work") == work) or bool(sig and ok.get("sig") == sig)


def still_passed(tid: str, t: dict[str, Any]) -> set[str]:
    """The kinds of review that came back ok for the thread's changes as they are now (the same fingerprint): a run
    that changed nothing since is not offered that review again. Not under the lock: it measures the changes."""
    oks = {k: str(v.get("sig") or "") for k, v in (t.get("reviewOk") or {}).items() if isinstance(v, dict)}
    if not any(oks.values()):
        return set()
    sig = signature(tid, t)
    return {k for k, s in oks.items() if sig and s == sig}


def signature(tid: str, t: dict[str, Any]) -> str:
    """The thread's own changes right now, as one fingerprint ('' when nothing can be measured). Not under the lock."""
    d = work_of(tid, t)
    return str(d.get("sig") or "") if d.get("files") else ""


def snapshot_digest(d: dict[str, Any]) -> str:
    """Stable across ordering of PRs and paths. Local sig includes the raw diff and untracked bytes."""
    if d.get("parts"):
        value: Any = sorted(snapshot_digest(part) for part in d["parts"])
    else:
        value = [sorted(d.get("paths") or []), d.get("diffHash") or d.get("sig"),
                 d.get("diff") or d.get("added_by") or d.get("added") or ""]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def snapshot(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """What a review starting now looks at: the thread's latest work, its changes' fingerprint, where they are (worktree
    or pull request, at which commit) and which files. Not under the lock (it runs git and gh)."""
    work = last_work(tid)
    d = work_of(tid, t)
    seen: dict[str, Any] = seen_of((work or {}).get("id", ""), d)
    seen["snapshot_digest"] = snapshot_digest(d)
    waiting = []
    for part in d.get("parts") or [d]:
        repo = part.get("repo") or t.get("repo")
        if repo and part.get("pr") and part.get("ci") != "green":
            waiting.append(f"{repo}#{part['pr']}")
    if waiting:
        seen["waitForGreen"] = waiting
    if d.get("files"):
        seen["paths"] = list(d.get("paths") or [])[:200]
        seen["code_lines"] = code_size(d)[1]
    return seen


def record(tid: str, t: dict[str, Any], kind: str, verdict: str, must: str, seen: dict[str, Any] | None = None) -> bool:
    """A review's verdict came back: ok (or concerns with nothing to fix) counts for what the reviewer saw (seen: the
    snapshot taken when it started), never for work the thread did while it ran; without a snapshot it counts for
    nothing. Must-fix items are kept with that snapshot: the next review of this kind re-checks them against the fix.
    The other kind's pass stays. Returns whether it passed. Under the lock."""
    ok = verdict.strip().lower() in {"approve", "ok", "concerns"} and (textrules.is_none(must) or not must.strip())
    if not (seen and (seen.get("work") or seen.get("sig"))):
        return ok
    if ok:
        t.setdefault("reviewOk", {})[kind] = {**{k: v for k, v in seen.items() if k != "paths"}, "verdict": verdict, "at": store.now()}
        (t.get("reviewFix") or {}).pop(kind, None)
    else:
        (t.get("reviewOk") or {}).pop(kind, None)
        t.setdefault("reviewFix", {})[kind] = {"must": textrules.short(must, 2000), "seen": {k: v for k, v in seen.items() if k != "paths"},
                                               "paths": list(seen.get("paths") or []), "at": store.now()}
    return ok


def findings_sent(t: dict[str, Any]) -> None:
    """Findings (must-fix or should-fix) went to the thread: what it does next is a follow-up, never new work that a
    passed review must look at again. Under the lock."""
    t["findingsAt"] = store.now()


# The review limit (MAX_REVIEWS gated reviews started): the board stops and the orchestrator says how to go on. Its
# decision, by POST /api/threads/review-limit or by its message after which the thread reports the goal reached with
# nothing left, clears the stop; it is logged in the thread's history.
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
    """The kinds of review the limit holds back (none accepted yet), the one the board stopped on first; [] when the
    thread is not at its limit."""
    lim = (t.get("reviewLimit") or {}).get("kind")
    if starts(t) < MAX_REVIEWS and not lim:
        return []
    kinds = [k for k in KINDS if not accepted(t, k)]
    return list(dict.fromkeys([*([lim] if lim and not accepted(t, lim) else []), *kinds]))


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
    """Accept the work as it is for every review kind the limit holds back: the gate lets "complete" through. Logged.
    Under the lock (re-entrant)."""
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
    (error, ''). accept: the thread completes as it is ("accept as done" for the user); fix: one more gated review,
    and the thread is sent to fix the must-fix items (text, else the last review's items); change: the task changes
    to text, with a fresh count of reviews. Clears the stop and the hand-over. Under the lock."""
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
    from .... import delivery
    if choice == "accept" and delivery.pending(tid):
        return "user message pending", ""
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
    message = text
    t["gateStarts"] = MAX_REVIEWS - 1 if choice == "fix" else 0     # fix: one more review; a new task: a fresh count
    t.pop("gateRounds", None)
    for k in kinds:
        (t.get("gateAccepted") or {}).pop(k, None)
    if choice == "change":
        t.pop("reviewFix", None)
    if choice == "fix" and not message:
        items = "; ".join(f"{k}: {m}" for k in kinds if (m := last_must_fix(tid, k)))
        message = ("Fix the must-fix items of the last independent review" + (f" ({items})" if items else "")
                   + ". Test the fix, then report again. The board runs one more review before accept as done.")
    t.pop("reviewLimit", None)
    t["complete"] = False
    store.log_decision({"thread": tid, "decision": "review-limit", "choice": choice, "kinds": kinds, "source": by,
                        "reason": textrules.short(reason, 300), "message": textrules.short(message, 300)})
    return "", message
