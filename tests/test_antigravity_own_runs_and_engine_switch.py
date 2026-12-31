"""Real behavioral tests for running Board's own runs (ORCH, decider, review, probe) natively on Antigravity,
verified ORCH vs work-thread authorization on POST /api/threads/engine, and strict continuity.order routing in
board/reviews.py without silently falling back to Claude.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import stat
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-agy-own-runs-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import (
    agents,
    cloud,
    config,
    decider,
    policy,
    probes,
    reviews,
    store,
    threads,
    web,
)

assert config.DATA == TMP, "tests must never touch the real data folder"


def _write_settings(tmp_path: pathlib.Path, data: dict) -> pathlib.Path:
    p = tmp_path / "board-settings.json"
    p.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return p


def _make_fake_agy(tmp_path: pathlib.Path, response_json: dict, exit_code: int = 0) -> pathlib.Path:
    """Create a real executable script that behaves like `agy` stream-json print mode."""
    script = tmp_path / "fake_agy.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "raw = sys.stdin.readline()\n"
        f"print(json.dumps({response_json!r}), flush=True)\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        cmd = tmp_path / "fake_agy.cmd"
        cmd.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return cmd
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class TestAntigravityOwnRuns:
    def test_agents_engine_and_own_engine_allow_antigravity_via_agents_setting_and_continuity(self, tmp_path, monkeypatch):
        settings_path = _write_settings(tmp_path, {"agents": "antigravity"})
        monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
        assert agents.agents_setting() == "antigravity"
        assert agents.agents_engine() == "antigravity"
        assert agents.threads_engine() == "antigravity"
        for kind in ("orch", "decider", "review", "probe"):
            assert agents.own_engine(kind) == "antigravity"

        # When agents is work-only ("pi"), continuity.order selects antigravity for own runs instead of claude.
        _write_settings(tmp_path, {
            "agents": "pi",
            "continuity": {
                "enabled": True,
                "order": {
                    "orch": ["antigravity", "codex"],
                    "decider": ["antigravity", "codex"],
                    "review": ["antigravity", "codex"],
                    "probe": ["antigravity", "codex"],
                },
            },
        })
        assert agents.threads_engine() == "pi"
        assert agents.agents_engine() == "antigravity"
        assert agents.own_engine("decider") == "antigravity"

        # When agents is codex, continuity.order can still route ORCH/decider/probe onto antigravity.
        _write_settings(tmp_path, {
            "agents": "codex",
            "continuity": {
                "enabled": True,
                "order": {
                    "orch": ["antigravity", "codex"],
                    "decider": ["antigravity", "codex"],
                    "probe": ["antigravity", "codex"],
                },
            },
        })
        assert agents.threads_engine() == "codex"
        assert agents.agents_engine() == "antigravity"
        assert agents.own_engine("orch") == "antigravity"
        assert agents.own_engine("decider") == "antigravity"
        assert agents.own_engine("probe") == "antigravity"

        # Without continuity.order, Pi still falls back to Claude for own runs.
        _write_settings(tmp_path, {"agents": "pi"})
        assert agents.threads_engine() == "pi"
        assert agents.agents_engine() == "claude"

    def test_ensure_orch_runs_on_antigravity_and_stays_local_when_orch_where_is_local(self, tmp_path, monkeypatch):
        settings_path = _write_settings(tmp_path, {
            "agents": "antigravity",
            "default_where": "cloud",
            "orch_where": "local",
        })
        monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
        store.state["threads"].pop("ORCH", None)
        try:
            assert threads.ensure_orch() is True
            orch_t = store.state["threads"]["ORCH"]
            assert orch_t["engine"] == "antigravity"
            assert not orch_t.get("cloud")
            assert cloud.orch_where() == "local"
            want_cloud, why_local = cloud.orch_place(orch_t)
            assert want_cloud is False
            assert "orch_where" in why_local
        finally:
            store.state["threads"].pop("ORCH", None)

    def test_decider_runs_natively_on_antigravity_via_real_subprocess(self, tmp_path, monkeypatch):
        fake_agy = _make_fake_agy(
            tmp_path,
            {"event": "result", "result": {"status": "SUCCESS", "response": "DECISION: continue\nREASON: tests pass\nMESSAGE: Keep going."}},
        )
        settings_path = _write_settings(tmp_path, {"agents": "antigravity"})
        monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
        monkeypatch.setattr(config, "agy_command", lambda: str(fake_agy))
        monkeypatch.setattr(config, "refused_exe", lambda _exe: "")
        store.state.setdefault("accounts", {}).clear()

        text, info = decider.run_engine("Decide next step", str(tmp_path))
        assert "DECISION: continue" in text
        assert not info.get("error")

        # Quota error from Antigravity is classified as usage_limit for failover.
        quota_agy = _make_fake_agy(
            tmp_path / "quota" if False else tmp_path,
            {"event": "result", "result": {"status": "ERROR", "error": "You have reached your quota limit. Your quota will reset in 3h"}},
            exit_code=1,
        )
        monkeypatch.setattr(config, "agy_command", lambda: str(quota_agy))
        text2, info2 = decider.run_engine("Decide next step", str(tmp_path))
        assert text2 == ""
        assert info2.get("error") == "usage limit"
        assert info2.get("usage_limit")

    def test_decider_passes_scoped_git_read_rules_and_recovers_from_denied_read_via_real_subprocess(self, tmp_path, monkeypatch):
        import subprocess as sp

        repo = tmp_path / "repo"
        repo.mkdir()
        sp.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        seen_log = tmp_path / "seen_calls.jsonl"
        script = tmp_path / "fake_agy_decider.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "argv = sys.argv[1:]\n"
            "settings = json.loads(argv[argv.index('--settings') + 1])\n"
            "raw = sys.stdin.readline()\n"
            f"with open({str(seen_log)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'settings': settings, 'stdin': json.loads(raw)}) + '\\n')\n"
            "deny = settings.get('permissions', {}).get('deny', [])\n"
            "if 'read_file(*)' not in deny:\n"
            "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '', "
            "'denied_actions': [{'action': 'read_file', 'display_name': 'ReadFile'}]}}), flush=True)\n"
            "else:\n"
            "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', "
            "'response': 'STEP: allow\\nREASON: Routine local commit in repo.'}}), flush=True)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            fake_agy = tmp_path / "fake_agy_decider.cmd"
            fake_agy.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
            fake_agy = script

        settings_path = _write_settings(tmp_path, {"agents": "antigravity"})
        monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
        monkeypatch.setattr(config, "agy_command", lambda: str(fake_agy))
        monkeypatch.setattr(config, "refused_exe", lambda _exe: "")
        store.state.setdefault("accounts", {}).clear()

        text, info = decider.run_engine("Decide git commit step", str(repo))
        assert "STEP: allow" in text
        assert not info.get("error")

        calls = [json.loads(line) for line in seen_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(calls) == 2
        git_dir = (repo / ".git").resolve().as_posix()
        first_perms = calls[0]["settings"]["permissions"]
        assert first_perms["allow"] == [f"read_file({git_dir})"]
        assert "command(*)" in first_perms["deny"]
        assert "write_file(*)" in first_perms["deny"]
        assert f"read_file({git_dir}/config)" in first_perms["deny"]
        assert f"read_file({git_dir}/config.worktree)" in first_perms["deny"]
        assert "read_file(*)" not in first_perms["allow"]
        assert f"read_file({repo.resolve().as_posix()})" not in first_perms["allow"]

        second_perms = calls[1]["settings"]["permissions"]
        assert "read_file(*)" in second_perms["deny"]
        assert "write_file(*)" in second_perms["deny"]
        assert "command(*)" in second_perms["deny"]
        assert "A tool call was denied by read-only policy" in calls[1]["stdin"]["message"]["content"]

    def test_probe_uses_antigravity_when_configured_and_keeps_claude_for_codex_default(self, tmp_path, monkeypatch):
        settings_path = _write_settings(tmp_path, {"agents": "antigravity"})
        monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
        assert probes.probe_engine() == "antigravity"

        _write_settings(tmp_path, {
            "agents": "codex",
            "continuity": {"enabled": True, "order": {"probe": ["antigravity", "codex"]}},
        })
        assert probes.probe_engine() == "antigravity"

        _write_settings(tmp_path, {"agents": "codex", "continuity": {"enabled": False, "order": {"probe": ["claude", "codex"]}}})
        assert probes.probe_engine() == "claude"


class TestReviewContinuityRouting:
    def test_reviews_strictly_respect_continuity_order_without_falling_back_to_claude(self, tmp_path, monkeypatch):
        settings_path = _write_settings(tmp_path, {
            "agents": "antigravity",
            "continuity": {
                "enabled": True,
                "order": {
                    "work": ["antigravity", "codex"],
                    "orch": ["antigravity", "codex"],
                    "decider": ["antigravity", "codex"],
                    "review": ["antigravity", "codex"],
                    "probe": ["antigravity", "codex"],
                },
            },
            "review_routing": {
                "mode": "matrix",
                "matrix": {"codex": "claude", "antigravity": "claude"},
            },
        })
        monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
        store.state["accounts"] = {}
        available = {"claude", "codex", "antigravity", "pi"}
        monkeypatch.setattr(reviews, "review_ready", lambda e: e in available)

        # Even though Claude is ready and named in review_routing.matrix, it is omitted from continuity.order.review.
        cands_for_codex = reviews.review_candidates("codex")
        assert cands_for_codex == ["antigravity", "codex"]
        assert "claude" not in cands_for_codex
        assert "pi" not in cands_for_codex
        assert reviews.reviewer_engine({"id": "T1", "engine": "codex"}) == "antigravity"

        cands_for_agy = reviews.review_candidates("antigravity")
        assert cands_for_agy == ["codex", "antigravity"]
        assert "claude" not in cands_for_agy
        assert reviews.reviewer_engine({"id": "T2", "engine": "antigravity"}) == "codex"

        # Visual reviews also never inject omitted Claude.
        vis = reviews.review_candidates("codex", visual=True)
        assert vis == ["antigravity", "codex"]
        assert "claude" not in vis

        # Cloud-only candidates also never inject omitted Claude.
        cloud_cands = reviews.review_candidates("codex", cloud_only=True, available_cloud={"claude", "codex", "antigravity"})
        assert cloud_cands == ["antigravity", "codex"]
        assert "claude" not in cloud_cands

        # When every configured engine is temporarily unready, reviewer_engine falls back to continuity.order.review[0], NOT claude.
        available.clear()
        assert reviews.reviewer_engine({"id": "T3", "engine": "codex"}) == "antigravity"

    def test_review_engine_fallback_stops_instead_of_falling_back_to_omitted_claude(self, tmp_path, monkeypatch):
        settings_path = _write_settings(tmp_path, {
            "agents": "antigravity",
            "continuity": {"enabled": True, "order": {"review": ["antigravity", "codex"]}},
        })
        monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
        store.state["accounts"] = {}
        monkeypatch.setattr(reviews, "review_ready", lambda e: e in {"claude", "codex", "antigravity"})

        parent = {"id": "T1", "engine": "antigravity", "cwd": str(tmp_path)}
        rt = {"id": "T2", "kind": "review", "reviewOf": "T1", "reviewKind": "quality", "engine": "codex", "cwd": str(tmp_path)}
        msg = {"id": "m1", "thread": "T2", "state": "failed", "answer": "", "review": "quality"}
        store.state["threads"] = {"T1": parent, "T2": rt}
        store.state["messages"] = [msg]

        # First failure moves codex -> antigravity (never claude).
        assert reviews.engine_fallback("T2", rt, msg, None, "codex") is True
        assert rt["engine"] == "antigravity"

        # Second failure exhausts ["antigravity", "codex"]: must return False instead of falling back to claude.
        msg["state"] = "failed"
        msg["answer"] = ""
        assert reviews.engine_fallback("T2", rt, msg, None, "antigravity") is False
        assert rt["engine"] == "antigravity"


class TestOrchEngineSwitchLiveHTTP:
    def _request(self, addr: tuple[str, int], body: dict, headers: dict[str, str]) -> tuple[int, dict]:
        conn = http.client.HTTPConnection(addr[0], addr[1], timeout=10)
        try:
            payload = json.dumps(body).encode("utf-8")
            full_headers = {
                "Host": f"127.0.0.1:{config.PORT}",
                "Origin": f"http://127.0.0.1:{config.PORT}",
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
                **headers,
            }
            conn.request("POST", "/api/threads/engine", body=payload, headers=full_headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_live_http_orch_allowed_and_work_thread_refused_with_403(self, tmp_path, monkeypatch):
        store.state.clear()
        store.state.update({
            "threads": {
                "ORCH": {"id": "ORCH", "title": "orchestrator", "cwd": str(tmp_path), "run": "running", "engine": "antigravity"},
                "T1": {"id": "T1", "title": "work task", "cwd": str(tmp_path), "run": "idle", "engine": "claude", "model": "", "ccid": "c-1"},
                "T2": {"id": "T2", "title": "busy task", "cwd": str(tmp_path), "run": "running", "engine": "claude", "model": ""},
            },
            "messages": [],
            "permissions": [],
        })
        store.procs.clear()
        monkeypatch.setattr(agents, "engine_missing", lambda _e: "")
        monkeypatch.setattr(store, "save_and_push", lambda *a, **k: None)
        probed: list[str] = []      # the cloud capability probe starts the agy CLI three times: a local thread's switch must not wait for it
        monkeypatch.setattr("board.engines.antigravity_cloud.missing", lambda: probed.append("agy") or "")

        caller = {"who": "ORCH"}

        def fake_peer_agent(_sock_peer):
            return caller["who"]

        monkeypatch.setattr(web.H, "_agent", lambda self: fake_peer_agent(None))
        monkeypatch.setattr(web.H, "_browser", lambda self: caller["who"] == "")

        with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
            t = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            t.start()
            try:
                # 1. Verified ORCH (no session cookie) switches idle T1 from claude -> antigravity -> 200.
                caller["who"] = "ORCH"
                code, out = self._request(server.server_address, {"thread": "T1", "engine": "antigravity"}, {})
                assert code == 200, out
                assert out == {"ok": True, "engine": "antigravity", "model": ""}
                assert store.state["threads"]["T1"]["engine"] == "antigravity"
                assert probed == []
                decisions = [d for d in store.recent_decisions("T1", n=20) if d.get("decision") == "engine"]
                assert decisions and decisions[-1]["source"] == "orchestrator"

                # 2. Verified ORCH trying to switch a running thread T2 -> 409.
                code_busy, out_busy = self._request(server.server_address, {"thread": "T2", "engine": "antigravity"}, {})
                assert code_busy == 409
                assert "working" in out_busy["error"]

                # 3. Arbitrary work thread ("T1") trying to switch engines -> 403 refusal.
                caller["who"] = "T1"
                code_work, out_work = self._request(server.server_address, {"thread": "T1", "engine": "codex"}, {})
                assert code_work == 403
                assert "orchestrator" in out_work["error"]
                assert store.state["threads"]["T1"]["engine"] == "antigravity"

                # 4. Unnamed caller ("") without session cookie -> 403 refusal.
                caller["who"] = ""
                code_anon, _ = self._request(server.server_address, {"thread": "T1", "engine": "codex"}, {})
                assert code_anon == 403
                assert store.state["threads"]["T1"]["engine"] == "antigravity"

                # 5. Authenticated browser user with session cookie -> 200.
                caller["who"] = ""
                code_user, out_user = self._request(
                    server.server_address,
                    {"thread": "T1", "engine": "codex"},
                    {"Cookie": f"{web.COOKIE}={config.SESSION}"},
                )
                assert code_user == 200, out_user
                assert store.state["threads"]["T1"]["engine"] == "codex"
            finally:
                server.shutdown()
                t.join(timeout=5)

        # Policy allows ORCH's curl call to /api/threads/engine without raising a credentials card.
        old_port = os.environ.get("BOARD_PORT")
        os.environ["BOARD_PORT"] = str(config.PORT)
        try:
            cmd = (
                f'curl -s -X POST http://127.0.0.1:{config.PORT}/api/threads/engine '
                f'-H "Origin: http://127.0.0.1:{config.PORT}" '
                '-H "Content-Type: application/json" -d "{\\"thread\\":\\"T1\\",\\"engine\\":\\"antigravity\\"}"'
            )
            assert policy.board_own(cmd) == []
            assert policy.command_verdict(cmd, str(tmp_path)).action == "none"
        finally:
            if old_port is None:
                os.environ.pop("BOARD_PORT", None)
            else:
                os.environ["BOARD_PORT"] = old_port
