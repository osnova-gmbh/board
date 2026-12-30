"""Task-grounded completion checks for delivered, read-only assessments.

This changes completion of the report, never the readiness of its subject. Unknown
or mixed scope falls back to the existing operational guards. No model decision,
thread title, research flag or agent scope assertion can create this exception.
"""
import re

from . import grants, store, textrules

READ_ONLY = re.compile(r"(?i)\bread[ -]only\s+(?:[\w-]+\s+){0,3}(?:audit|assessment|review)\b")
ADVERSE_ALLOWED = re.compile(
    r"(?i)\b(?:blocked|adverse|failed|negative)\s+(?:findings?|results?|outcomes?)\s+"
    r"(?:are\s+)?(?:allowed|acceptable|permitted|valid)\b"
    r"|\b(?:allow|accept|permit)\s+(?:documented\s+)?(?:blocked|adverse|failed|negative)\s+(?:findings?|results?|outcomes?)\b")
ACTION = re.compile(r"(?i)\b(?:implement|fix|patch|modify|change|update|edit|deploy|enable|restart|migrate|install|merge|ship|release)\b"
                    r"|\b(?:build|create|write)\s+(?:(?:a|the|new)\s+)*(?:code|config|handler|server|script|tests?)\b")
REQUIRED_TRIAL = re.compile(r"(?i)\b(?:run|execute|perform|require|must)\b[^.!?\n]{0,60}"
                            r"\b(?:live|end-to-end|e2e|runtime|queue|integration)\b[^.!?\n]{0,30}\b(?:tests?|trials?|checks?|verification|runs?)\b"
                            r"|\b(?:live|end-to-end|e2e|runtime|queue|integration)\b[^.!?\n]{0,30}\b(?:tests?|trials?|checks?|verification|runs?)\b"
                            r"[^.!?\n]{0,40}\b(?:(?:is|are)\s+(?:required|mandatory)|must|shall|before completion)\b")
CHANGED = re.compile(r"(?i)\b(?:implemented|patched|modified|changed|updated|deployed|restarted|migrated|merged|shipped|released)\b"
                     r"|\b(?:we|I)\s+(?:enabled|installed)\b"
                     r"|\b(?:added|wrote|created)\b[^.!?\n]{0,30}\b(?:code|config|handler|server|script|tests?)\b")
READY = re.compile(r"(?i)\b(?:release|deployment|production|system)\s*(?::|is)?\s*(?:ready|approved|green|safe)\b")
FINDING = re.compile(r"(?i)^\s*(?:[-*]\s*)?(?:assessment\s+)?findings?\s*(?:\d+\s*)?:")
HOLD = re.compile(r"(?i)^\s*(?:release|deployment|production)\s*(?::|is|remains)?\s*(?:on\s+)?(?:hold|blocked|unresolved|not ready)\b")
SUBJECT_FINDING = re.compile(r"(?i)\b(?:findings?|gaps?)\b")
ADVERSE_STATE = re.compile(r"(?i)\b(?:unresolved|blocked|failed|failing|unverified|unproven|missing|hold)\b")
EVIDENCE = re.compile(r"(?i)\b(?:ran|executed|inspected|compared|discovered|read|observed|verified|validated)\b")
MEASURED_CHECK = re.compile(r"(?i)\b(?:pytest|unittest|playwright)\b[^\n]{0,80}\b\d+\s+(?:passed|failed)\b")
RESULT = re.compile(r"(?i)\b(?:found|observed|returned|matched|passed|failed|exit|identified|discovered)\b.*\b\d+\b"
                    r"|\b\d+\b.*\b(?:passed|failed|matched|files|reports|skills|receipts|gaps)\b")
NON_EVIDENCE = re.compile(r"(?i)\b(?:not|never|will|would|should|could|plan|planned|expect|expected|example|sample|hypothetical|"
                          r"todo|tbd|mock|mocked|fake|unsupported|unverified)\b")
MISSING = re.compile(r"(?i)\b(?:missing|undelivered|unwritten|unfinished|unsupported)\s+(?:required\s+)?(?:reports?|deliverables?|artifacts?)\b"
                     r"|\b(?:reports?|deliverables?|artifacts?)\s+(?:is\s+|are\s+)?(?:missing|undelivered|unwritten|unfinished|unsupported)\b"
                     r"|\breport\s+(?:evidence|citations?)\s+(?:is\s+|are\s+)?(?:missing|unsupported)\b")
