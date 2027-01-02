"""Separate PR status subjects from delivery using the assignment and PR provenance."""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

from . import assessments, ghcalls, ownbranches, policy, store, textrules

READ_ONLY = re.compile(r"(?i)\bread[ -]only\b")
REPORT_TASK = re.compile(r"(?i)\b(?:prep|report|check|status|audit|assessment|review|verify|inspect|compare)\b")
SHORT_REF = re.compile(r"(?<![\w/.-])([\w.-]+)#(\d+)\b")
BARE_REF = re.compile(r"(?<![\w/])#(\d+)\b")
CLOSING = re.compile(r"(?i)^\s*(?:DONE|LEFT|NEEDS YOU|GOAL REACHED|CHECKPOINT|OPTION)\s*:")
EXECUTION = re.compile(r"(?i)\b(?:pytest|unittest|playwright|ran|run|executed|tested|skipped|live|e2e|end-to-end|server|browser|integration|queue)\b")
READ_ERROR = re.compile(r"(?i)\b(?:HTTP\s*[45]\d\d|fatal:|permission denied|not found|could not|command failed|failed with|exit\s+[1-9])\b")
_lock = threading.Lock()
_repos: dict[str, str] = {}
_evidence: dict[tuple[str, str], tuple[float, dict]] = {}
_exclusion_threads: set[str] = set()
EXCLUDED_DRAFTS = re.compile(
    r"(?im)(?:^|(?<=[.!?])\s+)\s*(?:\d+[.)]\s*)?leave\s+(?:the\s+)?draft\s+PRs?\s+"
    r"(?P<refs>(?:(?:https://github\.com/[\w.-]+/[\w.-]+/pull/\d+|[\w.-]+/[\w.-]+#\d+|#\d+)"
    r"(?:\s*(?:,\s*(?:and\s+)?|and\s+)|\s+)?)+)\s+untouched\b"
)
PROMOTION_REPOSITORY = re.compile(
    r"(?im)(?:^|(?<=[.!?])\s+)\s*(?:\d+[.)]\s*)?"
    r"(?:promote\s+(?:repository\s+)?|repository\s*:?\s+)"
    r"([\w.-]+/[\w.-]+)(?=\s|[.,;:]|$)"
)


def promotion_repositories(tid: str) -> set[str]:
    """Promotion targets come from trusted instructions, never reports or checkout names."""
    return _promotion_repositories(assessments._assignment_messages(tid))


def _promotion_repositories(messages: list[dict]) -> set[str]:
    if not messages or not assessments._assignment_author(messages[0]):
        return set()
    repos: set[str] = set()
    promotion = False
    for message in messages:
        if assessments._assignment_author(message):
            text = textrules._strip_quoted_blocks(str(message.get("text") or ""))
            # A backticked repository is a value; quoted instructions cannot set scope.
            text = re.sub(r"`([\w.-]+/[\w.-]+)`", r"\1", text)
            plain = textrules._unquoted_text(text)
            promotion = promotion or bool(re.search(r"(?im)(?:^|(?<=[.!?])\s+)\s*(?:\d+[.)]\s*)?promote\b", plain))
            repos.update(repo.lower() for repo in PROMOTION_REPOSITORY.findall(plain))
    return repos if promotion else set()


