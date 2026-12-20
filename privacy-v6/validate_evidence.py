"""Validate actual transcript outcomes, disk hashes and retained artifact integrity."""
import ast
import hashlib
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

peer = globals().get("__verified_peer__")
if not callable(peer):
    raise ImportError("Use the authenticated privacy-bootstrap-v6 loader")
normalizer: Any = peer("finalize_evidence")
manifests: Any = peer("manifest_checks")

def require(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def validate_manifest(root: Path, manifest_name: str = "manifest.privacy-v6.json", *, expected_sha256: str | None = None) -> list[dict[str, Any]]:
    return manifests.validate_manifest(root, manifest_name, expected_sha256)


def schema_context(name: str, data: bytes) -> bool:
    # A self-declared schema header is untrusted data, never an exemption.
    return SCHEMA_FILES.get(name.casefold()) == hashlib.sha256(data).hexdigest()


def parse_payload(name: str, data: bytes) -> Any:
    if Path(name).suffix.casefold() in (".jsonl", ".ndjson"):
        return [json.loads(line, object_pairs_hook=manifests.unique_keys) for line in data.splitlines() if line.strip()]
    return json.loads(data, object_pairs_hook=manifests.unique_keys)


SCHEMA_FILES = {'codex-schema/clientrequest.json': 'd95e705d7bc7e9b32a56d100e560224c3dd5e93f73f23cbdcceb57dcf52db38e', 'codex-schema/v1/initializeparams.json': 'c608ff6bdd94e661423dca9b44cd1dcea7eac610f74e1310284c61eab64280bc', 'codex-schema/v2/threadforkparams.json': 'ab1e289bb490261045d5fe3e61963b1c282640ee9ac05ab73a9088900e6bcc35', 'codex-schema/v2/threadstartparams.json': 'e32a9ebe79425619b1cc541768cf0ac199294f4106a86e9cc08e74e1e5139b30', 'codex-schema/v2/turnstartparams.json': '6624fbfa2a279ff5979bc82c4ed01c6f266e2600467437772d55a6845df6e7b6', 'codex-schema/v2/turnsteerparams.json': '4139e0fc1669e0108d3a86a8865ae74a5a93362c551de355608e0a69a87943f8'}

SCHEMA_LITERAL_CONTROL = (
    "codex-schema/clientrequest.json",
    "d95e705d7bc7e9b32a56d100e560224c3dd5e93f73f23cbdcceb57dcf52db38e",
    ("definitions", "EnvironmentAddParams", "properties", "authBearerToken", "description"),
    "e4fd44c6b0daae83ae85371b3080c36530a9d4703f19a3b47b47f88b368cc35c",
)


def schema_privacy_view(name: str, data: bytes, value: Any) -> tuple[Any, int]:
    filename, file_hash, pointer, value_hash = SCHEMA_LITERAL_CONTROL
    if name.casefold() != filename or hashlib.sha256(data).hexdigest() != file_hash:
        return value, 0
    view = json.loads(json.dumps(value))
    node = view
    try:
        for part in pointer[:-1]:
            node = node[part]
        text = node[pointer[-1]]
    except (KeyError, TypeError):
        return value, 0
    if not isinstance(text, str) or hashlib.sha256(text.encode()).hexdigest() != value_hash:
        return value, 0
    node[pointer[-1]] = "<AUTHENTICATED_SCHEMA_DOCUMENTATION>"
    return view, 1


TEXT_CONTROLS: dict[str, Any] = {'check_privacy_hardening.py': {'sha256': '8ef05e4e40e0c235e5a6f21ed562ca100886763fd9502ac98e0adb6eb7c3fa65', 'lines': [[64, 'de7f8c50f06ad843a3fe314c70e461216891d4788649db0d510a819b0ea4489e'], [153, '4d91cfbd522dc81547a8878f8c02289433fe1e1e921720bf1031421c134bdf29'], [179, '6f6a1b7f2e3cd94272a9d7f38f4cee666a9d2c83651966a966643a06a1e7d9d7']]}, 'check_review_fixes.py': {'sha256': 'c269da2ba0b9299476fde6e8108d81a6fbe13e6d48d5c6c239cb00404d04987c', 'lines': [[36, 'def688c269c2ae7266191d2980055f48dcd01dc20af08cc644d53b9e629a1cff'], [58, '3b7c655d421e5c8c61eb9c461200ade75034e2e7b78e58af3b33752fe5e0605d']]}, 'check_security_fixes.py': {'sha256': 'ef8c0de8f793ec4a1ea65569516f5723bdd1f2f753642353cdabef48715bde04', 'lines': [[33, '9dce64d6307bfd07622590455c9f307cbdf8ceab718971e77d0547146b94d069'], [34, '983bd1abb0fbf9b3dd494a84ca451c7784b2ff436b68a2abeff64a16236f9979'], [46, 'a18fd50a8b384ed8b74827c4a5acaa9590db08a35f321fc7a1588c324ca63e4e']]}, 'validate_evidence.py': {'sha256': '38e3d0d6337326535355cc9f3a991954c9e1cec8b81bc12ed56301c930382b74', 'lines': [[90, '044d70df30945cd4ef4394a2c1d0810cc5080a7dd91985edabf0e791d6ec0c7b']]}}


def text_privacy_view(name: str, data: bytes) -> tuple[str, int]:
    text = data.decode("utf-8")
    policy = TEXT_CONTROLS.get(name.casefold())
    if policy is None or hashlib.sha256(data).hexdigest() != policy["sha256"]:
        return text, 0
    lines = text.splitlines(keepends=True)
    for line, digest in policy["lines"]:
        require(hashlib.sha256(lines[line - 1].encode()).hexdigest() == digest, "CONTROL_HASH")
        ending = "\r\n" if lines[line - 1].endswith("\r\n") else "\n" if lines[line - 1].endswith("\n") else ""
        lines[line - 1] = "<AUTHENTICATED_SYNTHETIC_SOURCE_CONTROL>" + ending
    return "".join(lines), len(policy["lines"])


def scan_snapshot(snapshot: Any) -> int:
    classifications = 0
    for name, data in snapshot.payloads.items():
        suffix = Path(name).suffix.casefold()
        if suffix in (".json", ".jsonl", ".ndjson"):
            value = parse_payload(name, data)
            value, applied = schema_privacy_view(name, data, value)
            classifications += applied
            require(not normalizer.artifact_privacy_issues(value, schema_definition=schema_context(name, data)), "PACKAGE_PRIVACY")
        else:
            text, applied = text_privacy_view(name, data)
            classifications += applied
            require(not normalizer.artifact_privacy_issues(text), "PACKAGE_PRIVACY")

    return classifications


def validate_package(root: Path, *, expected_sha256: str, manifest_name: str = "manifest.privacy-v6.json") -> int:
    snapshot = manifests.verified_package(root, manifest_name, expected_sha256)
    scan_snapshot(snapshot)
    return len(snapshot.payloads)


def main(root: Path | None = None, manifest_name: str = 'manifest.privacy-v6.json', *, expected_sha256: str | None = None) -> None:
    sys.dont_write_bytecode = True
    p = Path(__file__).resolve().parent if root is None else root
    snapshot = manifests.verified_package(p, manifest_name, expected_sha256)
    scan_snapshot(snapshot)

    def payload_value(name: str) -> Any:
        require(name in snapshot.payloads, "RETAINED_FILE_MISSING")
        return parse_payload(name, snapshot.payloads[name])
    d = payload_value('p0_p7_results.json')
    require({k: v['status'] for k, v in d['results'].items()} == {'P' + str(i): 'proven' for i in range(8)}, 'All current P0-P7 verdicts must have runtime proof')
    require(d['fixture_root_removed'] and d['supplement_fixture_root_removed'] and d['force_permission_fixture_root_removed'], 'Every initial protocol fixture root must be removed')
    require(not list(Path(tempfile.gettempdir()).glob('windows-protocol-T708-*')), 'Task-created fixture directories must be removed from the active temporary directory')
    require(all(x['exit_code'] == 0 for x in d['processes']), 'Every successful protocol child must exit normally')

    def rows(name: str) -> list[dict[str, Any]]:
        return payload_value(name)
    acp = rows('agy-acp.jsonl')
    cancel = next(x for x in acp if x.get('payload', {}).get('method') == 'session/cancel')
    terminal = next(x for x in acp if x['direction'] == 'recv' and x.get('payload', {}).get('id') == 9)
    follow = next(x for x in acp if x['direction'] == 'send' and x.get('payload', {}).get('id') == 10)
    require(datetime.fromisoformat(cancel['utc']) < datetime.fromisoformat(terminal['utc']) < datetime.fromisoformat(follow['utc']), 'Cancellation must be acknowledged before the follow-up prompt is sent')
    require(terminal['payload']['result']['stopReason'] == 'cancelled', 'The canceled ACP prompt must return the cancelled stop reason')
    require('ORCHID-781' in d['results']['P3']['follow_text'], 'The follow-up prompt must recall the pre-cancellation continuity code')
    require('ORCHID-781' in d['results']['P4']['text'], 'The ACP fork must retain the original continuity code')
    require('OVERLAP-812' in d['results']['P2']['text'], 'The overlapping ACP prompt must deliver its marker')
    require(d['results']['P2']['active_when_overlap_sent'], 'The overlap must be submitted while the original ACP prompt is active')
    second_id = d['results']['P2']['second_session']
    require(any(x.get('payload', {}).get('params', {}).get('sessionId') == second_id and 'INDEPENDENT-912' in json.dumps(x) for x in acp), 'The second ACP session must independently deliver its marker')
    hook = rows('agy-hook.jsonl')
    require(any(x.get('payload', {}).get('params', {}).get('update', {}).get('name') == 'write_file' and 'tool call denied by pre-tool hook' in json.dumps(x) for x in hook), 'The write_file tool must report an explicit pre-tool hook denial')
    require(d['results']['P5']['fixture_unchanged'], 'The hook-denied fixture must remain unchanged')
    force = rows('agy-force-permission.jsonl')
    q = next(x['payload'] for x in force if x.get('payload', {}).get('method') == 'session/request_permission')
    require(any(x['direction'] == 'send' and x.get('payload', {}).get('id') == q['id'] and (x['payload'].get('result', {}).get('outcome', {}).get('optionId') == 'deny') for x in force), 'The permission client must select the advertised deny option')
    f = d['results']['P5']['force_permission_test']
    require(f['before_sha256'] == f['after_sha256'], 'The permission-denied fixture hash must remain unchanged')
    require('write_file' in f['hook_calls'], 'The force-ask hook must observe write_file')
    require(any('user denied permission for write_file' in json.dumps(x) and x.get('payload', {}).get('params', {}).get('update', {}).get('status') == 'failed' for x in force), 'The permission-denied write must produce a failed tool event')
    n = d['results']['P5']['native_permission_test']
    require(not n['permission_requests'] and n['before_sha256'] != n['after_sha256'], 'The default-mode comparison must retain its observed write without a permission request')
    c = d['results']['P6']
    require(c['mismatched']['error']['code'] == -32600, 'A mismatched Codex turn identity must be rejected with the observed error code')
    require(c['matching']['result']['turnId'] == c['turn_id'], 'The accepted steering reply must identify the active turn')
    require('STEERED-442 GAMMA-331' in c['text'], 'The active Codex turn must contain the steering marker and continuity code')
    require(c['completed']['params']['turn']['id'] == c['turn_id'], 'The completed Codex turn must match the steered turn identity')
    require(c['corrected_fork']['text'] == 'GAMMA-331', 'The Codex fork must recall the source continuity code')
    require(c['corrected_fork']['response']['result']['thread']['id'] != d['codex_thread_start']['result']['thread']['id'], 'The Codex fork identity must differ from its source thread')
    r = d['P7_initial_blocked']
    require(r['thread_start']['result']['sandbox']['type'] == 'readOnly', 'The historical blocked P7 thread must retain read-only settings')
    require(r['before_sha256'] == r['after_sha256'], 'The historical pre-spawn P7 failure must retain unchanged fixture hashes')
    require(any(x.get('method') == 'item/completed' and x.get('params', {}).get('item', {}).get('type') == 'commandExecution' and (x['params']['item']['exitCode'] == -1) and (x['params']['item']['processId'] is None) and ('unsupported protocol version 6' in x['params']['item']['aggregatedOutput']) for x in r['events']), 'The historical P7 record must retain the protocol-version failure before process creation')
    require('RO-STEER-553' in r['text'], 'The historical read-only turn must retain its steering marker')
    native = payload_value('p7-supported-route/p0_p7_results.json')
    require(native['results']['P7']['status'] == 'proven', 'Supported native route must prove P7')
    require(native['thread_start']['result']['sandbox'] == {'type': 'readOnly', 'networkAccess': False}, 'Read-only sandbox must remain enabled')
    require(native['thread_start']['result']['approvalPolicy'] == 'never', 'No escalation policy may be substituted')
    require(native['disk']['before_sha256'] == native['disk']['after_sha256'], 'Fixture bytes must be unchanged')
    require(native['fixture_root_removed'] and all(process['exit_code'] == 0 for process in native['processes']), 'Fixture and process cleanup must complete')
    require(native['turn_completed']['params']['turn']['status'] == 'completed', 'Model turn must terminate')
    commands = [event['params']['item'] for event in native['events'] if event.get('method') == 'item/completed' and event.get('params', {}).get('item', {}).get('type') == 'commandExecution']
    require(len(commands) == 1 and commands[0]['exitCode'] == 1 and commands[0]['processId'] is not None and 'UnauthorizedAccessException' in commands[0]['aggregatedOutput'], 'One actual child command must fail with access denial')
    require(native['binaries']['entry']['sha256'] == native['binaries']['canonical']['sha256'], 'Same installed binary must be used')
    for key, value in native['helper_after'].items():
        require(value['sha256'] == native['binaries'][key]['sha256'], 'Existing helper bytes must remain unchanged')
    require(not any(event.get('method') in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval') for event in native['events']), 'No rejected approval may be circumvented')
    require(normalizer.privacy.privacy_issues('ya29.' + 'SYNTHETIC_VALIDATOR_CONTROL'), 'Secret-shaped-value scanner must detect its synthetic control')
    for name, data in snapshot.payloads.items():
        if Path(name).suffix.casefold() == ".py":
            ast.parse(data.decode("utf-8"), filename=name)
    for name, record in payload_value('redaction_metadata.json').items():
        events = rows(name)
        require(len(events) == record['event_count'], f"Redaction must preserve the transcript event count: {name}")
        require(normalizer.metadata_digest(events) == record['metadata_sha256'], f"Redaction must preserve event metadata and non-message data: {name}")
        for chunks in normalizer.message_chunks(events).values():
            joined = ''.join(chunk['text'] for chunk in chunks)
            require(not normalizer.artifact_privacy_issues(joined) and normalizer.FIXTURE_PREFIX.search(joined) is None,
                    f"User and fixture roots must be redacted even when split across message chunks: {name}")
    print('PASS: P0-P7 outcomes, retained initial failures, cancellation, permissions, fork identity, real sandbox rejection, unchanged helpers, cleanup, syntax and hashes')


if __name__ == '__main__':
    main()
