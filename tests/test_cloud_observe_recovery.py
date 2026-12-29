"""Restart recovery through real HTTP, SQLite contention and a read-only history executable."""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import textwrap
import time

import pytest

from fixtures.continuity.stand_in import make_python_cli

ROOT = Path(__file__).resolve().parents[1]


def _env(data, exe=""):
    return dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
                BOARD_AUTHORITY=str(data / "authority.md"), BOARD_DOTENV="0", BOARD_CANARY="0",
                BOARD_CODEX_CLOUD=exe, BOARD_NO_BROWSER="1", BOARD_PORT="0")


def _child(data, code, exe=""):
    result = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, '.')\n" + textwrap.dedent(code)],
                            cwd=ROOT, env=_env(data, exe), capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr


def _until(check, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("recovery did not reach the expected observable condition")


def _seed(data, *, session="remote", identity=True):
    data.mkdir()
    (data / "settings.json").write_text("{}", encoding="utf-8")
    _child(data, f"""
        import os
        from board import cloudturns, config, store
        t = dict(id="pending", title="recovery", cloud=True, cloudProvider="codex", engine="codex",
                 run="running", runId="original", pid=os.getpid(), status="working", driver="board",
                 cwd=str(config.DATA), hold=dict(by="user", why="keep follow-up paused"), needs=cloudturns.WAIT)
        m = dict(id="message", thread="pending", text="work", state="running", at=store.now())
        store.state.update(threads={{"pending": t}}, messages=[m], permissions=[])
        path = cloudturns.claim(dict(thread="pending", run="original", message="message", session={session!r},
                                    request_guard=str(cloudturns.guard("pending"))))
        cloudturns.receipt(path, **({{"turn": {('' if identity == 'client' else 'original-turn')!r},
                                     "client_message": "original-client"}} if {identity!r} else {{}}))
        store.flush()
    """)


def _history(*, turn="original-turn", session="remote", status="completed", answers=("Verified answer",)):
    return dict(session=session, history=[dict(turn=dict(id=turn, status=status), items=[
        dict(turnId=turn, item=dict(type="agentMessage", phase="final_answer", text=answer)) for answer in answers])])


def _reader(data, payload):
    response = data / "history.json"
    response.write_text(json.dumps(payload), encoding="utf-8")
    script = data / "history.py"
    script.write_text(textwrap.dedent(f"""
        import pathlib, sys, time
        data = pathlib.Path({str(data)!r})
        assert sys.argv[1] == '--board-observe', 'history reader must never submit'
        if len(sys.argv) == 2:
            print('board-history-v1')
        else:
            with (data / 'reads').open('a') as log:
                log.write('observe\\n')
            (data / 'reading').touch()
            deadline = time.monotonic() + 20
            while (data / 'pause').exists():
                assert time.monotonic() < deadline
                time.sleep(.02)
            print((data / 'history.json').read_text(encoding='utf-8'))
    """), encoding="utf-8")
    return make_python_cli(data / "bin", script, name="codex-exec")


@contextmanager
def _server(data, exe):
    script = textwrap.dedent("""
        import pathlib, sys, threading
        sys.path.insert(0, '.')
        from board import app, cloudobserve, config, store, web
        app.reconcile_startup_state(store.state, set())
        store.flush()
        with app.Server(('127.0.0.1', 0), web.H) as server:
            (config.DATA / 'port').write_text(str(server.server_port), encoding='utf-8')
            cloudobserve.tick()
            def periodic():
                while True:
                    threading.Event().wait(.05)
                    cloudobserve.tick()
            threading.Thread(target=periodic, daemon=True).start()
            server.serve_forever(poll_interval=.02)
    """)
    (data / "port").unlink(missing_ok=True)
    job = None
    if os.name == "nt":
        from restart_runner_cleanup import RestartJob
        job = RestartJob()
    with (data / "process.log").open("a", encoding="utf-8") as log:
        proc = subprocess.Popen([sys.executable, "-I", "-c", script], cwd=ROOT, env=_env(data, exe),
                                stdout=log, stderr=subprocess.STDOUT,
                                creationflags=(subprocess.CREATE_NO_WINDOW | 0x4) if job else 0)
        try:
            if job:
                job.start(proc)
            _until(lambda: (data / "port").exists())
            port = int((data / "port").read_text(encoding="utf-8"))
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/api/health", headers={"Host": "127.0.0.1:0"})
                response = conn.getresponse()
                assert response.status == 200
                response.read()
            finally:
                conn.close()
            yield proc
        finally:
            if job:
                job.drain()
                job.close()
            elif proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _active(data):
    with sqlite3.connect(data / "board.db") as con:
        return con.execute("SELECT count(*) FROM runs WHERE kind='guard' AND state='active'").fetchone()[0]


@pytest.mark.parametrize("payload", [
    _history(turn="other"), _history(session="other"), _history(status="inProgress"),
    _history(status="failed"), _history(answers=("one", "two")), dict(session="remote", history=[]),
])
def test_cloud_observe_restart_preserves_unmatched_requests_and_blocks_duplicates(tmp_path, payload):
    data = tmp_path / "data"
    _seed(data)
    exe = _reader(data, payload)
    with _server(data, exe):
        _until(lambda: (data / "reading").exists())
        _until(lambda: (data / "decisions.jsonl").exists())
    assert _active(data) == 1
    _child(data, """
        from board import cloudturns, store
        assert cloudturns.reason('pending', store.state['threads']['pending'])
        assert store.state['messages'][0]['state'] == 'stopped'
        try:
            cloudturns.claim(dict(thread='pending', run='duplicate', message='next', session='remote',
                                 request_guard=str(cloudturns.guard('pending'))))
        except FileExistsError:
            pass
        else:
            raise AssertionError('duplicate submission was admitted')
    """)


@pytest.mark.parametrize("exhaust", [False, True])
def test_cloud_observe_retries_database_lock_and_collects_after_restart(tmp_path, exhaust):
    data = tmp_path / "data"
    _seed(data)
    exe = _reader(data, _history())
    (data / "pause").touch()
    with _server(data, exe):
        _until(lambda: (data / "reading").exists())
        # Interrupt the process with a remote observation in flight.
        assert _active(data) == 1
    (data / "reading").unlink()
    with _server(data, exe):
        _until(lambda: (data / "reading").exists())
        with sqlite3.connect(data / "board.db") as con:
            con.execute("BEGIN IMMEDIATE")
            (data / "pause").unlink()
            def retried():
                log = data / "decisions.jsonl"
                marker = '"attempt": 3, "retry": false' if exhaust else '"retry": true'
                return log.exists() and marker in log.read_text(encoding="utf-8")
            _until(retried, timeout=25)
            assert _active(data) == 1
            con.rollback()
        _until(lambda: _active(data) == 0, timeout=35)
    _child(data, """
        from board import cloudturns, store
        m = next(m for m in store.state['messages'] if m['state'] == 'answered')
        assert m['state'] == 'answered' and m['answer'] == 'Verified answer', m
        assert cloudturns.seen(cloudturns.guard('pending'), 'message')
        assert store.state['threads']['pending']['hold']
        assert len(store.state['messages']) == 2
        assert sum(m['state'] == 'answered' for m in store.state['messages']) == 1
    """)
    assert (data / "reads").read_text(encoding="utf-8").splitlines() == ['observe'] * (5 if exhaust else 3)


@pytest.mark.parametrize(("session", "identity"), [("", False), ("remote", False)])
def test_cloud_observe_never_expires_or_guesses_missing_request_identity(tmp_path, session, identity):
    data = tmp_path / "data"
    _seed(data, session=session, identity=identity)
    exe = _reader(data, _history())
    _child(data, """
        import sqlite3
        from board import cloudobserve, cloudturns, config, store
        store.state['threads']['pending'].pop('hold')
        store.state['threads']['pending']['run'] = 'idle'
        with sqlite3.connect(config.DATA / 'board.db') as con:
            con.execute("UPDATE runs SET created_at='2020-01-01T00:00:00Z' WHERE kind='guard'")
        cloudobserve.tick()
        assert cloudobserve._busy.acquire(timeout=15)
        cloudobserve._busy.release()
        assert cloudturns.has_guard('pending')
        assert not cloudturns.retired(cloudturns.guard('pending'), 'original')
    """, exe)


def test_cloud_observe_collects_matching_client_identifier_after_restart(tmp_path):
    data = tmp_path / "data"
    _seed(data, identity="client")
    history = _history()
    history["history"][0]["items"].append(dict(turnId="original-turn", item=dict(
        type="userMessage", clientId="original-client")))
    exe = _reader(data, history)
    with _server(data, exe):
        _until(lambda: _active(data) == 0)
    _child(data, """
        from board import cloudturns, store
        assert cloudturns.seen(cloudturns.guard('pending'), 'message')
        answers = [m['answer'] for m in store.state['messages'] if m['state'] == 'answered']
        assert answers == ['Verified answer'], answers
    """)
