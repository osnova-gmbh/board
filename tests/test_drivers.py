"""Remote drivers (board/drivers.py): a signed request names who drives the board from elsewhere, once, for this board
only; a revoked or expired driver is refused; each role may do only what its row says. Run:  python -I tests\\test_drivers.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-drivers-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, drivers
assert config.DATA == TMP, "tests must never touch the real data folder"

BODY = b'{"thread": "T1", "text": "go"}'


class Signing(unittest.TestCase):
    def setUp(self):
        for f in (drivers.registry_file(), drivers.keys_file()):
            f.unlink(missing_ok=True)
        drivers._seen.clear()
        self.board = drivers.board_name()

    def sig(self, kid, secret, **kw):
        return drivers.sign(secret, kid, kw.pop("board", self.board), kw.pop("method", "POST"), kw.pop("path", "/api/send"),
                            kw.pop("body", BODY), **kw)

    def test_a_good_signature_names_the_driver_and_counts_once(self):
        kid, secret = drivers.add("laptop-claude", "owner", "desktop session")
        p, why = drivers.verify(self.sig(kid, secret), "POST", "/api/send", BODY)
        self.assertEqual(why, "")
        self.assertEqual(p.identity.id, "driver:laptop-claude")
        self.assertEqual((p.driver, p.role, p.authority), ("laptop-claude", "owner", "user"))
        header = self.sig(kid, secret)
        self.assertIsNotNone(drivers.verify(header, "POST", "/api/send", BODY)[0])
        p, why = drivers.verify(header, "POST", "/api/send", BODY)
        self.assertIsNone(p)
        self.assertIn("used before", why)

    def test_the_request_is_bound_to_method_path_body_and_board(self):
        kid, secret = drivers.add("mgr", "manager")
        for kw, args in (({}, ("POST", "/api/threads/new", BODY)), ({}, ("POST", "/api/send", b"{}")),
                         ({}, ("GET", "/api/send", BODY))):
            p, why = drivers.verify(self.sig(kid, secret, **kw), *args)
            self.assertIsNone(p, args)
            self.assertIn("does not match", why)
        p, why = drivers.verify(self.sig(kid, secret, board="another-board"), "POST", "/api/send", BODY)
        self.assertIsNone(p)
        self.assertIn("another board", why)

    def test_old_future_and_pre_restart_signatures_are_refused(self):
        kid, secret = drivers.add("mgr", "manager")
        now = time.time()
        for ts, word in ((now - 600, "out of date"), (now + 600, "out of date")):
            p, why = drivers.verify(self.sig(kid, secret, ts=ts), "POST", "/api/send", BODY)
            self.assertIsNone(p)
            self.assertIn(word, why)
        old_start = drivers.STARTED
        try:
            drivers.STARTED = now + 60                     # the board "started" a minute after the request was signed
            p, why = drivers.verify(self.sig(kid, secret, ts=now), "POST", "/api/send", BODY)
            self.assertIsNone(p)
            self.assertIn("before this board started", why)
        finally:
            drivers.STARTED = old_start

    def test_a_wrong_key_unknown_driver_and_garbage_are_refused(self):
        kid, _secret = drivers.add("mgr", "manager")
        self.assertIn("does not match", drivers.verify(self.sig(kid, "0" * 64), "POST", "/api/send", BODY)[1])
        self.assertIn("unknown", drivers.verify(self.sig("ghost.00000000", "0" * 64), "POST", "/api/send", BODY)[1])
        for bad in ("", "v1.a.b", "v2.x", "v2." + "." * 5, "hello"):
            self.assertIn("not a driver signature", drivers.verify(bad, "POST", "/api/send", BODY)[1], bad)

    def test_revoke_rotate_and_expiry(self):
        kid, secret = drivers.add("mgr", "manager")
        kid2, secret2 = drivers.rotate("mgr")                # the old key stops working
        self.assertIn("unknown or revoked", drivers.verify(self.sig(kid, secret), "POST", "/api/send", BODY)[1])
        self.assertIsNotNone(drivers.verify(self.sig(kid2, secret2), "POST", "/api/send", BODY)[0])
        kid3, secret3 = drivers.rotate("mgr", keep_old=True)  # both work while the driver changes over
        self.assertIsNotNone(drivers.verify(self.sig(kid2, secret2), "POST", "/api/send", BODY)[0])
        self.assertTrue(drivers.revoke("mgr"))
        for k, s in ((kid2, secret2), (kid3, secret3)):
            self.assertIn("unknown or revoked", drivers.verify(self.sig(k, s), "POST", "/api/send", BODY)[1])
        k, s = drivers.add("temp", "customer", expires=time.time() - 5)
        self.assertIn("expired", drivers.verify(self.sig(k, s), "POST", "/api/send", BODY)[1])

    def test_keys_are_kept_apart_from_the_registry(self):
        _kid, secret = drivers.add("mgr", "manager")
        self.assertNotIn(secret, drivers.registry_file().read_text(encoding="utf-8"))
        self.assertIn(secret, drivers.keys_file().read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            drivers.add("mgr", "owner")                      # not a way to widen a driver's role
        with self.assertRaises(ValueError):
            drivers.add("Bad Name", "owner")
        with self.assertRaises(ValueError):
            drivers.add("x", "root")

    def test_the_board_name_is_made_once_and_kept(self):
        self.assertTrue(drivers.ID_RE.match(self.board))
        self.assertEqual(drivers.board_name(), self.board)


class Roles(unittest.TestCase):
    def principal(self, role, **kw):
        return drivers.Principal("d", "d.00000000", role, **kw)

    def test_owner_and_manager_do_not_get_the_pages_own_actions(self):
        for role in ("owner", "manager"):
            p = self.principal(role)
            for act in drivers.PAGE_ONLY:
                self.assertFalse(drivers.allowed(p, act)[0], (role, act))
            for act in ("read", "send", "new-thread", "stop", "orchestrate"):
                self.assertTrue(drivers.allowed(p, act, thread="T1")[0], (role, act))

    def test_authority_is_the_users_the_orchestrators_or_none(self):
        self.assertEqual([self.principal(r).authority for r in drivers.ROLES], ["user", "orchestrator", "customer"])

    def test_a_customer_sees_only_its_threads_and_folders(self):
        p = self.principal("customer", threads=["T7"], folders=["C:/work/cust"])
        self.assertTrue(drivers.allowed(p, "send", thread="T7")[0])
        self.assertTrue(drivers.allowed(p, "read", thread="T9", thread_driver="d")[0])         # one it started
        self.assertFalse(drivers.allowed(p, "send", thread="T9", thread_driver="other")[0])
        self.assertFalse(drivers.allowed(p, "send", thread="ORCH")[0])
        self.assertFalse(drivers.allowed(p, "send")[0])
        self.assertTrue(drivers.allowed(p, "new-thread", folder="C:\\work\\cust\\app")[0])
        self.assertFalse(drivers.allowed(p, "new-thread", folder="C:/work/customer-b")[0])    # a sibling by prefix
        self.assertFalse(drivers.allowed(p, "new-thread", folder="")[0])
        for act in ("stop", "orchestrate"):
            self.assertFalse(drivers.allowed(p, act, thread="T7")[0], act)


if __name__ == "__main__":
    unittest.main()