def excluded_assignment(tid: str) -> tuple[set[str], set[str]]:
    """Explicit draft exclusions in the recorded task, never claims in a report.

    Other mentions in trusted instructions veto an exclusion: contradictory or
    ambiguous scope must retain the ordinary completion checks.
    """
    from .plugins.core.orchestration import reviewgate
    messages = assessments._assignment_messages(tid)
    if not messages or not assessments._assignment_author(messages[0]):
        return set(), set()
    tasks = [textrules._strip_quoted_blocks(str(m.get("text") or "")) for m in messages
             if assessments._assignment_author(m)]
    # A later blanket instruction can require the excluded work without naming
    # its number. Treat that scope as ambiguous rather than guessing an exception.
    ambiguous = any(re.search(r"(?i)\b(?:all|every|any|remaining)\s+(?:draft\s+)?(?:PRs?|pull\s+requests?|drafts)\b", text)
                    or (not re.fullmatch(r"(?i)\s*(?:continue|go on|status\??)[.!\s]*", text)
                        and not reviewgate._find_pr_refs(text) and not BARE_REF.search(text)) for text in tasks[1:])
    repos = {repo.lower() for text in tasks for repo, _ in reviewgate._find_pr_refs(text) if repo}
    for text in tasks:
        repos.update(r.lower() for r in re.findall(r"`([\w.-]+/[\w.-]+)`", text))
        repos.update(r.lower() for r in re.findall(r"(?im)^\s*Repository\s+([\w.-]+/[\w.-]+)\b", text))
    default = next(iter(repos)) if len(repos) == 1 else ""

    def refs(text: str) -> set[str]:
        pairs = reviewgate._find_pr_refs(text)
        pairs += [("", n) for n in BARE_REF.findall(text)]
        return {f"{repo.lower() or default}#{num}" for repo, num in pairs}

    excluded: set[str] = set()
    other: set[str] = set()
    for text in tasks:
        # Inline quotations cannot grant an exclusion. Keep them in the veto
        # text, so an explicit conflicting requirement never disappears.
        plain = textrules._unquoted_text(text)
        for match in EXCLUDED_DRAFTS.finditer(plain):
            excluded.update(refs(match["refs"]))
        other.update(refs(EXCLUDED_DRAFTS.sub("", text)))
    if not excluded:
        return set(), other if _promotion_repositories(messages) else set()
    if ambiguous:
        return set(), excluded | other
    unresolved = {ref for ref in excluded if ref.startswith("#")}
    return excluded - other - unresolved, other | unresolved


def report_assignment(tid: str) -> list[str]:
    """Only a trusted read-only assignment can make its named PRs report subjects.

    Mode, title, labels and the reply cannot confer scope. Later operational or
    ambiguous instructions revoke it; automatic retries cannot change the task.
    """
    messages = assessments._assignment_messages(tid)
    if not messages or not assessments._assignment_author(messages[0]):
        return []
    tasks: list[str] = []
    for msg in messages:
        if not assessments._assignment_author(msg):
            continue
        raw = textrules._strip_quoted_blocks(str(msg.get("text") or ""))
        text = assessments._assignment_text(raw)
        if tasks and re.fullmatch(r"(?i)\s*(?:continue|go on|status\??)[.!\s]*", text):
            continue
        positive = assessments._positive_clauses(raw)
        if (assessments.ACTION.search(positive) or assessments.REQUIRED_TRIAL.search(positive)
                or not REPORT_TASK.search(text) or (not tasks and not READ_ONLY.search(text))):
            return []
        # Inline PR identifiers are values, while inline instructions can still
        # veto read-only scope. Quoted scope labels cannot establish the contract.
        tasks.append(raw)
    return tasks


@dataclass
class Scope:
    repo: str = ""
    known: dict[str, set[str]] = field(default_factory=dict)
    references: set[str] = field(default_factory=set)
    excluded: set[str] = field(default_factory=set)
    required: set[str] = field(default_factory=set)
    ambiguous: bool = False

    def key(self, repo: str, number: str) -> str:
        target = repo.lower()
        if not target:
            choices = self.known.get(number, set())
            if choices:
                target = next(iter(choices)) if len(choices) == 1 else ""
            else:
                target = self.repo
        return f"{target}#{number}" if target else ""

    def is_reference(self, repo: str, number: str) -> bool:
        return self.key(repo, number) in self.references

    def delivery_text(self, text: str) -> str:
        """Omit only status clauses about proven subjects from check inputs.

        The stored answer stays intact. Closing fields, execution admissions and
        change claims stay visible even when they share a clause with a subject.
        """
        from .plugins.core.orchestration import reviewgate
        if not self.references:
            return text
        kept = []
        for clause in re.split(r"(?<=[.!?])\s+|\n", text or ""):
            refs = reviewgate._find_pr_refs(clause)
            refs += [("", n) for n in BARE_REF.findall(clause)]
            if (refs and all(self.is_reference(repo, num) for repo, num in refs)
                    and not CLOSING.search(clause) and not EXECUTION.search(clause)
                    and not READ_ERROR.search(clause) and not assessments.CHANGED.search(clause)
                    and not assessments.ACTION.search(clause) and not assessments.DELIVERY_WORDS.search(clause)
                    and not assessments.MISSING.search(clause) and not assessments.MISSING_EVIDENCE.search(clause)):
                continue
            kept.append(clause)
        return "\n".join(kept)


