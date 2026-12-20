"""Task-grounded completion checks for delivered, read-only assessments.

This changes completion of the report, never the readiness of its subject. Unknown
or mixed scope falls back to the existing operational guards. No model decision,
thread title, research flag or agent scope assertion can create this exception.
"""
import re

from . import grants, ownbranches, store, textrules

READ_ONLY = re.compile(r"(?i)\bread[ -]only\s+(?:[\w-]+\s+){0,3}(?:audit|assessment|review)\b")
ADVERSE_ALLOWED = re.compile(
    r"(?i)\b(?:blocked|adverse|failed|negative)\s+(?:findings?|results?|outcomes?)\s+"
    r"(?:are\s+)?(?:allowed|acceptable|permitted|valid)\b"
    r"|\b(?:allow|accept|permit)\s+(?:documented\s+)?(?:blocked|adverse|failed|negative)\s+(?:findings?|results?|outcomes?)\b")
ACTION = re.compile(r"(?i)\b(?:implement|fix|patch|modify|change|update|deploy|enable|restart|migrate|install|merge|ship|release)\b")
REQUIRED_TRIAL = re.compile(r"(?i)\b(?:run|execute|perform|require|must)\b[^.!?\n]{0,60}"
                            r"\b(?:live|end-to-end|e2e|runtime|queue|integration)\b[^.!?\n]{0,30}\b(?:tests?|trials?|checks?|verification|runs?)\b")
CHANGED = re.compile(r"(?i)\b(?:implemented|patched|modified|changed|updated|deployed|restarted|migrated|merged|shipped|released)\b"
                     r"|\b(?:we|I)\s+(?:enabled|installed)\b")
READY = re.compile(r"(?i)\b(?:release|deployment|production|system)\s*(?::|is)?\s*(?:ready|approved|green|safe)\b")
FINDING = re.compile(r"(?i)^\s*(?:[-*]\s*)?(?:assessment\s+)?findings?\s*(?:\d+\s*)?:")
HOLD = re.compile(r"(?i)^\s*(?:release|deployment|production)\s*:\s*(?:hold|blocked|not ready)\b")
EVIDENCE = re.compile(r"(?i)^\s*evidence\s*:\s*.*\b(?:ran|executed|inspected|compared|discovered|read)\b")
RESULT = re.compile(r"(?i)\b(?:found|observed|returned|matched|passed|failed|exit|identified|discovered)\b.*\b\d+\b"
                    r"|\b\d+\b.*\b(?:passed|failed|matched|files|reports|skills|receipts|gaps)\b")
NON_EVIDENCE = re.compile(r"(?i)\b(?:not|never|will|would|should|could|plan|expect|mock|mocked|fake|unsupported|unverified)\b")
MISSING = re.compile(r"(?i)\b(?:missing|undelivered|unwritten|unfinished|unsupported)\s+(?:required\s+)?(?:reports?|deliverables?|evidence|citations?)\b"
                     r"|\b(?:reports?|deliverables?|evidence|citations?)\s+(?:is\s+|are\s+)?(?:missing|undelivered|unwritten|unfinished|unsupported)\b")
COUNTS = {word: i for i, word in enumerate(('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten'))}
REPORT_COUNT = re.compile(r"(?i)\b(?:deliver|provide|produce|write)(?:ed)?\s*:?\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+reports?\b")


def _plain(text: str) -> str:
    # Outside-text fences, markdown examples and quotations cannot confer scope.
    text = re.sub(r"(?s)<<UNTRUSTED\b[^\n]*>>.*?<<END\b[^\n]*>>", "", text)
    return textrules._unquoted_text(text)


def _positive_clauses(text: str) -> str:
    return "\n".join(c for c in re.split(r"[.!?;\n]", text)
                     if not re.match(r"(?i)^\s*(?:do not|don't|never|no|without)\b", c)
                     and not re.match(r"(?i)^\s*(?:recommend|describe|document|propose)\b", c))


def permitted(tid: str, answer: str = "", note: str = "") -> bool:
    """Only a full, user-authored assignment can allow adverse assessment results.

    A later substantive user instruction invalidates the narrow original contract
    unless it repeats that contract. This is intentionally conservative; automatic
    retry messages and agents cannot grant or revoke user scope.
    """
    with store.lock:
        messages = [dict(m) for m in store.state["messages"] if m.get("thread") == tid and not m.get("review")
                    and not m.get("compact") and m.get("state") != "deleted"]
        if not messages or not grants._mine(messages[0]):
            return False
    for m in messages:
        if not grants._mine(m):
            continue
        task = _plain(str(m.get("text") or ""))
        if m is not messages[0] and re.fullmatch(r"(?i)\s*(?:continue|go on|status\??)[.!\s]*", task):
            continue
        if not READ_ONLY.search(task) or not ADVERSE_ALLOWED.search(task):
            return False
        positive = _positive_clauses(task)
        if ACTION.search(positive) or REQUIRED_TRIAL.search(positive):
            return False
    report = _positive_clauses(_plain(answer + "\n" + note))
    return not bool(CHANGED.search(report) or READY.search(report) or ownbranches.of(tid))


def evidence(answer: str) -> bool:
    """Concrete performed assessment work, including adverse measured outcomes.

    A summary cannot manufacture evidence absent from the report. This has the
    same reported-evidence boundary as the operational text guards: semantic
    validation and independent reviews remain the decision engine's job.
    """
    return any(EVIDENCE.search(line) and RESULT.search(line) and not NON_EVIDENCE.search(line)
               for line in _plain(answer).splitlines())


def _delivery_text(text: str) -> str:
    # Only explicit findings/readiness labels describe the assessed subject.
    # LEFT, NEEDS YOU, missing deliverables and unlabelled open work stay intact.
    return "\n".join(line for line in text.splitlines() if not FINDING.search(line) and not HOLD.search(line))


def delivered(tid: str, answer: str, note: str = "") -> bool:
    return permitted(tid, answer, note) and evidence(answer)


def verification_gap(tid: str, answer: str, note: str = "") -> str:
    return "" if delivered(tid, answer, note) else textrules.verification_gap(answer, note)


def unrun_check(tid: str, answer: str, note: str = "") -> str:
    return "" if delivered(tid, answer, note) else textrules.unrun_check(answer, note)


def not_finished(tid: str, answer: str, note: str = "") -> str:
    if not permitted(tid, answer, note):
        return textrules.not_finished(answer, note)
    if not evidence(answer):
        return "assessment report lacks concrete performed evidence"
    if MISSING.search(answer + "\n" + note):
        return "assessment still names missing deliverables or unsupported evidence"
    with store.lock:
        original = next(str(m.get("text") or "") for m in store.state["messages"] if m.get("thread") == tid)
    requested = REPORT_COUNT.search(_plain(original))
    if requested:
        reported = REPORT_COUNT.search(_plain(answer))
        def count(match: re.Match[str]) -> int:
            value = match[1].lower()
            return int(value) if value.isdigit() else COUNTS[value]
        if not reported or count(reported) < count(requested):
            return "assessment has not delivered the requested report count"
    # Closing fields and unlabelled unfinished obligations still veto completion.
    # The original contract forbids operational work and requires no live trial.
    return textrules._open_items(_delivery_text(answer), _delivery_text(note))
