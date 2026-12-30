"""What each engine says when its account stops a run: (kind, wording) per engine. Pure data, no board imports, so
continuity and the drivers can both read it without a circular import. kind is one of limit, quota, auth, model,
capacity (the account's cap on environments running at once); the
order is the order they are tried in. A cloud session is Claude (continuity adds it)."""
import re

# "You've hit your 5-hour limit" (Claude), "You've reached your quota limit" and "out of quota" (the Antigravity CLI): the
# notices of an agent CLI whose account stops. NOTICE is the one pattern the board reads them with (limits.notice); the
# Claude signature below is the first part of it, so the two cannot drift apart.
_CLAUDE_LIMIT = (r"\b(?:hit|reached)\s+(?:your|the)\s+(?:[\w-]+\s+){0,3}limit\b|"
                 r"\b(?:usage|session|weekly|[\w-]+-hour)\s+limit\s+(?:reached|hit|exceeded)\b")
_AGY_LIMIT = r"\bexhausted\s+(?:your|the)\s+quota\b|\bout\s+of\s+quota\b"
NOTICE = re.compile("(?i)" + _CLAUDE_LIMIT + "|" + _AGY_LIMIT)

# Codex: "... You've hit your usage limit ... try again at Dec 10th, 2026 10:40 AM." The time of that sentence.
CODEX_TRY_AGAIN = re.compile(r"usage limit[^\"]*?try again at ([A-Z][a-z]{2} \d+\w*, \d{4} \d+:\d+ [AP]M)")
# an engine's call output that says it stopped on the account's limit, when it names no time (the one-shot calls read these)
SAYS_LIMIT = re.compile(r"(?i)usage limit|limit reached|rate limit")
SAYS_USAGE_LIMIT = re.compile(r"(?i)usage limit")

CLAUDE_MODEL = re.compile(r"\bclaude-[a-z]+-\d[\d-]*\b")       # the model a Claude notice names

SIGNATURES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "claude": [
        ("limit", re.compile("(?i)" + _CLAUDE_LIMIT)),
        ("limit", re.compile(r"(?i)\bout of usage credits\b.{0,40}\brate_limit\b")),
        ("quota", re.compile(r"(?i)\bcredit balance is too low\b")),
        ("auth", re.compile(r"(?i)\b(?:invalid api key|please run /login|oauth token (?:has )?expired|"
                            r"not logged in|authentication_error)\b")),
        # the account may not use the model: Claude Code's notices, and the API's 404 and 400 (the cloud passes them on).
        # Not a request the model declines, a policy message, an overload or a setting the model doesn't take
        ("model", re.compile(r"(?i)\b(?:issue with the selected model|not_found_error\b.{0,60}\bmodel|model_not_found|"
                             r"claude code [\d.]+ does not support this model|"
                             r"claude \w+ is not available with the claude \w+ plan)\b|"
                             r"\bmodel '[^']{1,80}' (?:not found|is not available|is restricted by your organization)\b|"
                             r"\b400\b.{0,160}\b(?:model|claude-[\w.-]+)\b[^.]{0,40}? is (?:not available|unavailable)\b")),
    ],
    "codex": [
        ("limit", re.compile(r"(?i)\b(?:hit your (?:[\w-]+\s+){0,2}usage limit|usage[ _]limit[ _](?:reached|exceeded))\b")),
        ("quota", re.compile(r"(?i)\b(?:insufficient_quota|exceeded your current quota|"
                             r"(?:out of|insufficient) (?:usage |cloud )?credits)\b")),
        ("auth", re.compile(r"(?i)\b(?:provided authentication token is expired|401 unauthorized|"
                            r"not logged in|please (?:run )?codex login|login required|"
                            r"refresh token (?:was )?(?:already used|expired))\b")),
        ("model", re.compile(r"(?i)\b(?:model is not supported when using codex|model_not_in_accessible_catalog)\b|"
                             r"'[\w.-]+' model is not supported")),
    ],
    # Pi passes the provider's error on as "<status>: {json}" (OpenRouter for DeepSeek on this PC)
    "pi": [
        ("limit", re.compile(r"(?i)\bhit your (?:[\w-]+\s+){0,2}usage limit\b")),     # its ChatGPT provider
        ("quota", re.compile(r"(?i)^402:|\b(?:insufficient (?:credits|balance)|exceed your available credits)\b")),
        ("auth", re.compile(r"(?i)^401:|\b(?:provided authentication token is expired|no auth credentials found|"
                            r"invalid api key|authentication fails)\b")),
        ("model", re.compile(r"(?i)^404:.{0,40}\b(?:no allowed providers are available for the selected model|"
                             r"model .{0,40}not found)")),
    ],
    # the agy CLI's own wording (its engine's runner and tests), and codes named in its binary
    "antigravity": [
        ("quota", re.compile(r"(?i)\b(?:quota exceeded for quota metric|\w*user_quota_exhausted|"
                             r"(?:out of|insufficient) (?:usage |cloud )?credits)\b")),
        ("limit", re.compile(r"(?i)\b(?:reached your (?:[\w-]+\s+)?quota limit|"
                             r"hit your (?:[\w-]+\s+)?(?:usage|quota) limit|"
                             r"quota\s+limit\s+(?:reached|exceeded)|"
                             r"individual\s+quota\s+reached|"
                             r"exhausted (?:your|the) quota|"
                             r"out of quota|resource_exhausted|model_capacity_exhausted|exhausted your capacity|"
                             r"quota (?:will )?reset)\b")),
        # A refresh timeout can include the same sign-in instructions as a genuine logout.
        ("auth", re.compile(r"(?is)^(?!(?=.*\bauthentication\s+required\b).*\btimed\s+out\b)"
                            r".*?\b(?:authentication required|unauthenticated|please (?:sign|log) ?in|"
                            r"login required)\b")),
        # the account's cap on cloud environments running at once (15 VMs): antigravity_cloud_runner's own words
        ("capacity", re.compile(r"(?i)\breached its running-environment limit\b")),
    ],
    "fixture-agent": [],
}

