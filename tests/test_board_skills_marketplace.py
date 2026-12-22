"""Validate the installable board-skills/ marketplace manifests, Foundation tooling, skills, evals, and discovery."""
import ast
import http.server
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE = ROOT / "board-skills"
PLUGIN = MARKETPLACE / "plugins" / "board"
SKILLS = PLUGIN / "skills"
TOOLING = MARKETPLACE / "tooling"
EXPECTED = {
    "design-board",
    "recover-board",
    "audit-board",
    "plan-board-recovery",
    "execute-board-recovery",
    "verify-board-live",
    "dispatch-from-board",
}
DOCUMENTS = sorted(SKILLS.glob("*/SKILL.md"))
EVALS = sorted(SKILLS.glob("*/evals.yaml"))
TRIGGER_PATTERNS = (
    r"[Uu]se when",
    r"when the user",
    r"when asked to",
    r"when someone",
    r"[Uu]se for",
    r"[Uu]se if",
    r"[Uu]se to",
)

EXPECTED_MANIFESTS: dict[Path, dict[str, Any]] = {
    MARKETPLACE / ".agents" / "plugins" / "marketplace.json": {
        "name": "board-skills",
        "interface": {"displayName": "Board Skills"},
        "plugins": [
            {
                "name": "board",
                "source": {"source": "local", "path": "./plugins/board"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Developer Tools",
            }
        ],
    },
    MARKETPLACE / ".claude-plugin" / "marketplace.json": {
        "name": "board-skills",
        "owner": {"name": "board maintainers"},
        "plugins": [
            {
                "name": "board",
                "source": "./plugins/board",
                "version": "0.1.0",
                "description": (
                    "Installable Board skills for designing UI, auditing/recovering Board, "
                    "and dispatching tasks through Board."
                ),
            }
        ],
    },
    MARKETPLACE / ".cursor-plugin" / "marketplace.json": {
        "name": "board-skills",
        "owner": {"name": "board maintainers"},
        "metadata": {"version": "0.1.0"},
        "plugins": [
            {
                "name": "board",
                "source": "./plugins/board",
                "version": "0.1.0",
                "description": (
                    "Installable Board skills for designing UI, auditing/recovering Board, "
                    "and dispatching tasks through Board."
                ),
            }
        ],
    },
    PLUGIN / "plugin.json": {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "board",
        "version": "0.1.0",
        "description": (
            "Installable Board skills for designing UI, auditing/recovering Board, "
            "and dispatching tasks through Board."
        ),
        "extensions": {
            "com.openai": {
                "interface": {
                    "displayName": "Board",
                    "shortDescription": "Design, recover, and dispatch tasks through Board",
                    "category": "Developer Tools",
                }
            }
        },
    },
    PLUGIN / ".claude-plugin" / "plugin.json": {
        "name": "board",
        "version": "0.1.0",
        "description": (
            "Installable Board skills for designing UI, auditing/recovering Board, "
            "and dispatching tasks through Board."
        ),
    },
}


def test_no_tracked_root_agent_or_claude_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT))
    from board import config

    tracked = subprocess.run(
        ["git", *config.GIT_SAFE, "ls-files", "--", ".agents/skills", ".claude/skills"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert not tracked.stdout.strip(), tracked.stdout
    ignored = subprocess.run(
        ["git", *config.GIT_SAFE, "check-ignore", "--no-index", ".agents/skills/example/SKILL.md", ".claude/skills/example/SKILL.md"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert len(ignored.stdout.splitlines()) == 2


def test_foundation_tooling_checks_pass() -> None:
    for script in (TOOLING / "validate_package.py", TOOLING / "check.py"):
        assert script.is_file(), f"Missing tooling script: {script}"
        result = subprocess.run(
            [sys.executable, "-I", str(script)],
            cwd=MARKETPLACE,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{script.name} failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


@pytest.mark.parametrize(
    ("mutated_evals", "expected_error"),
    [
        (
            "triggers:\n  - 'a'\n  - 'b'\n  - 'c'\ndistractors:\n  - 'x'\n  - 'y'\n",
            "cases must be a list of at least 2 behavioral cases",
        ),
        (
            "triggers:\n  - 'a'\n  - 'b'\n  - 'c'\ndistractors:\n  - 'x'\n  - 'y'\n"
            "cases:\n  - id: dup\n    prompt: 'first'\n    expected:\n      - 'e1'\n"
            "  - id: dup\n    prompt: 'second'\n    expected:\n      - 'e2'\n",
            "duplicate behavioral case id 'dup'",
        ),
        (
            "triggers:\n  - 'a'\n  - 'b'\n  - 'c'\ndistractors:\n  - 'x'\n  - 'y'\n"
            "cases:\n  - id: c1\n    prompt: ''\n    expected:\n      - 'e1'\n"
            "  - id: c2\n    prompt: 'second'\n    expected: []\n",
            "must have a non-empty string prompt",
        ),
    ],
    ids=["missing-cases", "duplicate-case-id", "empty-prompt-and-expected"],
)
def test_foundation_tooling_rejects_invalid_behavioral_cases(
    tmp_path: Path,
    mutated_evals: str,
    expected_error: str,
) -> None:
    pkg = tmp_path / "board-skills"
    shutil.copytree(MARKETPLACE, pkg)
    (pkg / "plugins" / "board" / "skills" / "audit-board" / "evals.yaml").write_text(mutated_evals, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(TOOLING / "validate_package.py"), str(pkg)],
        cwd=MARKETPLACE,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, f"Expected failure for {expected_error}, got stdout:\n{result.stdout}"
    assert expected_error in result.stderr


@pytest.mark.parametrize("value", ["null", "~", "42", "1.5", "true", "false", "null # comment", "42 # comment", "false # comment"])
@pytest.mark.parametrize("field", ["id", "prompt", "expected"])
@pytest.mark.parametrize("quoted", [False, True])
def test_fallback_case_string_values(tmp_path: Path, value: str, field: str, quoted: bool) -> None:
    """Run the actual validator without site packages, including PyYAML."""
    pkg = tmp_path / "board-skills"
    shutil.copytree(MARKETPLACE, pkg)
    scalar = json.dumps(value) if quoted else value
    fields = {"id": "first", "prompt": "do the audit", "expected": "report evidence"}
    fields[field] = scalar
    fixture = (
        "triggers:\n  - audit board\n  - inspect board\n  - check board\n"
        "distractors:\n  - make tea\n  - read book\n"
        f"cases:\n  - id: {fields['id']}\n    prompt: {fields['prompt']}\n"
        f"    expected:\n      - {fields['expected']}\n"
        "  - id: second\n    prompt: inspect settings\n    expected:\n      - report settings\n"
    )
    (pkg / "plugins/board/skills/audit-board/evals.yaml").write_text(fixture, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(pkg / "tooling/validate_package.py"), str(pkg)],
        capture_output=True, text=True, check=False,
    )
    if quoted:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1, result.stdout
        assert "expected a string scalar" in result.stderr


@pytest.mark.parametrize(
    ("manifest_path", "expected"),
    list(EXPECTED_MANIFESTS.items()),
    ids=lambda item: item.relative_to(ROOT).as_posix() if isinstance(item, Path) else "schema",
)
def test_marketplace_and_plugin_manifests(manifest_path: Path, expected: dict[str, Any]) -> None:
    assert manifest_path.is_file(), f"Missing manifest: {manifest_path}"
    actual = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert actual == expected
    for plugin_entry in actual.get("plugins", []):
        source = plugin_entry["source"]
        rel_path = source["path"] if isinstance(source, dict) else source
        resolved = (MARKETPLACE / rel_path).resolve()
        assert resolved == PLUGIN.resolve()
        assert (resolved / "plugin.json").is_file()
        assert (resolved / ".claude-plugin" / "plugin.json").is_file()


def test_marketplace_readme() -> None:
    readme = MARKETPLACE / "README.md"
    assert readme.is_file()
    content = readme.read_text(encoding="utf-8")
    assert "npx skills add ./board-skills/plugins/board/skills -s '*'" in content
    assert "npx --yes skills add ./board-skills/plugins/board/skills -s '*' -a claude-code -a codex -a pi -y" in content
    assert "update-skills" in content
    assert "python tooling/check.py" in content
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", content):
        if "://" not in target:
            assert (readme.parent / target.split("#")[0]).is_file(), target
    for name in EXPECTED:
        assert f"./plugins/board/skills/{name}/SKILL.md" in content


def test_skill_inventory() -> None:
    assert {p.parent.name for p in DOCUMENTS} == EXPECTED
    assert set(SKILLS.rglob("SKILL.md")) == set(DOCUMENTS)
    assert {p.parent.name for p in EVALS} == EXPECTED
    assert set(SKILLS.rglob("evals.yaml")) == set(EVALS)


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda p: p.parent.name)
def test_skill_metadata_and_links(document: Path) -> None:
    content = document.read_text(encoding="utf-8")
    assert len(content.splitlines()) <= 300
    sections = content.split("---\n", 2)
    assert sections[0] == "" and len(sections) == 3
    metadata = yaml.safe_load(sections[1])
    assert isinstance(metadata, dict)
    assert metadata["name"] == document.parent.name
    desc = metadata["description"]
    assert isinstance(desc, str) and 30 <= len(desc.strip()) <= 1024
    assert any(re.search(pattern, desc) for pattern in TRIGGER_PATTERNS), (
        f"{document.parent.name}: description must contain a Foundation trigger phrase"
    )
    assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", metadata["name"])
    assert len(metadata["name"]) <= 64
    body = sections[2].strip()
    assert body
    assert ".agents/skills/" not in content
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", body):
        if "://" not in target:
            resolved = (document.parent / target.split("#")[0]).resolve()
            assert resolved.is_file(), target
            assert resolved.is_relative_to(MARKETPLACE.resolve()), target
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert f"]({document.relative_to(ROOT).as_posix()})" in agents


@pytest.mark.parametrize("eval_file", EVALS, ids=lambda p: p.parent.name)
def test_skill_evals(eval_file: Path) -> None:
    """Validate Foundation Skillplane evals.yaml schema (triggers, distractors, and optional cases)."""
    data = yaml.safe_load(eval_file.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    triggers = data.get("triggers")
    distractors = data.get("distractors")
    assert isinstance(triggers, list) and len(triggers) >= 3
    assert isinstance(distractors, list) and len(distractors) >= 3
    assert all(isinstance(item, str) and item.strip() for item in triggers)
    assert all(isinstance(item, str) and item.strip() for item in distractors)
    cases = data.get("cases")
    assert isinstance(cases, list) and len(cases) >= 2
    seen_ids: set[str] = set()
    for case in cases:
        assert isinstance(case, dict)
        cid = case.get("id")
        prompt = case.get("prompt")
        expected = case.get("expected")
        assert isinstance(cid, str) and cid.strip() and cid not in seen_ids
        seen_ids.add(cid)
        assert isinstance(prompt, str) and prompt.strip()
        assert isinstance(expected, list) and expected
        assert all(isinstance(item, str) and item.strip() for item in expected)


def test_agents_and_claude_references() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "](board-skills/README.md)" in agents
    assert "](.agents/skills/" not in agents
    assert "](AGENTS.md)" in (ROOT / "CLAUDE.md").read_text(encoding="utf-8")


def test_board_discovers_marketplace_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("project_board_skills", ROOT / "board" / "skills.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOTS", [])
    monkeypatch.delenv("BOARD_SKILL_ROOTS", raising=False)

    found_from_marketplace = {item["name"]: item for item in module._from_folders(MARKETPLACE)}
    assert set(found_from_marketplace) == EXPECTED
    for document in DOCUMENTS:
        item = found_from_marketplace[document.parent.name]
        assert Path(item["path"]).resolve() == document.resolve()
        assert len(item["description"]) >= 30 and not item["description"].startswith(">")

    monkeypatch.setenv("BOARD_SKILL_ROOTS", str(SKILLS))
    found_from_env = {item["name"]: item for item in module._from_folders(ROOT)}
    assert set(found_from_env) == EXPECTED


def _extract_dispatch_helper_snippet() -> str:
    doc = (SKILLS / "dispatch-from-board" / "SKILL.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", doc, re.DOTALL)
    assert blocks, "dispatch-from-board/SKILL.md must include a stdlib-only Python snippet"
    return blocks[0]


def test_dispatch_from_board_documentation_contract() -> None:
    """Verify dispatch-from-board SKILL.md and evals.yaml document ORCH bypass, cloud default, live verification, MERGE REQUEST, global install link, and core API contracts."""
    skill_path = SKILLS / "dispatch-from-board" / "SKILL.md"
    doc = skill_path.read_text(encoding="utf-8")
    sections = doc.split("---\n", 2)
    assert sections[0] == "" and len(sections) == 3
    metadata = yaml.safe_load(sections[1])
    assert isinstance(metadata, dict)
    assert metadata["name"] == "dispatch-from-board"
    desc = str(metadata["description"])
    for trigger in ('"dispatch"', '"dispatch from board"', '"dispatch through board"', '"send to board"'):
        assert trigger in desc

    body = sections[2]
    normalized = " ".join(body.split())
    assert "bypasses slow synchronous ORCH" in normalized
    assert "Default to **`cloud: true`**" in normalized
    assert "unless the task explicitly requires local PC access" in normalized
    assert "self-contained task prompt" in normalized
    assert "live verification" in normalized
    assert "MERGE REQUEST: <owner>/<repo>#<pr> <40-char-sha>" in body

    readme_links = re.findall(r"\[board-skills/README\.md\]\(([^)]+)\)", body)
    assert readme_links, "dispatch-from-board/SKILL.md must link to board-skills/README.md for global installation"
    assert (skill_path.parent / readme_links[0].split("#")[0]).resolve() == (MARKETPLACE / "README.md").resolve()
    assert "Global availability" in body

    for required_ref in (
        "BOARD_URL",
        "BOARD_REMOTE_CONFIG",
        "BOARD_TOKEN",
        "data/runtime/port",
        "7820",
        "/api/update",
        "/api/engines",
        "board_session_<port>",
        "http.cookiejar.CookieJar",
        "Origin: <base_url>",
        "Content-Type: application/json",
        "/api/threads/new",
        "`first_message`",
        "`title`",
        "`goal`",
        "`cwd`",
        "`cloud`",
        "`engine`",
        "`model`",
        "`cloud_model`",
        "`size`",
        "`research`",
        "`start_when`",
        "`repos`",
        "/api/state",
        "/api/send",
    ):
        assert required_ref in body, f"Missing required reference in dispatch-from-board/SKILL.md: {required_ref}"

    eval_data = yaml.safe_load((SKILLS / "dispatch-from-board" / "evals.yaml").read_text(encoding="utf-8"))
    eval_expected = " ".join(
        item
        for case in eval_data["cases"]
        for item in case["expected"]
    )
    assert "bypassing synchronous ORCH" in eval_expected
    assert "cloud: true" in eval_expected
    assert "live verification" in eval_expected
    assert "MERGE REQUEST: <owner>/<repo>#<pr> <40-char-sha>" in eval_expected


def test_dispatch_from_board_python_snippet_end_to_end(tmp_path: Path) -> None:
    """Exercise the stdlib-only Python helper in dispatch-from-board/SKILL.md against a real local HTTP server."""
    doc = (SKILLS / "dispatch-from-board" / "SKILL.md").read_text(encoding="utf-8")
    for trigger in ('"dispatch"', '"dispatch from board"', '"dispatch through board"', '"send to board"'):
        assert trigger in doc
    snippet = _extract_dispatch_helper_snippet()
    tree = ast.parse(snippet)
    funcs = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert {"discover_board_url", "open_board_session", "api_get", "api_post", "pick_cloud_engine"} <= funcs.keys()
    for name, node in funcs.items():
        assert node.returns is not None, f"{name} must have a return type annotation"
        for arg in node.args.args:
            assert arg.annotation is not None, f"{name}({arg.arg}) must have a type annotation"

    recorded: dict[str, Any] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            assert isinstance(self.server, http.server.HTTPServer)
            port = self.server.server_port
            cookie_name = f"board_session_{port}"
            cookie_header = self.headers.get("Cookie", "")
            if self.path == "/" and f"{cookie_name}=test-session" not in cookie_header:
                self.send_response(303)
                self.send_header("Set-Cookie", f"{cookie_name}=test-session; HttpOnly; SameSite=Strict; Path=/")
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
                return
            if f"{cookie_name}=test-session" not in cookie_header:
                self._send_json(401, {"error": "missing cookie"})
                return
            if self.path == "/api/update":
                self._send_json(200, {"running": "abc1234"})
            elif self.path == "/api/engines":
                self._send_json(
                    200,
                    {
                        "default": "pi",
                        "engines": [
                            {"name": "claude", "missing": ""},
                            {"name": "codex", "missing": "codex was not found on this PC"},
                            {"name": "pi", "missing": ""},
                            {"name": "antigravity", "missing": "agy was not found"},
                        ],
                    },
                )
            elif self.path == "/api/state":
                self._send_json(200, {"threads": {"T99": {"id": "T99", "status": "running", "cloud": True}}})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            assert isinstance(self.server, http.server.HTTPServer)
            port = self.server.server_port
            expected_origin = f"http://127.0.0.1:{port}"
            if self.headers.get("Origin") != expected_origin:
                self._send_json(403, {"error": "bad origin"})
                return
            if self.headers.get("Cookie") or not self.headers.get("X-Board-Relay", "").startswith("v1.dispatch."):
                self._send_json(401, {"error": "missing supervisor signature or unexpected cookie"})
                return
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size).decode("utf-8"))
            recorded[self.path] = body
            if self.path == "/api/threads/new":
                self._send_json(200, {"ok": True, "thread": "T99", "where": "cloud"})
            elif self.path == "/api/send":
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"error": "not found"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        helper_path = tmp_path / "dispatch_helper.py"
        helper_path.write_text(snippet, encoding="utf-8")
        port_dir = tmp_path / "repo" / "data" / "runtime"
        port_dir.mkdir(parents=True)
        (port_dir / "port").write_text(str(port), encoding="utf-8")
        remote_cfg = tmp_path / "remote.json"
        remote_cfg.write_text(json.dumps({"url": "https://remote.example.test/", "token": "tok"}), encoding="utf-8")

        runner = tmp_path / "verify_helper.py"
        runner.write_text(
            "\n".join(
                [
                    "import importlib.util, json, os, pathlib, sys",
                    "spec = importlib.util.spec_from_file_location('dispatch_helper', sys.argv[1])",
                    "mod = importlib.util.module_from_spec(spec)",
                    "spec.loader.exec_module(mod)",
                    "repo = pathlib.Path(sys.argv[2])",
                    "remote_cfg = pathlib.Path(sys.argv[3])",
                    "os.environ['BOARD_URL'] = 'https://env.example.test/'",
                    "assert mod.discover_board_url(repo) == ('https://env.example.test', {})",
                    "os.environ['BOARD_TOKEN'] = 'env-tok'",
                    "assert mod.discover_board_url(repo) == ('https://env.example.test', {'Authorization': 'Bearer env-tok'})",
                    "os.environ.pop('BOARD_TOKEN')",
                    "os.environ.pop('BOARD_URL')",
                    "os.environ['BOARD_REMOTE_CONFIG'] = str(remote_cfg)",
                    "assert mod.discover_board_url(repo) == ('https://remote.example.test', {'Authorization': 'Bearer tok'})",
                    "os.environ.pop('BOARD_REMOTE_CONFIG')",
                    "base_url, extra = mod.discover_board_url(repo)",
                    "opener, cookie = mod.open_board_session(base_url, extra)",
                    "assert cookie == 'test-session'",
                    "os.environ.update(BOARD_RELAY_DRIVER_KEY='test-driver', BOARD_RELAY_VIA='dispatch')",
                    "upd = mod.api_get(opener, base_url, '/api/update', extra)",
                    "eng = mod.api_get(opener, base_url, '/api/engines', extra)",
                    "assert upd['running'] == 'abc1234' and eng['default'] == 'pi'",
                    "picked = mod.pick_cloud_engine(eng)",
                    "assert picked == 'claude'",
                    "assert mod.pick_cloud_engine({'default': 'codex', 'engines': [{'name': 'codex', 'missing': 'not found'}, {'name': 'antigravity', 'missing': ''}]}) == 'antigravity'",
                    "try:",
                    "    mod.pick_cloud_engine({'default': 'pi', 'engines': [{'name': 'claude', 'missing': 'no'}, {'name': 'pi', 'missing': ''}]})",
                    "    raise AssertionError('Expected RuntimeError when no cloud engine is available')",
                    "except RuntimeError:",
                    "    pass",
                    "payload = {'title': 'Ship fix', 'goal': 'Fix bug and land PR', 'cwd': str(repo), 'first_message': 'Ship fix and end with MERGE REQUEST: osnova-gmbh/board#1 ' + 'a' * 40, 'cloud': True, 'engine': picked, 'model': 'claude-opus-4-6', 'cloud_model': 'claude-opus-4-6', 'size': 'small', 'research': False, 'start_when': [{'pr': 'osnova-gmbh/board#1', 'is': 'merged'}], 'repos': ['osnova-gmbh/board']}",
                    "created = mod.api_post(opener, base_url, '/api/threads/new', payload, extra)",
                    "assert created['thread'] == 'T99'",
                    "state = mod.api_get(opener, base_url, '/api/state', extra)",
                    "assert state['threads']['T99']['cloud'] is True",
                    "sent = mod.api_post(opener, base_url, '/api/send', {'thread': 'T99', 'text': 'Follow up'}, extra)",
                    "assert sent['ok'] is True",
                ]
            ),
            encoding="utf-8",
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        result = subprocess.run(
            [sys.executable, "-I", str(runner), str(helper_path), str(tmp_path / "repo"), str(remote_cfg)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
        new_body = recorded["/api/threads/new"]
        assert new_body["cloud"] is True
        assert new_body["engine"] == "claude"
        assert new_body["title"] == "Ship fix"
        assert new_body["goal"] == "Fix bug and land PR"
        assert new_body["cloud_model"] == "claude-opus-4-6"
        assert new_body["start_when"] == [{"pr": "osnova-gmbh/board#1", "is": "merged"}]
        assert new_body["repos"] == ["osnova-gmbh/board"]
        assert recorded["/api/send"] == {"thread": "T99", "text": "Follow up"}
    finally:
        server.shutdown()
        server.server_close()


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"server.py did not listen on 127.0.0.1:{port} within {timeout}s")


def test_dispatch_from_board_real_board_pi_default_regression(tmp_path: Path) -> None:
    """Real server.py regression: Pi default engine fails cloud dispatch, while pick_cloud_engine selects an available cloud engine."""
    snippet = _extract_dispatch_helper_snippet()
    helper_path = tmp_path / "dispatch_helper.py"
    helper_path.write_text(snippet, encoding="utf-8")

    stand_in_spec = importlib.util.spec_from_file_location(
        "board_stand_in",
        ROOT / "tests" / "fixtures" / "continuity" / "stand_in.py",
    )
    assert stand_in_spec and stand_in_spec.loader
    stand_in = importlib.util.module_from_spec(stand_in_spec)
    stand_in_spec.loader.exec_module(stand_in)
    fake_claude = stand_in.make_claude(tmp_path / "bin")

    board_data = tmp_path / "board-data"
    board_data.mkdir()
    settings_path = tmp_path / "board-settings.json"
    settings_path.write_text(json.dumps({"agents": "pi"}), encoding="utf-8")
    authority_path = tmp_path / "authority.md"
    work_repo = tmp_path / "work-repo"
    subprocess.run(["git", "-c", "core.autocrlf=false", "init", "-q", str(work_repo)], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/osnova-gmbh/board.git"],
        cwd=str(work_repo),
        check=True,
    )

    port = _pick_free_port()
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    server_env = {
        **base_env,
        "BOARD_DATA": str(board_data),
        "BOARD_PORT": str(port),
        "BOARD_SETTINGS": str(settings_path),
        "BOARD_AUTHORITY": str(authority_path),
        "BOARD_NO_BROWSER": "1",
        "BOARD_CLAUDE": fake_claude,
    }
    proc = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "server.py")],
        cwd=str(ROOT),
        env=server_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_for_port(port)
        runner = tmp_path / "verify_pi_default.py"
        runner.write_text(
            "\n".join(
                [
                    "import importlib.util, os, pathlib, sys, urllib.error",
                    "spec = importlib.util.spec_from_file_location('dispatch_helper', sys.argv[1])",
                    "mod = importlib.util.module_from_spec(spec)",
                    "spec.loader.exec_module(mod)",
                    "work_repo = sys.argv[2]",
                    "base_url, extra = mod.discover_board_url()",
                    "opener, cookie = mod.open_board_session(base_url, extra)",
                    "assert cookie, 'expected real board_session_<port> cookie'",
                    "update = mod.api_get(opener, base_url, '/api/update', extra)",
                    "assert isinstance(update, dict), f'expected /api/update payload, got {update!r}'",
                    "engines = mod.api_get(opener, base_url, '/api/engines', extra)",
                    "assert engines['default'] == 'pi', f'expected default=pi, got {engines}'",
                    "# Raw Pi default must be rejected for cloud=True by real Board:",
                    "try:",
                    "    mod.api_post(opener, base_url, '/api/threads/new', {'first_message': 'Should fail on pi', 'cwd': work_repo, 'cloud': True, 'engine': engines['default'], 'start_when': [{'at': '2099-01-01T00:00'}]}, extra)",
                    "    raise AssertionError('expected HTTP 400 when posting cloud=True with engine=pi')",
                    "except urllib.error.HTTPError as err:",
                    "    assert err.code == 400, f'expected 400, got {err.code}'",
                    "# Helper selects an installed cloud-capable engine and real Board accepts cloud=True:",
                    "picked = mod.pick_cloud_engine(engines)",
                    "assert picked in ('claude', 'codex', 'antigravity'), f'unexpected engine: {picked}'",
                    "created = mod.api_post(opener, base_url, '/api/threads/new', {'title': 'Pi default fallback', 'first_message': 'Verify fallback cloud dispatch.', 'cwd': work_repo, 'cloud': True, 'engine': picked, 'size': 'small', 'start_when': [{'at': '2099-01-01T00:00'}]}, extra)",
                    "assert created.get('ok') is True and created.get('where') == 'cloud' and created.get('thread')",
                    "state = mod.api_get(opener, base_url, '/api/state', extra)",
                    "threads = state.get('threads', {})",
                    "tid = created['thread']",
                    "entry = threads.get(tid) if isinstance(threads, dict) else next((t for t in threads if t.get('id') == tid), None)",
                    "assert entry is not None and entry.get('cloud') is True",
                ]
            ),
            encoding="utf-8",
        )
        key = subprocess.check_output([sys.executable, "-I", str(ROOT / "scripts" / "relay.py"),
                                       "driver-key", "dispatch"], env=server_env, text=True).strip()
        client_env = {**base_env, "BOARD_PORT": str(port), "BOARD_RELAY_DRIVER_KEY": key, "BOARD_RELAY_VIA": "dispatch"}
        result = subprocess.run(
            [sys.executable, "-I", str(runner), str(helper_path), str(work_repo)],
            capture_output=True,
            text=True,
            env=client_env,
            check=False,
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()
