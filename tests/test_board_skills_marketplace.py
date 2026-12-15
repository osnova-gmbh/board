"""Validate the installable board-skills/ marketplace manifests, Foundation tooling, skills, evals, and discovery."""
import ast
import http.server
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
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


def test_no_root_agent_or_claude_skills():
    assert not (ROOT / ".agents" / "skills").exists()
    assert not (ROOT / ".claude" / "skills").exists()
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/.agents/skills/" in gitignore
    assert "/.claude/skills/" in gitignore


def test_foundation_tooling_checks_pass():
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
    ("manifest_path", "expected"),
    list(EXPECTED_MANIFESTS.items()),
    ids=lambda item: item.relative_to(ROOT).as_posix() if isinstance(item, Path) else "schema",
)
def test_marketplace_and_plugin_manifests(manifest_path: Path, expected: dict[str, Any]):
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


def test_marketplace_readme():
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


def test_skill_inventory():
    assert {p.parent.name for p in DOCUMENTS} == EXPECTED
    assert set(SKILLS.rglob("SKILL.md")) == set(DOCUMENTS)
    assert {p.parent.name for p in EVALS} == EXPECTED
    assert set(SKILLS.rglob("evals.yaml")) == set(EVALS)


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda p: p.parent.name)
def test_skill_metadata_and_links(document: Path):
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
            assert resolved.is_relative_to(SKILLS.resolve()), target
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert f"]({document.relative_to(ROOT).as_posix()})" in agents


@pytest.mark.parametrize("eval_file", EVALS, ids=lambda p: p.parent.name)
def test_skill_evals(eval_file: Path):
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


def test_agents_and_claude_references():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "](board-skills/README.md)" in agents
    assert "](.agents/skills/" not in agents
    assert "](AGENTS.md)" in (ROOT / "CLAUDE.md").read_text(encoding="utf-8")


def test_board_discovers_marketplace_skills(monkeypatch):
    spec = importlib.util.spec_from_file_location("project_board_skills", ROOT / "skills.py")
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


def test_dispatch_from_board_python_snippet_end_to_end(tmp_path: Path):
    """Exercise the stdlib-only Python helper in dispatch-from-board/SKILL.md against a real local HTTP server."""
    doc = (SKILLS / "dispatch-from-board" / "SKILL.md").read_text(encoding="utf-8")
    for trigger in ('"dispatch"', '"dispatch from board"', '"dispatch through board"', '"send to board"'):
        assert trigger in doc
    blocks = re.findall(r"```python\n(.*?)```", doc, re.DOTALL)
    assert blocks, "dispatch-from-board/SKILL.md must include a stdlib-only Python snippet"
    snippet = blocks[0]
    ast.parse(snippet)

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
            port = self.server.server_address[1]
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
                self._send_json(200, {"default": "claude", "engines": [{"name": "claude", "missing": False}]})
            elif self.path == "/api/state":
                self._send_json(200, {"threads": {"T99": {"id": "T99", "status": "running", "cloud": True}}})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            port = self.server.server_address[1]
            cookie_name = f"board_session_{port}"
            expected_origin = f"http://127.0.0.1:{port}"
            if self.headers.get("Origin") != expected_origin:
                self._send_json(403, {"error": "bad origin"})
                return
            if f"{cookie_name}=test-session" not in self.headers.get("Cookie", ""):
                self._send_json(401, {"error": "missing cookie"})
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
    thread = threading.Thread(target=server.serve_forever, daemon=True)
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
                    "os.environ.pop('BOARD_URL')",
                    "os.environ['BOARD_REMOTE_CONFIG'] = str(remote_cfg)",
                    "assert mod.discover_board_url(repo) == ('https://remote.example.test', {'Authorization': 'Bearer tok'})",
                    "os.environ.pop('BOARD_REMOTE_CONFIG')",
                    "base_url, extra = mod.discover_board_url(repo)",
                    "opener, cookie = mod.open_board_session(base_url, extra)",
                    "assert cookie == 'test-session'",
                    "upd = mod.api_get(opener, base_url, '/api/update', extra)",
                    "eng = mod.api_get(opener, base_url, '/api/engines', extra)",
                    "assert upd['running'] == 'abc1234' and eng['default'] == 'claude'",
                    "created = mod.api_post(opener, base_url, '/api/threads/new', {'first_message': 'Ship fix', 'cloud': True, 'engine': 'claude', 'size': 'small'}, extra)",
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
        assert recorded["/api/threads/new"]["cloud"] is True
        assert recorded["/api/send"] == {"thread": "T99", "text": "Follow up"}
    finally:
        server.shutdown()
        server.server_close()
