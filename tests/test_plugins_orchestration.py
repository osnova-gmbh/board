"""The core-shipped orchestration plugin (board/plugins/builtin/orchestration.py) on an isolated data folder: it is
registered as a built-in, reads the same state as the /api/* endpoints of orch, multi_orch, rounds and decisions, drives
nothing, and those endpoints answer exactly as before over live HTTP."""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-orchestration-plugin-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, multi_orch, plugins, store, web
from board.plugins.builtin import OrchestrationPlugin

assert config.DATA == TMP / "data", "tests must never touch the real data folder"


def tearDownModule() -> None:
    shutil.rmtree(TMP, ignore_errors=True)


class OrchestrationBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.srv.server_port
        saved = web.HOSTS, web.ORIGINS
        web.HOSTS = {f"127.0.0.1:{self.port}"}
        web.ORIGINS = {f"http://127.0.0.1:{self.port}"}
        th = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        th.start()

        def stop() -> None:
            self.srv.shutdown()
            self.srv.server_close()
            th.join(timeout=3)
            web.HOSTS, web.ORIGINS = saved
        self.addCleanup(stop)

    def req(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
                   "Cookie": f"{web.COOKIE}={config.SESSION}"}
        raw = json.dumps(body).encode() if body is not None else None
        if raw is not None:
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        finally:
            conn.close()

    def test_registered_core_builtin_that_drives_nothing(self) -> None:
        reg = plugins.PluginRegistry(data_root=config.DATA)
        self.assertIn("orchestration", plugins.ensure_builtins_registered(reg))
        self.assertIn("orchestration", plugins.BUILTIN_PLUGIN_IDS)
        m = reg.get("orchestration").manifest
        self.assertEqual((m.source, m.tier, m.default_enabled), ("builtin", "core", True))
        self.assertEqual(m.capabilities, ("orchestration", "orch", "multi_orch", "rounds", "decisions"))
        plugin = OrchestrationPlugin()
        ctx = plugins.PluginContext("orchestration", data_root=config.DATA)
        multi_orch.ensure_base()           # the base record GET /api/orchestrators makes on first use, too
        with store.lock:
            before = json.dumps(store.state.get("orchestrators"), sort_keys=True, default=str)
        self.assertEqual(plugin.tick(ctx, time.time()), {"ok": True})
        st = plugin.status(ctx)
        self.assertEqual(st["modules"], ["orch", "multi_orch", "rounds", "decisions"])
        self.assertEqual(st["orchestrators"], len(multi_orch.list_orchestrators(include_retired=False)))
        self.assertIn("every_min", st["rounds"])
        card = plugin.card(ctx)
        self.assertIn("orchestrators", card["headline"])
        with store.lock:
            self.assertEqual(json.dumps(store.state.get("orchestrators"), sort_keys=True, default=str), before)
        with self.assertRaises(ValueError):
            plugin.handle_action(ctx, "spawn", {})

    def test_plugin_and_existing_endpoints_agree_over_http(self) -> None:
        st, listed = self.req("GET", "/api/orchestrators?include_retired=0")
        self.assertEqual(st, 200, listed)
        self.assertEqual(listed["base_id"], multi_orch.BASE_ID)
        st, view = self.req("GET", "/api/plugins?id=orchestration")
        self.assertEqual(st, 200, view)
        self.assertEqual((view["plugin"]["tier"], view["plugin"]["source"]), ("core", "builtin"))
        st, res = self.req("POST", "/api/plugins/action", {"id": "orchestration", "action": "orchestrators"})
        self.assertEqual(st, 200, res)
        got = res.get("result", res)
        self.assertEqual([o["orch_id"] for o in got["orchestrators"]], [o["orch_id"] for o in listed["orchestrators"]])
        st, res = self.req("POST", "/api/plugins/action", {"id": "orchestration", "action": "status"})
        self.assertEqual(st, 200, res)
        self.assertEqual(res.get("result", res)["orchestrators"], len(listed["orchestrators"]))


if __name__ == "__main__":
    unittest.main()
