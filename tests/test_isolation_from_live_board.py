"""A test run never reaches the board that runs on this PC. Every full run used to send a few hundred "thread T1, run r1"
questions to port 7820, because one test file's environment (board thread, run and port, put there by pi_gate.py and the
hook's argument reader) outlived the file, and a later file's hook process inherited it. The live board logged each as a
refusal of an agent's call. conftest.py now keeps a file's environment in that file and refuses a connection to 7820.
Both are tried in a small test run of their own, with the suite's own conftest.py.
Run:  python -I -m pytest tests/test_isolation_from_live_board.py
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent


def nested_run(files: dict[str, str]) -> subprocess.CompletedProcess:
    """A pytest run in a folder of its own: the suite's conftest.py and the given test files (run in this order)."""
    folder = pathlib.Path(tempfile.mkdtemp(prefix="board-isolation-test-"))
    try:
        shutil.copy(HERE / "conftest.py", folder / "conftest.py")
        for name, text in files.items():
            (folder / name).write_text(textwrap.dedent(text), encoding="utf-8")
        return subprocess.run([sys.executable, "-I", "-m", "pytest", "-q", "-p", "no:cacheprovider", *files], cwd=folder,
                              capture_output=True, text=True, timeout=120)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class TheLiveBoardIsLeftAlone(unittest.TestCase):
    def test_what_one_file_puts_in_the_environment_does_not_reach_the_next_file(self):
        done = nested_run({
            "test_a_sets.py": """
                import os
                def test_it_sets_the_board_environment():
                    os.environ.update(BOARD_THREAD="T1", BOARD_RUN="r1", BOARD_PORT="7820")
                """,
            "test_b_reads.py": """
                import os
                def test_it_does_not_find_it():
                    assert {k: os.environ.get(k) for k in ("BOARD_THREAD", "BOARD_RUN", "BOARD_PORT")} == \\
                        {"BOARD_THREAD": None, "BOARD_RUN": None, "BOARD_PORT": None}
                """})
        self.assertEqual(done.returncode, 0, done.stdout[-1500:])

    def test_a_connection_to_the_live_boards_port_is_refused_by_the_suite_itself(self):
        done = nested_run({
            "test_c_connects.py": """
                import socket
                import pytest
                @pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
                def test_it_is_refused_with_the_suites_words(host):
                    for how in ("connect", "connect_ex"):
                        s = socket.socket()
                        try:
                            with pytest.raises(ConnectionRefusedError, match="never talk to the live board"):
                                getattr(s, how)((host, 7820))
                        finally:
                            s.close()
                """})
        self.assertEqual(done.returncode, 0, done.stdout[-1500:])

    def test_other_connections_are_not_in_the_way(self):
        done = nested_run({
            "test_d_other_port.py": """
                import socket
                def test_a_server_of_its_own_can_be_reached():
                    srv = socket.socket()
                    srv.bind(("127.0.0.1", 0))
                    srv.listen(1)
                    c = socket.create_connection(("127.0.0.1", srv.getsockname()[1]), timeout=5)
                    c.close()
                    srv.close()
                """})
        self.assertEqual(done.returncode, 0, done.stdout[-1500:])


if __name__ == "__main__":
    unittest.main()
