"""Real subprocess, runner, HTTP/SSE, and SQLite integration tests for the fixture-agent engine."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_py(data_dir: Path, code: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update({
        "BOARD_DATA": str(data_dir),
        "BOARD_SETTINGS": str(data_dir / "settings.json"),
        "BOARD_AUTHORITY": str(data_dir / "authority.md"),
        "BOARD_POLICY": "strict",
        "BOARD_CANARY": "0",
        "BOARD_SELF_UPDATE": "0",
        **(extra_env or {}),
    })
    env.pop("BOARD_FIXTURE_AGENT", None)
    env.pop("BOARD_FIXTURE_CORPUS", None)
    env.pop("BOARD_FIXTURE_DECIDER_MODE", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r})\n{code}"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        check=True,
    )


class FixtureAgentCLITests(unittest.TestCase):
    """Exercise standalone fixture_agent.py directly over real stdin/stdout pipes."""

    def _invoke(self, argv: list[str], stdin_text: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "runners" / "fixture_agent.py"), *argv],
            cwd=str(ROOT),
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )

    def test_streaming_corpus_replay_and_large_payload_sizing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fixture-cli-corpus-") as tmp:
            corpus = Path(tmp) / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "turns": [
                        {
                            "tools": ["git status", "pytest -q"],
                            "chunks": ["Working on ", "replay corpus."],
                            "response": "Corpus answer.\n\nDONE: replayed\nLEFT: none\nNEEDS YOU: nothing\nGOAL REACHED: yes",
                            "usage": {"input_tokens": 512, "cache_read_tokens": 128, "output_tokens": 256, "thinking_tokens": 32},
                        }
                    ]
                }) + "\n",
                encoding="utf-8",
            )
            req = json.dumps({"event": "user", "message": {"content": "Run anonymized replay."}}) + "\n"
            res = self._invoke(
                ["--session", "sess-corpus-1", "--corpus", str(corpus), "--payload-bytes", "6000", "--state-dir", tmp],
                req,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            events = [json.loads(ln) for ln in res.stdout.splitlines() if ln.strip()]
            kinds = [e.get("event") for e in events]
            self.assertIn("init", kinds)
            self.assertIn("step_update", kinds)
            self.assertEqual(kinds[-1], "result")
            body = events[-1]["result"]
            self.assertEqual(body["status"], "SUCCESS")
            self.assertEqual(body["conversation_id"], "sess-corpus-1")
            self.assertGreaterEqual(len(body["response"].encode("utf-8")), 6000)
            self.assertIn("Corpus answer.", body["response"])

    def test_chaos_modes_mid_turn_exit_malformed_jsonl_and_reconnect(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fixture-cli-chaos-") as tmp:
            req = json.dumps({"event": "user", "message": {"content": "Chaos test."}}) + "\n"

            # 1. mid_turn_exit exits non-zero without emitting result
            r_exit = self._invoke(["--session", "c-exit", "--chaos", "mid_turn_exit:1", "--state-dir", tmp], req)
            self.assertNotEqual(r_exit.returncode, 0)
            self.assertNotIn('"event": "result"', r_exit.stdout)

            # 2. malformed_jsonl injects invalid JSON lines yet recovers and emits final result
            r_mal = self._invoke(["--session", "c-mal", "--chaos", "malformed_jsonl", "--state-dir", tmp], req)
            self.assertEqual(r_mal.returncode, 0, r_mal.stderr)
            raw_lines = [ln for ln in r_mal.stdout.splitlines() if ln.strip()]
            bad_count = 0
            last_ev = None
            for ln in raw_lines:
                try:
                    last_ev = json.loads(ln)
                except ValueError:
                    bad_count += 1
            self.assertGreaterEqual(bad_count, 2)
            self.assertIsInstance(last_ev, dict)
            self.assertEqual(last_ev.get("event"), "result")

            # 3. reconnect drops attempt 1 (exit 2) and succeeds cleanly on resumed attempt 2
            r_drop = self._invoke(["--session", "c-rec", "--chaos", "reconnect:1", "--state-dir", tmp], req)
            self.assertEqual(r_drop.returncode, 2)
            self.assertNotIn('"event": "result"', r_drop.stdout)
            r_ok = self._invoke(["--session", "c-rec", "--chaos", "reconnect:1", "--state-dir", tmp], req)
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            evs = [json.loads(ln) for ln in r_ok.stdout.splitlines() if ln.strip()]
            self.assertEqual(evs[-1]["event"], "result")
            self.assertEqual(evs[-1]["result"]["status"], "SUCCESS")

    def test_one_shot_ask_decider_and_summary_modes(self) -> None:
        dec_prompt = (
            "You are the board's DECISION ENGINE for one thread.\n"
            "complete is available, if you find it true.\n"
        )
        r_dec = self._invoke(["--ask", "--output-format", "stream-json", "--decision", "auto"], dec_prompt)
        self.assertEqual(r_dec.returncode, 0, r_dec.stderr)
        dec_ev = json.loads(r_dec.stdout.strip().splitlines()[-1])
        self.assertIn("DECISION: complete", dec_ev["result"]["response"])

        sum_prompt = "Return ONLY a JSON object with title, subtitle, summary, open, buttons.\nReport:\nVerified WAL.\nLEFT: none\n"
        r_sum = self._invoke(["--ask", "--summary", "--output-format", "stream-json"], sum_prompt)
        self.assertEqual(r_sum.returncode, 0, r_sum.stderr)
        sum_ev = json.loads(r_sum.stdout.strip().splitlines()[-1])
        note = json.loads(sum_ev["result"]["response"])
        self.assertTrue(note["title"])
        self.assertIn("Verified WAL.", note["summary"])


class FixtureEngineIntegrationTests(unittest.TestCase):
    """Verify engine table isolation, driver planning, steer_runner execution, and decider routing."""

    def test_opt_in_isolation_keeps_production_engine_lists_clean(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fixture-optin-") as tmp:
            res = _run_py(
                Path(tmp),
                """
