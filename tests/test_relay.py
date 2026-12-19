"""Real relay cryptographic and persistent-key boundaries, isolated per case."""
import importlib
import time

from test_real_http_lifecycle import BoardCase

VIA = 'claude-desktop'


class TheSignature(BoardCase):
    def setUp(self):
        super().setUp()
        self.relay = importlib.import_module('board.relay')
        self.relay.key()

    def sign(self, **kw):
        a = dict(via=VIA, method="POST", path="/api/send", body=b'{"a": 1}')
        a.update(kw)
        return self.relay.sign(self.relay.driver_key(a["via"]), **a)

    def test_a_good_signature_is_accepted_once(self):
        header = self.sign()
        self.assertEqual(self.relay.verify(header, "POST", "/api/send", b'{"a": 1}'), (VIA, ""))
        via, why = self.relay.verify(header, "POST", "/api/send", b'{"a": 1}')
        self.assertEqual(via, "")
        self.assertIn("used before", why)

    def test_the_key_is_made_once_and_kept(self):
        self.assertTrue(self.relay.key_file().is_file())
        first = self.relay.key()
        self.relay._key.clear()
        self.assertEqual(self.relay.key(), first)
        self.assertGreaterEqual(len(first), 32)

    def test_anything_changed_after_signing_is_refused(self):
        header = self.sign()
        for what, args in (("body", ("POST", "/api/send", b'{"a": 2}')), ("path", ("POST", "/api/threads/new", b'{"a": 1}')),
                           ("method", ("GET", "/api/send", b'{"a": 1}'))):
            with self.subTest(changed=what):
                self.assertEqual(self.relay.verify(header, *args)[0], "")

    def test_who_relays_is_signed_too(self):
        parts = self.sign(via="claude-desktop").split(".")
        parts[1] = "orchestrator"
        self.assertEqual(self.relay.verify(".".join(parts), "POST", "/api/send", b'{"a": 1}')[0], "")

    def test_an_old_or_future_signature_is_refused(self):
        for skew in (-self.relay.MAX_AGE - 5, self.relay.MAX_AGE + 5):
            with self.subTest(skew=skew):
                header = self.sign(ts=time.time() + skew)
                self.assertIn("out of date", self.relay.verify(header, "POST", "/api/send", b'{"a": 1}')[1])

    def test_each_driver_has_a_key_of_its_own(self):
        self.assertNotEqual(self.relay.driver_key("claude-desktop"), self.relay.driver_key("codex"))
        self.assertNotIn(self.relay.key(), (self.relay.driver_key("claude-desktop"), self.relay.driver_key("codex")))
        # the board's own key, or another driver's, does not sign for this driver
        for wrong in (self.relay.key(), self.relay.driver_key("codex")):
            header = self.relay.sign(wrong, "claude-desktop", "POST", "/api/send", b"{}")
            self.assertEqual(self.relay.verify(header, "POST", "/api/send", b"{}")[0], "")
        header = self.relay.sign(self.relay.driver_key("codex"), "codex", "POST", "/api/send", b"{}")
        self.assertEqual(self.relay.verify(header, "POST", "/api/send", b"{}"), ("codex", ""))

    def test_a_signature_made_with_another_key_is_refused(self):
        header = self.relay.sign("0" * 64, VIA, "POST", "/api/send", b'{"a": 1}')
        self.assertIn("does not match", self.relay.verify(header, "POST", "/api/send", b'{"a": 1}')[1])

    def test_a_signature_that_is_not_plain_hex_is_refused_not_raised(self):
        # a non-ASCII signature used to raise TypeError in the comparison (an unhandled error in the request handler)
        base = self.sign().rsplit(".", 1)[0]
        e_acute, squared = chr(0xE9), chr(0xB2)
        for bad in (e_acute * 64, squared + "a" * 63, "g" * 64, "a" * 63, "a" * 65, ""):
            with self.subTest(sig=bad):
                self.assertEqual(self.relay.verify(f"{base}.{bad}", "POST", "/api/send", b'{"a": 1}'), ("", "not a relay signature"))
        # a good one still passes after those
        self.assertEqual(self.relay.verify(self.sign(), "POST", "/api/send", b'{"a": 1}'), (VIA, ""))

    def test_malformed_headers_are_refused(self):
        for bad in (f"v1.{VIA}.².aabbccdd.00", f"v1.{VIA}.{'9' * 5000}.aabbccdd.00", "", "x", "v1.a.b.c", "v2.a.1.aa.bb", "v1.Bad Name.1.aabbccdd.00", f"v1.{VIA}.xx.aabbccdd.00",
                    f"v1.{VIA}.{int(time.time())}.zz.00", "v1.." + "a" * 5):
            with self.subTest(header=bad):
                self.assertEqual(self.relay.verify(bad, "POST", "/api/send", b"{}")[0], "")
