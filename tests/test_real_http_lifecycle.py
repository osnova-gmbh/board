"""Loopback tests with the production request handler and a disposable board."""
import gzip
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def detach_board():
    return {k: sys.modules.pop(k) for k in list(sys.modules) if k == "board" or k.startswith("board.")}


def cleanup_board(directory):
    # Windows can briefly retain board.lock after the server process exits.
    deadline = time.monotonic() + 3
    while True:
        try:
            directory.cleanup()
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


class BoardCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(cleanup_board, directory)
        self.data = Path(directory.name)
        self.enterContext(patch.dict(os.environ, BOARD_DATA=str(self.data), BOARD_POLICY="strict",
                                     BOARD_SELF_UPDATE="0", BOARD_SESSION="", BOARD_PORT="0",
                                     BOARD_SETTINGS=str(self.data / "settings.json"), BOARD_AUTHORITY=str(self.data / "authority.md")))
        self.addCleanup(sys.modules.update, detach_board())
        self.addCleanup(detach_board)
        from board import payload, store, web
        self.store, self.payload, self.web = store, payload, web
        self.history = [dict(principal="user", thread="T", id=str(i), state="answered", text=f"grüße {i}", at=f"2025-01-0{i}T12:00:00")
                        for i in (1, 2)]
        store.state.update(threads={"T": dict(driver="board", status="done", updated="2025-01-01", ccid="old")},
                           messages=self.history.copy())

    def start_server(self):
        web = self.web
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), web.H))
        self.port = server.server_port
        # The handler computes these at import, before the OS assigns the ephemeral port.
        host = f"127.0.0.1:{self.port}"
        self.origin = "http://" + host
        web.config.PORT = self.port
        os.environ["BOARD_PORT"] = str(self.port)
        server.RequestHandlerClass = importlib.reload(web).H
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.cookie = ""
        self.login, _ = self.request("/login", expected=303)
        self.cookie = self.login["Set-Cookie"].split(";", 1)[0]

    def request(self, path, body=None, *, expected=200, auth=True, origin=True, headers=None):
        fields = dict(headers or {})
        if auth:
            fields["Cookie"] = self.cookie
        if body is not None:
            if origin:
                fields.setdefault("Origin", self.origin)
            if not isinstance(body, bytes):
                fields["Content-Type"] = "application/json"
                body = json.dumps(body).encode()
        client = HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            client.request("GET" if body is None else "POST", path, body, fields)
            with client.getresponse() as response:
                data = response.read()
                self.assertEqual(response.status, expected, (path, data[:300]))
                return response.headers, data
        finally:
            client.close()

    def api(self, path, body=None, **kw):
        return json.loads(self.request("/api/" + path, body, **kw)[1])


class ManualUpdate(BoardCase):
    def test_manual_update_reports_current_and_held_with_real_local_git(self):
        import subprocess
        from board import config, selfupdate

        def git(folder, *args):
            return subprocess.check_output(["git", *config.GIT_SAFE, "-c", "user.name=test",
                "-c", "user.email=test@example.invalid", "-C", str(folder), *args], text=True,
                stderr=subprocess.DEVNULL).strip()

        origin, work, live = (self.data / name for name in ("origin.git", "work", "live"))
        git(self.data, "init", "--bare", "-b", "main", str(origin))
        git(self.data, "clone", str(origin), str(work))
        (work / "app.txt").write_text("first")
        git(work, "add", "app.txt")
        git(work, "commit", "-m", "first")
        git(work, "push", "origin", "main")
        git(self.data, "clone", str(origin), str(live))
        config.SETTINGS_FILE.write_text(json.dumps({"self_update": {"mode": "manual"}}))
        selfupdate.REPO, selfupdate.LOG = live, self.data / "updates.jsonl"
        selfupdate.mark_start()
        original_head = git(live, "rev-parse", "HEAD")
        self.start_server()
        result = self.api("update-now", {})
        self.assertEqual(result["state"], "current")
        self.assertEqual(result["why"], "")
        self.assertFalse(result["enabled"])  # manual work is allowed; automatic updates stay disabled
        (work / "app.txt").write_text("next")
        git(work, "commit", "-am", "next")
        git(work, "push", "origin", "main")
        (live / "app.txt").write_text("uncommitted local work")
        result = self.api("update-now", {})
        self.assertEqual(result["state"], "held")
        self.assertIn("uncommitted changes", result["why"])
        self.assertEqual(self.api("update")["why"], result["why"])
        for mode in ("off", "auto"):  # fixture BOARD_SELF_UPDATE=0 also disables auto mode effectively
            config.SETTINGS_FILE.write_text(json.dumps({"self_update": {"mode": mode}}))
            self.assertEqual(self.api("update-now", {})["state"], "off")
        self.assertEqual(git(live, "rev-parse", "HEAD"), original_head)
        self.assertFalse(selfupdate.LOG.exists() and '"event": "applied"' in selfupdate.LOG.read_text())