def of(tid: str, thread: dict, extra: str = "", *, cached: bool = False) -> Scope:
    """Read PR identity outside store.lock; unknown or owned PRs remain delivery.

    A verified binding and owned branch override a read-only task. A PR mention
    saved without verification is not ownership evidence. Repository-qualified
    identities remain distinct, including equal PR numbers in different repos.
    """
    from .plugins.core.orchestration import reviewgate
    scope = Scope()
    tasks = report_assignment(tid)
    excluded, scope.required = excluded_assignment(tid) if not tasks else (set(), set())
    if not tasks and not excluded and not scope.required:
        return scope
    cwd = str(thread.get("cwd") or "")
    if cached:
        with _lock:
            scope.repo = _repos.get(cwd, "")
    else:
        scope.repo = policy.repo_identity(cwd)
        with _lock:
            _repos[cwd] = scope.repo
    _, answers = reviewgate.thread_texts(tid)
    texts = [*tasks, *answers, extra]
    pairs = [pair for text in texts for pair in reviewgate._find_pr_refs(text)]
    for ref in excluded | scope.required:
        excluded_repo, excluded_num = ref.rsplit("#", 1)
        pairs.append((excluded_repo, excluded_num))
    bound = thread.get("pr")
    if (excluded or scope.required) and isinstance(bound, dict) and bound.get("verified") is True:
        ref_repo, ref_num = reviewgate.parse_pr_ref(str(bound.get("ref") or ""))
        repos = {value.lower() for value in (str(bound.get("repo") or ""), ref_repo) if value}
        numbers = {str(bound[k]) for k in ("number", "pr") if bound.get(k)}
        if ref_num:
            numbers.add(ref_num)
        if len(repos) > 1 or len(numbers) > 1 or any(not n.isdigit() for n in numbers):
            scope.ambiguous = True
            return scope
    if isinstance(bound, dict) and bound.get("verified") is True:
        repo, num = reviewgate.parse_pr_ref(str(bound.get("ref") or ""))
        repo = str(bound.get("repo") or repo)
        num = str(bound.get("number") or bound.get("pr") or num)
        if repo and num.isdigit():
            pairs.append((repo, num))
    for repo, num in pairs:
        if repo:
            scope.known.setdefault(num, set()).add(repo.lower())
    reported = {scope.key(repo, num) for text in [*answers, extra] for repo, num in reviewgate._find_pr_refs(text)}
    reported.update(scope.key("", num) for text in [*answers, extra] for num in BARE_REF.findall(text))
    subjects: set[str] = set(excluded)
    for text in tasks:
        subjects.update(scope.key(repo, num) for repo, num in reviewgate._find_pr_refs(text))
        subjects.update(scope.key("", num) for num in BARE_REF.findall(text))
        for short, num in SHORT_REF.findall(text):
            choices = {repo for repo in scope.known.get(num, set()) if repo.rsplit("/", 1)[-1] == short.lower()}
            if len(choices) == 1:
                subjects.add(f"{next(iter(choices))}#{num}")
    subjects.discard("")
    owned_refs = set()
    if isinstance(bound, dict) and bound.get("verified") is True:
        bound_repo, bound_num = reviewgate.parse_pr_ref(str(bound.get("ref") or ""))
        bound_key = scope.key(str(bound.get("repo") or bound_repo), str(bound.get("number") or bound.get("pr") or bound_num))
        # Verified PR metadata alone proves identity, not task ownership. An
        # excluded draft must still pass the live identity and branch checks.
        if bound_key not in excluded:
            owned_refs.add(bound_key)
    adopted_repo, adopted_num = reviewgate.parse_pr_ref(str(thread.get("adoptedPr") or ""))
    if adopted_repo and adopted_num:
        owned_refs.add(scope.key(adopted_repo, adopted_num))
    with store.lock:
        for other_tid, other in store.state["threads"].items():
            foreign = other.get("pr")
            if tasks and other_tid != tid and isinstance(foreign, dict) and foreign.get("verified") is True:
                subjects.add(scope.key(str(foreign.get("repo") or ""), str(foreign.get("number") or foreign.get("pr") or "")))
        watched = (store.state.get("ciWatch") or {}).get("open") or {}
        if isinstance(watched, dict):
            owned_refs.update(str(ref).lower() for ref, entry in watched.items() if isinstance(entry, dict)
                              and (entry.get("thread") == tid or entry.get("owner") == tid))
    owned_branches = ownbranches.of(tid)
    for ref in sorted((subjects & (reported | excluded)) - owned_refs - {""}):
        repo, num = ref.rsplit("#", 1)
        if cached:
            with _lock:
                until, saved = _evidence.get((cwd, ref), (0, {}))
            info = saved if until > time.monotonic() else None
        else:
            info = ghcalls.json_call("pr-scope", ["pr", "view", num, "-R", repo, "--json",
                                    "number,url,headRefName,headRepository,isCrossRepository,isDraft,state"],
                                    cwd=cwd or None, timeout=30, ttl=30)
            with _lock:
                if len(_evidence) > 500:
                    _evidence.clear()
                    _repos.clear()
                    _exclusion_threads.clear()
                _evidence[(cwd, ref)] = (time.monotonic() + 30, info if isinstance(info, dict) else {})
        if not isinstance(info, dict):
            continue
        head_repo = info.get("headRepository")
        branch = str(info.get("headRefName") or "")
        if (info.get("number") != int(num) or str(info.get("url") or "").lower() != f"https://github.com/{repo}/pull/{num}"
                or info.get("isCrossRepository") is not False or not isinstance(head_repo, dict)
                or str(head_repo.get("nameWithOwner") or "").lower() != repo or not branch):
            continue
        if branch in owned_branches or (repo == scope.repo and branch == str(thread.get("branch") or "").removeprefix("refs/heads/")):
            continue
        if ref in excluded:
            if info.get("isDraft") is not True or info.get("state") != "OPEN":
                continue
            scope.excluded.add(ref)
        scope.references.add(ref)
    if scope.excluded and not cached:
        with _lock:
            _exclusion_threads.add(tid)
    return scope


