"""Who-is-calling lookups (board/peers.py) on a real loopback connection while other Python work runs.

Every request of the page asks the operating system which process holds the client's end of its connection. On Windows
that is a TCP table, a toolhelp walk of every process and the start times of the caller's parents: through ctypes.WinDLL
each of those calls let go of the GIL and had to win it back from the Python work running meanwhile, so one lookup took
seconds on a busy board. The calls now keep the GIL; the lookup must name this process and stay fast under load.
"""
from __future__ import annotations

import os
import pathlib
import socket
import statistics
import sys
import threading
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from board import peers  # noqa: E402


def _burn(stop: threading.Event) -> None:
    while not stop.is_set():
        sum(i * i for i in range(2000))


@unittest.skipUnless(peers.SUPPORTED, "the system can't say who holds a connection here")
class PeerLookupUnderLoad(unittest.TestCase):
    def test_lookup_names_this_process_and_stays_fast_while_python_work_runs(self) -> None:
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            client = socket.create_connection(srv.getsockname())
            conn, _ = srv.accept()
            try:
                server_port = srv.getsockname()[1]
                client_port = client.getsockname()[1]
                self.assertEqual(peers.owner(client_port, server_port), os.getpid())
                chain = peers.ancestry(os.getpid())
                self.assertTrue(chain and chain[0] == os.getpid(), chain)
                if sys.platform != "win32":
                    # Linux scans /proc: the last owners are looked at first, so the page's next request (same
                    # browser process) reads a few descriptors instead of every process's (seconds under load)
                    self.assertEqual(peers._recent_owners[0], os.getpid())
                    return
                stop = threading.Event()
                burners = [threading.Thread(target=_burn, args=(stop,), daemon=True) for _ in range(2)]
                for b in burners:
                    b.start()
                try:
                    times = []
                    for _ in range(10):
                        t = time.perf_counter()
                        self.assertEqual(peers.owner(client_port, server_port), os.getpid())
                        peers.ancestry(os.getpid())
                        times.append((time.perf_counter() - t) * 1e3)
                finally:
                    stop.set()
                    for b in burners:
                        b.join(10)
                # each Win32 call used to hand the GIL over: hundreds per lookup with hundreds of processes
                self.assertLess(statistics.median(times), 100, times)
            finally:
                conn.close()
                client.close()


@unittest.skipUnless(sys.platform == "win32", "Windows DLLs")
class HeldDll(unittest.TestCase):
    def test_kernel32_calls_through_the_held_dll_answer_like_windll(self) -> None:
        import ctypes
        held = peers._held_dll("kernel32")
        self.assertEqual(held.GetCurrentProcessId(), os.getpid())
        self.assertEqual(held.GetCurrentProcessId(), ctypes.WinDLL("kernel32").GetCurrentProcessId())


if __name__ == "__main__":
    unittest.main()
