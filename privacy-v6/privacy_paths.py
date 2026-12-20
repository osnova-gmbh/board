"""Pure Windows profile handling; ambiguous free text is rejected without partial masking."""
from pathlib import Path
import re
from typing import Any

Edit = tuple[int, int, str]
PATH_FIELDS = {"path", "cwd", "home", "codexHome", "fixture_root", "argv"}
_PREFIX = r"(?<!\w)(?:[\\/]{2}[?.][\\/]+)?[A-Z]:[\\/]+Users[\\/]+"
_COMPONENT = r'''[^\\/\x00-\x1f"<>:|?*]+'''
WINDOWS_USER_ROOT = re.compile(_PREFIX + _COMPONENT, re.IGNORECASE)
STRUCTURED_USER_ROOT = re.compile(r"\A" + _PREFIX + _COMPONENT, re.IGNORECASE)
_COMPACT = re.compile(r"[\w.-]+(?:'+[\w.-]+)*\Z", re.UNICODE)


def canonical_root(text: str) -> str:
    value = re.sub(r"[\\/]+", "/", text).casefold()
    return re.sub(r"^/[?.]/", "", value).rstrip("/")


def root_edits(text: str, *, structured_path: bool = False, known_home: str | None = None) -> list[Edit]:
    edits: list[Edit] = []
    for candidate in WINDOWS_USER_ROOT.finditer(text):
        left, right = candidate.span()
        if structured_path and left == 0:
            # A typed path may hold a full profile component only when a path suffix, an exact
            # known home or a compact name proves it is not an inline annotation.
            typed = text[left:right]
            typed_suffix = right < len(text) and text[right] in "\\/"
            typed_known = known_home is not None and canonical_root(typed) == canonical_root(known_home)
            # As in free text, trailing periods are syntax: they stay outside the marker, so
            # `name.` and `name` remain distinguishable. Windows profile names cannot end with one.
            while not (typed_suffix or typed_known) and typed.endswith("."):
                typed = typed[:-1]
                right -= 1
            typed_profile = re.sub(_PREFIX, "", typed, count=1, flags=re.IGNORECASE)
            if not (typed_suffix or typed_known or _COMPACT.fullmatch(typed_profile)):
                raise ValueError("Ambiguous typed path annotation; keep annotations in a separate field")
            edits.append((left, right, "<HOME>"))
            continue
        component = text[left:right]
        path_suffix = right < len(text) and text[right] in "\\/"
        # A wrapper is syntax only when its matching opener precedes the root.
        wrapper = {"'": "'", '"': '"', "(": ")", "[": "]", "{": "}"}.get(text[left - 1:left] if left else "")
        if wrapper and component.endswith(wrapper):
            component = component[:-1]
            right -= 1
        # Windows profile components cannot end with a period.
        while not path_suffix and component.endswith("."):
            component = component[:-1]
            right -= 1
        profile = re.sub(_PREFIX, "", component, count=1, flags=re.IGNORECASE)
        known = known_home is not None and canonical_root(component) == canonical_root(known_home)
        spaced_path = path_suffix and all(_COMPACT.fullmatch(part) for part in profile.split(" "))
        if (not profile or profile.endswith(" ") or
                (not known and not spaced_path and not _COMPACT.fullmatch(profile))):
            raise ValueError("Ambiguous free-text profile; use a structured path or exact known home")
        edits.append((left, right, "<HOME>"))
    return edits


def apply_edits(text: str, edits: list[Edit]) -> str:
    for left, right, marker in reversed(edits):
        text = text[:left] + marker + text[right:]
    return text


def known_pattern(root: str) -> str:
    root = re.sub(r"^[\\/]{2}[?.][\\/]+", "", root).rstrip("\\/")
    spelling = r"[\\/]+".join(re.escape(part) for part in re.split(r"[\\/]+", root))
    device = r"(?:[\\/]{2}[?.][\\/]+)?" if re.match(r"^[A-Za-z]:", root) else ""
    return r"(?<!\w)" + device + spelling + r'''(?=$|[\\/\x00-\x1f"<>:|?*])'''


def clean_paths(text: str, home: str, work: str | None = None, *, structured_path: bool = False) -> str:
    spans = root_edits(text, structured_path=structured_path, known_home=home)
    # Foreign roots remain fully rooted and detectable; never substitute their known prefix.
    exact = [(left, right, marker) for left, right, marker in spans
             if canonical_root(text[left:right]) == canonical_root(home)]
    text = apply_edits(text, exact)
    if work is not None:
        text = re.sub(known_pattern(work), "<FIXTURES>", text, flags=re.IGNORECASE)
    return text


def reject_key(key: str, *, home: str | None = None, work: str | None = None) -> None:
    if WINDOWS_USER_ROOT.search(key):
        raise ValueError("User root in JSON key; keys cannot be renamed safely")
    if home is not None and clean_paths(key, home, work) != key:
        raise ValueError("Known private path in JSON key; keys cannot be renamed safely")


def redact_user_roots(value: Any, *, structured_path: bool = False, known_home: str | None = None) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            reject_key(str(key))
            result[key] = redact_user_roots(child, structured_path=path_context(key), known_home=known_home)
        return result
    if isinstance(value, list):
        return [redact_user_roots(child, structured_path=structured_path, known_home=known_home) for child in value]
    if isinstance(value, str):
        return apply_edits(value, root_edits(value, structured_path=structured_path, known_home=known_home))
    return value


def user_root_issues(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [issue for key, child in value.items() for issue in (*user_root_issues(str(key)), *user_root_issues(child))]
    if isinstance(value, list):
        return [issue for child in value for issue in user_root_issues(child)]
    return ["unredacted Windows profile root"] if isinstance(value, str) and WINDOWS_USER_ROOT.search(value) else []


def path_context(key: Any) -> bool:
    return isinstance(key, str) and key in PATH_FIELDS


def default_home() -> str:
    return str(Path.home())