def cached_exclusions(tid: str, thread: dict, extra: str = "") -> set[str]:
    # Most threads have no measured exclusions. Keep locked binding/round paths
    # constant-time for them instead of scanning the whole message history.
    with _lock:
        if tid not in _exclusion_threads:
            return set()
    return of(tid, thread, extra, cached=True).excluded


def reconcile_binding(tid: str, thread: dict, scope: Scope) -> None:
    """Remove a proven mistaken draft association, without granting completion.

    Uses only cached provenance under store.lock. Ordinary PR, proof, review,
    pending-message and acceptance checks still decide whether the work is done.
    """
    from .plugins.core.orchestration import reviewgate
    bound = thread.get("pr")
    if not isinstance(bound, dict):
        return
    repo, num = reviewgate.parse_pr_ref(str(bound.get("ref") or ""))
    key = scope.key(str(bound.get("repo") or repo), str(bound.get("number") or bound.get("pr") or num))
    if key not in scope.excluded:
        return
    with store.lock:
        live = store.state["threads"].get(tid)
        if live is thread and live.get("pr") == bound and key in of(tid, live, cached=True).excluded:
            live.pop("pr", None)
            store.log_decision({"thread": tid, "decision": "pr-association-cleared", "source": "rule", "pr": key,
                                "reason": "recorded task excludes this verified draft on an unowned branch"})


def delivery_texts(tid: str, answer: str, note: str = "") -> tuple[str, str]:
    # Text predicates also run under store.lock (notably late summaries). They
    # may use recent measured evidence but must never spawn git or contact GitHub.
    with store.lock:
        thread = dict(store.state["threads"].get(tid) or {})
    scope = of(tid, thread, answer + "\n" + note, cached=True)
    return scope.delivery_text(answer), scope.delivery_text(note)