import json
from board import agents, decider, engines, reviews, threads

assert engines.FIXTURE in engines.CAPS
assert engines.caps_of(engines.FIXTURE).synthetic is True
assert engines.FIXTURE not in agents.ENGINES
assert engines.FIXTURE not in reviews.REVIEW_ENGINES
assert engines.FIXTURE not in threads.ENGINE_SID
assert agents.fixture_enabled() is False
assert "disabled" in agents.engine_missing(engines.FIXTURE)
eng, _m, why = agents.pick_engine(engines.FIXTURE)
assert eng == "" and "disabled" in why
print("OPT_IN_OK")
""",
            )
            self.assertIn("OPT_IN_OK", res.stdout)

    def test_stub_precedes_account_limit_and_fixture_keeps_review_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "settings.json").write_text(json.dumps({"agents": "codex", "continuity": {"enabled": True}}))
            _run_py(data, """
from board import agents, continuity, decider, reviewgate, store
account = continuity.account(agents.own_engine("decider"))
store.state["accounts"] = {account: {"kind": "limit", "until": "2999-01-01"}}
assert decider.known_limit()["skipped"]
text, info = decider.run_engine("You are the board's DECISION ENGINE. LEFT: step 2", ".")
assert info["mode"] == "stub" and "DECISION: continue" in text
t = {"engine": "fixture-agent", "title": "review retained work", "messages": []}
assert "assessment" in reviewgate.gate("T1", t)
""", {"BOARD_FIXTURE_AGENT": "1", "BOARD_DECIDER_MODE": "stub", "BOARD_FIXTURE_DECIDER_MODE": "stub"})

    def test_usage_audit_requires_valid_fixture_ledger(self) -> None:
        from scripts.benchmark_scale import audit_zero_cost, verified_zero_cost

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            ledger = data / "usage.jsonl"
            self.assertFalse(audit_zero_cost(data)["zero_cost_verified"])
            good = ('{"ev":"start","run":"r","engine":"fixture-agent","cost":0}\n'
                    '{"ev":"update","run":"r"}\n{"ev":"end","run":"r","outcome":"failed","cost":null}\n{"ev":"backfill"}\n')
            for bad in ("{", "{}", '{"ev":"end","run":"missing"}', '{"ev":"end","run":"r","spend":1}', '{"engine":"codex"}', '{"engine":"fixture-agent","cost":1}',
                        '{"engine":"fixture-agent","spend":0.00000001}', '{"engine":"fixture-agent","cost":"bad"}'):
                ledger.write_text(good + bad)
                self.assertFalse(audit_zero_cost(data)["zero_cost_verified"], bad)
            ledger.write_text(good)
            audit = audit_zero_cost(data)
            self.assertTrue(verified_zero_cost({"tiers": [{"audit": audit}], "chaos": {}}))
            self.assertFalse(verified_zero_cost({"tiers": [{"audit": audit}], "chaos": {"audit": {}}}))

    def test_enabled_driver_plan_run_steer_runner_and_zero_cost_decider(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fixture-driver-") as tmp:
            data = Path(tmp)
            res = _run_py(
                data,
                """
import json, pathlib, subprocess, sys
from board import agents, config, decider, engines, summaries
from board.engines.base import RunContext

assert agents.fixture_enabled() is True
assert agents.engine_missing(engines.FIXTURE) == ""
eng, model, why = agents.pick_engine("fixture-agent", "fixture-small/chaos:malformed_jsonl")
assert (eng, model, why) == ("fixture-agent", "fixture-small/chaos:malformed_jsonl", "")

