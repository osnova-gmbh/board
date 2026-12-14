"""Before "accept as done": does this thread need an independent review, which one, and what does the reviewer look at?

Reviews run where they pay off (the user, 13 Dec, after the night of 12 Dec: 94 reviews, 63 of them found nothing):
- what changed decides, measured on the thread's own work: its worktree against the merge-base, else the pull request
  its latest answer names, else what it changed in its folder since it started. The orchestrator's size word counts
  only when nothing can be measured;
- the first review: none for documentation, tests or data alone, none for a report without code, none for small work
  (at most 3 code files and 150 changed code lines, checks green, no risk category). Anything else gets one thorough
  quality review (the large model, high effort). There is no light level any more: light reviews found nothing;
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
import os
import pathlib
import re
import subprocess
from typing import Any

from .. import config


from . import status


from .. import store, textrules
from .. import actors

SIZES = ("small", "medium", "large")
# the orchestrator's "hierarchical" is large work split further: reviewed as large
SIZE_WORDS = {"small": "small", "medium": "medium", "large": "large", "hierarchical": "large"}
# code files / changed code lines: at most the first pair is small, more than the second pair is large
SMALL_DIFF = (3, 150)
LARGE_DIFF = (15, 800)
MAX_REVIEWS = 3             # gated reviews per thread, all kinds, counted on starts: then the orchestrator decides
MAX_ROUNDS = MAX_REVIEWS    # the older name
FULL_RECHECK = 150          # a fix larger than this (changed lines) gets a full re-review, not a re-check
TRIVIAL_FIX = 20            # a fix of tests or documentation only, under this many lines: no re-review
KINDS = ("quality", "security")
RECHECK_DIFF_MAX = 30_000   # of a fix's diff, this much goes to the reviewer (it can read the rest with git)
DIFF_TEXT_MAX = 400_000     # diff text read for risk categories
UNTRACKED_MAX = 1_000_000   # of each file not yet in git: read at most this much
UNTRACKED_FILES_MAX = 50    # files not yet in git counted as the thread's work, at most
UNTRACKED_TOTAL = 4_000_000  # of all those files together: read at most this much
PRS_MAX = 6                 # pull requests of the latest answer measured together, at most
PR_REF = re.compile(r"(?i)(?:\bPR\s*#|\bpull request\s*#|/pull/)(\d+)")
FILE_REF = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.(?:py|ts|tsx|js|jsx|mjs|css|html|md|json|toml|ya?ml|ps1|sh|sql|go|rs|java|cs|rb|php)\b")

# Each engine's review model and effort. "" model: the engine's (or the thread's) own default. board-settings.json
# "review_tiers" overrides it, e.g. {"codex": {"deep": {"model": "gpt-6-luna", "effort": "high"}}}. Codex and Pi take
# the thread's or the setting's model (config.codex_model / config.pi_model). One level: "deep"; an older "light"
# (a setting, a queued message) runs as deep.
TIERS: dict[str, dict[str, dict[str, str]]] = {
    "claude": {"deep": {"model": "opus", "effort": "high"}},
    "codex":  {"deep": {"model": "", "effort": "high"}},
    "pi":     {"deep": {"model": "", "effort": "high"}},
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
# and changed lines of code files that look like code (an identifier with an underscore, a call, a command line), not
# comments. Bare words ("session", "delete" in prose, "token", "cookie", "port =", "subprocess", "Escape") triggered 28
# of 39 security reviews on 12 Dec and are not on this list. (id, what it is, path pattern, code pattern)
RISKS: list[tuple[str, str, str, str]] = [
    ("authority", "who may send, grant, discard or release: the rules that decide what an agent or a message may do",
     r"(^|/)[^/]*(polic(y|ies)|permissions?|perm_|grants?|authori[sz]\w*|useronly|user_only|authority|approvals?|acl|rbac|"
     r"roles?|reviewgate|\w*_gate|guard)[^/]*\.\w+$|(^|/)(reviews|decisions)\.py$",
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
     r"session_?token|ssh_?key|authenticat|csrf|jwt|log_?in|sign_?in|set_?cookie)\w*\s*[(=\[:]|set-cookie|\bjwt\.(en|de)code\(|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|"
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
     r"reset\s+--hard|branch\s+-D\b|\bclean\s+-[a-z]*f|worktree\s+(remove|prune)|\bgc\s+--prune|\bdocker\s+(rm|volume\s+rm|system\s+prune)|"
     # the word "delete" and its kin, as code: a call or a name being called, never the word in a sentence
     r"\b(os\.(remove|unlink)|shutil\.rmtree)\(|\.unlink\w*\(|\bunlink\w*\(|\bfs\.(rm|rmdir)(Sync)?\(|\.rm(Sync)?\(|"
     r"\.delete(_\w+)?\(|\bdelete_\w+\(|\b\w+_delete\("),
    # the security words the user keeps (13 Dec): session, token, cookie, login, csrf, jwt, authenticate. As code only:
    # a name used in code (called, indexed, assigned, an attribute), never the word in prose, a comment, a document or
    # a test
    ("auth-session", "sign-in, sessions, tokens and cookies: who the board or an app takes a caller to be",
     r"(^|/)[^/]*(session|token|cookie|login|sign_?in|csrf|jwt|authenticat)[^/]*\.\w+$",
     r"\b\w*(session|token|cookie|log_?in|sign_?in|csrf|jwt|authenticat)\w*(?:\s*[(\[]|\s*=(?!=)|\.(?=[a-z_]))"),
    ("privileges", "running with more rights: sudo, chmod, chown, setuid, an elevated process",
     r"$^",
     r"\bsudo\s+\w|[\"']sudo[\"']|\bchmod\s+[-+0-7ugoa]|\bos\.chmod\(|\bchown\b|\bsetuid\(|-Verb\s+RunAs|\bicacls\b"),
    ("injection-upload", "text injected into a query, a command or a prompt, and files uploaded from outside",
     r"(^|/)[^/]*(upload|inject)[^/]*\.\w+$",
     r"\b\w*(inject|upload)\w*(?:\s*[(\[]|\s*=(?!=)|\.(?=[a-z_]))|\bexecute\(\s*f[\"']|%s[\"']\s*%\s*\w"),
]
_RISK_RE = [(rid, what, re.compile(p, re.I), re.compile(c, re.I)) for rid, what, p, c in RISKS]
# literal secrets and bank numbers: matched in every file, not only in code (no word of prose looks like these)
LITERAL = {
    "secrets": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|"
                          r"\bsk-[A-Za-z0-9_-]{20,}|\bxox[bpas]-[A-Za-z0-9-]{10,}"),
    "confidential-data": re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}\b"),
}
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b", re.I)
EXAMPLE_MAIL = re.compile(r"(?i)@(?:[\w-]+\.)*(?:example\.(?:com|org|net)|example|invalid|test|localhost|local)\b|^(?:no-?reply|noreply)@")
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|--\s|<!--|\"\"\"|''')")


def risks(d: dict[str, Any]) -> list[tuple[str, str]]:
    """The risk categories a measured change touches: [(category, what matched)], at most one per category: by the
    paths of code files and their added or removed lines (never comment lines); tests and documents never count."""
    paths = [str(p).replace("\\", "/") for p in d.get("paths") or []]
    paths = list(dict.fromkeys([*paths, *(d.get("removed_by") or {})]))
    by = d.get("added_by")
    if by is None:                       # only the added text: it counts as code when the change has code
        by = {"": d.get("added") or ""} if any(is_code(p) for p in paths) else {}
    by = dict(by)
    for p, text in (d.get("removed_by") or {}).items():
        by[p] = by.get(p, "") + "\n" + str(text)
    code = "\n".join(ln for p, text in by.items() if is_code(p) for ln in str(text).splitlines() if not COMMENT.match(ln))
    out = []
    folder = str(d.get("where") or "").replace("\\", "/")
    code_paths = [p for p in paths if is_code(p)]
    data_paths = [p for p in paths if not is_doc_or_test(p)]          # data files too: they may hold customer data
    # what can't be prose: a key, a token or an IBAN in any file (a config, a fixture, a log, a document) counts
    every = "\n".join(str(text) for text in by.values())
    if d.get("added_by") is None:
        every += "\n" + str(d.get("added") or "")
    literal = {rid: (LITERAL[rid].search(every) if rid in LITERAL else None) for rid, *_ in RISKS}
    # a person's e-mail address in a data file (an export, a fixture of real rows) is personal data; not in code or
    # documents, where addresses are examples and contacts
    rows = "\n".join(str(text) for p, text in by.items() if p and not is_code(p) and not is_doc_or_test(p))
    mail = next((m for m in EMAIL.finditer(rows) if not EXAMPLE_MAIL.search(m.group(0))), None)
    literal["confidential-data"] = literal.get("confidential-data") or mail
    for rid, _, pre, cre in _RISK_RE:
        # paths of code only (a test or a document about a risk is none); for confidential data also data files and
        # the folder's own name: an invoice or customer folder holds such data
        where = [*data_paths, *([folder] if folder else [])] if rid == "confidential-data" else code_paths
        hit = next((p for p in where if pre.search(p)), None)
        m = None if hit else (cre.search(code) or literal.get(rid))
        if hit:
            out.append((rid, hit))
        elif m:
            seen = m.group(0).strip()
            # a secret is never copied into the log: its first characters say what it is
            secret = rid == "secrets" and bool(LITERAL["secrets"].fullmatch(seen))
            out.append((rid, seen[:8] + "…" if secret else seen[:60]))
    return out


# what in a report says the checks did not pass, or did not run
NOT_GREEN = re.compile(
    r"(?i)(\b[1-9]\d* (?:tests? )?(?:failed|failing)\b|\b[1-9]\d* tests? (?:errors?|errored)\b|\btests? (?:failed|fail|failing|are red)\b|"
    r"\bchecks? (?:failed|fail|failing|are red)\b|\bred\b(?: checks?| ci| build)|\bbuild (?:failed|fails|broke)|"
    r"\bnot (?:yet )?(?:tested|run|proven|verified)\b|\buntested\b|\bunproven\b|\bcould ?n[o']t (?:run|test))")


# a report that says something about tests or checks at all (passed, ran, green ...): else they count as unknown
CHECKS_MENTIONED = re.compile(r"(?i)\b(?:tests?|tested|testing|pytest|unittest|jest|vitest|checks?|ci|lint(?:er|ing)?|ruff|mypy|tsc|"
                              r"type ?check(?:s|ed)?|build(?:s)?|suite|passed|green)\b")


def setting_on() -> bool:
    """board-settings.json "review_gate": false switches the gate off (reviews stay buttons only)."""
    return config.setting("review_gate", True) is not False


def tier(engine: str, level: str = "deep", t: dict[str, Any] | None = None) -> dict[str, str]:
    """The model and effort a review runs with on this engine: every review is a deep one (an older "light" too). An
    engine without a named model takes the thread's (or the setting's) own: the large one the user runs work on."""
    base = dict(TIERS.get(engine, TIERS["claude"])["deep"])
    over = config.setting("review_tiers", {})
    named = isinstance(over, dict) and isinstance(over.get(engine), dict) and isinstance(over[engine].get("deep"), dict)
    if isinstance(over, dict) and isinstance(over.get(engine), dict):
        mine = over[engine].get("deep")
        if isinstance(mine, dict):
            base.update({k: str(v) for k, v in mine.items() if k in ("model", "effort") and isinstance(v, str)})
    if not base["model"]:
        if engine == "codex":
            if config.own_model(t, "codex"):
                base["model"] = config.codex_model(t)
            else:                                  # Claude reviews on Opus: Codex's counterpart of it
                base["model"], eff = config.codex_pick({"kind": "review"})
                if eff and not (named and "effort" in over[engine]["deep"]):
                    base["effort"] = eff
        elif engine == "pi":
            base["model"] = config.pi_model(t)
    return base


def _git(cwd: str, *args: str, timeout: int = 20) -> str:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def added_by_file(raw: str, *, removed: bool = False) -> dict[str, str]:
    """Added (or removed) lines of a unified diff, per new (or old) path, bounded by DIFF_TEXT_MAX."""
    out: dict[str, list[str]] = {}
    cur = None
    header, prefix = ("--- ", "-") if removed else ("+++ ", "+")
    for ln in raw[:DIFF_TEXT_MAX].splitlines():
        if ln.startswith("diff --git "):
            cur = None
        elif ln.startswith(header):
            p = ln[4:].strip()
            cur = None if p == "/dev/null" else p[2:] if p.startswith(("a/", "b/", "w/")) else p
            if cur is not None:
                out.setdefault(cur, [])
        elif ln.startswith(prefix) and cur is not None:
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
            "added_by": by, "removed_by": added_by_file(raw_added, removed=True),
            "sig": sig.hexdigest(), "head": _git(cwd, "rev-parse", "HEAD").strip(), "base": base}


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


EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
EDIT_WEIGHT = 5                 # a file the run changed in a worktree counts this many times a command run there


RUN_LOGS_MAX = 10               # the thread's newest run logs looked through for the worktree it worked in


def run_logs(tid: str, t: dict[str, Any]) -> list[pathlib.Path]:
    """The logs of the thread's runs, newest first (the one its row names first), at most RUN_LOGS_MAX."""
    try:
        logs = sorted(config.LOGS.glob(f"{tid}-*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        logs = []
    named = pathlib.Path(str(t.get("log") or "")) if t.get("log") else None
    if named is not None and named.is_file():
        logs = [named, *(f for f in logs if f.resolve() != named.resolve())]
    return logs[:RUN_LOGS_MAX]


def _tool_inputs(log: pathlib.Path) -> list[tuple[bool, str]]:
    """(changes a file, the call's input as text) for every tool call of a run's log: Claude's tool_use and the
    Codex shape's started items. Only what the agent did, never what it wrote in prose."""
    import json
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[tuple[bool, str]] = []
    for line in lines:
        if '"tool_use"' not in line and '"item.started"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            for c in (ev.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    out.append((c.get("name") in EDIT_TOOLS, json.dumps(c.get("input") or {})))
        elif ev.get("type") == "item.started" and isinstance(ev.get("item"), dict):
            it = ev["item"]
            out.append((it.get("type") == "file_change", json.dumps(it)))
    return out


def worked_worktree(cwd: str, logs: list[pathlib.Path]) -> tuple[str, str] | None:
    """The worktree the thread's latest work happened in, by its own tool calls: in the newest run that touched any
    worktree, the one whose path its edits and commands use most (a changed file counts EDIT_WEIGHT times). A run that
    only read or reported (no worktree at all) is passed over. None when no run touched one.
    14 Dec: a security review measured .worktrees/queue-card for a thread whose latest work was in .worktrees/ci-watch:
    the report named neither, and the thread's messages last named queue-card, only to say it stays unused."""
    trees = worktrees(cwd) if logs else []
    # each one's full path, or its last two parts (.worktrees/<name>) after a slash, never the start of a longer name
    pats = [(tree, re.compile(rf"(?:{re.escape(tree[0].lower().rstrip('/'))}|/{re.escape('/'.join(tree[0].lower().rstrip('/').split('/')[-2:]))})(?![\w.-])"))
            for tree in trees]
    for log in logs:
        calls = [(edit, text.replace("\\\\", "/").replace("\\", "/").lower()) for edit, text in _tool_inputs(log)]
        best, most = None, 0
        for tree, here in pats:
            n = sum((EDIT_WEIGHT if edit else 1) for edit, text in calls if here.search(text))
            if n > most:
                best, most = tree, n
        if best:
            return best
    return None


def named_worktree(cwd: str, texts: str) -> tuple[str, str] | None:
    """The worktree the thread names (its path, its .worktrees/<name> or its branch), the one named last."""
    low, best, at = texts.replace("\\", "/").lower(), None, -1
    for path, branch in worktrees(cwd):
        keys = [path.lower(), "/".join(path.lower().split("/")[-2:])] + ([branch.lower()] if len(branch) > 3 else [])
        pos = max((low.rfind(k) for k in keys if k), default=-1)
        if pos > at:
            best, at = (path, branch), pos
    return best


def latest_prs(answers: list[str]) -> list[str]:
    """The pull requests of the thread's latest answer that names any: the ones its DONE line names, else every one it
    names, in order, at most PRS_MAX. [] when no answer names one. No matching of branch names: that picked the wrong
    pull request (12 Dec: #170 for #195, #186 for #199)."""
    for ans in reversed(answers):
        done = re.search(r"(?im)^\W*DONE\W*:(.*)$", ans or "")
        in_done = (PR_REF.findall(done.group(1)) or re.findall(r"(?<![\w/])#(\d+)\b", done.group(1))) if done else []
        nums = in_done or PR_REF.findall(ans or "")
        if nums:
            return list(dict.fromkeys(nums))[:PRS_MAX]
    return []


def latest_pr(answers: list[str]) -> str:
    """The first pull request of the thread's latest answer that names one ('' when none)."""
    return next(iter(latest_prs(answers)), "")


def pr_diff(cwd: str, number: str) -> dict[str, Any]:
    """A pull request's changes as GitHub has them (open or merged): {} when gh can't tell."""
    from .. import ghcalls                            # counted with the board's other GitHub calls
    j = ghcalls.json_call("review", ["pr", "view", number, "--json",
                                     "files,additions,deletions,headRefName,headRefOid,state,url,statusCheckRollup"],
                          cwd=cwd, timeout=30)
    if not isinstance(j, dict):
        return {}
    raw = ghcalls.call("review", ["pr", "diff", number], cwd=cwd, timeout=60) or ""
    files = [f for f in j.get("files") or [] if isinstance(f, dict)]
    per = {str(f.get("path") or ""): int(f.get("additions") or 0) + int(f.get("deletions") or 0) for f in files}
    by = added_by_file(raw)
    repo = "/".join(str(j.get("url") or "").split("/")[3:5])
    head = str(j.get("headRefOid") or "")
    return {"files": len(per), "lines": int(j.get("additions") or 0) + int(j.get("deletions") or 0), "paths": list(per),
            "per_file": per, "added": "\n".join(by.values()), "added_by": by,
            "removed_by": added_by_file(raw, removed=True), "sig": "pr:" + head, "head": head,
            "branch": str(j.get("headRefName") or ""), "pr": str(number), "repo": repo, "where": f"PR #{number}",
            "ci": ci_of(j.get("statusCheckRollup")), "src": [{"kind": "pr", "pr": str(number), "repo": repo, "head": head}]}


def ci_of(rollup: Any) -> str:
    """A pull request's checks (gh's statusCheckRollup): "red" when one failed, "green" when all passed, else ""."""
    states = [str(c.get("conclusion") or c.get("state") or "").upper() for c in rollup or [] if isinstance(c, dict)]
    if any(x in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE") for x in states):
        return "red"
    if states and all(x in ("SUCCESS", "NEUTRAL", "SKIPPED") for x in states):
        return "green"
    return ""


def linked_worktree(cwd: str) -> bool:
    """cwd is a worktree of its own (git worktree add), not a repository's main folder that threads share."""
    # both from git in the same absolute form: a path joined here could differ from git's by a short (8.3) name
    out = _git(cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").split("\n")
    if len(out) < 2 or not out[0].strip() or not out[1].strip():
        return False
    git_dir, common = out[0].strip(), out[1].strip()
    try:
        # the same folder, however it is written: a Windows short (8.3) name such as C:\Users\RUNNER~1, case, slashes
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
    ci = "red" if "red" in cis else "green" if cis and all(c == "green" for c in cis) else ""
    return {"ci": ci, "files": len(per), "lines": sum(per.values()), "paths": list(per), "per_file": per, "added_by": by,
            "removed_by": {f: "\n".join(str(p.get("removed_by", {}).get(f, "")) for p in parts)
                           for p in parts for f in p.get("removed_by", {})},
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
    # where the latest run really worked, by its own tool calls; only without that, the worktree the thread's words
    # name last (words also name worktrees to leave alone)
    wt = worked_worktree(cwd, run_logs(tid, t)) or named_worktree(cwd, texts)
    parts = []
    if wt:
        d = diff_of(wt[0])
        if d and d.get("files"):
            parts.append({**d, "where": wt[0], "src": [{"kind": "wt", "where": wt[0], "head": d.get("head", "")}]})
    for n in latest_prs(answers):
        d = pr_diff(cwd, n)
        if d.get("files"):
            parts.append(d)
    if parts:
        return merge(parts)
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
    m = NOT_GREEN.search(report or "")
    unknown = not m and not CHECKS_MENTIONED.search(report or "") and ci != "green"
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
    # code it names but nothing measurable (gh or git could not tell): fails closed, unless the orchestrator's size
    # word, which counts only now, says small
    if size == "small" and green and not risky:
        return ""
    return f"size {size}" if size != "small" else "checks not green" if not green else "a risk category"


def assess(tid: str, t: dict[str, Any], diff: dict[str, Any] | None = None) -> dict[str, Any]:
    """The quick assessment: size, checks, risk categories, and the reviews due on first sight [(kind, "deep")]."""
    if diff is None:
        diff = work_of(tid, t)
    work = last_work(tid)
    return {**judge(diff, (work or {}).get("answer") or "", str(t.get("size") or "")), "work": (work or {}).get("id", "")}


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
        size = (hint or "unmeasured") if named else "small"
        found = risks({"paths": named})
    first = first_review(cf, cl, green, bool(found), measured, size)
    reviews = ([("quality", "deep")] if first else []) + ([("security", "deep")] if found else [])
    why = (f"size {size}"
           + (f", {cf} code files / {cl} code lines of {diff['files']} files / {diff['lines']} lines"
              + (f" in {diff['where']}" if diff.get("where") else "") if measured
              else f", no measurable diff: {cf} code files named in the report"
              + (f" (the orchestrator said {size_word})" if hint and cf else ""))
           + (", checks green" if green else f", checks not green (\"{m.group(0)}\")" if m
              else ", checks unknown (the report doesn't mention tests or checks)")
           + (", risk: " + "; ".join(f"{r} (\"{e}\")" for r, e in found) if found else ", no risk category")
           + ("" if first else ", no quality review needed" if (cf or not measured) else ", no code changed"))
    return {"size": size, "hint": hint, "files": diff.get("files", 0) if measured else 0,
            "lines": diff.get("lines", 0) if measured else 0, "code_files": cf, "code_lines": cl, "green": green,
            "red": bool(m), "sensitive": bool(found), "risks": [r for r, _ in found], "reviews": reviews, "why": why,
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
    if d.get("src"):
        out["src"] = [dict(s) for s in d["src"]]
    return out


def compare_prs(repo: str, a: str, b: str) -> dict[str, Any]:
    """The change between two commits of a GitHub repository (gh api compare): {} when gh can't tell."""
    if not (repo and a and b):
        return {}
    from .. import ghcalls                            # two commits compare the same for good: kept
    j = ghcalls.json_call("review", ["api", f"repos/{repo}/compare/{a}...{b}"], timeout=60,
                          final=lambda x: isinstance(x, dict) and len(a) == len(b) == 40)
    if not isinstance(j, dict):
        return {}
    per, by, removed, text = {}, {}, {}, []
    for f in j.get("files") or []:
        p = str(f.get("filename") or "")
        per[p] = int(f.get("additions") or 0) + int(f.get("deletions") or 0)
        patch = str(f.get("patch") or "")
        by[p] = "\n".join(x[1:] for x in patch.splitlines() if x.startswith("+") and not x.startswith("+++"))
        removed[str(f.get("previous_filename") or p)] = "\n".join(
            x[1:] for x in patch.splitlines() if x.startswith("-") and not x.startswith("---"))
        text.append(f"--- {p}\n{patch}")
    return {"files": len(per), "lines": sum(per.values()), "paths": list(per), "per_file": per, "added_by": by,
            "removed_by": removed,
            "text": "\n".join(text)}


def worktree_since(where: str, old: str, new: str = "") -> dict[str, Any]:
    """A worktree now (committed, uncommitted and new files) against the commit a review saw."""
    if not os.path.isdir(where):
        return {}
    d = diff_of(where, old)
    return {**d, "text": _git(where, "diff", old)} if d else {}


def _whole(p: dict[str, Any]) -> dict[str, Any]:
    return {**p, "text": "\n\n".join(f"--- {f}\n{x}" for f, x in (p.get("added_by") or {}).items())}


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
    old = {(s.get("kind"), s.get("pr") or s.get("where")): s for s in old_src}
    parts, texts = [], []
    for p in cur.get("parts") or [cur]:
        for s in p.get("src") or []:
            before = old.get((s.get("kind"), s.get("pr") or s.get("where")))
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
            # once per thread, unless the work since brought a risk category that review never saw
            new = sorted(set(a.get("risks") or []) - set(ok.get("risks") or [])) if "risks" in ok else []
            return {"mode": "full", "why": f"a risk category the security review did not see: {', '.join(new)}"} if new else None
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


def covered(tid: str, kind: str, a: dict[str, Any], *, pending: bool = False) -> str:
    """Another thread on the same worktree has a passed review (or a pending review when requested) for this signature: the
    thread it belongs to, else ''. Two threads on one worktree are not both reviewed."""
    where = str(a.get("where") or "")
    if not where or where.startswith("PR #") or not a.get("sig"):
        return ""
    with store.lock:
        for k, v in store.state["threads"].items() if not pending else []:
            if k == tid or v.get("kind") in ("review", "probe"):
                continue
            ok = (v.get("reviewOk") or {}).get(kind) or {}
            if ok.get("where") == where and ok.get("sig") == a["sig"] and not (v.get("reviewFix") or {}).get(kind):
                return k
        for k, v in store.state["threads"].items() if pending else []:
            seen = v.get("reviewSeen") or {}
            if (v.get("kind") == "review" and v.get("reviewOf") not in (tid, None) and v.get("reviewKind") == kind
                    and not v.get("reviewDone") and seen.get("where") == where and seen.get("sig") == a["sig"]):
                return k
    return ""


def gate(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """What stands before "accept as done": {"review": kind, "level": "deep", "why": ..., "recheck": {...}?} for the
    next review due, {"stop": why} when MAX_REVIEWS gated reviews already started, or {} when nothing does. Always
    with the assessment. Quality comes first; security only once quality passed or was not needed."""
    if tid == "ORCH" or t.get("kind") in ("review", "probe") or not setting_on():
        return {}
    a = assess(tid, t)
    for kind in KINDS:
        d = due(t, kind, a)
        if not d or accepted(t, kind, a["work"]):
            continue
        other = covered(tid, kind, a) if not (t.get("reviewFix") or {}).get(kind) else ""
        if other:
            a["why"] += f", the {kind} review of this worktree is {other}'s"
            continue
        pending = covered(tid, kind, a, pending=True)
        if pending:
            return {"pending": pending, "kind": kind, "assessment": a}
        if kind == "security" and a.get("red"):
            # the security review runs at the end, on work whose checks are green (the task, 13 Dec): red checks
            # first go back to the thread
            return {"hold": "the checks are not green (" + (re.sub(r".*checks not green \(\"([^\"]*)\"\).*", r"\1", a["why"])
                                                          if "checks not green" in a["why"] else "red") + ")",
                    "kind": kind, "assessment": a}
        n = starts(t)
        if n >= MAX_REVIEWS:
            return {"stop": f"{n} independent reviews already ran for this thread, the most the board starts by itself",
                    "kind": kind, "assessment": a}
        return {"review": kind, "level": "deep", "why": d["why"], "mode": d["mode"],
                **({"recheck": d["recheck"]} if d.get("recheck") else {}), "assessment": a}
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


def snapshot(tid: str, t: dict[str, Any]) -> dict[str, Any]:
    """What a review starting now looks at: the thread's latest work, its changes' fingerprint, where they are (worktree
    or pull request, at which commit) and which files. Not under the lock (it runs git and gh)."""
    work = last_work(tid)
    d = work_of(tid, t)
    seen: dict[str, Any] = seen_of((work or {}).get("id", ""), d)
    seen["finding_ids"] = {k: [item["id"] for item in fix.get("items", [])] or ["legacy"]
                           for k, fix in (t.get("reviewFix") or {}).items()}
    if d.get("files"):
        seen["paths"] = list(d.get("paths") or [])[:200]
        seen["code_lines"] = code_size(d)[1]
        seen["risks"] = [r for r, _ in risks(d)]
    return seen


def record(tid: str, t: dict[str, Any], kind: str, verdict: str, must: str, seen: dict[str, Any] | None = None,
           should: str = "", review: str = "") -> bool:
    """A review's verdict came back: ok (or, for quality, concerns with nothing to fix) counts for what the reviewer
    saw (seen: the snapshot taken when it started), never for work the thread did while it ran; without a snapshot it
    counts for nothing. A security review passes only with "ok": its concerns filed as should-fix are re-checked like
    must-fix items. Must-fix items are kept with that snapshot: the next review of this kind re-checks them against the
    fix. The other kind's pass stays. Returns whether it passed. Under the lock."""
    ok = not verdict.startswith("stop") and (textrules.is_none(must) or not must.strip()) and bool(verdict)
    if ok and kind == "security" and not verdict.startswith("ok"):
        ok = False
        must = should if should and not textrules.is_none(should) else "the security review's concerns (its report)"
    if not (seen and (seen.get("work") or seen.get("sig"))) and ok:
        return ok
    seen = seen or {}
    previous = (t.get("reviewFix") or {}).get(kind) or {}
    items = list(previous.get("items") or [])
    if previous and not items:
        items = [{"id": "legacy", "must": previous["must"], "seen": previous["seen"],
                  "paths": previous.get("paths") or [], "review": ""}]
    if ok:
        resolved = (seen.get("finding_ids") or {}).get(kind)
        items = [item for item in items if resolved is None or item["id"] not in resolved]
    elif verdict:
        (t.get("reviewOk") or {}).pop(kind, None)
        identity = hashlib.sha256(repr((review, seen.get("sig"), seen.get("work"), must)).encode()).hexdigest()
        if not any(item["id"] == identity for item in items):
            items.append({"id": identity, "must": must, "seen": dict(seen),
                          "paths": list(seen.get("paths") or []), "review": review})
    if items:
        (t.get("reviewOk") or {}).pop(kind, None)
        t.setdefault("reviewFix", {})[kind] = {"must": "\n".join(item["must"] for item in items),
                                               "seen": items[0]["seen"], "items": items,
                                               "paths": list(dict.fromkeys(p for item in items for p in item["paths"])),
                                               "at": store.now()}
        return False
    if ok:
        t.setdefault("reviewOk", {})[kind] = {**{k: v for k, v in seen.items() if k != "paths"}, "at": store.now()}
        (t.get("reviewFix") or {}).pop(kind, None)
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


def mark_limit(t: dict[str, Any], kind: str, risks_open: list[str] | None = None) -> None:
    """The board stopped on the review limit for this kind (and these risk categories, when security is the one held
    back): the orchestrator's decision clears it. Under the lock."""
    t["reviewLimit"] = {"kind": kind, "at": store.now(), **({"risks": list(risks_open)} if risks_open else {})}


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
        lim = t.get("reviewLimit") or {}
        # risk categories that go unreviewed with this acceptance are said so in the log
        passed = (t.get("reviewOk") or {}).get("security") or {}
        unreviewed = sorted(set(lim.get("risks") or []) - set(passed.get("risks") or [])) if "security" in kinds else []
        for k in kinds:
            t.setdefault("gateAccepted", {})[k] = {"by": by, "actor": actors.of_source(by), "at": store.now(), "why": textrules.short(why, 200),
                                                   "work": (last_work(tid) or {}).get("id", ""),
                                                   **({"unreviewed": unreviewed} if k == "security" and unreviewed else {})}
        t.pop("reviewLimit", None)
    store.log_decision({"thread": tid, "decision": "review-limit", "choice": "accept", "kinds": kinds, "source": by,
                        "reason": textrules.short(why, 300),
                        **({"security_skipped": unreviewed} if unreviewed else {})})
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
