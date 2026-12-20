"""Pure passive byte and metadata correction; no capture, manifest refresh or executable main."""
from collections.abc import Iterator
import hashlib
import json
from pathlib import Path
import re
from typing import Any

peer = globals().get("__verified_peer__")
if not callable(peer):
    raise ImportError("Use the authenticated privacy-bootstrap-v6 loader")
privacy: Any = peer("protocol_trial")
paths: Any = peer("privacy_paths")
FIXTURE_PREFIX = privacy.FIXTURE_PREFIX
WINDOWS_USER_ROOT = paths.WINDOWS_USER_ROOT
PATH_FIELDS = paths.PATH_FIELDS
Json = dict[str, Any]
# ACP content-chunk streams that carry joined text; metadata digests keep the historical message-only scope.
CHUNK_KINDS = ("agent_message_chunk", "agent_thought_chunk", "user_message_chunk")
MESSAGE_KINDS = ("agent_message_chunk",)
# Methods that start or end an ACP turn for a session. Chunks of one id-less run never cross one.
TURN_METHODS = frozenset({"session/prompt", "session/cancel", "session/new", "session/fork"})
Edit = tuple[int, int, str]
root_edits = paths.root_edits
apply_edits = paths.apply_edits
redact_user_roots = paths.redact_user_roots
user_root_issues = paths.user_root_issues

def artifact_privacy_issues(value: Any, *, schema_definition: bool = False) -> list[str]:
    issues = privacy.privacy_issues(value, schema_definition=schema_definition) + user_root_issues(value)

    def visit(item: Any) -> None:
        if isinstance(item, str):
            if FIXTURE_PREFIX.search(item):
                issues.append("unredacted fixture root")
        elif isinstance(item, dict):
            for key, child in item.items():
                visit(str(key))
                visit(child)
        elif isinstance(item, list):
            for row in item:
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload")
                if not isinstance(payload, dict) or payload.get("method") != "session/update":
                    continue
                params = payload.get("params")
                update = params.get("update") if isinstance(params, dict) else None
                if not isinstance(params, dict) or not isinstance(update, dict):
                    issues.append("malformed ACP update")
                elif update.get("sessionUpdate") in CHUNK_KINDS:
                    content = update.get("content")
                    # Non-text blocks (image, audio, resource links) legitimately carry no text; their
                    # strings are still scanned row by row. A text block must carry a string.
                    if not isinstance(content, dict) or (
                            content.get("type", "text") == "text" and not isinstance(content.get("text"), str)):
                        issues.append("malformed ACP message content")
            for child in item:
                visit(child)
    visit(value)
    for chunks in message_chunks(value).values():
        joined = "".join(chunk["text"] for chunk in chunks)
        issues.extend(privacy.privacy_issues(joined))
        issues.extend(user_root_issues(joined))
        if FIXTURE_PREFIX.search(joined):
            issues.append("unredacted joined fixture root")
    return issues

def sanitize(value: Any, *, structured_path: bool = False, home: Path | None = None, work: Path | None = None) -> Any:
    """Visit each container once and carry path context through scalar/list values."""
    home = Path.home() if home is None else home
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            paths.reject_key(str(key), home=str(home), work=str(work) if work is not None else None)
            if privacy.privacy_issues(str(key)) or FIXTURE_PREFIX.search(str(key)):
                raise ValueError("Private JSON key cannot be retained or renamed")
            result[key] = "<REDACTED>" if privacy.sensitive_key(str(key)) else sanitize(item, structured_path=paths.path_context(key), home=home, work=work)
        return result
    if isinstance(value, list):
        return [sanitize(item, structured_path=structured_path, home=home, work=work) for item in value]
    if isinstance(value, str):
        value = paths.redact_user_roots(value, structured_path=structured_path, known_home=str(home))
        value = privacy.clean(value, home=home, work=work, structured_path=structured_path)
        return FIXTURE_PREFIX.sub("<FIXTURE_ROOT>", value)
    return value

def row_lists(value: Any) -> Iterator[list[Any]]:
    """Every list in a document, depth first, so rows are found however deeply they are nested."""
    if isinstance(value, list):
        yield value
        for child in value:
            yield from row_lists(child)
    elif isinstance(value, dict):
        for child in value.values():
            yield from row_lists(child)

