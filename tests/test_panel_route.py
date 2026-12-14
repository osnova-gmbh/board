"""The orchestrator's own window: GET /panel is the board page, with the same checks as "/".

The user talks to the orchestrator in a separate, floating window. /panel serves the same page (static/index.html as
of the last commit); a browser without the cookie gets it and comes back to /panel, an agent gets nothing. Its script
static/detach.js is one of the page's own files.
Run:  python -I tests\\test_panel_route.py
"""
import atexit
import http.client
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-panel-route-"))
atexit.register(shutil.rmtree, TMP, True)     # also when run as "python -I tests\..." (no pytest folder to clean up)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, pagefiles, web
assert config.DATA == TMP, "tests must never touch the real data folder"
from http.server import ThreadingHTTPServer

HOST = f"127.0.0.1:{config.PORT}"


class Panel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.saved = web.H._agent

    def tearDown(self):
        web.H._agent = self.saved

    def get(self, path, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": HOST}
        if cookie:
            h["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        c.request("GET", path, headers=h)
        r = c.getresponse()
        out = (r.status, r.read(), dict(r.getheaders()))
        c.close()
        return out

    def test_the_signed_in_page_gets_the_board_page(self):
        page = pagefiles.read("static/index.html")
        for path in ("/panel", "/panel?thread=T5", "/panel?"):
            st, body, h = self.get(path)
            self.assertEqual(st, 200, path)
            self.assertEqual(body, page, path)
            self.assertEqual(h["Content-Type"], "text/html; charset=utf-8")
            self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(self.get("/")[1], page, "the same page as the main window")

    def test_without_the_cookie_it_hands_it_over_and_comes_back(self):
        st, _, h = self.get("/panel", cookie=False)
        self.assertEqual(st, 303)
        self.assertIn(f"{web.COOKIE}={config.SESSION}", h["Set-Cookie"])
        self.assertEqual(h["Location"], "/panel")
        self.assertEqual(self.get("/panel?thread=T5", cookie=False)[2]["Location"], "/panel?thread=T5")
        self.assertEqual(self.get("/panel?x=%0d%0aSet-Cookie:a", cookie=False)[2]["Location"], "/panel",
                         "only a plain query comes back")
        self.assertEqual(self.get("/", cookie=False)[2]["Location"], "/", "the main window still comes back to /")

    def test_agents_get_nothing(self):
        web.H._agent = lambda self: "T6"
        for cookie in (True, False):
            st, body, h = self.get("/panel", cookie=cookie)
            self.assertEqual(st, 403, cookie)
            self.assertNotIn("Set-Cookie", h)
            self.assertIn(b"as an agent", body)

    def test_host_is_checked(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/panel", headers={"Host": "evil.example:7820"})
        self.assertEqual(c.getresponse().status, 403)
        c.close()

    def test_detach_script_is_one_of_the_pages_files(self):
        self.assertEqual(web.STATIC["/static/detach.js"], ("detach.js", "text/javascript; charset=utf-8"))
        st, _, _ = self.get("/static/detach.js", cookie=False)
        self.assertEqual(st, 401, "only for the signed-in page")


if __name__ == "__main__":
    unittest.main()
