"""The board page's session lives on the server: POST /logout ends it (every copy of the old cookie stops working)
and it ends by itself after its lifetime; opening the page again hands over a fresh one. Real server, real HTTP."""
import time
from http.cookies import SimpleCookie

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

    def session_cookie(self, header):
        cookies = SimpleCookie(header)
        name = f"board_session_{self.port}"
        self.assertIn(name, list(cookies))
        cookie = cookies[name]
        self.assertEqual(cookie["path"], "/")
        self.assertEqual(cookie["domain"], "")
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"].lower(), "strict")
        return cookie

    def fresh_cookie(self):
        headers, _ = self.request("/login", expected=303, auth=False)
        cookie = self.session_cookie(headers["Set-Cookie"])
        self.assertTrue(cookie.value)
        age = int(cookie["max-age"])
        self.assertGreater(age, 0)
        return f"{cookie.key}={cookie.coded_value}", age


class LogoutHTTP(_Session):
    def test_logout_ends_the_session_on_the_server(self):
        old = self.cookie
        self.assertEqual(self.reads(old), 200)
        # without the session nobody signs the page out
        self.request("/logout", {}, auth=False, expected=403)
        self.assertEqual(self.reads(old), 200)
        headers, raw = self.request("/logout", {})
        self.assertIn(b'"ok": true', raw)
        cleared = self.session_cookie(headers["Set-Cookie"])
        self.assertFalse(cleared.value)
        self.assertEqual(cleared["max-age"], "0")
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
        cookie, age = self.fresh_cookie()
        self.assertEqual(cookie, self.cookie)          # the same session until it runs out
        self.assertLessEqual(age, self.LIFETIME)       # the browser keeps it no longer than the server does
        self.assertEqual(self.reads(cookie), 200)
        time.sleep(max(0.0, self.LIFETIME + 1 - (time.monotonic() - started)))
        self.assertEqual(self.reads(cookie), 401)
        new, _ = self.fresh_cookie()
        self.assertNotEqual(new, cookie)
        self.assertEqual(self.reads(new), 200)
        self.assertTrue(any(d.get("decision") == "session-ended" and "lifetime" in d.get("reason", "") for d in self.decisions()))