class Lifecycle(BoardCase):
    def setUp(self):
        super().setUp()
        self.start_server()

    def test_answer_notification_does_not_block_other_http_reads_during_save(self):
        self.store.state["threads"]["ORCH"] = {"id": "ORCH", "driver": "board", "status": "need"}
        answer = dict(thread="T", id="reply", principal="user", text="Use the local file", state="queued", notifyOrch=True)
        self.store.state["messages"].append(answer)
        self.store.flush()
        updates = self.payload.feed.subscribe(self.store.state)
        self.addCleanup(self.payload.feed.unsubscribe, updates)
        updates.get(timeout=2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            with self.store._disk:
                notification = pool.submit(self.web.resume_answers)
                # ORCH has published the answer and must wait for the real snapshot writer.
                change = json.loads(updates.get(timeout=3))
                self.assertEqual(change["threads"]["set"]["ORCH"]["answeredElsewhere"][0]["text"], answer["text"])
                state = pool.submit(self.api, "state").result(timeout=3)
                self.assertEqual(state["threads"]["T"]["status"], "done")
                self.assertFalse(notification.done())
            notification.result(timeout=3)
        saved = self.store.load()
        self.assertNotIn("notifyOrch", saved["messages"][-1])
        self.assertEqual(len(saved["threads"]["ORCH"]["answeredElsewhere"]), 1)

    def test_cookie_and_page(self):
        # Both entry points issue a cookie and point directly at the signed-in page.
        root, _ = self.request("/", auth=False, expected=303)
        for headers in (root, self.login):
            self.assertEqual(headers["Location"], "/")
            cookie = SimpleCookie(headers["Set-Cookie"])[f"board_session_{self.port}"]
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Strict")
            self.assertEqual(f"{cookie.key}={cookie.value}", self.cookie)
        self.assertEqual(self.request("/")[1].replace(b"\r\n", b"\n"), (ROOT / "static/index.html").read_bytes().replace(b"\r\n", b"\n"))

    def test_host_and_origin(self):
        bad = {"Host": "evil.invalid"}
        self.request("/", headers=bad, expected=403)
        self.request("/api/stop-all", {}, headers=bad, expected=403)
        self.request("/api/stop-all", {}, origin=False, expected=403)
        self.request("/api/stop-all", {}, headers={"Origin": "https://evil.invalid"}, expected=403)

    def test_sensitive_actions_require_page_authority_and_persist_their_real_effects(self):
        from board.db import SqliteBoardStore

        self.store.state['threads']['T']['allowed'] = ['Read']
        self.store.save_and_push()
        repository = SqliteBoardStore(self.data / 'board.db')
        before = repository.read_state()
        actions = [('stop-all', {}), ('restart', {}), ('revoke', {'thread': 'T', 'tool': 'Read'}),
                   ('clear', {'thread': 'T'}), ('policy', {'preset': 'strict'})]
        for action, body in actions:
            with self.subTest(action=action):
                self.api(action, body, auth=False, expected=403)
                self.assertEqual(repository.read_state(), before)
        self.assertTrue(self.api('stop-all', {})['ok'])
        self.assertTrue(self.api('revoke', {'thread': 'T', 'tool': 'Read'})['ok'])
        self.assertEqual(repository.read_state()['threads']['T']['allowed'], [])
        self.assertTrue(self.api('clear', {'thread': 'T'})['ok'])
        saved = repository.read_state()
        self.assertEqual(saved['messages'], [])
        self.assertEqual(saved['threads']['T']['ccid'], '')
        self.assertEqual(saved['threads']['T']['oldCcids'], ['old'])
        archives = list((self.data / 'archive').glob('T-*.json'))
        self.assertEqual(len(archives), 1)
        self.assertEqual(json.loads(archives[0].read_text(encoding='utf-8'))['messages'], self.history)
        self.assertIn('fixed', self.api('policy', {'preset': 'strict'}, expected=409)['error'])
        policy = self.data / 'policy.json'
        policy.write_text(json.dumps({'preset': 'strict'}), encoding='utf-8')
        with patch.dict(os.environ, BOARD_POLICY=str(policy)):
            self.assertEqual(self.api('policy', {'preset': 'strict'})['policy']['preset'], 'strict')
        self.assertEqual(json.loads(policy.read_text(encoding='utf-8'))['preset'], 'strict')

    def test_update_refuses_a_run_whose_process_identity_cannot_be_recovered(self):
        thread = self.store.state['threads']['T']
        thread.update(run='running', runId='lost-process')
        thread.pop('pid', None)
        self.store.save_and_push()
        refusal = self.api('update-now', {}, expected=409)
        self.assertIn('T run without a process id', refusal['error'])
        self.assertEqual(self.api('state')['threads']['T']['run'], 'running')
        from board import quiet
        self.assertFalse(quiet.RESTARTING.is_set())

    def test_events(self):
        self.request("/api/events", auth=False, expected=401)
        client = HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(client.close)
        client.request("GET", "/api/events", headers={"Cookie": self.cookie})
        with client.getresponse() as stream, ThreadPoolExecutor(max_workers=1) as reader:
            self.assertEqual(stream.status, 200)
            self.assertEqual(stream.getheader("Content-Type"), "text/event-stream")

            def frame():
                line = stream.readline()
                self.assertTrue(line.startswith(b"data: "), line)
                self.assertEqual(stream.readline(), b"\n")
                return json.loads(line[6:])

            initial = reader.submit(frame).result(timeout=6)
            self.assertIs(initial["full"], True)
            self.assertNotIn("T", initial["threads"])
            self.assertEqual(initial["tabCounts"]["done"], 1)
            self.assertEqual(initial["messages"], [])
            self.assertEqual(initial["permissions"], [])
            self.assertEqual(initial["alwaysAllowed"], {})
            self.assertEqual(len(self.payload.feed.listeners), 1)
            pending = reader.submit(frame)
            self.assertTrue(self.api("status", {"thread": "T", "status": "need"})["ok"])
            diff = pending.result(timeout=6)
            self.assertNotIn("full", diff)
            self.assertEqual(diff["seq"], initial["seq"] + 1)
            self.assertEqual(diff["threads"]["set"]["T"]["status"], "need")
            self.assertEqual(diff["messages"]["set"], self.history[-2:])
        client.close()
        # A FIN can take two writes to surface. Wake the handler without waiting for heartbeats.
        deadline = time.monotonic() + 3
        while self.payload.feed.listeners and time.monotonic() < deadline:
            with self.store.lock:
                for listener in self.payload.feed.listeners:
                    self.payload.feed.resync(listener)
            time.sleep(0.02)
        self.assertEqual(self.payload.feed.listeners, [])

    def test_compressed_state_and_history(self):
        thread = self.store.state["threads"]["T"]
        thread.update(dict.fromkeys(self.payload.THREAD_INTERNAL, "private"))
        thread["title"] = "long" * 800
        headers, raw = self.request("/api/state", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(headers["Content-Encoding"], "gzip")
        page = json.loads(gzip.decompress(raw))
        self.assertEqual(page["messages"], [])
        visible = page["threads"]["T"]
        self.assertTrue(self.payload.THREAD_INTERNAL.isdisjoint(visible))
        self.assertEqual(visible["updated"], self.history[-1]["at"])
        self.assertEqual(self.api("messages?thread=T")["messages"], self.history)

    def test_paged_full_history(self):
        messages = [dict(id=f"h{i:03}", thread="T", state="answered", at=f"2026-12-15T12:{i:02}:00Z",
                         text=f"question {i}", answer="answer " + "x" * 7000) for i in range(55)]
        self.store.state["messages"] = messages[30:]
        archive = self.data / "archive"
        archive.mkdir()
        (archive / "clean.json").write_text(json.dumps({"thread": "T", "messages": messages[:30]}), encoding="utf-8")
        page = self.api("history?thread=T")
        self.assertEqual(len(page["messages"]), 40)
        self.assertEqual(page["messages"][0]["id"], "h054")
        older = self.api("history?thread=T&before=" + page["next"])
        self.assertEqual(len(older["messages"]), 15)
        self.assertIsNone(older["next"])
        combined = page["messages"] + older["messages"]
        self.assertEqual(len({m["id"] for m in combined}), 55)
        self.assertTrue(all(len(m["answer"]) > 6000 for m in combined))
        self.api("history?thread=T&before=broken", expected=400)
        self.api("history?thread=missing", expected=404)

    def test_history_unreadable_archives_leave_readable_messages_available(self):
        for folder in (self.data / "archive", self.data / "archive-messages"):
            folder.mkdir()
            archived = {"id": "archived", "thread": "T", "at": "2024-01-01T00:00:00Z",
                        "state": "answered", "text": "kept archive", "answer": "x" * 7001}
            (folder / "good.json").write_text(json.dumps([archived]), encoding="utf-8")
            bad = folder / "bad.json"
            for broken in (b'{"messages": [', b'\xff', b'null', b'42', b'"text"', b'{"messages": null}',
                           b'{"messages": {}}', b'{"messages": "text"}'):
                with self.subTest(folder=folder.name, broken=broken):
                    bad.write_bytes(broken)
                    page = self.api("history?thread=T")
                    self.assertEqual({m["id"] for m in page["messages"]}, {"1", "2", "archived"})
                    self.assertEqual(next(m["answer"] for m in page["messages"] if m["id"] == "archived"), "x" * 7001)
            bad.unlink()

    def test_history_archive_entries_require_a_usable_message_id(self):
        archive = self.data / "archive"
        archive.mkdir()
        entries = [{"thread": "T", "at": "2024-01-01T00:00:00Z", "text": "broken record"},
                   {"id": None, "thread": "T"}, {"id": "", "thread": "T"}, {"id": [], "thread": "T"},
                   {"id": "kept", "thread": "T", "at": "2024-02-01T00:00:00Z", "text": "valid archive"}]
        (archive / "mixed.json").write_text(json.dumps({"messages": entries}), encoding="utf-8")
        page = self.api("history?thread=T")
        self.assertEqual([m["id"] for m in page["messages"]], ["2", "1", "kept"])

    def test_history_uses_earliest_board_boundary_across_archives_and_live_state(self):
        import shutil
        import uuid
        cid = uuid.uuid4().hex
        from board import threads
        project = Path.home() / ".claude" / "projects" / ("board-history-test-" + uuid.uuid4().hex)
        project.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, project)
        self.addCleanup(threads._conv_paths.pop, cid, None)
        session = [{"type": "user", "uuid": "mirror", "timestamp": "2025-01-01T11:00:00Z",
                    "message": {"content": "earliest archived question"}},
                   {"type": "assistant", "uuid": "outside", "timestamp": "2025-01-01T11:30:00Z",
                    "message": {"content": "conversation-only answer"}}]
        (project / (cid + ".jsonl")).write_text("\n".join(json.dumps(e) for e in session), encoding="utf-8")
        archive = self.data / "archive"
        archive.mkdir()
        for name, at, text in (("a-early", "10:00:00", "earliest archived question"),
                               ("z-late", "12:00:00", "later archived question")):
            (archive / (name + ".json")).write_text(json.dumps({"thread": "T", "ccid": cid, "messages": [
                {"id": name, "thread": "T", "at": "2025-01-01T" + at + "Z", "text": text}]}), encoding="utf-8")
        self.store.state["messages"] = [{"id": "live", "thread": "T", "at": "2025-01-01T14:00:00Z", "text": "live question"}]
        for current in (False, True):
            with self.subTest(current=current):
                self.store.state["threads"]["T"].update(ccid=cid if current else "", oldCcids=[] if current else [cid])
                first = self.api("history?thread=T&limit=2")
                second = self.api("history?thread=T&limit=2&before=" + first["next"])
                self.assertEqual([m["id"] for m in first["messages"] + second["messages"]],
                                 ["live", "z-late", "conversation:outside", "a-early"])
                self.assertIsNone(second["next"])

    def test_upload(self):
        self.api("upload", expected=404)
        content = b"\x00\xffhello"
        uploaded = self.api("upload?thread=T&name=file.bin", content)
        self.assertTrue(uploaded["url"].startswith("/uploads/T/"))
        self.assertEqual(self.request(uploaded["url"])[1], content)
        self.store.save_and_push()
        for dots in ("..", "%2e%2e"):
            self.request(f"/uploads/T/{dots}/{dots}/state.json", expected=404)

    def test_stats_and_update(self):
        self.assertTrue({"totals", "metrics", "cleanup"} <= self.api("stats").keys())
        update = self.api("update")
        self.assertFalse(update["enabled"])
        self.assertEqual(update["state"], "current")
        self.assertEqual(update["why"], "")


if __name__ == "__main__":
    unittest.main()
