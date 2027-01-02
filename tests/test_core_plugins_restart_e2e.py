"""The core plugins history, agent_runtime and orchestration, and the storage-manager store plugin, in a real Board.

Each test drives real processes on an isolated ``BOARD_DATA``: a store seeded and flushed to ``board.db`` by one
interpreter, then a real ``server.py`` answering ``/api/plugins`` and ``/api/context/*``, stopped, and a second
``server.py`` on the same data. What a plugin answers, what ``board-settings.json`` and the plugin's ``data.json``
hold, and which modules a fresh interpreter loads are read back from the live processes and the disk, never mocked.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent.parent
SECRET = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1"
CORE = ("agent_runtime", "history", "orchestration")
ENGINES = {"claude", "codex", "antigravity", "pi", "fatt"}
# The watches the orchestration plugin dispatches on each heartbeat (board/plugins/core/orchestration/plugin.py).
ORCH_WATCHES = {"decisions.policy_changed", "decisions.stale_deciding", "decisions.undecided_answers",
                "decisions.auto_accept_due", "resolution.sweep", "rounds.tick", "supervisor.retire_watch",
                "supervisor.periodic_tick"}

SEED = textwrap.dedent(f"""
    import sys
    sys.path.insert(0, ".")
    from board import store
    with store.lock:
        store.state["threads"]["T1"] = {{"id": "T1", "title": "child", "cwd": ".", "ccid": "sess-1",
                                        "parent_orch_conversation_id": "conv-9", "parent_orch_turn_id": "turn-3",
                                        "lastContextTokens": 10}}
        for n in range(3):
            store.state["messages"].append({{"id": f"m{{n}}", "thread": "T1", "at": f"2026-12-01T10:0{{n}}:00Z",
                                             "state": "answered", "principal": "user", "text": f"question {{n}}",
                                             "answer": f"answer {{n}} key {SECRET}",
                                             "answeredAt": f"2026-12-01T10:0{{n}}:30Z"}})
    store.save_and_push(["T1"])
    store.flush()
""")


# agent_runtime keeps no state of its own: what must survive a restart is each thread's ``engine`` and the session id
# in that engine's ``sid_field`` (both saved in the store), the plugin's enabled flag (board-settings.json), and the
# engine registry, rebuilt from code on every start. An adapter registered at run time is process-local by design.
RUNTIME_SEED = textwrap.dedent("""
    import sys
    sys.path.insert(0, ".")
    from dataclasses import replace
    from board import engines, store
    with store.lock:
        store.state["threads"]["TC"] = {"id": "TC", "title": "codex work", "cwd": ".", "engine": "codex",
                                        "codex_sid": "cx-session-1"}
        store.state["threads"]["TP"] = {"id": "TP", "title": "pi work", "cwd": ".", "engine": "pi",
                                        "pi_sid": "pi-session-1", "ccid": "cc-earlier"}
        store.state["threads"]["TX"] = {"id": "TX", "title": "retired engine", "cwd": ".",
                                        "engine": "retired-engine", "ccid": "cc-session-1"}
    store.save_and_push(["TC", "TP", "TX"])
    store.flush()
    caps = replace(engines.caps_of("fatt"), name="scratch", sid_field="scratch_sid")
    engines.REGISTRY.register(engines.Adapter(caps, lambda: engines.get("fatt")))
    assert "scratch" in engines.REGISTRY.names(work=True)
""")

RUNTIME_READ = textwrap.dedent("""
    import json, sys
    sys.path.insert(0, ".")
    from board import engines, store
    fields = engines.sid_fields()
    with store.lock:
        threads = {tid: dict(store.state["threads"][tid]) for tid in ("TC", "TP", "TX")}
    print(json.dumps({
        "engines": list(engines.REGISTRY.names(work=True)),
        "sidFields": fields,
        "threads": {tid: {"engine": engines.engine_of(t), "sids": {e: t.get(f) for e, f in fields.items() if t.get(f)},
                          "otherHistory": engines.REGISTRY.has_history(t, engines.engine_of(t))}
                    for tid, t in threads.items()},
    }, sort_keys=True))
