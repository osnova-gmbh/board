"""The remote listener (board/remote.py): /remote/v1/* answers only a good X-Board-Driver signature. An owner is the user's
relay, a manager is the orchestrator and never the user, a customer is not switched on; an unsigned, wrong-board, revoked,
expired, replayed, altered or agent-run call is refused and logged, and nothing but the listed routes is reachable.
Run:  python -I tests\\test_remote.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-remote-test-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ.pop("BOARD_REMOTE_PORT", None)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, drivers, relay, remote, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
drivers.STARTED = time.time() - 600


class Fake(remote.RH):
    def __init__(self, method, path, body=None, header=None, raw=None, client="203.0.113.9", extra=None, sign_as=None):
        raw = raw if raw is not None else json.dumps(body if body is not None else {}).encode()
        self.path, self.rfile, self.command = path, io.BytesIO(raw), method
        self.client_address = (client, 50000)
        self.server = mock.Mock(server_address=("192.0.2.1", 7899))
        self.headers = {"Content-Length": str(len(raw)), "Host": "board.tailnet.example:7899"}
        if header is None and sign_as:
            kid, secret = sign_as
            header = drivers.sign(secret, kid, drivers.board_name(), method, path, raw)
        if header:
            self.headers[drivers.HEADER] = header
        self.headers.update(extra or {})
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)

    def _refuse(self, code, why):
        self.out = (code, {"error": why})


def call(method, path, body=None, **kw):
    if method == "GET":
        kw.setdefault("raw", b"")
    r = Fake(method, path, body, **kw)
    getattr(r, "do_" + method)()
    return r.out


def thread(tid="T5", **kw):
    t = {"id": tid, "title": "the work", "engine": "claude", "driver": "board", "run": "idle", "status": "need",
         "cwd": str(TMP), "updated": store.now()}
    t.update(kw)
    store.state["threads"][tid] = t
    return t


class Base(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        self.logged = []
        drivers._seen.clear()
        remote._hits.clear()
        for f in (drivers.registry_file(), drivers.keys_file()):
            f.unlink(missing_ok=True)
        self.owner = drivers.add("laptop-claude", "owner")
        self.manager = drivers.add("vps-board", "manager")
        self.customer = drivers.add("acme", "customer", threads=["T5"], folders=[str(TMP)])
        self.t = thread()
        thread("T6")
        for p in (mock.patch.object(store, "save_and_push"), mock.patch.object(store, "log_decision", side_effect=self.logged.append),
                  mock.patch.object(runs, "start_run")):
            p.start()
            self.addCleanup(p.stop)

    def decisions(self, kind):
        return [e for e in self.logged if e["decision"] == kind]


ROUTES = [
    ("send", "/remote/v1/send", {"thread": "T5", "text": "go on"}),
    ("hold", "/remote/v1/threads/hold", {"thread": "T5", "why": "probe"}),
    ("release", "/remote/v1/threads/release", {"thread": "T5"}),
    ("wait", "/remote/v1/threads/wait", {"thread": "T5", "cancel": True}),
    ("start-when", "/remote/v1/threads/start-when", {"thread": "T5", "action": "discard"}),
    ("cloud", "/remote/v1/threads/cloud", {"thread": "T5", "cloud": True}),
    ("rename", "/remote/v1/threads/rename", {"thread": "T5", "title": "renamed"}),
    ("batch", "/remote/v1/threads/batch", {"threads": ["T5"], "topic": "a topic"}),
]


class Off(unittest.TestCase):
    def test_off_unless_a_port_is_set_and_never_the_boards_own(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOARD_REMOTE_PORT", None)
            self.assertEqual(remote.port(), 0)
            for bad in ("", "x", "0", "70000", str(config.PORT)):
                os.environ["BOARD_REMOTE_PORT"] = bad
                self.assertEqual(remote.port(), 0, bad)
            os.environ["BOARD_REMOTE_PORT"] = "7899"
            self.assertEqual(remote.port(), 7899)

    def test_binds_loopback_unless_the_owner_names_an_interface(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOARD_REMOTE_BIND", None)
            self.assertEqual(remote.bind(), "127.0.0.1")
            os.environ["BOARD_REMOTE_BIND"] = "100.64.0.5"
            self.assertEqual(remote.bind(), "100.64.0.5")

    def test_app_starts_nothing_without_the_port(self):
        from board import app
        os.environ.pop("BOARD_REMOTE_PORT", None)
        self.assertIsNone(app.start_remote())


class Refused(Base):
    def test_every_route_refuses_an_unsigned_call(self):
        for name, path, body in ROUTES:
            with self.subTest(route=name):
                self.logged.clear()
                code, _ = call("POST", path, body)
                self.assertEqual(code, 401)
                self.assertTrue(self.decisions("driver-refused"))
        self.assertEqual(call("GET", "/remote/v1/state")[0], 401)
        self.assertEqual(self.t["title"], "the work")
        self.assertEqual(store.state["messages"], [])

    def test_the_page_cookie_and_the_local_relay_open_nothing_here(self):
        cookie = {"Cookie": f"{web.COOKIE}={config.SESSION}"}
        self.assertEqual(call("POST", "/remote/v1/send", {"thread": "T5", "text": "x"}, extra=cookie)[0], 401)
        raw = b'{"thread": "T5", "text": "x"}'
        hdr = {relay.HEADER: relay.sign(relay.driver_key("claude-desktop"), "claude-desktop", "POST", "/remote/v1/send", raw)}
        self.assertEqual(call("POST", "/remote/v1/send", raw=raw, extra=hdr)[0], 403)
        self.assertEqual(store.state["messages"], [])

    def test_only_the_listed_routes_exist(self):
        for path in ("/", "/api/send", "/api/state", "/remote/v1/", "/remote/v1/threads/discard", "/remote/v1/cards/answer",
                     "/remote/v1/settings", "/remote/v1/send?x=1", "/remote/v1/../api/send", "/remote/v2/send"):
            with self.subTest(path=path):
                self.assertEqual(call("POST", path, {"thread": "T5", "text": "x"}, sign_as=self.owner)[0], 404)
                self.assertEqual(call("GET", path, sign_as=self.owner)[0], 404)

    def test_wrong_key_board_body_path_or_method_is_refused(self):
        kid, secret = self.owner
        body = {"thread": "T5", "text": "x"}
        raw = json.dumps(body).encode()
        good = drivers.sign(secret, kid, drivers.board_name(), "POST", "/remote/v1/send", raw)
        cases = {
            "another board": drivers.sign(secret, kid, "other-board", "POST", "/remote/v1/send", raw),
            "wrong secret": drivers.sign("0" * 64, kid, drivers.board_name(), "POST", "/remote/v1/send", raw),
            "unknown key": drivers.sign(secret, "ghost.00000000", drivers.board_name(), "POST", "/remote/v1/send", raw),
            "other path": drivers.sign(secret, kid, drivers.board_name(), "POST", "/remote/v1/threads/hold", raw),
            "other method": drivers.sign(secret, kid, drivers.board_name(), "GET", "/remote/v1/send", raw),
            "old": drivers.sign(secret, kid, drivers.board_name(), "POST", "/remote/v1/send", raw, ts=time.time() - 600),
            "garbage": "v2.nonsense",
        }
        for name, header in cases.items():
            with self.subTest(case=name):
                self.assertEqual(call("POST", "/remote/v1/send", raw=raw, header=header)[0], 403)
        altered = json.dumps({"thread": "T5", "text": "something else"}).encode()
        self.assertEqual(call("POST", "/remote/v1/send", raw=altered, header=good)[0], 403)
        self.assertEqual(store.state["messages"], [])
        self.assertEqual(call("POST", "/remote/v1/send", raw=raw, header=good)[0], 200)

    def test_a_replayed_signature_is_refused(self):
        kid, secret = self.owner
        raw = b'{"thread": "T5", "text": "once"}'
        header = drivers.sign(secret, kid, drivers.board_name(), "POST", "/remote/v1/send", raw)
        self.assertEqual(call("POST", "/remote/v1/send", raw=raw, header=header)[0], 200)
        code, out = call("POST", "/remote/v1/send", raw=raw, header=header)
        self.assertEqual(code, 403)
        self.assertIn("used before", out["error"])

    def test_a_revoked_or_expired_driver_is_refused(self):
        drivers.revoke("laptop-claude")
        self.assertEqual(call("POST", "/remote/v1/send", {"thread": "T5", "text": "x"}, sign_as=self.owner)[0], 403)
        kid, secret = drivers.add("short", "owner", expires=time.time() - 5)
        self.assertEqual(call("POST", "/remote/v1/send", {"thread": "T5", "text": "x"}, sign_as=(kid, secret))[0], 403)

    def test_a_customer_is_not_served_yet(self):
        for name, path, body in ROUTES:
            with self.subTest(route=name):
                self.assertEqual(call("POST", path, body, sign_as=self.customer)[0], 403)
        self.assertEqual(call("GET", "/remote/v1/state", sign_as=self.customer)[0], 403)
        self.assertEqual(store.state["messages"], [])

    def test_an_oversized_body_and_bad_json_are_refused(self):
        big = b"{" + b" " * (remote.BODY_MAX + 1) + b"}"
        self.assertEqual(call("POST", "/remote/v1/send", raw=big, sign_as=self.owner)[0], 413)
        self.assertEqual(call("POST", "/remote/v1/send", raw=b"[1]", sign_as=self.owner)[0], 400)
        self.assertEqual(call("POST", "/remote/v1/send", raw=b"nope", sign_as=self.owner)[0], 400)

    def test_a_flood_from_one_address_is_slowed(self):
        codes = {call("POST", "/remote/v1/send", {"thread": "T5", "text": "x"})[0] for _ in range(remote.RATE + 5)}
        self.assertIn(429, codes)

    def test_an_agent_run_of_this_board_with_a_signature_is_refused(self):
        for who, ok in (("T6", False), ("ORCH", False), (None, False), ("", True)):
            with self.subTest(agent=who):
                self.logged.clear()
                with mock.patch.object(web.H, "_agent", return_value=who):
                    code, _ = call("POST", "/remote/v1/send", {"thread": "T5", "text": "x"}, sign_as=self.owner, client="127.0.0.1")
                self.assertEqual(code == 200, ok)
                store.state["messages"].clear()
                if not ok:
                    self.assertEqual(store.state["messages"], [])
        # from another machine the signature is the identity: no local lookup is made
        with mock.patch.object(web.H, "_agent", side_effect=AssertionError("looked up")):
            self.assertEqual(call("POST", "/remote/v1/send", {"thread": "T5", "text": "y"}, sign_as=self.owner)[0], 200)


class Owner(Base):
    def test_an_owner_is_the_users_relay_on_every_route_and_is_logged(self):
        for name, path, body in ROUTES:
            with self.subTest(route=name):
                self.logged.clear()
                code, out = call("POST", path, body, sign_as=self.owner)
                self.assertNotEqual(code, 403, out)
                self.assertTrue(self.decisions("driver-call"))
                self.assertEqual(self.decisions("driver-call")[0]["driver"], "laptop-claude")
                self.assertEqual(self.decisions("driver-call")[0]["role"], "owner")
        self.assertEqual(self.t["title"], "renamed")
        sent = [m for m in store.state["messages"] if m["thread"] == "T5" and m["text"] == "go on"]
        self.assertEqual(sent[0].get("relay"), "remote:laptop-claude")
        self.assertFalse(sent[0].get("from_agent"))

    def test_an_owner_never_does_what_only_the_page_does(self):
        for text in ("Allowed for this thread from now on: git push", "Board settings: mode=bypass"):
            code, _ = call("POST", "/remote/v1/send", {"thread": "T5", "text": text}, sign_as=self.owner)
            self.assertEqual(code, 403, text)
        self.assertEqual(store.state["messages"], [])

    def test_a_new_thread_is_made_as_the_users_relay(self):
        with mock.patch.object(web.threads, "start_thread", create=True):
            code, out = call("POST", "/remote/v1/threads/new", {"title": "t", "first_message": "do it", "cwd": str(TMP)},
                             sign_as=self.owner)
        self.assertNotIn(code, (401, 403, 404), out)

    def test_an_owner_reads_the_state(self):
        code, out = call("GET", "/remote/v1/state", sign_as=self.owner)
        self.assertEqual(code, 200)
        self.assertIsInstance(out, dict)
        self.assertEqual(call("GET", "/remote/v1/messages?thread=T5", sign_as=self.owner)[0], 200)
        self.assertEqual(call("GET", "/remote/v1/messages?thread=NOPE", sign_as=self.owner)[0], 404)
        self.assertTrue(self.decisions("driver-read"))


class Manager(Base):
    def test_a_manager_is_the_orchestrator_never_the_user(self):
        code, out = call("POST", "/remote/v1/send", {"thread": "T5", "text": "go on"}, sign_as=self.manager)
        self.assertEqual(code, 200, out)
        m = [m for m in store.state["messages"] if m["thread"] == "T5"][-1]
        self.assertTrue(m.get("from_orch"))
        self.assertFalse(m.get("relay"))
        self.assertEqual(self.decisions("driver-call")[-1]["role"], "manager")

    def test_a_manager_takes_the_orchestrators_routes_but_not_the_users_own(self):
        for name, path, body in ROUTES:
            with self.subTest(route=name):
                self.assertNotEqual(call("POST", path, body, sign_as=self.manager)[0], 403)
        for text in ("Allowed for this thread from now on: git push", "Board settings: mode=bypass"):
            self.assertEqual(call("POST", "/remote/v1/send", {"thread": "T5", "text": text}, sign_as=self.manager)[0], 403)

    def test_a_manager_reads(self):
        self.assertEqual(call("GET", "/remote/v1/state", sign_as=self.manager)[0], 200)


class TheLocalPortIsUnchanged(Base):
    def test_the_local_handler_still_refuses_driver_signatures_and_other_hosts(self):
        class L(web.H):
            def __init__(self, hdr):
                self.path, self.rfile = "/api/send", io.BytesIO(b"{}")
                self.headers = {"Content-Length": "2", "Host": "evil.example", "Origin": "http://evil.example", **hdr}
                self.out = None

            def _json(self, code, obj):
                self.out = (code, obj)

            def _refuse(self, code, why):
                self.out = (code, {"error": why})
        r = L({drivers.HEADER: drivers.sign(self.owner[1], self.owner[0], drivers.board_name(), "POST", "/api/send", b"{}")})
        r.do_POST()
        self.assertEqual(r.out[0], 403)


if __name__ == "__main__":
    unittest.main()
