"""Saving the state never stalls the page, and never loses a write (14 Dec: with runs at work the 14.7 MB state was
written every 1-1.5 s, and every request, even the favicon, waited 0.5-1 s before each write landed).

- state.json keeps the messages of finished threads in archive files (one per thread, written once, under a new name
  when they change): a load puts them back in their places, and a crash at any point of a save leaves a complete state
  whose archive files are all there.
- A run's live text is not written; a save that writes nothing new doesn't write.
- The page's update is built from a snapshot outside the lock: requests don't wait for it, and an update built from an
  older snapshot never undoes a newer one.
- The page files' commit is read from the repository's files, without starting git.
Run:  python -I tests\\test_save_stall.py
"""
import json
import os
import pathlib
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-save-stall-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, pagefiles, payload, store
assert config.DATA == TMP, "tests must never touch the real data folder"


def msg(mid, tid, state="answered", **kw):
    return {"id": mid, "thread": tid, "text": f"text {mid}", "at": f"2026-12-14T00:00:{len(mid):02d}Z", "state": state,
            "answer": f"answer {mid} " + "é" * 5, **kw}


def thread(tid, status="need", **kw):
    return {"id": tid, "title": tid.lower(), "status": status, "run": "idle", "driver": "board", "needs": "", "options": [],
            "kind": "work", **kw}


def on_disk() -> dict:
    return json.loads(config.STATE_FILE.read_text(encoding="utf-8"))


def archive_files() -> list[str]:
    d = store.archive_dir()
    return sorted(f.name for f in d.iterdir()) if d.exists() else []


