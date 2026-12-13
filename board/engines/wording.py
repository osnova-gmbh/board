"""What each engine says when its account stops a run: (kind, wording) per engine. Pure data, no board imports, so
continuity and the drivers can both read it without a circular import. kind is one of limit, quota, auth, model; the
order is the order they are tried in. The wording of Claude and Codex is still in continuity.SIGNATURES (it moves here
with their drivers)."""
import re

SIGNATURES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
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
        ("quota", re.compile(r"(?i)\b(?:quota exceeded for quota metric|\w*user_quota_exhausted)\b")),
        ("limit", re.compile(r"(?i)\b(?:reached your (?:[\w-]+\s+)?quota limit|exhausted (?:your|the) quota|"
                             r"out of quota|resource_exhausted|model_capacity_exhausted|exhausted your capacity|"
                             r"quota (?:will )?reset)\b")),
        ("auth", re.compile(r"(?i)\b(?:authentication required|unauthenticated|please (?:sign|log) ?in|"
                            r"login required)\b")),
    ],
}
