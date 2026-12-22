"""Passive real-file regressions; no model, protocol, reviewer, network or native runtime calls."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
V5_MANIFEST = "dc188504f02206f61874596fc423681ea9f0957e287ff054743d105844e30da2"


def require(value: object, message: str) -> None:
    if not value:
        raise RuntimeError(message)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_file(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Loader unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def rejected(action: Any) -> None:
    try:
        action()
    except (ValueError, AssertionError, RuntimeError, ImportError):
        return
    raise RuntimeError("Unsafe negative control accepted")


def index(folder: Path, name: str = "manifest.privacy-v6.json") -> str:
    rows = []
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name != name:
            data = path.read_bytes()
            rows.append({"path": path.relative_to(folder).as_posix(), "bytes": len(data), "sha256": sha(data)})
    data = json.dumps(rows, indent=2).encode() + b"\n"
    (folder / name).write_bytes(data)
    return sha(data)


def row(text: str, n: int) -> dict[str, Any]:
    return {"sequence": n, "direction": "recv", "payload": {"method": "session/update", "params": {
        "sessionId": "synthetic-session", "update": {"sessionUpdate": "agent_message_chunk", "messageId": "synthetic-message",
                                                    "content": {"type": "text", "text": text}}}}}


def privacy_tests(old: Any, new: Any, validator: Any) -> dict[str, Any]:
    root = "R:" + "/Users/" + "SyntheticPerson"
    token = "ya29." + "SYNTHETIC_REVIEW_CONTROL"
    fixture = "windows-protocol-" + "T708-synthetic_control"
    old_key = old.sanitize({token: "keep"}) == {token: "keep"}
    old_fixture = old.sanitize({fixture: "keep"}) == {fixture: "keep"}
    require(old_key and old_fixture, "Frozen key failures not reproduced")
    key_cases = [token, fixture, root, "<HOME>", "safe"]
    for key in key_cases[:3]:
        for value in ({key: "keep"}, {"nested": [{key: "keep"}, {"<HOME>": "keep"}]}):
            rejected(lambda value=value: new.sanitize(value))
            rejected(lambda value=value: new.privacy.clean(value, home=Path(root)))
            require(new.artifact_privacy_issues(value), "Key scanner missed control")
            rejected(lambda value=value: new.redact_recorded_bytes(json.dumps(value).encode()))
    require(new.sanitize({"safe": "keep", "password": "synthetic opaque"}) == {"safe": "keep", "password": "<REDACTED>"}, "Sensitive value masking")

    old_suffix_count = 0
    old_known_suffix_count = 0
    variants = [";Suffix", "=Suffix", ")Suffix", "]Suffix", "}Suffix", ", Suffix", " (Suffix", " Suffix", "'Suffix", "-Suffix"]
    count = 0
    for suffix in variants:
        sample = root + suffix
        try:
            output = old.sanitize(sample)
            old_suffix_count += output.startswith("<HOME>") and bool(output[len("<HOME>"):])
        except ValueError:
            pass
        try:
            output = old.privacy.clean(sample, home=Path(root))
            old_known_suffix_count += output.startswith("<HOME>") and bool(output[len("<HOME>"):])
        except ValueError:
            pass
        try:
            output = new.sanitize(sample, home=Path(root))
            require(output == "<HOME>", "Generic redaction leaked a suffix")
        except ValueError:
            pass
        try:
            output = new.privacy.clean(sample, home=Path(root))
            require(output == sample, "Known-home prefix leaked foreign suffix")
            require(new.artifact_privacy_issues(output), "Foreign root became undetectable")
        except ValueError:
            pass
        typed = new.sanitize({"path": sample + "/file", "note": "keep"}, home=Path(root))
        require(typed == {"path": "<HOME>/file", "note": "keep"}, "Typed full component lost")
        require(new.sanitize(typed, home=Path(root)) == typed, "Idempotence")
        count += 1
    require(old_suffix_count >= 5 and old_known_suffix_count >= 5, "Frozen suffix failures not reproduced")
    for name in ("SyntheticPerson", "O'Brien", "'Synthetic'", "Synthetic Space", "Synthetic;Tail", "Synthetic=Tail", "Synthetic)Tail"):
        for separator in ("/", "\\", "//", "\\\\"):
            for case in ("Users", "uSeRs"):
                path = "R:" + separator + case + separator + name
                require(new.sanitize({"path": path + separator + "file"})["path"] == "<HOME>" + separator + "file", "Typed case/separator/name")
                if name in ("SyntheticPerson", "O'Brien", "Synthetic Space"):
                    require(new.sanitize("path:" + path + separator + "file") == "path:<HOME>" + separator + "file", "Free text with explicit path suffix")
                else:
                    rejected(lambda path=path, separator=separator: new.sanitize("path:" + path + separator + "file"))
                known = new.privacy.clean(path, home=Path(path), structured_path=True)
                require(known == "<HOME>", "Exact known root")
                count += 1
    for sample, expected in (("path:" + root, "path:<HOME>"), ("'" + root + "'", "'<HOME>'"),
                             ("(" + root + ")", "(<HOME>)"), (root + ".", "<HOME>."),
                             (root + ":annotation", "<HOME>:annotation"), (root + "\tannotation", "<HOME>\tannotation"),
                             (root + "/file; note=keep", "<HOME>/file; note=keep")):
        require(new.sanitize(sample) == expected, "Unambiguous syntax lost")
        count += 1
    negatives = ("ordinary annotation; path=relative", "Users are ordinary text", "R:Users/Synthetic", "prefixR:" + "/Users" + "/Synthetic", "passwords are not paths", "schema fields: type, default, properties")
    for sample in negatives:
        require(new.sanitize(sample) == sample and not new.artifact_privacy_issues(sample), "Ordinary safe text changed")
    nested = {"outer": [{"path": root + " Space/file", "argv": [root + " Space/file"]}], "safe": ["one", "two"]}
    clean_code = new.privacy.clean.__code__
    calls = 0

    def trace(frame: Any, event: str, argument: Any) -> None:
        nonlocal calls
        if event == "call" and frame.f_code is clean_code:
            calls += 1
    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        corrected = new.sanitize(nested)
    finally:
        sys.setprofile(previous)
    require(calls == 4 and corrected == {"outer": [{"path": "<HOME>/file", "argv": ["<HOME>/file"]}], "safe": ["one", "two"]}, "Single traversal or structured list context")
    a = [row("keep", 1), {"path": root + "/file", "note": "annotation A"}]
    b = [row("keep", 1), {"path": root + "/file", "note": "annotation B"}]
    require(new.metadata_digest(a) != new.metadata_digest(b), "Distinct annotations collapsed")
    for device in ("//?/", "\\\\?\\", "//./"):
        value = {"path": device + root + "/file"}
        require(new.metadata_digest([value]) == new.metadata_digest([new.sanitize(value)]), "Device metadata mismatch")

    chunks = 0
    for sample in (root, "R:" + "/Users" + "/O'Brien", token, fixture):
        for split in range(1, len(sample)):
            records = [row(sample[:split], 1), row(sample[split:], 2)]
            require(new.artifact_privacy_issues(records), "Joined scanner missed split")
            before = new.metadata_digest(records)
            if sample in (token,):
                # Secret rewriting is deliberately separate; detection must never hide joined secrets.
                chunks += 1
                continue
            data = ("\r\n".join(json.dumps(item, ensure_ascii=True) for item in records) + "\r\n").encode()
            if sample == fixture:
                new.normalize_message_chunks(records)
                require(not new.artifact_privacy_issues(records), "Joined fixture normalization")
            else:
                fixed = new.redact_recorded_bytes(data, ndjson=True)
                require(fixed.count(b"\r\n") == 2 and new.redact_recorded_bytes(fixed, ndjson=True) == fixed, "CRLF/idempotence")
                corrected = [json.loads(line) for line in fixed.splitlines()]
                require(before == new.metadata_digest(corrected), "Chunk metadata/order changed")
                require(not new.artifact_privacy_issues(corrected), "Joined root remains")
            chunks += 1
    safe = b'{ "ordinary" : "\\u0061 safe", "number":1.00 }\r\n'
    require(new.redact_recorded_bytes(safe) == safe, "Byte-exact negative control")
    annotated = ('{ "text" : "' + root + '/file; note=keep", "number":1.00 }\r\n').encode()
    require(new.redact_recorded_bytes(annotated) == annotated.replace(root.encode(), b"<HOME>"), "Non-root annotation bytes changed")
    shapes: list[Any] = [None, [], "bad", 1]
    for shape in shapes:
        require(new.artifact_privacy_issues([{"payload": {"method": "session/update", "params": shape}}]), "Malformed ACP params")
        require(new.artifact_privacy_issues([{"payload": {"method": "session/update", "params": {"update": shape}}}]), "Malformed ACP update")
        require(new.artifact_privacy_issues([{"payload": {"method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": shape}}}}]), "Malformed ACP content")

    schema_count = 0
    for keyword in ("anyOf", "allOf", "oneOf", "prefixItems", "items", "additionalItems", "additionalProperties", "contains", "not", "if", "then", "else", "propertyNames", "unevaluatedProperties", "unevaluatedItems", "contentSchema"):
        definition: Any = {"default": "opaque synthetic secret"}
        if keyword in ("anyOf", "allOf", "oneOf", "prefixItems"):
            definition = [definition]
        document: Any = {"properties": {"password": {keyword: definition}}}
        require(new.artifact_privacy_issues(document, schema_definition=True), "Sensitive schema context dropped")
        schema_count += 1
    document = {"$schema": "https://json-schema.org/draft/2020-12/schema", "password": {"default": "opaque"}}
    require(not validator.schema_context("schema.json", json.dumps(document).encode()), "Header self-opt-in")
    require(new.artifact_privacy_issues(document), "Forged schema header suppressed secret")
    old_schema = {"properties": {"password": {"anyOf": [{"default": "opaque synthetic secret"}]}}}
    require(not old.artifact_privacy_issues(old_schema, schema_definition=True), "Frozen combinator failure not reproduced")
    require(not new.artifact_privacy_issues({"properties": {"password": {"type": "string"}}}, schema_definition=True), "Legitimate schema literal rejected")
    require(new.artifact_privacy_issues({"properties": {"password": {"$ref": "#/$defs/text"}}}, schema_definition=True), "Unresolved sensitive reference")
    for literal in ("default", "const", "examples", "enum"):
        for keyword in ("allOf", "anyOf", "oneOf"):
            literal_value: Any = ["opaque synthetic"] if literal in ("examples", "enum") else "opaque synthetic"
            nested_definition = {"properties": {"nested": {"items": {literal: literal_value}}}}
            document = {"properties": {"password": {keyword: [nested_definition]}}}
            require(new.artifact_privacy_issues(document, schema_definition=True), "Nested inherited schema sensitivity")
            schema_count += 1
    require(not hasattr(new, "main") and not hasattr(new, "refresh_manifest") and not hasattr(new.privacy, "start_trial"), "Executable native surface remains")
    return {"old_secret_and_fixture_key_failures": 2, "old_suffix_leaks": old_suffix_count, "old_known_home_suffix_leaks": old_known_suffix_count, "old_schema_combinator_failure": True,
            "path_cases": count, "split_boundaries": chunks, "schema_combinators": schema_count, "negative_controls": len(negatives),
            "single_pass_scalar_calls": calls, "crlf_and_nonroot_bytes_preserved": True}


def kind_row(text: str, n: int, kind: str) -> dict[str, Any]:
    result = row(text, n)
    result["payload"]["params"]["update"]["sessionUpdate"] = kind
    return result


def v6_tests(old5: Any, new: Any) -> dict[str, Any]:
    """Frozen v5 failures and their v6 corrections, through real helper calls."""
    root = "R:" + "/Users/" + "SyntheticPerson"
    home = Path(root)
    old_collisions = 0
    for first, second in ((" alpha", " beta"), (", alpha", ", beta"), (" (alpha)", " (beta)"), (";alpha", ";beta")):
        a, b = {"cwd": root + first}, {"cwd": root + second}
        require(old5.sanitize(a, home=home) == old5.sanitize(b, home=home) == {"cwd": "<HOME>"}, "Frozen typed annotation collision not reproduced")
        require(old5.metadata_digest([old5.sanitize(a, home=home)]) == old5.metadata_digest([old5.sanitize(b, home=home)]), "Frozen digest collision")
        old_collisions += 1
        rejected(lambda a=a: new.sanitize(a, home=home))
        rejected(lambda b=b: new.sanitize(b, home=home))
        rejected(lambda a=a: new.redact_recorded_bytes(json.dumps(a).encode()))
    accepted = {root: "<HOME>", root + "/file": "<HOME>/file", root + " alpha/file": "<HOME>/file", root + ".hidden": "<HOME>"}
    for source, expected in accepted.items():
        require(new.sanitize({"cwd": source}, home=home) == {"cwd": expected}, "Legitimate typed path changed")
    spaced = Path("R:" + "/Users/" + "Synthetic Space")
    require(new.sanitize({"cwd": str(spaced).replace("\\", "/")}, home=spaced) == {"cwd": "<HOME>"}, "Exact known spaced home rejected")
    for note in ("annotation A", "annotation B"):
        require(new.sanitize({"cwd": root + "/file", "note": note}, home=home) == {"cwd": "<HOME>/file", "note": note}, "Separate annotation changed")
    require(new.metadata_digest([{"cwd": root + "/file", "note": "A"}]) != new.metadata_digest([{"cwd": root + "/file", "note": "B"}]), "Distinct annotations collapsed")
    old_misses = 0
    kind_boundaries = 0
    for kind in new.CHUNK_KINDS:
        for sample in (root, "R:" + "/Users" + "/O'Brien", "R:\\" + "Users\\SyntheticPerson\\file"):
            for split in range(1, len(sample)):
                records = [kind_row(sample[:split], 1, kind), kind_row(sample[split:], 2, kind)]
                if kind != "agent_message_chunk":
                    old_misses += not old5.artifact_privacy_issues(records)
                require(new.artifact_privacy_issues(records), "Joined chunk scanner missed split")
                data = ("\r\n".join(json.dumps(item, ensure_ascii=True) for item in records) + "\r\n").encode()
                fixed = new.redact_recorded_bytes(data, ndjson=True)
                require(fixed.count(b"\r\n") == 2 and new.redact_recorded_bytes(fixed, ndjson=True) == fixed, "CRLF/idempotence")
                corrected = [json.loads(line) for line in fixed.splitlines()]
                require(not new.artifact_privacy_issues(corrected), "Joined chunk root remains")
                joined = "".join(item["payload"]["params"]["update"]["content"]["text"] for item in corrected)
                require(joined.count("<HOME>") == 1 and "Users" not in joined and "SyntheticPerson" not in joined, "Joined replacement shape")
                for before, after in zip(records, corrected, strict=True):
                    for key in ("sequence", "direction"):
                        require(before[key] == after[key], "Row metadata changed")
                    left, right = before["payload"]["params"]["update"], after["payload"]["params"]["update"]
                    require({k: v for k, v in left.items() if k != "content"} == {k: v for k, v in right.items() if k != "content"}, "Update identity changed")
                kind_boundaries += 1
    require(old_misses > 0, "Frozen non-message chunk bypass not reproduced")
    mixed = [kind_row("R:/Users/", 1, "agent_thought_chunk"), kind_row("SyntheticPerson", 2, "agent_message_chunk")]
    require(not new.artifact_privacy_issues(mixed), "Different chunk kinds were joined")
    safe = [kind_row("ordinary ", 1, "agent_thought_chunk"), kind_row("annotation; path=relative", 2, "agent_thought_chunk")]
    data = ("\r\n".join(json.dumps(item, ensure_ascii=True) for item in safe) + "\r\n").encode()
    require(new.redact_recorded_bytes(data, ndjson=True) == data and not new.artifact_privacy_issues(safe), "Ordinary chunk text changed")
    for kind in new.CHUNK_KINDS:
        kept = [kind_row("keep", 1, kind)]
        require(new.metadata_digest(kept) == old5.metadata_digest(kept), "Historical metadata digest scope changed")
    return {"old_typed_annotation_collisions": old_collisions, "old_non_message_chunk_misses": old_misses,
            "chunk_kinds": len(new.CHUNK_KINDS), "kind_split_boundaries": kind_boundaries, "typed_accepts": len(accepted) + 1,
            "distinct_annotation_digests": True, "message_only_metadata_scope_preserved": True}


def ndjson(records: list[dict[str, Any]], newline: str = "\r\n", final: bool = True) -> bytes:
    text = newline.join(json.dumps(item, ensure_ascii=True) for item in records)
    return (text + (newline if final else "")).encode()


def idless(text: str, number: int, kind: str) -> dict[str, Any]:
    item = kind_row(text, number, kind)
    del item["payload"]["params"]["update"]["messageId"]
    return item


def v6_extended_tests(old5: Any, new: Any) -> dict[str, Any]:
    """Annotation variants, three-way splits, interleaving, missing ids, non-text blocks, escapes, fixtures."""
    root = "R:" + "/Users/" + "SyntheticPerson"
    home = Path(root)
    spaced_root = "R:" + "/Users/" + "Synthetic Space"
    counts = {"typed_preserved_annotations": 0, "typed_annotation_rejections": 0, "typed_trailing_period_cases": 0, "typed_directory_name_cases": 0,
              "known_home_byte_cases": 0, "three_way_boundaries": 0, "interleaved_cases": 0, "missing_id_cases": 0,
              "non_text_cases": 0, "line_ending_cases": 0, "escaped_char_cases": 0, "fixture_boundaries": 0,
              "old_fixture_chunk_misses": 0, "nested_group_cases": 0, "old_nested_leaks": 0, "nested_negative_cases": 0,
              "turn_boundary_cases": 0, "canonical_round_trip_cases": 0}
    for suffix in (" alpha", ", alpha", " (alpha)", ";alpha", "=alpha", " alpha beta"):
        rejected(lambda suffix=suffix: new.sanitize({"cwd": root + suffix}, home=home))
        rejected(lambda suffix=suffix: new.redact_recorded_bytes(json.dumps({"cwd": root + suffix}).encode()))
        counts["typed_annotation_rejections"] += 1
    # A control character ends the profile component, so an annotation after it is preserved, never swallowed.
    tab_a = new.sanitize({"cwd": root + "\talpha"}, home=home)
    tab_b = new.sanitize({"cwd": root + "\tbeta"}, home=home)
    require(tab_a == {"cwd": "<HOME>\talpha"} and tab_b == {"cwd": "<HOME>\tbeta"}, "Control-separated annotation lost")
    require(new.metadata_digest([tab_a]) != new.metadata_digest([tab_b]), "Control-separated annotation digests collapsed")
    counts["typed_preserved_annotations"] = 2
    for period, expected in ((".", "<HOME>."), ("..", "<HOME>..")):
        require(new.sanitize({"cwd": root + period}, home=home) == {"cwd": expected}, "Trailing period dropped")
        require(old5.sanitize({"cwd": root + period}, home=home) == {"cwd": "<HOME>"}, "Frozen period collapse not reproduced")
        counts["typed_trailing_period_cases"] += 1
    require(new.metadata_digest([{"cwd": root + "."}]) != new.metadata_digest([{"cwd": root}]), "Trailing period digest collapsed")
    # A component followed by a path separator is a directory name, not an annotation: it is replaced whole
    # and never leaks; all foreign directory names intentionally share one marker.
    for name in ("Name, alpha", "Name, beta", "Name (alpha); x"):
        out = new.sanitize({"cwd": "R:" + "/Users/" + name + "/file"}, home=home)
        require(out == {"cwd": "<HOME>/file"} and "alpha" not in json.dumps(out), "Typed directory name leaked")
        counts["typed_directory_name_cases"] += 1
    data = json.dumps({"cwd": spaced_root}).encode()
    rejected(lambda: new.redact_recorded_bytes(data))
    require(new.redact_recorded_bytes(data, known_home=spaced_root) == data.replace(spaced_root.encode(), b"<HOME>"), "Known home bytes")
    rejected(lambda: new.metadata_digest([{"cwd": spaced_root}]))
    require(new.metadata_digest([{"cwd": spaced_root}], known_home=spaced_root) == new.metadata_digest([{"cwd": "<HOME>"}]), "Known home digest")
    rows_known = [{"cwd": spaced_root}]
    record = {"event_count": 1, "metadata_sha256": new.metadata_digest([{"cwd": "<HOME>"}]), "user_root_redaction": "recorded"}
    new.canonicalize_user_root_metadata(record, rows_known, known_home=spaced_root)
    rejected(lambda: new.canonicalize_user_root_metadata(record, rows_known))
    chunk_rows = [kind_row(spaced_root[:12], 1, "agent_thought_chunk"), kind_row(spaced_root[12:], 2, "agent_thought_chunk")]
    rejected(lambda: new.normalize_message_chunks(chunk_rows))
    require(new.normalize_message_chunks(chunk_rows, known_home=spaced_root) == 2, "Known home chunk correction")
    counts["known_home_byte_cases"] = 5
    sample = root + "/f"
    for kind in new.CHUNK_KINDS:
        for first in range(1, len(sample) - 1):
            for second in range(first + 1, len(sample)):
                parts = [sample[:first], sample[first:second], sample[second:]]
                records = [kind_row(text, number, kind) for number, text in enumerate(parts, 1)]
                require(new.artifact_privacy_issues(records) or parts[0] != "R:", "Three-way split missed")
                fixed = new.redact_recorded_bytes(ndjson(records), ndjson=True)
                corrected = [json.loads(line) for line in fixed.splitlines()]
                joined = "".join(item["payload"]["params"]["update"]["content"]["text"] for item in corrected)
                require(joined == "<HOME>/f" and not new.artifact_privacy_issues(corrected), "Three-way correction")
                require(new.redact_recorded_bytes(fixed, ndjson=True) == fixed and len(corrected) == 3, "Three-way idempotence")
                counts["three_way_boundaries"] += 1
    for kind in new.CHUNK_KINDS:
        stream = [kind_row("R:" + "/Users" + "/Synth", 1, kind), kind_row("ordinary ", 2, kind), kind_row("eticPerson/f", 3, kind), kind_row("text", 4, kind)]
        stream[0]["payload"]["params"]["update"]["messageId"] = "message-a"
        stream[2]["payload"]["params"]["update"]["messageId"] = "message-a"
        stream[1]["payload"]["params"]["update"]["messageId"] = "message-b"
        stream[3]["payload"]["params"]["update"]["messageId"] = "message-b"
        require(new.artifact_privacy_issues(stream), "Interleaved split missed")
        corrected = [json.loads(line) for line in new.redact_recorded_bytes(ndjson(stream), ndjson=True).splitlines()]
        texts = ["".join(item["payload"]["params"]["update"]["content"]["text"] for item in corrected if item["sequence"] in group) for group in ((1, 3), (2, 4))]
        require(texts == ["<HOME>/f", "ordinary text"] and not new.artifact_privacy_issues(corrected), "Interleaved correction")
        counts["interleaved_cases"] += 1
    for kind in new.CHUNK_KINDS:
        run = [idless("R:/Users/", 1, kind), idless("SyntheticPerson/f", 2, kind)]
        require(new.artifact_privacy_issues(run), "Id-less run not joined")
        corrected = [json.loads(line) for line in new.redact_recorded_bytes(ndjson(run), ndjson=True).splitlines()]
        require("".join(item["payload"]["params"]["update"]["content"]["text"] for item in corrected) == "<HOME>/f", "Id-less correction")
        broken = [idless("R:/Users/", 1, kind), {"sequence": 2, "direction": "recv", "payload": {"method": "other"}}, idless("SyntheticPerson/f", 3, kind)]
        require(new.artifact_privacy_issues(broken), "Interrupted id-less root split accepted")
        corrected = [json.loads(line) for line in new.redact_recorded_bytes(ndjson(broken), ndjson=True).splitlines()]
        require(corrected[1] == broken[1] and not new.artifact_privacy_issues(corrected), "Interrupted id-less correction")
        require("".join(item["payload"]["params"]["update"]["content"]["text"] for item in corrected if item["sequence"] != 2) == "<HOME>/f", "Interrupted id-less joined text")
        secret = "ya29." + "SYNTHETIC_REVIEW_CONTROL"
        for cut in range(1, len(secret)):
            credential = [idless(secret[:cut], 1, kind), {"sequence": 2, "direction": "recv", "payload": {"method": "other"}}, idless(secret[cut:], 3, kind)]
            require(new.artifact_privacy_issues(credential), "Interrupted id-less credential split accepted")
            counts["missing_id_cases"] += 1
        other = idless("SyntheticPerson/f", 3, kind)
        other["payload"]["params"]["sessionId"] = "synthetic-other-session"
        require(not new.artifact_privacy_issues([idless("R:/Users/", 1, kind), other]), "Different sessions were joined")
        literal = [idless("R:/Users/", 1, kind), kind_row("SyntheticPerson/f", 2, kind)]
        literal[1]["payload"]["params"]["update"]["messageId"] = "None"
        require(not new.artifact_privacy_issues(literal), "Literal None id grouped with missing id")
        counts["missing_id_cases"] += 1
    blocks = [{"type": "resource_link", "uri": "file:///synthetic/doc.txt", "name": "doc"}, {"type": "image", "data": "AAAA", "mimeType": "image/png"},
              {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"}, {"type": "resource", "resource": {"uri": "file:///synthetic/a", "text": "ordinary"}}]
    for kind in ("agent_thought_chunk", "user_message_chunk", "agent_message_chunk"):
        for block in blocks:
            item = kind_row("x", 1, kind)
            item["payload"]["params"]["update"]["content"] = block
            require(not new.artifact_privacy_issues([item]), "Non-text block flagged")
            blob = ndjson([item])
            require(new.redact_recorded_bytes(blob, ndjson=True) == blob, "Non-text block bytes changed")
            counts["non_text_cases"] += 1
        bad = kind_row("x", 1, kind)
        del bad["payload"]["params"]["update"]["content"]["text"]
        require(new.artifact_privacy_issues([bad]), "Text block without text accepted")
        rooted = kind_row("x", 1, kind)
        rooted["payload"]["params"]["update"]["content"] = {"type": "resource_link", "uri": root + "/f", "name": "doc"}
        require(new.artifact_privacy_issues([rooted]), "Root in non-text block missed")
        fixed = new.redact_recorded_bytes(ndjson([rooted]), ndjson=True)
        require(root.encode() not in fixed and b"<HOME>/f" in fixed, "Root in non-text block not corrected")
        counts["non_text_cases"] += 2
    split = [kind_row(root[:10], 1, "user_message_chunk"), kind_row(root[10:] + "/f", 2, "user_message_chunk")]
    for newline, final in (("\n", True), ("\n", False), ("\r\n", False), ("\r\n", True)):
        blob = ndjson(split, newline, final)
        fixed = new.redact_recorded_bytes(blob, ndjson=True)
        require(fixed.endswith(newline.encode()) == final and fixed.count(newline.encode()) == (2 if final else 1), "Line endings changed")
        require(new.redact_recorded_bytes(fixed, ndjson=True) == fixed and not new.artifact_privacy_issues([json.loads(x) for x in fixed.splitlines()]), "Line ending idempotence")
        counts["line_ending_cases"] += 1
    for prefix in ("\u00e9", "\U0001F600", "\u4e2d\u6587"):
        records = [kind_row(prefix + " " + root[:10], 1, "agent_thought_chunk"), kind_row(root[10:] + "/f", 2, "agent_thought_chunk")]
        fixed = new.redact_recorded_bytes(ndjson(records), ndjson=True)
        corrected = [json.loads(line) for line in fixed.splitlines()]
        joined = "".join(item["payload"]["params"]["update"]["content"]["text"] for item in corrected)
        require(joined == prefix + " <HOME>/f" and fixed.count(b"\\u") >= (1 if prefix != "\U0001F600" else 2), "Escaped characters changed")
        counts["escaped_char_cases"] += 1
    fixture = "windows-protocol-" + "T708-synthetic_control"
    for kind in new.CHUNK_KINDS:
        for cut in range(1, len(fixture)):
            records = [kind_row(fixture[:cut], 1, kind), kind_row(fixture[cut:], 2, kind)]
            old_records = json.loads(json.dumps(records))
            if kind != "agent_message_chunk":
                counts["old_fixture_chunk_misses"] += old5.normalize_message_chunks(old_records) == 0
            require(new.artifact_privacy_issues(records), "Fixture split missed")
            new.normalize_message_chunks(records)
            joined = "".join(item["payload"]["params"]["update"]["content"]["text"] for item in records)
            require(joined == "<FIXTURE_ROOT>" and not new.artifact_privacy_issues(records), "Fixture correction")
            counts["fixture_boundaries"] += 1
    require(counts["old_fixture_chunk_misses"] > 0, "Frozen fixture chunk bypass not reproduced")

    def nested_row(text: str, number: int, session: str = "synthetic-session") -> dict[str, Any]:
        item = kind_row(text, number, "agent_message_chunk")
        item["payload"]["params"]["sessionId"] = session
        return item

    head_row, tail_row = nested_row("R:/Use", 1), nested_row("rs/SyntheticPerson/f", 2)
    shapes: dict[str, Any] = {"dict_wrapped": {"events": [head_row, tail_row]}, "list_in_list": [[head_row], [tail_row]],
                              "sibling_keys": {"first": [head_row], "second": [tail_row]},
                              "deep": {"result": {"pages": [{"events": [head_row]}, {"events": [tail_row]}]}}}
    for name, shape in shapes.items():
        blob = json.dumps(shape, ensure_ascii=True).encode()
        counts["old_nested_leaks"] += b"SyntheticPerson" in old5.redact_recorded_bytes(blob)
        require(new.artifact_privacy_issues(shape), "Nested split missed: " + name)
        fixed = new.redact_recorded_bytes(blob)
        require(b"SyntheticPerson" not in fixed and b"Users" not in fixed and new.redact_recorded_bytes(fixed) == fixed, "Nested correction: " + name)
        require(not new.artifact_privacy_issues(json.loads(fixed)), "Nested root remains: " + name)
        require(new.metadata_digest([shape]) == new.metadata_digest([json.loads(fixed)]), "Nested metadata digest changed: " + name)
        counts["nested_group_cases"] += 1
    require(counts["old_nested_leaks"] > 0, "Frozen nested bypass not reproduced")
    preserved = b'{ "note" : "keep  me" , "events": ' + json.dumps([head_row, tail_row]).encode() + b' }\r\n'
    fixed = new.redact_recorded_bytes(preserved)
    require(fixed.startswith(b'{ "note" : "keep  me" , "events": ') and fixed.endswith(b' }\r\n') and b"SyntheticPerson" not in fixed, "Nested byte preservation")
    counts["nested_group_cases"] += 1
    apart = {"a": [nested_row("R:/Use", 1, "synthetic-one")], "b": [nested_row("rs/SyntheticPerson/f", 2, "synthetic-two")]}
    blob = json.dumps(apart).encode()
    require(not new.artifact_privacy_issues(apart) and new.redact_recorded_bytes(blob) == blob, "Different sessions joined across containers")
    ordinary = {"events": [nested_row("ordinary ", 1), nested_row("annotation; path=relative", 2)], "note": "keep"}
    blob = json.dumps(ordinary).encode()
    require(not new.artifact_privacy_issues(ordinary) and new.redact_recorded_bytes(blob) == blob, "Ordinary nested text changed")
    counts["nested_negative_cases"] += 2
    # An id-less run must not cross a completed ACP turn: the two unrelated halves would otherwise
    # concatenate into a root and be rewritten. A run interrupted by a non-turn row still joins.
    for kind in new.CHUNK_KINDS:
        turn_split = [idless("R:/Use", 1, kind),
                      {"sequence": 2, "direction": "recv", "payload": {"method": "session/prompt", "params": {"sessionId": "synthetic-session"}}},
                      idless("rs/ordinary-annotation", 3, kind)]
        blob = ndjson(turn_split)
        require(new.redact_recorded_bytes(blob, ndjson=True) == blob, "Id-less run crossed a completed turn")
        require(not new.artifact_privacy_issues(turn_split), "Turn-separated id-less text flagged")
        counts["turn_boundary_cases"] += 1
    # A corrected split root in any chunk kind round-trips through the privacy ledger digest,
    # both with a message id and id-less, so canonicalization never collides with the ledger.
    for kind in new.CHUNK_KINDS:
        for mid in (None, "canonical-round-trip"):
            split_rows = [kind_row("R:/Use", 1, kind), kind_row("rs/SyntheticPerson/f", 2, kind)]
            for row in split_rows:
                update = row["payload"]["params"]["update"]
                if mid is None:
                    update.pop("messageId", None)
                else:
                    update["messageId"] = mid
            record = {"metadata_sha256": new.metadata_digest(split_rows, redact_sensitive=False, redact_user_paths=False), "event_count": 2}
            new.canonicalize_user_root_metadata(record, split_rows)
            new.normalize_message_chunks(split_rows)
            split_rows = [new.sanitize(row) for row in split_rows]
            require(new.metadata_digest(split_rows) == record["metadata_sha256"], "Corrected split root did not round-trip")
            new.canonicalize_user_root_metadata(record, split_rows)
            counts["canonical_round_trip_cases"] += 1
    return counts


def loader_tests(boot: Any, scratch: Path, digest: str) -> dict[str, Any]:
    sentinel = scratch / "execution-sentinel.txt"
    injected = b'\nfrom pathlib import Path\nPath(' + repr(str(sentinel)).encode() + b').write_text("unexpected execution")\n'
    # Actual old loader behavior on disposable copies: module code runs before payload authentication.
    old = scratch / "old"
    shutil.copytree(ROOT / "privacy-v4", old)
    with (old / "validate_evidence.py").open("ab") as stream:
        stream.write(injected)
    load_file("frozen_v4_pre_auth_reproduction", old / "validate_evidence.py")
    require(sentinel.read_text() == "unexpected execution", "Frozen pre-auth execution not reproduced")
    sentinel.unlink()
    count = 0
    for name in sorted(boot.AuthenticatedModules.NAMES):
        copy = scratch / ("tamper-" + name)
        shutil.copytree(ROOT / "privacy-v6", copy)
        with (copy / (name + ".py")).open("ab") as stream:
            stream.write(injected)
        rejected(lambda copy=copy: boot.AuthenticatedModules(copy, digest))
        require(not sentinel.exists(), "Tampered module executed before auth")
        count += 1
    copy = scratch / "post-auth"
    shutil.copytree(ROOT / "privacy-v6", copy)
    registry = boot.AuthenticatedModules(copy, digest)
    for name in registry.NAMES:
        with (copy / (name + ".py")).open("ab") as stream:
            stream.write(injected)
    validator = registry.load("validate_evidence")
    validator.scan_snapshot(registry.snapshot)
    require(not sentinel.exists(), "Authenticated source reopened during imports")
    rejected(lambda: registry.load("archived_helper"))
    rejected(lambda: boot.AuthenticatedModules(copy, "0" * 64))
    rejected(lambda: load_file("untrusted_direct_v6", ROOT / "privacy-v6/finalize_evidence.py"))
    return {"frozen_pre_auth_execution_reproduced": True, "tampered_modules_rejected_before_execution": count,
            "post_auth_mutation_executed_original_snapshot": True, "archival_and_direct_import_rejected": True}


def manifest_tests(boot: Any, validator: Any, scratch: Path, require_symlinks: bool) -> dict[str, Any]:
    package = scratch / "manifest-controls"
    package.mkdir()
    (package / "safe.txt").write_bytes(b"ordinary safe annotation\r\n")
    digest = index(package)
    require(validator.validate_package(package, expected_sha256=digest) == 2, "Complete package positive control")
    original = (package / "manifest.privacy-v6.json").read_bytes()
    records = json.loads(original)
    for name in ("../outside.txt", "/absolute", "R:/absolute", "x\\y", "x/../y", "x.", "AUX.txt"):
        bad = [{**records[0], "path": name}]
        data = json.dumps(bad).encode()
        (package / "manifest.privacy-v6.json").write_bytes(data)
        rejected(lambda data=data: boot.verified_package(package, "manifest.privacy-v6.json", sha(data)))
    for bad in ([records[0], records[0]], [records[0], {**records[0], "path": "SAFE.TXT"}]):
        data = json.dumps(bad).encode()
        (package / "manifest.privacy-v6.json").write_bytes(data)
        rejected(lambda data=data: boot.verified_package(package, "manifest.privacy-v6.json", sha(data)))
    (package / "manifest.privacy-v6.json").write_bytes(original)
    (package / "unlisted.txt").write_text("ordinary")
    rejected(lambda: boot.verified_package(package, "manifest.privacy-v6.json", digest))
    (package / "unlisted.txt").unlink()
    rejected(lambda: boot.verified_package(package, "manifest.privacy-v6.json", "0" * 64))
    (package / "safe.txt").write_text("changed")
    rejected(lambda: boot.verified_package(package, "manifest.privacy-v6.json", digest))

    for suffix in (".txt", ".ndjson", ".jsonl", ".JSON"):
        p = scratch / ("format" + suffix.replace(".", "-"))
        p.mkdir()
        content = {"$schema": "https://json-schema.org/draft/2020-12/schema", "password": "opaque"}
        (p / ("control" + suffix)).write_text(json.dumps(content) if suffix != ".txt" else "R:" + "/Users" + "/Synthetic", encoding="utf-8")
        pin = index(p)
        rejected(lambda p=p, pin=pin: validator.validate_package(p, expected_sha256=pin))
        # main must scan text before its corpus outcome checks, including under -O.
        try:
            validator.main(p, expected_sha256=pin)
        except AssertionError as error:
            require(str(error) == "PACKAGE_PRIVACY", "main failed before scanning all formats")
        else:
            raise RuntimeError("Unsafe main accepted")

    linkroot = scratch / "links"
    linkroot.mkdir()
    outside = scratch / "owned-outside"
    outside.mkdir()
    canary = outside / "canary.txt"
    canary.write_bytes(b"untouched canary\n")
    link = linkroot / "hard.txt"
    os.link(canary, link)
    rejected(lambda: boot.contained(linkroot, "hard.txt"))
    rejected(lambda: boot.inventory(linkroot))
    link.unlink()
    junction = False
    if os.name == "nt":
        directory = linkroot / "junction"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(directory), str(outside)], capture_output=True, timeout=15)
        require(result.returncode == 0, "Owned junction creation failed")
        try:
            rejected(lambda: boot.contained(linkroot, "junction/canary.txt"))
            rejected(lambda: boot.inventory(linkroot))
            junction = True
        finally:
            require(directory.parent == linkroot and directory.resolve() == outside.resolve(), "Junction cleanup containment")
            os.rmdir(directory)
    symlinks = 0
    unsupported: list[int] = []
    for target, is_dir in ((canary, False), (outside, True)):
        link = linkroot / ("symlink-dir" if is_dir else "symlink-file")
        try:
            os.symlink(target, link, target_is_directory=is_dir)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            unsupported.append(1314)
        else:
            try:
                rejected(lambda link=link, is_dir=is_dir: boot.contained(linkroot, link.name + ("/canary.txt" if is_dir else "")))
                rejected(lambda: boot.inventory(linkroot))
                symlinks += 1
            finally:
                link.unlink()
    require(not require_symlinks or symlinks == 2, "Required actual symlink capability unavailable")
    require(canary.read_bytes() == b"untouched canary\n", "Outside canary changed")
    return {"unsafe_path_controls": 7, "duplicate_controls": 2, "all_formats_scanned": 4, "actual_hardlink_rejected": True,
            "actual_junction_rejected": junction, "actual_symlinks_rejected": symlinks, "unsupported_winerrors": unsupported,
            "os_o_nofollow": hasattr(os, "O_NOFOLLOW"), "canary_unchanged": True}


def worker(require_symlinks: bool) -> dict[str, Any]:
    boot = load_file("trusted_bootstrap_v6", ROOT / "privacy-bootstrap-v6/run.py")
    digest = sha((ROOT / "privacy-v6/manifest.privacy-v6.json").read_bytes())
    registry = boot.AuthenticatedModules(ROOT / "privacy-v6", digest)
    validator = registry.load("validate_evidence")
    core_classifications = validator.scan_snapshot(registry.snapshot)
    entries = json.loads((ROOT / "privacy-v6/frozen-inputs.json").read_bytes())
    for entry in entries:
        data = (ROOT / entry["path"]).read_bytes()
        require(len(data) == entry["bytes"] and sha(data) == entry["sha256"], "Frozen source changed")
    with tempfile.TemporaryDirectory(prefix="privacy-v6-passive-", dir=ROOT) as directory:
        scratch = Path(directory)
        require(scratch.resolve().parent == ROOT.resolve(), "Scratch containment")
        old = load_file("frozen_v4_normalizer", ROOT / "privacy-v4/finalize_evidence.py")
        privacy = privacy_tests(old, registry.load("finalize_evidence"), validator)
        boot5 = load_file("frozen_bootstrap_v5", ROOT / "privacy-bootstrap-v5/run.py")
        old5 = boot5.AuthenticatedModules(ROOT / "privacy-v5", V5_MANIFEST).load("finalize_evidence")
        normalizer_v6 = registry.load("finalize_evidence")
        privacy["v6"] = {**v6_tests(old5, normalizer_v6), **v6_extended_tests(old5, normalizer_v6)}
        loader = loader_tests(boot, scratch, digest)
        containment = manifest_tests(boot, validator, scratch, require_symlinks)
        retained = scratch / "retained-copy"
        shutil.copytree(ROOT / "evidence", retained)
        v2pin = "ba5e3a45a5da998b64bb9e8d1046290b1e9c5173fc55fac25b59a9674fef7efb"
        snapshot = boot.verified_package(retained, "manifest.privacy-v2.json", v2pin)
        classifications = validator.scan_snapshot(snapshot)
        require(classifications == 10, "Pinned source/schema controls count")
        validator.main(retained, "manifest.privacy-v2.json", expected_sha256=v2pin)
        outcome_checks = "PASS"  # validator.main raised on any failed historical outcome, so reaching here is the observation.
        metadata = json.loads(snapshot.payloads["redaction_metadata.json"])
        metadata_records = len(metadata)
        metadata_events = sum(record["event_count"] for record in metadata.values())
        normalizer = registry.load("finalize_evidence")
        byte_identity_files = 0
        for name, data in snapshot.payloads.items():
            if Path(name).suffix.casefold() in (".json", ".jsonl") and not name.casefold().startswith("codex-schema/"):
                require(normalizer.redact_recorded_bytes(data, ndjson=Path(name).suffix.casefold() == ".jsonl") == data,
                        "Retained corrected artifact bytes changed on copy")
                byte_identity_files += 1
        # A mutation of a pinned source control disables every classification for that file.
        data = snapshot.payloads["check_security_fixes.py"]
        _, applied = validator.text_privacy_view("check_security_fixes.py", data + b"\n# mutation\n")
        require(applied == 0, "Mutated control file trusted")
        require(normalizer.artifact_privacy_issues(validator.text_privacy_view("check_security_fixes.py", data + b"\n# mutation\n")[0]),
                "Disabled source control classification concealed test literals")
        cli = [sys.executable, "-B", "-I", *(["-O"] if not __debug__ else []), str(ROOT / "privacy-bootstrap-v6/run.py"),
               "--expected-sha256", digest]
        process = subprocess.run([*cli, "--retained-data", str(retained), "--data-manifest", "manifest.privacy-v2.json", "--data-sha256", v2pin],
                                 capture_output=True, text=True, timeout=60)
        require(process.returncode == 0 and "PASS: authenticated passive privacy-v6 snapshot" in process.stdout, "Real bootstrap CLI failed")
        process = subprocess.run([*cli, "--helper-dir", str(ROOT / "evidence")], capture_output=True, text=True, timeout=30)
        require(process.returncode == 2, "CLI archive selector accepted")
        for entry in entries:
            data = (ROOT / entry["path"]).read_bytes()
            require(len(data) == entry["bytes"] and sha(data) == entry["sha256"], "Frozen source changed after tests")
        return {"optimized": not __debug__, "core_classifications": core_classifications, "frozen_files_checked_twice": len(entries),
                "privacy": privacy, "loader": loader, "containment": containment, "real_cli": "PASS; archival selector rejected",
                "retained_copy": {"files": len(snapshot.payloads), "classifications": classifications, "byte_identity_files": byte_identity_files,
                    "historical_outcome_checks": outcome_checks, "metadata_records": metadata_records, "events": metadata_events}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--require-symlinks", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.worker:
        result: Any = worker(args.require_symlinks)
    else:
        result = []
        for mode in ([], ["-O"]):
            command = [sys.executable, "-B", "-I", *mode, str(Path(__file__).resolve()), "--worker"]
            if args.require_symlinks:
                command.append("--require-symlinks")
            process = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=180)
            require(process.returncode == 0, "Passive worker failed:\n" + process.stderr)
            result.append(json.loads(process.stdout.splitlines()[-1]))
    if args.output:
        require(args.output.resolve().is_relative_to(ROOT.resolve()), "Proof path containment")
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
