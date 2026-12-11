"""Live updates are small: the page gets the whole state once, then only what changed.

11 Dec: every save wrote state.json with indent while holding the lock and sent the whole 8.7 MB state to every open
tab, every 0.3-2 s while the orchestrator ran; a trivial GET waited up to 1.1 s and the page parsed and redrew it all.
Now a save serializes only the entries that changed, writes state.json (exactly json.dumps(state)) after the lock,
and pushes only the changes; a finished message's running log (`live`) stays in state.json but is never sent.
The page applies each push with its own applyPush (taken from static/board.js and run in node).
Run:  python -I tests\\test_small_pushes.py
"""
import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-push-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, store
from test_index_ui import NODE, func
assert config.DATA == TMP, "tests must never touch the real data folder"


def msg(i, tid="T1", **kw):
    m = {"id": f"m{i}", "thread": tid, "text": f"question {i}", "at": f"2026-12-11T10:00:{i:02d}Z", "state": "answered",
         "answer": "a long answer " * 20, "summary": f"summary {i}", "live": "· running: git status\n" * 50}
    m.update(kw)
    return m


def fresh_state():
    return {"threads": {"T1": {"id": "T1", "title": "one", "status": "need", "options": [{"label": "go"}]},
                        "T2": {"id": "T2", "title": "two", "status": "working", "run": "running"}},
            "messages": [msg(1), msg(2), msg(3, "T2", state="running", summary=None, answer=None, live="· thinking…")],
            "permissions": [{"id": "p1", "thread": "T1", "state": "answered"}],
            "orchEvents": {"pending": [], "sent": [1.5]}}


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update(fresh_state())
        store._mirror = store._Mirror()
        store._written = 0
        self.q = __import__("queue").Queue()
        store.listeners[:] = [self.q]
        self.pushes = [store.full_push()]            # what a page that connects now gets first

    def save(self):
        store.save_and_push()
        self.pushes.append(self.q.get_nowait())
        return self.pushes[-1]

    def tearDown(self):
        store.listeners[:] = []


class FileAndPushes(Base):
    def test_file_is_exactly_the_state_as_json(self):
        self.save()
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), json.dumps(store.state))
        st = store.state
        st["messages"][0]["summary"] = "changed"
        st["messages"].append(msg(4))
        st["threads"]["T1"]["options"].append({"label": "stop"})      # nested, changed in place
        del st["threads"]["T2"]
        st["permissions"].insert(0, {"id": "p0", "thread": "T1"})
        st["policySignature"] = "abc"
        self.save()
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), json.dumps(store.state))
        self.assertEqual(json.loads(config.STATE_FILE.read_text(encoding="utf-8")), store.state)

    def test_a_save_with_nothing_new_pushes_nothing(self):
        self.save()
        self.assertEqual(self.save(), "{}")

    def test_only_the_changed_message_is_pushed(self):
        self.save()
        store.state["messages"][1]["summary"] = "a new summary"
        d = json.loads(self.save())
        self.assertEqual(list(d), ["lists"])
        self.assertEqual([m["id"] for m in d["lists"]["messages"]["set"]], ["m2"])
        self.assertNotIn("ids", d["lists"]["messages"])        # nothing went away or moved

    def test_a_new_message_is_appended_without_the_order(self):
        self.save()
        store.state["messages"].append(msg(9))
        d = json.loads(self.save())
        self.assertEqual([m["id"] for m in d["lists"]["messages"]["set"]], ["m9"])
        self.assertNotIn("ids", d["lists"]["messages"])

    def test_a_finished_message_is_sent_without_its_live_log(self):
        page = store.page_state()
        by = {m["id"]: m for m in page["messages"]}
        self.assertNotIn("live", by["m1"])                        # answered and summarized
        self.assertEqual(by["m3"]["live"], "· thinking…")         # running
        self.assertIn("live", store.state["messages"][0])          # state.json keeps it
        for m, keep in [(msg(5, summary=None), True),                       # its answer waits for a summary (sumWait)
                        (msg(6, summary=None, summaryError="TimeoutExpired"), False),
                        (msg(7, state="stopped", summary=None), False),
                        (msg(8, state="failed", summary=None), False)]:
            self.assertEqual("live" in store.page_item("messages", m), keep, m)

    def test_the_live_log_of_a_finished_message_changing_pushes_nothing(self):
        self.save()
        store.state["messages"][0]["live"] += "· more"
        self.assertEqual(self.save(), "{}")

    def test_an_older_save_never_overwrites_a_newer_file(self):
        # two saves at once: the later one reaches the file first, the earlier one then writes nothing
        store._write(3, '{"newer": 1}')
        store._write(2, '{"older": 1}')
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), '{"newer": 1}')
        store._write(4, '{"newest": 1}')
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), '{"newest": 1}')

    def test_a_list_without_ids_is_sent_whole(self):
        store.state["permissions"].append({"id": "p1", "thread": "T1"})       # a duplicate id
        self.save()
        store.state["permissions"][0]["state"] = "expired"
        d = json.loads(self.save())
        self.assertEqual(d["whole"]["permissions"], store.page_state()["permissions"])
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), json.dumps(store.state))