def message_chunks(rows: Any, kinds: tuple[str, ...] = CHUNK_KINDS) -> dict[tuple[str, ...], list[Json]]:
    """Group chunks by kind, session, message id and turn, wherever the rows sit.

    A chunk without a message id has no message boundary of its own, so it joins the other
    id-less chunks of its kind and session only while no completed turn or other session update
    stands between them. Turn-starting methods and every non-joinable session update end that run,
    so unrelated text is never concatenated into a false root. Id-bearing chunks keep their own
    message identity and are never merged with an id-less run.
    """
    groups: dict[tuple[str, ...], list[Json]] = {}
    turn: dict[str, int] = {}
    for row in (item for rows_list in row_lists(rows) for item in rows_list):
        payload = row.get("payload") if isinstance(row, dict) else None
        if not isinstance(payload, dict):
            continue
        params: Any = payload.get("params")
        session = str(params.get("sessionId")) if isinstance(params, dict) and params.get("sessionId") is not None else ""
        if payload.get("method") != "session/update":
            if payload.get("method") in TURN_METHODS:
                turn[session] = turn.get(session, 0) + 1
            continue
        update: Any = params.get("update") if isinstance(params, dict) else None
        content = update.get("content") if isinstance(update, dict) and update.get("sessionUpdate") in kinds else None
        if not isinstance(content, dict) or content.get("type", "text") != "text" or not isinstance(content.get("text"), str):
            # Any other session update is a boundary an id-less run must not cross.
            turn[session] = turn.get(session, 0) + 1
            continue
        message_id = update.get("messageId", params.get("messageId"))
        key: tuple[str, ...]
        if message_id is None:
            key = (str(update.get("sessionUpdate")), session, "no-id", "turn:" + str(turn.get(session, 0)))
        else:
            key = (str(update.get("sessionUpdate")), session, "id:" + str(message_id))
        groups.setdefault(key, []).append(content)
    return groups

def chunk_edits(rows: Any, known_home: str | None = None) -> dict[int, list[Edit]]:
    """Map joined root spans back to the original content objects and offsets."""
    edits: dict[int, list[Edit]] = {}
    for chunks in message_chunks(rows).values():
        joined = "".join(chunk["text"] for chunk in chunks)
        matches = sorted(root_edits(joined, known_home=known_home)
                         + [(m.start(), m.end(), "<FIXTURE_ROOT>") for m in FIXTURE_PREFIX.finditer(joined)])
        # A fixture-like profile can overlap a user-root span. The enclosing root wins.
        nonoverlapping: list[Edit] = []
        for match in matches:
            if not nonoverlapping or match[0] >= nonoverlapping[-1][1]:
                nonoverlapping.append(match)
        matches = nonoverlapping
        if not matches:
            continue
        start = 0
        for chunk in chunks:
            end = start + len(chunk["text"])
            for left, right, marker in matches:
                if right <= start or left >= end:
                    continue
                edits.setdefault(id(chunk), []).append((max(left, start) - start, min(right, end) - start,
                                                        marker if left >= start else ""))
            start = end
    return edits

def normalize_message_chunks(rows: Any, known_home: str | None = None) -> int:
    """Redact joined roots without moving events or changing their metadata."""
    edits = chunk_edits(rows, known_home)
    changed = 0
    for chunks in message_chunks(rows).values():
        for chunk in chunks:
            if id(chunk) in edits:
                original = chunk["text"]
                chunk["text"] = apply_edits(original, edits[id(chunk)])
                changed += chunk["text"] != original
    return changed

