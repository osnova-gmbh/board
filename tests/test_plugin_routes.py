"""Declarative plugin route mounting (board/plugins/routes.py): the router's own rules, and the live board server
answering every ``/api/plugins*`` path through it exactly as before (status codes, bodies, auth order), plus plugin-
declared routes mounted lazily under ``/api/plugin/<id>/`` on the first request.

Run:  uv run pytest tests/test_plugin_routes.py -q
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import pathlib
import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from typing import Any, ClassVar

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-plugin-routes-"))
os.environ.setdefault("BOARD_DATA", str(TMP / "data"))
os.environ.setdefault("BOARD_SETTINGS", str(TMP / "board-settings.json"))
os.environ.setdefault("BOARD_DOTENV", "0")
(TMP / "data").mkdir(parents=True, exist_ok=True)

from board import config, plugins, web
from board.plugins import host, routes
from board.plugins.registry import LazyPlugin
from board.plugins.routes import RouteRefused, RouteRequest, Router

SECRET = b"route-test-secret"


class RouterRules(unittest.TestCase):
    def test_exact_prefix_stage_and_page_only_matching(self) -> None:
        r = Router()
        r.add("GET", "/api/x", lambda q: (200, {"x": True}))
        r.add("POST", "/api/hook/", lambda q: (200, {"tail": q.params["tail"]}), prefix=True, stage="public")
        r.add("POST", "/api/admin", lambda q: (200, {}), page_only=True)
        self.assertIsNotNone(r.match("GET", "/api/x"))
        self.assertIsNone(r.match("POST", "/api/x"))
        self.assertIsNone(r.match("GET", "/api/x/"))
        self.assertIsNone(r.match("POST", "/api/hook/abc"), "a public route is not matched at the page stage")
        hook = r.match("POST", "/api/hook/abc", stage="public")
        assert hook is not None
        self.assertEqual(r.dispatch(hook, RouteRequest("POST", "/api/hook/abc")), (200, {"tail": "abc"}))
        admin = r.match("POST", "/api/admin")
        assert admin is not None
        self.assertEqual(r.dispatch(admin, RouteRequest("POST", "/api/admin"))[0], 403)
        self.assertEqual(r.dispatch(admin, RouteRequest("POST", "/api/admin", authed=True))[0], 200)

    def test_duplicates_and_bad_declarations_are_refused(self) -> None:
        r = Router()
        r.add("GET", "/api/x", lambda q: (200, {}))
        with self.assertRaises(ValueError):
            r.add("GET", "/api/x", lambda q: (200, {}))
        for bad in (("BREW", "/api/y"), ("GET", "api/y"), ("GET", "/api/y?q=1")):
            with self.assertRaises(ValueError):
                r.add(bad[0], bad[1], lambda q: (200, {}))
        with self.assertRaises(ValueError):
            r.add("GET", "/api/z", lambda q: (200, {}), stage="nowhere")

    def test_every_original_plugin_path_is_mounted(self) -> None:
        mounted = {(x.method, x.path, x.stage) for x in routes.ROUTER.routes()}
        for item in (("GET", "/api/plugins", "page"), ("GET", "/api/plugins/events", "page"),
                     ("POST", "/api/plugins/toggle", "page"), ("POST", "/api/plugins/reload", "page"),
                     ("POST", "/api/plugins/install", "page"), ("POST", "/api/plugins/action", "page"),
                     ("POST", "/api/plugins/webhook/", "public")):
            self.assertIn(item, mounted)

    def test_plugin_routes_are_namespaced_and_cannot_shadow_core_paths(self) -> None:
        r = Router()
        got = routes.mount_plugin_routes("demo", [{"method": "GET", "path": "hello", "handler": lambda q: (200, {})}], r)
        self.assertEqual([x.path for x in got], ["/api/plugin/demo/hello"])
        for bad in ("../plugins", "a/../../b"):
            with self.assertRaises(ValueError):
                routes.mount_plugin_routes("demo", [{"path": bad, "handler": lambda q: (200, {})}], r)
        with self.assertRaises(ValueError):
            routes.mount_plugin_routes("Bad Id", [], r)

    def test_webhook_refusals_happen_before_the_body_is_read(self) -> None:
        def never(n: int) -> bytes:
            raise AssertionError("the body must not be read")
        hook = routes.ROUTER.match("POST", "/api/plugins/webhook/x", stage="public")
        assert hook is not None
        for req, code in ((RouteRequest("POST", "/api/plugins/webhook/x", raw_query="token=1", read_raw=never), 400),
                          (RouteRequest("POST", "/api/plugins/webhook/x", headers={"Content-Length": "99999999"},
                                        read_raw=never), 413),
                          (RouteRequest("POST", "/api/plugins/webhook/x", headers={"Content-Length": "x"},
                                        read_raw=never), 400)):
            with self.assertRaises(RouteRefused) as cm:
                routes.ROUTER.dispatch(hook, req)
            self.assertEqual(cm.exception.code, code)


class _HookPlugin(host.BasePlugin):
    """A real plugin with a signed webhook, a declared route and an action."""

    manifest = host.PluginManifest(id="route-demo", name="Route Demo", version="1.0.0", description="route demo",
                                   webhook_auth="hmac-sha256")
    hits: ClassVar[list[str]] = []
    header_names: ClassVar[list[set[str]]] = []

    def handle_webhook(self, ctx: host.PluginContext, headers: dict, body: bytes) -> dict:
        self.header_names.append({k.lower() for k in headers})
        sig = {k.lower(): v for k, v in headers.items()}.get("x-signature", "")
        if not hmac.compare_digest(sig, hmac.new(SECRET, body, hashlib.sha256).hexdigest()):
            raise PermissionError("bad signature")
        self.hits.append(body.decode())
        return {"ok": True, "got": body.decode()}

    def handle_action(self, ctx: host.PluginContext, action: str, params: Any) -> dict:
        if action == "echo":
            return {"echo": dict(params)}
        raise ValueError(f"unknown action {action}")

    def routes(self) -> list[dict]:
        return [{"method": "GET", "path": "hello", "handler": lambda q: (200, {"hello": q.q("name", "world")}),
                 "page_only": False, "summary": "say hello"},
                {"method": "POST", "path": "echo", "handler": lambda q: (200, {"echo": dict(q.body)})},
                {"method": "GET", "path": "private", "handler": lambda q: (200, {"private": True})}]


class LiveServerRoutes(unittest.TestCase):
    """The real board HTTP handler (web.H) on a socket, with an isolated registry and data folder."""

    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plugin-routes-live-"))
        self.data = self.work / "data"
        self.data.mkdir()
        self.settings = self.work / "board-settings.json"
        self.settings.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        self._old = config.SETTINGS_FILE, config.DATA, plugins.REGISTRY, plugins._builtins_loaded
        config.SETTINGS_FILE, config.DATA = self.settings, self.data
        plugins.REGISTRY = plugins.PluginRegistry(data_root=self.data)
        plugins._builtins_loaded = True
        plugins.REGISTRY.register(LazyPlugin(_HookPlugin.manifest, lambda: _HookPlugin()))
        routes.forget_plugin_routes("route-demo")
        _HookPlugin.hits = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.srv.server_port
        self._hosts = web.HOSTS, web.ORIGINS
        web.HOSTS = {f"127.0.0.1:{self.port}"}
        web.ORIGINS = {f"http://127.0.0.1:{self.port}"}
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self._cleanup)
        self.cookie = f"{web.COOKIE}={config.SESSION}"

    def _cleanup(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(3)
        web.HOSTS, web.ORIGINS = self._hosts
        plugins.REGISTRY.stop_all()
        routes.forget_plugin_routes("route-demo")
        config.SETTINGS_FILE, config.DATA, plugins.REGISTRY, plugins._builtins_loaded = self._old
        shutil.rmtree(self.work, ignore_errors=True)

    def call(self, method: str, path: str, body: Any = None, *, cookie: bool = True, raw: bytes | None = None,
             headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        h = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}", **(headers or {})}
        if cookie:
            h["Cookie"] = self.cookie
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(text) if text else {})
        finally:
            conn.close()

    def test_plugins_overview_events_toggle_action_keep_their_contract(self) -> None:
        st, body = self.call("GET", "/api/plugins")
        self.assertEqual(st, 200)
        self.assertEqual([p["id"] for p in body["plugins"]], ["route-demo"])
        self.assertEqual(body["summary"], {"total": 1, "enabled": 0, "running": 0})
        self.assertEqual(self.call("GET", "/api/plugins?id=nope"),
                         (404, {"error": "unknown plugin: nope"}))
        self.assertEqual(self.call("GET", "/api/plugins/events?limit=x"),
                         (400, {"error": "limit must be an integer"}))
        self.assertEqual(self.call("GET", "/api/plugins/events"), (200, {"events": []}))
        self.assertEqual(self.call("POST", "/api/plugins/action", {"id": "route-demo", "action": "echo"})[0], 409)
        self.assertEqual(self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": "yes"}),
                         (400, {"error": "enabled must be a boolean"}))
        st, body = self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": True})
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"] and body["plugin"]["enabled"] and body["plugin"]["running"])
        st, body = self.call("POST", "/api/plugins/action", {"id": "route-demo", "action": "echo", "params": {"a": 1}})
        self.assertEqual((st, body), (200, {"ok": True, "pluginId": "route-demo", "action": "echo",
                                            "result": {"echo": {"a": 1}}}))
        self.assertEqual(self.call("POST", "/api/plugins/action", {"id": "route-demo", "action": "nope"})[0], 400)
        self.assertEqual(self.call("POST", "/api/plugins/action", {"id": "ghost", "action": "x"}),
                         (404, {"error": "unknown plugin: ghost"}))

    def test_page_only_routes_and_unauthenticated_callers_are_refused(self) -> None:
        self.assertEqual(self.call("POST", "/api/plugins/reload", {}, cookie=False)[0], 403)
        self.assertEqual(self.call("POST", "/api/plugins/install", {"source": "/x"}, cookie=False)[0], 403)
        self.assertEqual(self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": True},
                                   cookie=False)[0], 403)
        st, body = self.call("POST", "/api/plugins/reload", {})
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])

    def test_signed_webhook_is_served_before_board_auth_by_the_public_route(self) -> None:
        self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": True})
        payload = b'{"mail": 1}'
        sig = hmac.new(SECRET, payload, hashlib.sha256).hexdigest()
        st, body = self.call("POST", "/api/plugins/webhook/route-demo", raw=payload, cookie=False,
                             headers={"X-Signature": sig, "Origin": "https://elsewhere.example"})
        self.assertEqual((st, body), (200, {"ok": True, "got": '{"mail": 1}'}))
        self.assertEqual(self.call("POST", "/api/plugins/webhook/route-demo", raw=payload, cookie=False,
                                   headers={"X-Signature": "0" * 64}),
                         (401, {"error": "webhook signature refused"}))
        self.assertEqual(self.call("POST", "/api/plugins/webhook/route-demo?token=abc", raw=payload,
                                   cookie=False)[0], 400)
        self.assertEqual(self.call("POST", "/api/plugins/webhook/ghost", raw=payload, cookie=False),
                         (404, {"error": "unknown plugin"}))
        self.assertEqual(_HookPlugin.hits, ['{"mail": 1}'])

    def test_public_webhook_hides_which_plugins_exist_and_never_forwards_board_credentials(self) -> None:
        payload = b'{"mail": 2}'
        sig = hmac.new(SECRET, payload, hashlib.sha256).hexdigest()
        self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": False})
        disabled = self.call("POST", "/api/plugins/webhook/route-demo", raw=payload, cookie=False,
                             headers={"X-Signature": sig})
        ghost = self.call("POST", "/api/plugins/webhook/ghost", raw=payload, cookie=False)
        self.assertEqual(disabled, ghost)
        self.assertEqual(disabled, (404, {"error": "unknown plugin"}))
        self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": True})
        _HookPlugin.header_names.clear()
        st, _ = self.call("POST", "/api/plugins/webhook/route-demo", raw=payload, cookie=True,
                          headers={"X-Signature": sig, "Authorization": "Bearer board-secret"})
        self.assertEqual(st, 200)
        self.assertEqual(len(_HookPlugin.header_names), 1)
        seen = _HookPlugin.header_names[0]
        self.assertIn("x-signature", seen)
        self.assertFalse(seen & {"cookie", "authorization"})

    def test_plugin_declared_routes_mount_lazily_and_follow_the_enable_state(self) -> None:
        self.assertFalse(plugins.REGISTRY.is_loaded("route-demo"))
        self.assertNotIn("/api/plugin/route-demo/hello", {r.path for r in routes.ROUTER.routes()})
        self.assertEqual(self.call("GET", "/api/plugin/route-demo/hello"),
                         (409, {"error": "plugin route-demo is disabled"}))
        self.assertTrue(plugins.REGISTRY.is_loaded("route-demo"), "the first request to its namespace loads it")
        self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": True})
        self.assertEqual(self.call("GET", "/api/plugin/route-demo/hello?name=ada"), (200, {"hello": "ada"}))
        self.assertEqual(self.call("POST", "/api/plugin/route-demo/echo", {"k": "v"}), (200, {"echo": {"k": "v"}}))
        self.assertEqual(self.call("POST", "/api/plugin/route-demo/echo", {"k": "v"}, cookie=False)[0], 403)
        # a page-only GET route answers the signed-in page, and nobody without the cookie
        self.assertEqual(self.call("GET", "/api/plugin/route-demo/private"), (200, {"private": True}))
        self.assertIn(self.call("GET", "/api/plugin/route-demo/private", cookie=False)[0], (401, 403))
        st, body = self.call("GET", "/api/plugins/routes")
        self.assertEqual(st, 200)
        mounted = [(r["method"], r["path"]) for r in body["routes"] if r["owner"] == "plugin:route-demo"]
        self.assertCountEqual(mounted, [("GET", "/api/plugin/route-demo/hello"), ("POST", "/api/plugin/route-demo/echo"),
                                        ("GET", "/api/plugin/route-demo/private")])
        self.assertEqual(self.call("POST", "/api/plugins/toggle", {"id": "route-demo", "enabled": False})[0], 200)
        for method, path in mounted:
            self.assertEqual(self.call(method, path)[0], 409)
        self.assertEqual(self.call("GET", "/api/plugin/route-demo/missing")[0], 404)

    def test_core_api_paths_next_to_the_plugin_routes_still_answer(self) -> None:
        st, body = self.call("GET", "/api/storage")
        self.assertEqual(st, 200)
        self.assertIn("categories", json.dumps(body))
        self.assertEqual(self.call("GET", "/api/resources")[0], 200)


if __name__ == "__main__":
    unittest.main()