t = {"id": "T1", "title": "fixture test", "cwd": str(config.HERE), "engine": "fixture-agent", "model": model, "effort": "low"}
ctx = RunContext("T1", t, {"id": "m1", "text": "check stream"}, "r1", "check stream")
plan = engines.get(engines.FIXTURE).plan_run(ctx)
assert plan.runner_engine == "fixture-agent"
assert t.get("fixture_sid")

proc = subprocess.run(plan.args, cwd=str(config.HERE), capture_output=True, text=True, encoding="utf-8", timeout=25)
assert proc.returncode == 0, proc.stderr
lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
parsed = []
raw_malformed = 0
for ln in lines:
    try:
        parsed.append(json.loads(ln))
    except ValueError:
        raw_malformed += 1
assert raw_malformed >= 2, "FixtureAdapter must pass malformed lines through to test runs.py resilience"
assert any(e.get("type") == "board.session" and e.get("engine") == "fixture-agent" for e in parsed)
assert any(e.get("type") == "turn.completed" and e.get("total_cost_usd") == 0.0 for e in parsed)
assert any(e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "agent_message"
           and (e.get("item") or {}).get("phase") != "commentary" for e in parsed)

# Test both subprocess and stub decider modes via decider.run_engine_fixture
txt_sub, info_sub = decider.run_engine_fixture("You are the board's DECISION ENGINE. complete is available.", str(config.HERE))
assert "DECISION: complete" in txt_sub and info_sub.get("cost_usd") == 0.0 and info_sub.get("mode") == "subprocess"

import os
os.environ["BOARD_FIXTURE_DECIDER_MODE"] = "stub"
txt_stub, info_stub = decider.run_engine_fixture("You are the board's DECISION ENGINE. LEFT: step 2", str(config.HERE))
assert "DECISION: continue" in txt_stub and info_stub.get("cost_usd") == 0.0 and info_stub.get("mode") == "stub"

