"""Pure privacy functions extracted from the historical trial recorder; no runtime entry."""
from pathlib import Path
import re
from typing import Any

peer = globals().get("__verified_peer__")
if not callable(peer):
    raise ImportError("Use the authenticated privacy-bootstrap-v6 loader")
paths: Any = peer("privacy_paths")
WORK: Path | None = None
FIXTURE_PREFIX = re.compile(r"windows-protocol-T708-[a-zA-Z0-9_]+", re.IGNORECASE)
SENSITIVE_KEYS = {"accesstoken", "refreshtoken", "idtoken", "apikey", "authorization", "proxyauthorization",
                  "cookie", "setcookie", "secret", "password", "clientsecret", "token", "sessiontoken",
                  "credential", "credentials", "installationid", "servername"}
SECRET_PATTERN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|ya29\.[A-Za-z0-9_.-]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b")
BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+([^\s\"',;}]+)")
AUTH_PATTERN = re.compile(r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*)(?:Bearer|Basic)\s+([^\s\"',;}]+)")
COOKIE_PATTERN = re.compile(r"(?i)\b((?:set-)?cookie\s*[:=]\s*)([^\r\n\"']+)")
ASSIGNMENT_PATTERN = re.compile(r"(?i)\b((?:access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|client[_-]?secret|password|authorization|cookie)[\"'\s]*[:=][\"'\s]*)([^\s\"',;}]+)")


def sensitive_key(key: str) -> bool:
    return re.sub(r"[-_\s]", "", key).casefold() in SENSITIVE_KEYS

def clean(value: Any, home: Path | None = None, work: Path | None = None, *, structured_path: bool = False) -> Any:
    home = Path.home() if home is None else home
    work = WORK if work is None else work
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            paths.reject_key(str(key), home=str(home), work=str(work) if work is not None else None)
            if privacy_issues(str(key)) or FIXTURE_PREFIX.search(str(key)):
                raise ValueError("Private JSON key cannot be retained or renamed")
            result[key] = "<REDACTED>" if sensitive_key(str(key)) else clean(item, home, work, structured_path=paths.path_context(key))
        return result
    if isinstance(value, list):
        return [clean(item, home, work, structured_path=structured_path) for item in value]
    if isinstance(value, str):
        value = paths.clean_paths(value, str(home), str(work) if work is not None else None, structured_path=structured_path)
        value = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "<EMAIL>", value)
        value = AUTH_PATTERN.sub(r"\1<REDACTED>", value)
        value = COOKIE_PATTERN.sub(r"\1<REDACTED>", value)
        value = BEARER_PATTERN.sub("Bearer <REDACTED>", value)
        value = SECRET_PATTERN.sub("<REDACTED>", value)
        value = ASSIGNMENT_PATTERN.sub(r"\1<REDACTED>", value)
    return value

def privacy_issues(value: Any, *, schema_definition: bool = False) -> list[str]:
    issues: list[str] = []

    def text_issues(text: str) -> None:
        issues.extend(paths.user_root_issues(text))
        if FIXTURE_PREFIX.search(text):
            issues.append("unredacted fixture root")
        if SECRET_PATTERN.search(text):
            issues.append("unredacted token-shaped text")
        for pattern in (BEARER_PATTERN, AUTH_PATTERN, COOKIE_PATTERN, ASSIGNMENT_PATTERN):
            for match in pattern.finditer(text):
                if match.group(match.lastindex or 1).strip() != "<REDACTED>":
                    issues.append("unredacted credential-like text")

    def visit(item: Any, schema: bool = False, sensitive_schema: bool = False) -> None:
        if schema and not isinstance(item, (dict, bool)):
            issues.append("invalid schema definition")
            return
        if isinstance(item, dict):
            for key, child in item.items():
                text_issues(str(key))
                if schema and key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
                    if not isinstance(child, dict):
                        issues.append("invalid schema definition map")
                        continue
                    for field, definition in child.items():
                        text_issues(str(field))
                        visit(definition, True, sensitive_schema or sensitive_key(str(field)))
                elif schema and sensitive_schema and key in ("default", "const", "examples", "enum"):
                    candidates = child if isinstance(child, list) else [child]
                    if any(candidate not in (None, "<REDACTED>") for candidate in candidates):
                        issues.append("unredacted sensitive schema literal")
                    visit(child)
                elif schema and key in ("items", "additionalItems", "additionalProperties", "contains", "not", "if", "then", "else", "propertyNames", "unevaluatedProperties", "unevaluatedItems", "contentSchema"):
                    if isinstance(child, list):
                        for definition in child:
                            visit(definition, True, sensitive_schema)
                    else:
                        visit(child, True, sensitive_schema)
                elif schema and key in ("allOf", "anyOf", "oneOf", "prefixItems"):
                    if not isinstance(child, list):
                        issues.append("invalid schema definition list")
                    else:
                        for definition in child:
                            visit(definition, True, sensitive_schema)
                elif schema and sensitive_schema and key in ("$ref", "$dynamicRef", "$recursiveRef"):
                    issues.append("unresolved sensitive schema reference")
                    visit(child)
                else:
                    if sensitive_key(str(key)) and child != "<REDACTED>" and child is not None:
                        issues.append("unredacted sensitive field")
                    visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str):
            text_issues(item)
    visit(value, schema_definition)
    return issues
