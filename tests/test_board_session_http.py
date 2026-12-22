"""The board page's session lives on the server: POST /logout ends it (every copy of the old cookie stops working)
and it ends by itself after its lifetime; opening the page again hands over a fresh one. Real server, real HTTP."""
import re
import time

from http_board import HTTPBoard


class _Session(HTTPBoard):
    def reads(self, cookie):
        """The status of an authenticated read with this cookie."""
        import http.client
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            client.request("GET", "/api/state", None, {"Cookie": cookie, "Origin": self.origin})
            response = client.getresponse()
            response.read()
            return response.status
        finally:
            client.close()

    def fresh_cookie(self):
        headers, _ = self.request("/login", expected=303, auth=False)
        return headers["Set-Cookie"].split(";", 1)[0], headers["Set-Cookie"]


class LogoutHTTP(_Session):
    def test_logout_ends_the_session_on_the_server(self):
        old = self.cookie
        self.assertEqual(self.reads(old), 200)
        # without the session nobody signs the page out
        self.request("/logout", {}, auth=False, expected=403)
        self.assertEqual(self.reads(old), 200)
        headers, raw = self.request("/logout", {})
        self.assertIn(b'"ok": true', raw)
        self.assertRegex(headers["Set-Cookie"], r"Max-Age=0\b")
        # the cookie the browser had (and any copy of it) now counts for nothing
        self.assertEqual(self.reads(old), 401)
        self.request("/logout", {}, expected=403)
        new, _ = self.fresh_cookie()
        self.assertNotEqual(new, old)
        self.assertEqual(self.reads(new), 200)
        self.assertEqual(self.reads(old), 401)
        self.assertTrue(any(d.get("decision") == "session-ended" and "signed out" in d.get("reason", "") for d in self.decisions()))


class LifetimeHTTP(_Session):
    LIFETIME = 4

    def prepare_environment(self, env):
        env["BOARD_SESSION_LIFETIME_S"] = str(self.LIFETIME)

    def test_the_session_ends_after_its_lifetime(self):
        started = time.monotonic()
        cookie, header = self.fresh_cookie()
        self.assertEqual(cookie, self.cookie)          # the same session until it runs out
        age = int(re.search(r"Max-Age=(\d+)", header).group(1))
        self.assertLessEqual(age, self.LIFETIME)       # the browser keeps it no longer than the server does
        self.assertEqual(self.reads(cookie), 200)
        time.sleep(max(0.0, self.LIFETIME + 1 - (time.monotonic() - started)))
        self.assertEqual(self.reads(cookie), 401)
        new, _ = self.fresh_cookie()
        self.assertNotEqual(new, cookie)
        self.assertEqual(self.reads(new), 200)
        self.assertTrue(any(d.get("decision") == "session-ended" and "lifetime" in d.get("reason", "") for d in self.decisions()))
