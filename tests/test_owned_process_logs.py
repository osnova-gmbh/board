"""Read an owned child's complete log promptly without confusing a result with exit."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap


def test_owned_process_exit_drains_log_without_pid_debounce(tmp_path: Path) -> None:
    code = """
        import pathlib
        import subprocess
        import threading
        import time
        from board import runs

        log = pathlib.Path(sys.argv[1]) / "child.log"
        child = (
            "import sys\\n"
            "with open(sys.argv[1], 'wb', buffering=0) as stream:\\n"
            "    stream.write(b'first\\\\n')\\n"
            "    sys.stdin.buffer.read(1)\\n"
            "    stream.write(b'last without newline')\\n"
        )
        with subprocess.Popen([sys.executable, "-I", "-c", child, str(log)], stdin=subprocess.PIPE) as process:
            lines = []
            failures = []
            first = threading.Event()
            finished = threading.Event()

            def read() -> None:
                try:
                    for line in runs.tail(log, process.pid, process=process):
                        lines.append(str(line))
                        first.set()
                except BaseException as exc:
                    failures.append(exc)
                finally:
                    finished.set()

            deadline = time.monotonic() + 10
            while not log.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert log.exists()
            reader = threading.Thread(target=read)
            reader.start()
            try:
                assert first.wait(5), failures
                assert process.poll() is None
                assert not finished.wait(0.1), "live child was mistaken for a completed run"
                process.stdin.write(b"x")
                process.stdin.close()
                assert process.wait(timeout=5) == 0
                assert finished.wait(1), "owned exit still waited for PID-only debounce"
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                reader.join(timeout=5)
            assert not reader.is_alive()
            assert not failures, failures
            assert lines == ["first\\n", "last without newline"], lines
    """
    settings = tmp_path / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, '.')\n" + textwrap.dedent(code), str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        env=dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_SETTINGS=str(settings), BOARD_CANARY="0"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