# Test summary_note routes cleanly to fixture-agent with zero paid calls
from board import store
store.state["threads"]["T1"] = t
note = summaries.summary_note("Return ONLY a JSON object.\\nReport:\\nDone.\\nLEFT: none", "T1")
assert note["summary"]
print("DRIVER_OK")
""",
                extra_env={"BOARD_FIXTURE_AGENT": "1", "BOARD_FIXTURE_DECIDER_MODE": "subprocess"},
            )
            self.assertIn("DRIVER_OK", res.stdout, res.stderr)


class LiveBoardFixtureEndToEndTests(unittest.TestCase):
    """Real live server.py + HTTP + SSE + SQLite WAL + fixture-agent + chaos verification."""

    def _req(self, port: int, cookie: str, path: str, body: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
        headers = {"Host": f"127.0.0.1:{port}", "Cookie": cookie}
        raw = None
        if body is not None:
            headers["Origin"] = f"http://127.0.0.1:{port}"
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode("utf-8")
        conn = HTTPConnection("127.0.0.1", port, timeout=25)
        try:
            conn.request("GET" if body is None else "POST", path, raw, headers)
            with conn.getresponse() as resp:
                data = resp.read()
                return resp.status, (json.loads(data) if data else {})
        finally:
            conn.close()

    def test_live_http_multi_turn_decision_queue_chaos_and_sqlite_wal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fixture-live-e2e-", ignore_cleanup_errors=True) as tmp:   # Windows keeps a runner's files a moment after the server ends
            root = Path(tmp)
            data_dir = root / "data"
            work_dir = root / "work"
            data_dir.mkdir()
            work_dir.mkdir()
            port = _free_port()
            settings_file = data_dir / "board-settings.json"
            settings_file.write_text(
                json.dumps({
                    "agents": "fixture-agent",
                    "default_where": "local",
                    "local_runs_max": 4,
                    "self_update": {"mode": "off"},
                    "review_gate": False,
                    "settle_routine": False,
                    "fixture_agent": {"enabled": True, "decider_mode": "stub", "decision": "auto"},
                }),
                encoding="utf-8",
            )
            auth_file = data_dir / "authority.md"
            auth_file.write_text((ROOT / "authority.example.md").read_text(encoding="utf-8"), encoding="utf-8")
            env = dict(os.environ)
            env.update({
                "BOARD_DATA": str(data_dir),
                "BOARD_PORT": str(port),
                "BOARD_SETTINGS": str(settings_file),
                "BOARD_AUTHORITY": str(auth_file),
                "BOARD_POLICY": "strict",
                "BOARD_SELF_UPDATE": "0",
                "BOARD_CANARY": "0",
                "BOARD_NO_BROWSER": "1",
                "BOARD_FIXTURE_AGENT": "1",
                "BOARD_FIXTURE_DECIDER_MODE": "stub",
            })
            env.pop("BOARD_SESSION", None)
            env.pop("BOARD_SESSION_FILE", None)

            proc = subprocess.Popen(
                [sys.executable, "-I", str(ROOT / "server.py")],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                cookie = ""
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    try:
                        conn = HTTPConnection("127.0.0.1", port, timeout=2)
                        conn.request("GET", "/login", headers={"Host": f"127.0.0.1:{port}"})
                        with conn.getresponse() as r:
                            r.read()
                            if r.status in (200, 303) and r.getheader("Set-Cookie"):
                                cookie = str(r.getheader("Set-Cookie")).split(";", 1)[0]
                                conn.close()
                                break
                        conn.close()
                    except OSError:
                        time.sleep(0.1)
                self.assertTrue(cookie, "live server did not start")

                # /api/engines includes fixture-agent when enabled
                code, eng_res = self._req(port, cookie, "/api/engines")
                self.assertEqual(code, 200)
                eng_names = [e["name"] for e in eng_res["engines"]]  # type: ignore[index]
                self.assertIn("fixture-agent", eng_names)

                # 1) Multi-turn thread: turn 1 -> decider queues continue -> turn 2 -> decider marks complete
                c1, o1 = self._req(port, cookie, "/api/threads/new", {
                    "size": "small", "cloud": False,
                    "title": "Multi-turn fixture",
                    "goal": "Complete 2 deterministic turns",
                    "cwd": str(work_dir),
                    "engine": "fixture-agent",
                    "model": "fixture-small/turns:2",
                    "where": "local",
                    "first_message": "Execute two replay turns.",
                })
                self.assertEqual(c1, 200, o1)
                tid_multi = str(o1["thread"])

                # 2) Mid-turn exit chaos thread: fails with brokeOff=True
                c2, o2 = self._req(port, cookie, "/api/threads/new", {
                    "size": "small", "cloud": False,
                    "title": "Crash fixture",
                    "goal": "Detect mid-turn exit",
                    "cwd": str(work_dir),
                    "engine": "fixture-agent",
                    "model": "fixture-small/chaos:mid_turn_exit:1",
                    "where": "local",
                    "first_message": "Crash mid-turn.",
                })
                self.assertEqual(c2, 200, o2)
                tid_crash = str(o2["thread"])

                # Wait for both threads to finish all turns & decisions
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    _, st = self._req(port, cookie, "/api/state")
                    ths = st.get("threads") or {}
                    busy = any(
                        ths.get(t, {}).get("run") == "running" or ths.get(t, {}).get("deciding")  # type: ignore[union-attr]
                        for t in (tid_multi, tid_crash)
                    )
                    if not busy:
                        # Ensure multi-turn thread actually ran at least 2 messages (initial + decider continue)
                        _, mm = self._req(port, cookie, f"/api/messages?thread={tid_multi}")
                        turns = mm.get("messages") or []
                        _, crash = self._req(port, cookie, f"/api/messages?thread={tid_crash}")
                        failures = crash.get("messages") or []
                        if (isinstance(turns, list) and len(turns) >= 2 and all(m.get("state") == "answered" for m in turns)
                                and isinstance(failures, list) and failures and failures[-1].get("state") == "failed"):
                            break
                    time.sleep(0.2)

                _, mm = self._req(port, cookie, f"/api/messages?thread={tid_multi}")
                msgs_multi = mm.get("messages") or []
                self.assertGreaterEqual(len(msgs_multi), 2)  # type: ignore[arg-type]
                self.assertTrue(all(m.get("state") == "answered" for m in msgs_multi))  # type: ignore[union-attr]
                self.assertIn("GOAL REACHED: yes", str(msgs_multi[-1].get("answer") or ""))  # type: ignore[index]

                _, mc = self._req(port, cookie, f"/api/messages?thread={tid_crash}")
                msgs_crash = mc.get("messages") or []
                self.assertEqual(msgs_crash[-1].get("state"), "failed")  # type: ignore[index]
                self.assertTrue(msgs_crash[-1].get("brokeOff"))  # type: ignore[index]

                # Verify /api/threads?tab=all works and SQLite WAL is intact
                c_all, _ = self._req(port, cookie, "/api/threads?tab=all")
                self.assertEqual(c_all, 200)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

            with closing(sqlite3.connect(data_dir / "board.db")) as con:
                self.assertEqual(str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
                self.assertEqual(str(con.execute("PRAGMA integrity_check").fetchone()[0]).lower(), "ok")


if __name__ == "__main__":
    unittest.main()