# Antigravity's cloud VM lane: its two VM limits, both apart from the account's token quota (limits.vm_limit_kind).
# daily_compute: the daily remote-sandbox compute allowance (resets 00:00 America/Los_Angeles).
# concurrent_env: the cap on environments running at once ("reached its running-environment limit").
# A VM term next to a daily/allowance limit; token windows (5h, weekly, tokens, rate limits) carry no VM term.
_VM = r"(?:cloud[- ]?vms?|vms?|virtual[- ]machines?|remote[- ]?sandbox(?:es)?|sandbox(?:es)?|compute)"
_VM_LIMIT = r"(?:limit|quota|allowance|cap)"
_VM_DAILY = r"(?:daily|per[- ]day|today|24[- ]?h(?:ours?)?)"
AGY_VM_DAILY = [
    re.compile(rf"\b{_VM_DAILY}\b[^.\n]{{0,80}}\b{_VM}\b[^.\n]{{0,80}}\b{_VM_LIMIT}", re.I),
    re.compile(rf"\b{_VM}\b[^.\n]{{0,80}}\b{_VM_DAILY}\b[^.\n]{{0,80}}\b{_VM_LIMIT}", re.I),
    re.compile(rf"\b{_VM}\b[^.\n]{{0,40}}\b(?:time|hours?|minutes?|usage)\b[^.\n]{{0,20}}\ballowance\b", re.I),
    re.compile(rf"\b{_VM}\b[^.\n]{{0,60}}\b{_VM_LIMIT}\b[^.\n]{{0,60}}\b(?:reached|exceeded|exhausted|used up)\b[^.\n]{{0,60}}\b{_VM_DAILY}\b", re.I),
]
AGY_VM_CONCURRENT = re.compile(
    r"running[- ]environments?[- ]limit|\b(?:concurrent|simultaneous|parallel)\b[^.\n]{0,40}\b(?:environments?|vms?|sandbox(?:es)?)\b"
    r"[^.\n]{0,40}\b(?:limit|cap|quota)|\btoo many (?:running|active|concurrent) (?:environments|vms|sandboxes|remote agents)", re.I)
AGY_VM_TOKEN_WORDS = re.compile(r"\btokens?\b|\b5[- ]?h(?:our)?s?\b|\bweekly\b|\brate[- ]?limit", re.I)
AGY_VM_STRONG = re.compile(r"\b(?:cloud[- ]?vms?|vms?|virtual[- ]machines?|remote[- ]?sandbox(?:es)?)\b", re.I)

# Banners an engine appends to a normal non-error assistant stream (often after > MAX_TEXT chars of partial output)
# and closes with is_error=False. Anchored to the tail of the output so ordinary prose discussing limits never matches.
TRAILING_SIGNATURES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "antigravity": [
        ("limit", re.compile(
            r"(?i)\u26a0\ufe0f?[ \t]*individual\s+quota\s+reached\b[^\n\"'`]{0,200}\s*$"
        )),
        ("limit", re.compile(
            r"(?i)(?:^|\n)[ \t]*individual\s+quota\s+reached\.?(?:[ \t]+please\s+upgrade\s+your\s+subscription\b[^\n\"'`]{0,200})?\s*$"
        )),
        ("limit", re.compile(
            r"(?i)(?:^|\n|[.!?][ \t]*)[ \t]*individual\s+quota\s+reached\.?[ \t]+please\s+upgrade\s+your\s+subscription\b[^\n\"'`]{0,200}\s*$"
        )),
    ],
}