MISSING_EVIDENCE = re.compile(r"(?i)\b(?:missing|unsupported)\s+(?:evidence|citations?)\b"
                              r"|\b(?:evidence|citations?|claims?)\s+(?:is\s+|are\s+)?(?:missing|unsupported)\b")
DELIVERY_WORDS = re.compile(r"(?i)\b(?:reports?|deliverables?|artifacts?|citations?|required|LEFT|DONE|NEEDS YOU|GOAL REACHED)\b")
REPORT_FILE = re.compile(r"[\w][\w./-]*\.md\b")
COUNTS = {word: i for i, word in enumerate(('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten'))}
REPORT_COUNT = re.compile(r"(?i)\b(?:deliver(?:ed)?|provid(?:e|ed)|produc(?:e|ed)|writ(?:e|ten))\s*:?\s+(?:all\s+)?"
                          r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+reports?\b")
CONTEXT = ("ASSESSMENT CONTRACT: The recorded assignment explicitly requests a read-only assessment and accepts "
           "adverse findings. Judge delivery of every requested report, citation and measured evidence separately from "
           "the subject's readiness. Documented findings and a release HOLD can remain after delivery. Missing "
           "deliverables, unsupported claims, required trials, operational changes and approval gates still block "
           "completion. Do not prescribe remediation or operational trials merely to turn an adverse finding green.")


def _plain(text: str) -> str:
    # Markdown examples and quotations cannot confer scope.
    return textrules._unquoted_text(text).replace("**", "").replace("__", "")


def _assignment_text(text: str) -> str:
    # Fenced outside text is dropped only from the user's assignment: in a report a forged fence would hide a change,
    # a missing report or a readiness claim from every check.
    return _plain(re.sub(r"(?s)<<UNTRUSTED\b[^\n]*>>.*?<<END\b[^\n]*>>", "", text))


def _raw(text: str) -> str:
    # A report's own fences, quotations and code blocks cannot confer scope, but they cannot hide a change, a
    # missing report or a readiness claim from a veto either: the vetoes read the report as written.
    return text.replace("**", "").replace("__", "")


def _positive_clauses(text: str) -> str:
    return "\n".join(c for c in re.split(r"[.!?;,\n]|\b(?:but|then|also)\b", text, flags=re.I)
                     if not re.match(r"(?i)^\s*(?:do not|don't|never|no|without)\b", c))


def _assignment_messages(tid: str) -> list[dict]:
    """The thread's own messages in order, without review, compacted or deleted ones: the assignment is the first."""
    with store.lock:
        return [dict(m) for m in store.state["messages"] if m.get("thread") == tid and not m.get("review")
                and not m.get("compact") and m.get("state") != "deleted"]


def _assignment_author(m: dict) -> bool:
    return grants._mine(m) or (grants.is_supervisor(m.get("principal"))
                              and not (m.get("by_orch") or m.get("auto") or m.get("from_agent") or m.get("event")))


def permitted(tid: str, answer: str = "", note: str = "") -> bool:
    """A full assignment from the user or a signed supervisor can allow adverse assessment results.

    A later substantive instruction from either invalidates the narrow original contract
    unless it repeats that contract. This is intentionally conservative; automatic
    retry messages and agents cannot grant or revoke user scope.
    """
    messages = _assignment_messages(tid)
    if not messages or not _assignment_author(messages[0]):
        return False
    for m in messages:
        if not _assignment_author(m):
            continue
        task = _assignment_text(str(m.get("text") or ""))
        if m is not messages[0] and re.fullmatch(r"(?i)\s*(?:continue|go on|status\??)[.!\s]*", task):
            continue
        if not READ_ONLY.search(task) or not ADVERSE_ALLOWED.search(task):
            return False
        # Quotations cannot GRANT scope, but quoted requirements still veto it.
        positive = _positive_clauses(str(m.get("text") or ""))
        if ACTION.search(positive) or REQUIRED_TRIAL.search(positive):
            return False
    report = _positive_clauses(_raw(answer + "\n" + note))
    return not bool(CHANGED.search(report) or READY.search(report))


def report_only(t: dict | None) -> bool:
    """A thread the board itself keeps read-only (plan mode): it can deliver a report or research, never an operational
    change. Its mode is the board's enforcement, not a label: a research flag, a title or the report's own scope
    assertion grants nothing here. The board's own review and probe threads have their own paths."""
    from . import agents
    if not t:
        return False
    return t.get("kind") not in ("review", "probe") and bool(agents.read_only(t))


def report_thread(tid: str) -> bool:
    with store.lock:
        return report_only(store.state["threads"].get(tid))


def evidence(answer: str) -> bool:
    """Concrete performed assessment work, including adverse measured outcomes.

    A summary cannot manufacture evidence absent from the report. This has the
    same reported-evidence boundary as the operational text guards: semantic
    validation and independent reviews remain the decision engine's job.
    """
    return any((EVIDENCE.search(line) or MEASURED_CHECK.search(line)) and RESULT.search(line) and not NON_EVIDENCE.search(line)
               for line in _plain(answer).splitlines())


def _delivery_text(text: str) -> str:
    # Only explicit findings/readiness labels describe the assessed subject.
    # LEFT, NEEDS YOU, missing deliverables and unlabelled open work stay intact.
    kept = []
    for line in _plain(text).splitlines():
        if FINDING.search(line) or HOLD.search(line) or (SUBJECT_FINDING.search(line) and ADVERSE_STATE.search(line)
                                                       and not DELIVERY_WORDS.search(line)):
            continue
        # Older summaries may put an unrequested live trial in `open`. The user
        # contract, not the summary's label, determines whether that trial is due.
        if not DELIVERY_WORDS.search(line) and textrules.LIVE_VERIFY.search(line) and textrules.verification_gap(line):
            continue
        kept.append(line)
    return "\n".join(kept)


def delivered(tid: str, answer: str, note: str = "") -> bool:
    return permitted(tid, answer, note) and evidence(answer) and not not_finished(tid, answer, note)


def verification_gap(tid: str, answer: str, note: str = "") -> str:
    # Scope decides whether an operational trial is due. Delivery/closing fields
    # independently decide completion; an unfinished report still owes a report,
    # not an operational change the original assignment did not request.
    # A thread that changes nothing owes no operational trial: that demand is for code and config changes only.
    if report_thread(tid):
        return ""
    from . import pr_scope
    answer, note = pr_scope.delivery_texts(tid, answer, note)
    return "" if permitted(tid, answer, note) and evidence(answer) else textrules.verification_gap(answer, note)


def unrun_check(tid: str, answer: str, note: str = "") -> str:
    from . import pr_scope
    answer, note = pr_scope.delivery_texts(tid, answer, note)
    found = "" if permitted(tid, answer, note) and evidence(answer) else textrules.unrun_check(answer, note)
    # a live run a read-only report thread did not make is a scope note of its report; any other unrun check stays
    return "" if found and report_thread(tid) and textrules.LIVE_WORDS.search(found) else found


def not_finished(tid: str, answer: str, note: str = "") -> str:
    from . import pr_scope
    answer, note = pr_scope.delivery_texts(tid, answer, note)
    if pr_scope.report_assignment(tid) and MISSING.search(_raw(answer + "\n" + note)):
        return "report still names missing deliverables or unsupported evidence"
    report = report_thread(tid)
    if not permitted(tid, answer, note):
        return textrules.report_not_finished(answer, note) if report else textrules.not_finished(answer, note)
    if not evidence(answer):
        return "assessment report lacks concrete performed evidence"
    if MISSING.search(_raw(answer + "\n" + note)) or MISSING_EVIDENCE.search(_delivery_text(answer + "\n" + note)):
        return "assessment still names missing deliverables or unsupported evidence"
    original = str(_assignment_messages(tid)[0].get("text") or "")
    assignment = _assignment_text(original)
    requested = REPORT_COUNT.search(assignment)
    if requested:
        def count(match: re.Match[str]) -> int:
            value = match[1].lower()
            return int(value) if value.isdigit() else COUNTS[value]
        # Any claim in the report may state the delivered count; the largest one counts.
        reported = max((count(m) for m in REPORT_COUNT.finditer(_plain(answer))), default=0)
        if reported < count(requested):
            return "assessment has not delivered the requested report count"
        # A count is a claim: when the assignment lists the report files, each one must appear in the report.
        listed = re.split(r"\n\s*\n", assignment[requested.end():], maxsplit=1)[0]
        written = _plain(answer).lower()
        missing = [n for n in dict.fromkeys(REPORT_FILE.findall(listed)) if n.lower() not in written]
        if missing:
            return "assessment has not delivered the requested reports: " + ", ".join(missing)
    # Closing fields and unlabelled unfinished obligations still veto completion.
    # The original contract forbids operational work and requires no live trial.
    if report:
        return textrules._report_items(_delivery_text(answer), _delivery_text(note))
    return textrules._open_items(_delivery_text(answer), _delivery_text(note))