@unittest.skipUnless(NODE, "node is not installed")
class PageApplies(Base):
    def page(self, pushes):
        """S on a page that got these pushes, in order, through board.js's own applyPush."""
        body = "\n".join(["let S={threads:{},messages:[],permissions:[]};", func("applyPush"),
                          "const out=[];", *[f"out.push(applyPush({p}));" for p in pushes],
                          "console.log(JSON.stringify({S, out}));"])
        r = subprocess.run([NODE, "-"], input=body, capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode:
            raise AssertionError(r.stderr)
        return json.loads(r.stdout)

    def test_the_page_ends_with_the_same_board_after_every_kind_of_change(self):
        st = store.state
        steps = [
            lambda: None,
            lambda: st["messages"].append(msg(4)),
            lambda: st["messages"][0].update(summary="changed", options=[{"label": "a"}]),
            lambda: st["messages"][3].update(state="deleted"),
            lambda: st["messages"][2].update(state="answered", answer="done", live="· done"),   # waits for its summary
            lambda: st["messages"][2].update(summary="short"),                                   # now its live goes
            lambda: st.update(messages=[m for m in st["messages"] if m["thread"] != "T2"]),     # a thread deleted
            lambda: st["threads"].pop("T2"),
            lambda: st["threads"].update(T3={"id": "T3", "title": "three", "status": "need"}),
            lambda: st["threads"]["T1"]["options"].append({"label": "stop"}),
            lambda: st["permissions"].insert(0, {"id": "p0", "thread": "T3", "state": "waiting"}),
            lambda: st["orchEvents"]["sent"].append(2.5),
            lambda: st.update(policySignature="x"),
            lambda: st.pop("policySignature"),
            lambda: st["messages"].reverse(),
            lambda: st["permissions"].append({"id": "p0", "thread": "T3"}),       # duplicate id: sent whole
            lambda: st["permissions"].pop(),                                       # and by id again
        ]
        expected = []
        for step in steps:
            step()
            self.save()
            expected.append(copy.deepcopy(store.page_state()))
        for n in range(1, len(self.pushes)):     # after every push, the page has exactly what the server has
            got = self.page(self.pushes[:n + 1])
            self.assertEqual(got["S"], expected[n - 1], f"after step {n - 1}")

    def test_a_page_that_connects_between_saves_catches_up(self):
        self.save()
        store.state["messages"].append(msg(4))               # changed, not saved yet
        with store.lock:
            first = store.full_push()                          # a new page connects now
        store.state["messages"][0]["summary"] = "later"
        self.save()
        self.assertEqual(self.page([first, self.pushes[-1]])["S"], store.page_state())


if __name__ == "__main__":
    unittest.main()
