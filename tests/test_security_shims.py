"""board/<mod>.py for the modules moved into board/security/ stays a working name for them: a read, a patch and a
concurrent first import through either name reach the one module (real processes, real threads)."""
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import pytest

HERE = Path(__file__).resolve().parent.parent
MOVED = ("actor", "capabilities", "drivers", "keyhole", "peers", "relay", "tailnet")


def run(code: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="board-shim-test-") as data:
        env = {"BOARD_DATA": data, "PATH": "", "SYSTEMROOT": "", "PYTHONPATH": str(HERE)}
        return subprocess.run([sys.executable, "-I", "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=120,
                              env=env, cwd=data)


class SecurityShims(unittest.TestCase):
    def test_a_first_import_from_many_threads_gives_every_thread_the_whole_module(self):
        for name in MOVED:
            done = run(f"""
                import sys, threading, importlib
                sys.path.insert(0, {str(HERE)!r})
                real = importlib.import_module("board.security.{name}")
                public = [n for n in dir(real) if not n.startswith("_")][:5]
                sys.modules.pop("board.security.{name}", None)
                bad, gate = [], threading.Barrier(12)
                def work():
                    gate.wait()
                    try:
                        mod = importlib.import_module("board.{name}")
                        for n in public:
                            getattr(mod, n)
                    except Exception as e:
                        bad.append(repr(e))
                ts = [threading.Thread(target=work) for _ in range(12)]
                [t.start() for t in ts]; [t.join() for t in ts]
                print("BAD", bad)
            """)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("BAD []", done.stdout, name)

    def test_the_old_and_the_new_name_share_one_state(self):
        from board import peers
        from board.security import peers as moved
        self.assertIs(peers.started, moved.started)
        with mock.patch("board.peers.started", lambda *a, **k: "patched"):
            self.assertEqual(moved.started(1), "patched")

    def test_a_patch_through_the_old_name_is_undone_by_pytests_monkeypatch(self):
        with pytest.MonkeyPatch.context() as mp:
            from board import peers
            from board.security import peers as moved
            original = moved.agent_of
            mp.setattr(peers, "agent_of", lambda *a: "T99")
            self.assertEqual(moved.agent_of(1, 2, {}), "T99")
        self.assertIs(moved.agent_of, original)
        self.assertIn("agent_of", vars(peers))

    def test_a_private_name_and_the_module_identity_read_through(self):
        done = run("""
            import board.relay as old
            import board.security.relay as new
            assert old.key is new.key and old.__doc__ and old.driver_key is new.driver_key
            old.EXAMPLE = 1
            assert new.EXAMPLE == 1
            del old.EXAMPLE
            assert not hasattr(new, "EXAMPLE")
            print("OK")
        """)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("OK", done.stdout)


if __name__ == "__main__":
    unittest.main()