""")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http(port: int, method: str, path: str, body: dict[str, Any] | None = None, *,
          cookie: str = "") -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"}
    if cookie:
        headers["Cookie"] = cookie
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(text) if text else {}
    finally:
        conn.close()


class _Board:
    """One isolated data folder shared by a store seeder, plain interpreters and successive ``server.py`` processes."""

    SESSION = "core-plugins-restart-session-0123456789"

    def __init__(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-core-plugins-"))
        self.data = self.work / "data"
        self.data.mkdir()
        self.settings = self.work / "board-settings.json"
        self.settings.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        (self.work / "authority.md").write_text("# Test Authority\n", encoding="utf-8")
        (self.work / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
        self.proc: subprocess.Popen[bytes] | None = None
        self.port = 0
        self.log = self.work / "server.log"

    def env(self, **extra: str) -> dict[str, str]:
        return {**os.environ, "BOARD_DATA": str(self.data), "BOARD_SETTINGS": str(self.settings),
                "BOARD_AUTHORITY": str(self.work / "authority.md"), "BOARD_POLICY": str(self.work / "policy.json"),
                "BOARD_DOTENV": "0", **extra}

    def python(self, code: str) -> str:
        out = subprocess.run([sys.executable, "-I", "-c", code], cwd=HERE, env=self.env(), capture_output=True,
                             text=True, timeout=120, check=False)
        if out.returncode:
            raise AssertionError(out.stderr[-3000:])
        return out.stdout.strip()

    @property
    def cookie(self) -> str:
        return f"board_session_{self.port}={self.SESSION}"

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        return _http(self.port, method, path, body, cookie=self.cookie)

    def action(self, plugin: str, action: str, **params: Any) -> tuple[int, dict[str, Any]]:
        return self.call("POST", "/api/plugins/action", {"id": plugin, "action": action, "params": params})

    def plugin(self, plugin_id: str) -> dict[str, Any]:
        st, body = self.call("GET", f"/api/plugins?id={plugin_id}")
        if st != 200:
            raise AssertionError(body)
        return body["plugin"]

    def start(self) -> int:
        self.port = _free_port()
        env = self.env(BOARD_PORT=str(self.port), BOARD_SESSION=self.SESSION, BOARD_NO_BROWSER="1",
                       BOARD_CLEANUP="0", BOARD_HOUSEKEEPING="0", BOARD_ALLOW_OTHER_BRANCH="1", BOARD_PLUGINS="1")
        with self.log.open("ab") as fh:
            self.proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=HERE, env=env,
                                         stdout=fh, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"server.py exited {self.proc.returncode}:\n{self.tail()}")
            try:
                if _http(self.port, "GET", "/api/health")[0] == 200:
                    return self.proc.pid
            except OSError:
                pass
            time.sleep(0.2)
        raise AssertionError(f"server.py never became healthy:\n{self.tail()}")

    def tail(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")[-3000:] if self.log.is_file() else ""

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=15,
                           check=False)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)

    def close(self) -> None:
        self.stop()
        shutil.rmtree(self.work, ignore_errors=True)


class CorePluginsInFreshInterpreters(unittest.TestCase):
    """Unit level: registration, laziness and the in-process answers, each in its own interpreter."""

    def setUp(self) -> None:
        self.board = _Board()
        self.addCleanup(self.board.close)

    def test_registration_loads_no_plugin_module_and_each_answers_on_first_use(self) -> None:
        self.board.python(SEED)
        got = json.loads(self.board.python(textwrap.dedent("""
            import json, sys
            sys.path.insert(0, ".")
            from board import plugins
            reg = plugins.PluginRegistry()
            ids = plugins.ensure_builtins_registered(reg)
            lazy = [m for m in sys.modules if m.startswith(("board.plugins.builtin.history",
                    "board.plugins.builtin.agent_runtime", "board.plugins.builtin.storage_manager",
                    "board.plugins.core.orchestration"))]
            out = {"lazy": lazy, "ids": sorted(reg.list_ids())}
            out["loadedBefore"] = {p: reg.is_loaded(p) for p in ("history", "agent_runtime", "orchestration")}
            out["tiers"] = {p: [reg.get(p).manifest.tier, reg.is_enabled(p)] for p in
                            ("history", "agent_runtime", "orchestration")}
            out["storage"] = reg.is_enabled("storage-manager")
            out["engines"] = sorted(reg.run_action("agent_runtime", "status", {})["engines"])
            page = reg.run_action("history", "conversation", {"id": "T1", "limit": 2})
            out["page"] = [page["total"], len(page["messages"]), bool(page.get("before") or page.get("nextBefore")
                           or page.get("hasMore"))]
            out["leak"] = json.dumps(page).count("a1b2c3d4e5f6g7h8i9j0k1")
            out["link"] = reg.run_action("history", "link", {"thread": "T1"})["line"]
            out["orchDecisionsLoaded"] = "board.plugins.core.orchestration.decisions" in sys.modules
            try:
                reg.set_enabled("orchestration", False)
            except ValueError as exc:
                out["orchOff"] = str(exc)
            print(json.dumps(out))
        """)).splitlines()[-1])
        self.assertEqual([], got["lazy"], "registering built-ins must import no plugin module")
        self.assertTrue({"history", "agent_runtime", "orchestration", "storage-manager"} <= set(got["ids"]))
        self.assertEqual({"history": False, "agent_runtime": False, "orchestration": False}, got["loadedBefore"])
        self.assertEqual({p: ["core", True] for p in CORE}, got["tiers"])
        self.assertFalse(got["storage"], "storage-manager is opt-in")
        self.assertEqual(sorted(ENGINES), got["engines"])
        self.assertEqual(3, got["page"][0])
        self.assertEqual(2, got["page"][1])
        self.assertEqual(0, got["leak"], "a conversation page must never carry a credential")
        self.assertIn("/api/context/conversation/conv-9?turn=turn-3", got["link"])
        self.assertFalse(got["orchDecisionsLoaded"], "loading orchestration's manifest must not import its engine")
        self.assertEqual("Board requires orchestration", got["orchOff"])

    def test_storage_manager_ring_buffer_and_toggle_survive_a_new_interpreter(self) -> None:
        code = textwrap.dedent("""
            import json, sys
            sys.path.insert(0, ".")
            from board import plugins
            reg = plugins.PluginRegistry()
            plugins.ensure_builtins_registered(reg)
            if FIRST:
                reg.set_enabled("storage-manager", True)
            else:
                reg.start_enabled()
            n = reg.run_action("storage-manager", "sample", {})["growth"]["sampleCount"]
            print(json.dumps({"enabled": reg.is_enabled("storage-manager"), "samples": n}))
            reg.stop_all()
        """)
        first = json.loads(self.board.python("FIRST = True\n" + code).splitlines()[-1])
        # set_enabled starts the plugin (one sample) and the action takes another.
        self.assertEqual({"enabled": True, "samples": 2}, first)
        saved = json.loads(self.board.settings.read_text(encoding="utf-8"))
        self.assertIs(True, saved["plugins"]["storage-manager"]["enabled"])
        data_json = self.board.data / "plugins" / "storage-manager" / "data.json"
        self.assertEqual(2, len(json.loads(data_json.read_text(encoding="utf-8"))["samples"]))
        second = json.loads(self.board.python("FIRST = False\n" + code).splitlines()[-1])
        self.assertEqual({"enabled": True, "samples": 4}, second, "the ring buffer must continue, not restart")


class CorePluginsAcrossServerRestart(unittest.TestCase):
    """Integration and restart durability: live HTTP on server.py, stopped and started again on the same data."""

    def setUp(self) -> None:
        self.board = _Board()
        self.addCleanup(self.board.close)

    def _core_answers(self) -> dict[str, Any]:
        """What the three core plugins answer over live HTTP right now."""
        b = self.board
        st, overview = b.call("GET", "/api/plugins")
        self.assertEqual(200, st, overview)
        by_id = {p["id"]: p for p in overview["plugins"]}
        for pid in CORE:
            self.assertTrue(by_id[pid]["enabled"], by_id[pid])
        st, runtime = b.action("agent_runtime", "status")
        self.assertEqual(200, st, runtime)
        self.assertEqual(ENGINES, set(runtime["result"]["engines"]))
        st, page = b.action("history", "conversation", id="T1", limit=50)
        self.assertEqual(200, st, page)
        st, route = b.call("GET", "/api/context/conversation/T1?limit=50")
        self.assertEqual(200, st, route)
        self.assertEqual(route, page["result"], "the plugin and /api/context/conversation must answer the same page")
        self.assertNotIn(SECRET, json.dumps(page))
        st, link = b.action("history", "link", thread="T1")
        self.assertEqual(200, st, link)
        self.assertIn("conv-9", link["result"]["line"])
        st, missing = b.action("history", "conversation", id="ghost")
        self.assertGreaterEqual(st, 400, missing)
        st, index = b.action("history", "index")
        self.assertEqual(200, st, index)
        st, index_route = b.call("GET", "/api/context/index")
        self.assertEqual(200, st, index_route)
        self.assertEqual(index_route, index["result"])
        st, compaction = b.action("history", "compaction", thread="T1")
        self.assertEqual(200, st, compaction)
        self.assertEqual("T1", compaction["result"]["thread"])
        watches = self._settled_watches()
        st, off = b.call("POST", "/api/plugins/toggle", {"id": "orchestration", "enabled": False})
        self.assertGreaterEqual(st, 400, off)
        self.assertTrue(b.plugin("orchestration")["running"], "a refused disable must leave orchestration running")
        return {"messages": [m.get("id") for m in page["result"]["messages"]], "total": page["result"]["total"],
                "watches": sorted(watches)}

    def _settled_watches(self) -> dict[str, Any]:
        """Orchestration watch health once the server's heartbeat has dispatched every watch at least once."""
        deadline = time.monotonic() + 30
        health: dict[str, Any] = {}
        while time.monotonic() < deadline:
            st, body = self.board.action("orchestration", "status")
            self.assertEqual(200, st, body)
            health = body["result"]["watches"]
            if ORCH_WATCHES <= set(health) and all(health[k]["lastRunAt"] and not health[k]["inFlight"]
                                                   for k in ORCH_WATCHES):
                break
            time.sleep(0.25)
        self.assertEqual(set(), ORCH_WATCHES - set(health), health)
        self.assertEqual([], [k for k in ORCH_WATCHES if not health[k]["lastRunAt"]], health)
        self.assertEqual([], [k for k in ORCH_WATCHES if health[k]["lastError"]], health)
        return {k: health[k] for k in ORCH_WATCHES}

    def test_core_plugins_answer_the_same_before_and_after_a_restart(self) -> None:
        b = self.board
        b.python(SEED)
        pid1 = b.start()
        before = self._core_answers()
        # The three seeded messages, plus whatever orchestration's decision engine posted to the idle thread.
        self.assertTrue({"m0", "m1", "m2"} <= set(before["messages"]), before)
        b.stop()
        pid2 = b.start()
        self.assertNotEqual(pid1, pid2)
        after = self._core_answers()
        self.assertEqual(before["watches"], after["watches"])
        self.assertEqual(set(), set(before["messages"]) - set(after["messages"]),
                         "every message answered before the restart must still be served after it")
        self.assertGreaterEqual(after["total"], before["total"])

    def _runtime_state(self) -> dict[str, Any]:
        return json.loads(self.board.python(RUNTIME_READ).splitlines()[-1])

    def test_agent_runtime_engines_sessions_and_toggle_survive_restarts(self) -> None:
        b = self.board
        b.python(RUNTIME_SEED)
        seeded = self._runtime_state()
        expected = {
            "TC": {"engine": "codex", "sids": {"codex": "cx-session-1"}, "otherHistory": False},
            "TP": {"engine": "pi", "sids": {"claude": "cc-earlier", "pi": "pi-session-1"}, "otherHistory": True},
            "TX": {"engine": "claude", "sids": {"claude": "cc-session-1"}, "otherHistory": False},
        }
        self.assertEqual(expected, seeded["threads"], "an unknown engine must resolve to claude")
        self.assertEqual(sorted(ENGINES), sorted(seeded["engines"]),
                         "an adapter registered at run time must not outlive its process")
        self.assertNotIn("scratch", seeded["sidFields"])

        b.start()
        st, status1 = b.action("agent_runtime", "status")
        self.assertEqual(200, st, status1)
        st, off = b.call("POST", "/api/plugins/toggle", {"id": "agent_runtime", "enabled": False})
        self.assertEqual(200, st, off)
        self.assertEqual((False, False), (off["plugin"]["enabled"], off["plugin"]["running"]))
        st, refused = b.action("agent_runtime", "status")
        self.assertEqual(409, st, refused)
        b.stop()
        self.assertIs(False, json.loads(b.settings.read_text(encoding="utf-8"))["plugins"]["agent_runtime"]["enabled"])
        self.assertEqual(seeded, self._runtime_state(), "a server run must keep every thread's engine and session")

        b.start()
        self.assertEqual((False, False), (b.plugin("agent_runtime")["enabled"], b.plugin("agent_runtime")["running"]),
                         "a disabled agent_runtime must stay disabled after a restart")
        st, refused = b.action("agent_runtime", "status")
        self.assertEqual(409, st, refused)
        st, on = b.call("POST", "/api/plugins/toggle", {"id": "agent_runtime", "enabled": True})
        self.assertEqual(200, st, on)
        b.stop()
        self.assertEqual(seeded, self._runtime_state(), "a stopped runtime plugin must not touch thread sessions")

        b.start()
        self.assertEqual((True, True), (b.plugin("agent_runtime")["enabled"], b.plugin("agent_runtime")["running"]))
        st, status3 = b.action("agent_runtime", "status")
        self.assertEqual(200, st, status3)
        self.assertEqual(status1["result"], status3["result"])
        self.assertEqual(ENGINES, set(status3["result"]["engines"]))
        b.stop()
        self.assertEqual(seeded, self._runtime_state())

    def test_storage_manager_toggle_and_samples_survive_restarts(self) -> None:
        b = self.board
        b.start()
        off = b.plugin("storage-manager")
        self.assertEqual((False, False), (off["enabled"], off["running"]))
        st, refused = b.action("storage-manager", "sample")
        self.assertEqual(409, st, refused)
        st, on = b.call("POST", "/api/plugins/toggle", {"id": "storage-manager", "enabled": True})
        self.assertEqual(200, st, on)
        self.assertTrue(on["plugin"]["running"])
        st, sample = b.action("storage-manager", "sample")
        self.assertEqual(200, st, sample)
        count1 = sample["result"]["growth"]["sampleCount"]
        self.assertGreaterEqual(count1, 2)
        st, dry = b.action("storage-manager", "cleanup")
        self.assertEqual(200, st, dry)
        st, bad = b.action("storage-manager", "housekeeping_run", job="no-such-job")
        self.assertEqual(400, st, bad)
        b.stop()

        data_json = b.data / "plugins" / "storage-manager" / "data.json"
        first_ts = [s["ts"] for s in json.loads(data_json.read_text(encoding="utf-8"))["samples"]]
        self.assertEqual(count1, len(first_ts))
        self.assertIs(True, json.loads(b.settings.read_text(encoding="utf-8"))["plugins"]["storage-manager"]["enabled"])

        b.start()
        back = b.plugin("storage-manager")
        self.assertEqual((True, True), (back["enabled"], back["running"]), "an enabled plugin must come back running")
        st, sample2 = b.action("storage-manager", "sample")
        self.assertEqual(200, st, sample2)
        # The restart's start() (and any due tick) sampled, this action once more: every earlier sample was kept.
        count2 = sample2["result"]["growth"]["sampleCount"]
        self.assertGreaterEqual(count2, count1 + 2)
        self.assertEqual(first_ts, [s["ts"] for s in json.loads(data_json.read_text(encoding="utf-8"))["samples"]][:count1])
        st, off2 = b.call("POST", "/api/plugins/toggle", {"id": "storage-manager", "enabled": False})
        self.assertEqual(200, st, off2)
        b.stop()

        b.start()
        gone = b.plugin("storage-manager")
        self.assertEqual((False, False), (gone["enabled"], gone["running"]), "a disabled plugin must stay off")
        self.assertEqual(count2, len(json.loads(data_json.read_text(encoding="utf-8"))["samples"]),
                         "a disabled plugin must not sample after a restart")
        for pid in CORE:
            self.assertTrue(b.plugin(pid)["enabled"], pid)


if __name__ == "__main__":
    unittest.main()