class Base(unittest.TestCase):
    def setUp(self):
        store.save_trouble.clear()
        for f in (config.STATE_FILE, store.pending_file(), config.STATE_FILE.with_suffix(".tmp")):
            f.unlink(missing_ok=True)
        shutil.rmtree(store.archive_dir(), ignore_errors=True)
        store._archived.clear()
        store._texts.clear()
        store._last.update(text="", at=0.0, file=None)
        with store.lock:
            store.state["threads"] = {"A": thread("A", status="done"), "B": thread("B"), "C": thread("C", status="done")}
            store.state["messages"] = [msg("a1", "A"), msg("b1", "B"), msg("a2", "A", summary="s"), msg("c1", "C"),
                                       msg("b2", "B", state="running", live="· step 1\n· step 2")]
            store.state["permissions"] = []
        for patch in (mock.patch.object(store, "log_decision"), mock.patch.object(store, "SAVE_RETRY_S", 3600.0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(store.save_trouble.clear)

    def tearDown(self):
        if store._retry[0] is not None:
            store._retry[0].cancel()
            store._retry[0] = None

    def expected(self) -> list[dict]:
        """The messages as a load must give them back: everything but the live text."""
        with store.lock:
            return [{k: v for k, v in m.items() if k != "live"} for m in store.state["messages"]]


class Archive(Base):
    def test_nested_message_edits_are_persisted_after_a_cached_write(self):
        store.state["messages"][1]["options"] = [{"text": "before"}]
        store.write_state()
        store.state["messages"][1]["options"][0]["text"] = "after"
        store.write_state()
        saved = next(m for m in store.load()["messages"] if m["id"] == "b1")
        self.assertEqual(saved["options"], [{"text": "after"}])

    def test_finished_threads_messages_go_to_their_archive_and_a_load_puts_them_back_in_order(self):
        store.write_state()
        disk = on_disk()
        self.assertEqual(len(archive_files()), 2, "one file each for the two done threads")
        stubs = [m for m in disk["messages"] if "archive" in m]
        self.assertEqual(len(stubs), 3, "a1, a2 and c1 are in their archives; state.json keeps a small entry each")
        self.assertTrue(all(set(m) == {"archive", "n"} for m in stubs))
        self.assertEqual([m.get("id") for m in disk["messages"] if "archive" not in m], ["b1", "b2"])
        self.assertNotIn("live", json.dumps(disk), "a run's live text is not written")
        self.assertEqual(store.load()["messages"], self.expected())

    def test_an_unchanged_state_is_not_written_again(self):
        store.write_state()
        before = (config.STATE_FILE.stat().st_mtime_ns, archive_files())
        with store.lock:
            store.state["messages"][4]["live"] += "\n· step 3"      # live text alone: nothing to write
        time.sleep(0.02)
        store.write_state()
        self.assertEqual((config.STATE_FILE.stat().st_mtime_ns, archive_files()), before)

    def test_a_change_to_an_archived_message_gets_a_new_file_and_the_old_one_goes(self):
        store.write_state()
        old = archive_files()
        with store.lock:
            store.state["messages"][2]["summary"] = "a newer summary"
        store.write_state()
        new = archive_files()
        self.assertEqual(len(new), 2)
        self.assertEqual(len(set(new) - set(old)), 1, "only A's archive is written again")
        self.assertEqual(store.load()["messages"], self.expected())

    def test_a_thread_opened_again_has_its_messages_back_in_state_json(self):
        store.write_state()
        with store.lock:
            store.state["threads"]["A"]["status"] = "need"
        store.write_state()
        self.assertEqual(len(archive_files()), 1, "A's archive is gone, C's stays")
        self.assertEqual([m.get("id") for m in on_disk()["messages"] if "archive" not in m], ["a1", "b1", "a2", "b2"])
        self.assertEqual(store.load()["messages"], self.expected())

    def test_a_thread_with_a_message_waiting_is_not_archived(self):
        with store.lock:
            store.state["messages"].append(msg("c2", "C", state="queued"))
        store.write_state()
        self.assertEqual([m.get("id") for m in on_disk()["messages"] if "archive" not in m], ["b1", "c1", "b2", "c2"])

    def test_a_restart_does_not_write_the_archive_again(self):
        store.write_state()
        files = archive_files()
        store._archived.clear()
        store._texts.clear()
        store._last.update(text="", at=0.0)
        got = store.load()                          # as at a start: the archive as it is on disk
        self.assertEqual(sorted(v[0] for v in store._archived.values()), files)
        with store.lock:
            store.state["messages"] = got["messages"]
        store.write_state()
        self.assertEqual(archive_files(), files)


class CrashMidSave(Base):
    """A save that dies at any step: the next start loads a complete state, with everything the last finished save had."""

    def crash_at(self, where: str):
        store.write_state()                         # the last save that finished
        saved = self.expected()
        with store.lock:
            store.state["messages"][0]["summary"] = "changed after the save"   # a1, archived: a new file
            store.state["threads"]["C"]["status"] = "need"                    # C's messages back in state.json
            store.state["messages"].append(msg("b3", "B"))

        class Crash(Exception):
            pass
        real_write, real_place = pathlib.Path.write_text, store._place

        def write_text(self_, data, *a, **k):
            if where == "archive" and self_.parent == store.archive_dir():
                real_write(self_, data[:len(data) // 2], *a, **k)            # cut off mid-file
                raise Crash
            if where == "tmp" and self_ == config.STATE_FILE.with_suffix(".tmp"):
                real_write(self_, data[:len(data) // 2], *a, **k)
                raise Crash
            return real_write(self_, data, *a, **k)

        def place(tmp):
            if where == "place":
                raise Crash
            ok = real_place(tmp)
            if where == "after-place":
                raise Crash
            return ok
        with mock.patch.object(pathlib.Path, "write_text", write_text), mock.patch.object(store, "_place", place):
            with self.assertRaises(Crash):
                store.write_state()
        return saved

    def test_a_crash_while_an_archive_file_is_written_keeps_the_last_save(self):
        saved = self.crash_at("archive")
        self.assertEqual(store.load()["messages"], saved)

    def test_a_crash_while_state_json_is_written_keeps_the_last_save(self):
        saved = self.crash_at("tmp")
        self.assertEqual(store.load()["messages"], saved)

    def test_a_crash_before_state_json_is_replaced_keeps_the_last_save_or_the_whole_new_one(self):
        saved = self.crash_at("place")
        got = store.load()["messages"]             # state.tmp is complete and newer: load() may take it
        self.assertIn(got, (saved, self.expected()))

    def test_a_crash_after_state_json_is_replaced_has_the_new_save_and_the_next_save_tidies_up(self):
        self.crash_at("after-place")
        self.assertEqual(store.load()["messages"], self.expected())
        store.write_state()
        named = {m["archive"] for m in on_disk()["messages"] if "archive" in m}
        self.assertEqual(set(archive_files()), named, "files no state names are removed")

    def test_a_missing_archive_file_passes_that_copy_over(self):
        store.write_state()
        saved = self.expected()
        pending = store.pending_file()
        pending.write_text(config.STATE_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        os.utime(pending, (time.time() + 60, time.time() + 60))           # newer than state.json
        doc = json.loads(pending.read_text(encoding="utf-8"))
        doc["messages"][0] = {"archive": "A.1.json", "n": 0}               # names a file that isn't there
        pending.write_text(json.dumps(doc), encoding="utf-8")
        os.utime(pending, (time.time() + 60, time.time() + 60))
        self.assertEqual(store.load()["messages"], saved, "the pending copy is passed over, state.json is loaded")


class HeldStateJson(Base):
    def test_a_save_beside_a_held_state_json_keeps_its_archive_files(self):
        store.write_state()
        with store.lock:
            store.state["messages"][3]["summary"] = "new"                    # c1: C's archive is written again
        real = pathlib.Path.replace

        def held(self_, target):
            if pathlib.Path(target) == config.STATE_FILE:
                raise PermissionError(13, "held")
            return real(self_, target)
        with mock.patch.object(pathlib.Path, "replace", held):
            store.write_state()
        self.assertEqual(len(archive_files()), 3, "the old file (state.json names it) and the new one (the pending copy)")
        self.assertEqual(store.load()["messages"], self.expected(), "the pending copy, newer, with its archive")
        store.write_state()                          # state.json can be replaced again
        self.assertEqual(len(archive_files()), 2)
        self.assertEqual(store.load()["messages"], self.expected())


class PageUpdateOutsideTheLock(unittest.TestCase):
    def test_nested_message_edits_are_published_after_a_cached_build(self):
        store.state["messages"][0]["options"] = [{"text": "before"}]
        self.feed.update(store.state)
        store.state["messages"][0]["options"][0]["text"] = "after"
        update = json.loads(self.feed.update(store.state))
        changed = next(m for m in update["messages"]["set"] if m["id"] == "a1")
        self.assertEqual(changed["options"], [{"text": "after"}])

    def setUp(self):
        self.feed = payload.Feed()
        with store.lock:
            store.state["threads"] = {"A": thread("A"), "B": thread("B")}
            store.state["messages"] = [msg("a1", "A"), msg("b1", "B")]
            store.state["permissions"] = []

    def test_requests_do_not_wait_for_the_page_build(self):
        q = self.feed.subscribe_from(store.lock, store.snapshot)
        self.assertIn('"full":true', q.get(timeout=2))
        real = payload.page_state
        building = threading.Event()

        def slow(state):
            building.set()
            time.sleep(0.6)
            return real(state)
        waited = []

        def request():
            building.wait(5)
            t0 = time.perf_counter()
            with store.lock:
                pass
            waited.append(time.perf_counter() - t0)
        th = threading.Thread(target=request)
        th.start()
        with store.lock:
            store.state["threads"]["A"]["needs"] = "built slowly"
        with mock.patch.object(payload, "page_state", slow):
            self.feed.publish_from(store.lock, store.snapshot)
        th.join(5)
        self.assertLess(waited[0], 0.1, "the lock was free while the page's update was built")
        self.assertIn("built slowly", q.get(timeout=2))

    def test_an_older_build_never_undoes_a_newer_push_of_one_thread(self):
        q = self.feed.subscribe_from(store.lock, store.snapshot)
        q.get(timeout=2)
        real = payload.page_state
        late = threading.Event()

        def slow(state):
            out = real(state)                       # built from the snapshot taken before the send below
            late.wait(5)
            return out
        t = threading.Thread(target=lambda: self.feed.publish_from(store.lock, store.snapshot))
        with mock.patch.object(payload, "page_state", slow):
            with store.lock:
                store.state["threads"]["B"]["needs"] = "older change"
            t.start()
            time.sleep(0.2)
            with store.lock:                         # a send to A meanwhile: pushed at once (store.push_now)
                store.state["messages"].append(msg("a2", "A", state="queued"))
                store.state["threads"]["A"]["needs"] = "newer"
                upd = self.feed.update_threads(store.state, {"A"})
                for x in list(self.feed.listeners):
                    x.put(upd)
            late.set()
            t.join(5)
        got = []
        while True:
            try:
                got.append(q.get_nowait())
            except queue.Empty:
                break
        self.assertIn("a2", got[0])
        self.assertIn("older change", "".join(got[1:]), "the older build still brings B's change")
        self.assertNotIn('"id":"A"', "".join(got[1:]), "A's row is not sent back as it was before the push")
        with store.lock:
            self.assertIn("a2", self.feed.messages)
            self.assertIn('"needs":"newer"', self.feed.threads["A"], "the mirror keeps A as the newer push left it")
            self.assertIn('"needs":"older change"', self.feed.threads["B"])

    def test_a_build_from_an_older_snapshot_than_the_last_full_update_is_dropped(self):
        q = self.feed.subscribe_from(store.lock, store.snapshot)
        q.get(timeout=2)
        with store.lock:
            old_at = self.feed._next()
            old = self.feed.texts(payload.page_state(store.snapshot()))
            store.state["threads"]["A"]["needs"] = "newest"
            self.assertIn("newest", self.feed.update(store.state))
            self.assertEqual(self.feed.apply(old, old_at), "", "nothing: a newer full update is in")
            self.assertIn("newest", self.feed.threads["A"])

    def test_a_page_that_connects_while_nobody_listens_gets_the_whole_state_first(self):
        self.feed.ready = False
        q = self.feed.subscribe_from(store.lock, store.snapshot)
        first = q.get(timeout=2)
        self.assertTrue(first.startswith('{"full":true'))
        self.assertIn("a1", first)

    def test_the_same_update_from_a_snapshot_as_from_the_state(self):
        other = payload.Feed()
        with store.lock:
            a = self.feed.texts(payload.page_state(store.state))
            b = other.texts(payload.page_state(store.snapshot()))
        self.assertEqual(a, b)


def card(pid, tid, state="waiting"):
    return {"id": pid, "thread": tid, "state": state, "tool": "Bash", "input": {"command": "echo x"},
            "at": "2026-12-14T00:00:30Z"}


class CardsInTheOneThreadPush(unittest.TestCase):
    """A card's answer reaches the page with its thread's own push, and an older full update never brings it back."""

    def setUp(self):
        self.feed = payload.Feed()
        self.q = queue.Queue()
        self.feed.listeners.append(self.q)
        with store.lock:
            store.state["threads"] = {"A": thread("A"), "B": thread("B")}
            store.state["messages"] = [msg("a1", "A"), msg("b1", "B")]
            store.state["permissions"] = [card("pa", "A"), card("pb", "B")]
            self.feed.update(store.state)

    def test_an_answered_card_leaves_and_a_new_one_comes_with_the_threads_push(self):
        with store.lock:
            store.state["permissions"][0]["state"] = "allowed"
            store.state["permissions"].append(card("pa2", "A"))
            upd = json.loads(self.feed.update_threads(store.state, {"A"}))
        self.assertEqual([p["id"] for p in upd["permissions"]["set"]], ["pa2"])
        self.assertEqual(upd["permissions"]["order"], ["pb", "pa2"], "pa is gone, B's card stays")
        self.assertEqual(self.feed.porder, ["pb", "pa2"])

    def test_an_older_full_update_does_not_bring_an_answered_card_back(self):
        with store.lock:
            old_at = self.feed._next()
            old = self.feed.texts(payload.page_state(store.snapshot()))      # pa still waits in this one
            store.state["permissions"][0]["state"] = "denied"
            self.feed.update_threads(store.state, {"A"})
            upd = self.feed.apply(old, old_at)
        self.assertNotIn('"pa"', upd)
        self.assertNotIn("pa", self.feed.perms)
        self.assertIn("pb", self.feed.perms)


class ClicksAnswerAtOnce(unittest.TestCase):
    """A click on the running board: its thread reaches the open page before the click is answered, and nothing else
    (the housekeeping, the whole page's update, the file) is done on the way."""

    def setUp(self):
        self.saved = store.SYNC_SAVE
        store.SYNC_SAVE = False
        with store.lock:
            store.state["threads"] = {"A": thread("A"), "B": thread("B")}
            store.state["messages"] = [msg("a1", "A")]
            store.state["permissions"] = []
            self.q = payload.feed.subscribe(store.state)
        self.q.get(timeout=2)

    def tearDown(self):
        with store.lock:
            payload.feed.unsubscribe(self.q)
        store.flush()
        store.SYNC_SAVE = self.saved

    def test_a_snooze_is_on_the_page_before_its_answer_and_waits_for_nothing_else(self):
        slow = mock.Mock(side_effect=lambda: time.sleep(0.5))
        with mock.patch.object(store, "housekeeping", slow), mock.patch.object(payload, "page_state",
                                                                                 side_effect=AssertionError("no full build")):
            with store.lock:
                store.state["threads"]["A"]["snoozeUntil"] = "2026-12-15T00:00:00Z"
            t0 = time.perf_counter()
            store.save_thread("A")
            took = time.perf_counter() - t0
            got = self.q.get_nowait()
        self.assertLess(took, 0.1, "the click's save does no housekeeping and builds no whole page")
        self.assertIn("2026-12-15T00:00:00Z", got)
        self.assertNotIn('"B"', got.split('"messages"')[0], "only the clicked thread")

    def test_the_rest_follows_in_the_background(self):
        with store.lock:
            store.state["threads"]["B"]["needs"] = "changed elsewhere"
            store.state["threads"]["A"]["pinned"] = "2026-12-14T00:00:00Z"
        store.save_thread("A")
        later = ""
        end = time.time() + 5
        while "changed elsewhere" not in later and time.time() < end:
            try:
                later += self.q.get(timeout=0.5)
            except queue.Empty:
                pass
        self.assertIn("changed elsewhere", later, "the pusher's full update brings the other thread's change")


class PageFilesCommit(unittest.TestCase):
    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()

    def test_the_commit_read_from_files_is_the_one_git_names(self):
        repo = pathlib.Path(tempfile.mkdtemp(prefix="board-headfiles-"))
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "one")
        saved = pagefiles.REPO
        try:
            pagefiles.REPO = repo
            self.assertEqual(pagefiles.head_from_files(), self.git(repo, "rev-parse", "HEAD"))     # a loose ref
            self.git(repo, "pack-refs", "--all")
            self.assertEqual(pagefiles.head_from_files(), self.git(repo, "rev-parse", "HEAD"))     # packed-refs
            self.git(repo, "checkout", "-q", "--detach")
            self.assertEqual(pagefiles.head_from_files(), self.git(repo, "rev-parse", "HEAD"))     # a detached HEAD
            self.git(repo, "checkout", "-q", "main")
            wt = repo.parent / (repo.name + "-wt")
            self.git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
            self.git(wt, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "two")
            pagefiles.REPO = wt
            self.assertEqual(pagefiles.head_from_files(), self.git(wt, "rev-parse", "HEAD"))       # a worktree
            pagefiles.REPO = repo.parent / "not-a-repository"
            self.assertIsNone(pagefiles.head_from_files())
        finally:
            pagefiles.REPO = saved
            pagefiles.reset()


if __name__ == "__main__":
    unittest.main()