def redact_recorded_bytes(data: bytes, *, ndjson: bool = False, known_home: str | None = None) -> bytes:
    """Passive root correction: retain every byte outside exact serialized root spans.

    Keys are rejected before writing. Joined ACP roots retain their original rows,
    and only the row containing a root's first character receives its marker.
    This does not invoke main(), recapture interfaces, rewrite ledgers or launch tools.
    """
    text = data.decode("utf-8")

    def unique_keys(pairs: list[tuple[str, Any]]) -> Json:
        result: Json = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON keys are not safe to correct")
            result[key] = value
        return result

    value = ([json.loads(line, object_pairs_hook=unique_keys) for line in text.splitlines() if line.strip()]
             if ndjson else json.loads(text, object_pairs_hook=unique_keys))
    joined_edits = chunk_edits(value, known_home)
    tokens = iter(re.finditer(r'"(?:\\.|[^"\\])*"', text))
    replacements: list[Edit] = []

    def string_token(original: str, edits: list[Edit]) -> None:
        token = next(tokens)
        if json.loads(token.group()) != original:
            raise ValueError("JSON string traversal did not match the recorded bytes")
        if not edits:
            return
        # Map decoded character offsets to original JSON escapes, including surrogate pairs.
        raw = token.group()
        offsets = [1]
        index = 1
        while index < len(raw) - 1:
            end = index + 1
            if raw[index] == "\\":
                end = index + (6 if raw[index + 1] == "u" else 2)
                if raw[index + 1] == "u" and 0xD800 <= int(raw[index + 2:end], 16) <= 0xDBFF:
                    if raw[end:end + 2] == "\\u" and 0xDC00 <= int(raw[end + 2:end + 6], 16) <= 0xDFFF:
                        end += 6
            offsets.append(end)
            index = end
        if len(offsets) != len(original) + 1:
            raise ValueError("Ambiguous JSON character offsets")
        for left, right, marker in edits:
            replacements.append((token.start() + offsets[left], token.start() + offsets[right],
                                 json.dumps(marker, ensure_ascii=True)[1:-1]))

    def walk(item: Any, overrides: list[Edit] | None = None, *, structured_path: bool = False) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if WINDOWS_USER_ROOT.search(key) or privacy.privacy_issues(key) or FIXTURE_PREFIX.search(key):
                    raise ValueError("Windows user roots in JSON keys require explicit rejection")
                string_token(key, [])
                walk(child, joined_edits.get(id(item)) if key == "text" else None, structured_path=key in PATH_FIELDS)
        elif isinstance(item, list):
            for child in item:
                walk(child, structured_path=structured_path)
        elif isinstance(item, str):
            string_token(item, root_edits(item, structured_path=structured_path, known_home=known_home) if overrides is None else overrides)

    walk(value)
    return apply_edits(text, sorted(replacements)).encode("utf-8")

def metadata_digest(rows: list[Json], *, redact_sensitive: bool = True, redact_user_paths: bool = True,
                    known_home: str | None = None) -> str:
    metadata = json.loads(json.dumps(rows))
    for chunks in message_chunks(metadata, MESSAGE_KINDS).values():
        for chunk in chunks:
            chunk["text"] = "<AGENT_MESSAGE_TEXT>"
    if redact_user_paths:
        # Canonicalize joined roots and fixtures in the same way normalize_message_chunks rewrites
        # them, so the digest is invariant under that correction and corrected thought/user split
        # roots round-trip through the privacy ledger instead of colliding with it.
        edits = chunk_edits(metadata, known_home)
        for chunks in message_chunks(metadata).values():
            for chunk in chunks:
                if id(chunk) in edits:
                    chunk["text"] = apply_edits(chunk["text"], edits[id(chunk)])
        metadata = redact_user_roots(metadata, known_home=known_home)
    if redact_sensitive:
        metadata = privacy.clean(metadata)
    return hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=True).encode("utf-8")).hexdigest()

def canonicalize_user_root_metadata(record: Json, rows: list[Json], known_home: str | None = None) -> None:
    """Check the old protected digest before extending its approved root canonicalization."""
    if len(rows) != record["event_count"]:
        raise ValueError("User-root correction changed the protected event count")
    if "user_root_redaction" not in record:
        old_digest = metadata_digest(rows, redact_user_paths=False)
        if old_digest != record["metadata_sha256"]:
            raise ValueError("Pre-correction metadata did not match the checked privacy ledger")
        record["pre_user_root_metadata_sha256"] = old_digest
        record["metadata_sha256"] = metadata_digest(rows, known_home=known_home)
        record["user_root_redaction"] = "Windows profile roots canonicalized; pre-correction metadata checked and retained"
    elif metadata_digest(rows, known_home=known_home) != record["metadata_sha256"]:
        raise ValueError("Canonical user-root metadata did not match the privacy ledger")
