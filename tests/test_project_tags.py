"""Project tags of threads (board/tags.py): normalization, the routes over real HTTP, board.db and the lazy page.

Run:  python -I -m pytest tests/test_project_tags.py"""
import http.client
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-tags-"))
os.environ.setdefault("BOARD_DATA", str(TMP))
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))

from board import payload, tags
from test_relay_live import RelayBoard

VIA = "claude-desktop"


class Normalize(unittest.TestCase):
    def test_trim_lowercase_dedupe_keep_order(self):
        self.assertEqual(tags.normalize_tags([" Alpha ", "beta", "ALPHA", "v1.2", "a:b/c_d-e"]),
                         ["alpha", "beta", "v1.2", "a:b/c_d-e"])

    def test_a_comma_separated_string_is_the_pages_form(self):
        self.assertEqual(tags.normalize_tags(" Web, api ,web"), ["web", "api"])
        self.assertEqual(tags.normalize_tags("a,, b,"), ["a", "b"])
        self.assertEqual(tags.normalize_tags(""), [])
        self.assertEqual(tags.normalize_tags(None), [])

    def test_bad_tags_are_refused_by_name(self):
        for bad in (["has space"], ["-lead"], ["x" * 41], ["UPPER!"], [""], [3], {"a": 1}):
            with self.assertRaises(ValueError, msg=bad):
                tags.normalize_tags(bad)
        self.assertEqual(tags.normalize_tags(["x" * 40]), ["x" * 40])

    def test_at_most_sixteen(self):
        self.assertEqual(len(tags.normalize_tags([f"t{i}" for i in range(16)])), 16)
        with self.assertRaises(ValueError):
            tags.normalize_tags([f"t{i}" for i in range(17)])

    def test_count_and_match(self):
        threads = {"T1": {"tags": ["b", "a"]}, "T2": {"tags": ["b"]}, "T3": {}, "T4": {"tags": "junk"}, "T5": {"tags": ["c", "BAD!"]}}
        self.assertEqual(tags.list_tags(threads), [{"tag": "b", "count": 2}, {"tag": "a", "count": 1}, {"tag": "c", "count": 1}])
        self.assertEqual(tags.thread_tags(threads["T5"]), ["c"])
        self.assertTrue(tags.matches_tag(threads["T1"], " A "))
        self.assertFalse(tags.matches_tag(threads["T3"], "a"))


class TagsHTTP(RelayBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        seed["threads"]["T5"].update(whereShort="alpha-repo", tags=["web"])
        seed["threads"]["T6"].update(whereShort="beta-repo", tags=["web", "api"], status="waiting")
        seed["threads"]["T6"].pop("hold", None)

    def sign(self, path, body):
        return self.evaluate("from board import relay; print(json.dumps(relay.sign(relay.driver_key(sys.argv[2]), "
                             "sys.argv[2],'POST',sys.argv[3],sys.argv[4].encode())))", VIA, path, json.dumps(body))

    def relayed(self, path, body, expected=200):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            client.request("POST", path, json.dumps(body), {"Origin": self.origin, "Content-Type": "application/json",
                                                            "X-Board-Relay": self.sign(path, body)})
            response = client.getresponse()
            out = json.loads(response.read())
            self.assertEqual(response.status, expected, out)
            return out
        finally:
            client.close()

    def page(self, path, body=None, expected=200):
        _, raw = self.request(path, body, expected=expected)
        return json.loads(raw)

    def stored(self, tid="T5"):
        return self.snapshot()["threads"][tid].get("tags")

    def test_the_page_sets_adds_and_removes_and_the_database_keeps_it(self):
        out = self.page("/api/threads/tags", {"thread": "T5", "tags": [" Proj-X ", "proj-x", "batch:1"]})
        self.assertEqual(out, {"ok": True, "thread": "T5", "tags": ["proj-x", "batch:1"]})
        out = self.page("/api/threads/tags", {"thread": "T5", "action": "add", "tags": ["web", "proj-x"]})
        self.assertEqual(out["tags"], ["proj-x", "batch:1", "web"])
        out = self.page("/api/threads/T5/tags", {"action": "remove", "tags": ["batch:1", "nope"]})
        self.assertEqual(out["tags"], ["proj-x", "web"])
        self.command(op="flush")
        self.assertEqual(self.stored(), ["proj-x", "web"])
        self.assertTrue(any(e["decision"] == "tags-changed" and e["thread"] == "T5" for e in self.decisions()))
        self.assertEqual(self.page("/api/threads/tags", {"thread": "T5", "tags": []})["tags"], [])

    def test_bad_requests_are_400(self):
        for body in ({"thread": "T5", "tags": ["no good"]}, {"thread": "T5", "tags": [""]},
                     {"thread": "T5", "tags": ["a"], "action": "swap"}, {"thread": "T99", "tags": ["a"]},
                     {"thread": "ORCH", "tags": ["a"]}, {"thread": "T5", "tags": [f"t{i}" for i in range(17)]}):
            self.page("/api/threads/tags", body, expected=400)
        self.assertEqual(self.stored(), ["web"])

    def test_orchestrator_and_relay_may_tag_a_work_threads_agent_may_not(self):
        orch = self.caller("ORCH")
        out = self.post_as(orch, "/api/threads/tags", {"thread": "T5", "tags": ["from-orch"], "action": "add"})
        self.assertEqual(out["tags"], ["web", "from-orch"])
        out = self.relayed("/api/threads/tags", {"thread": "T5", "tags": ["web"], "action": "remove"})
        self.assertEqual(out["tags"], ["from-orch"])
        work = self.caller("T6")
        self.post_as(work, "/api/threads/tags", {"thread": "T5", "tags": ["evil"]}, expected=403)
        self.assertNotIn("evil", [row["tag"] for row in self.page("/api/tags")["tags"]])
        self.assertEqual(self.stored(), ["from-orch"])

    def test_list_and_filter(self):
        self.assertEqual(self.page("/api/tags"), {"tags": [{"tag": "web", "count": 2}, {"tag": "api", "count": 1}]})
        waiting = self.page("/api/threads?tab=all&tag=api")["threads"]
        self.assertEqual(sorted(waiting), ["T6"])
        self.assertEqual(sorted(self.page("/api/threads?tab=all&tag=WEB")["threads"]), ["T5", "T6"])
        self.assertEqual(sorted(self.page("/api/threads?tab=all&repo=alpha-repo")["threads"]), ["T5"])
        self.assertEqual(self.page("/api/threads?tab=all&tag=api&repo=alpha-repo")["threads"], {})

    def test_new_thread_takes_tags_as_a_list_or_the_forms_string(self):
        body = {"title": "tagged", "first_message": "tagged work FAKE-SLOW 30", "cwd": str(self.data), "cloud": False,
                "engine": "claude", "size": "small"}
        out = self.page("/api/threads/new", {**body, "tags": "Launch, q1 ,launch"})
        self.assertEqual(out["tags"], ["launch", "q1"])
        self.assertEqual(self.page("/api/threads/new", {**body, "tags": ["q1"]})["tags"], ["q1"])
        untagged = self.page("/api/threads/new", body)
        self.assertNotIn("tags", untagged)
        self.page("/api/threads/new", {**body, "tags": ["bad tag"]}, expected=400)
        got = {row["tag"]: row["count"] for row in self.page("/api/tags")["tags"]}
        self.assertEqual((got["launch"], got["q1"]), (1, 2))

    def test_an_agents_brief_takes_tags(self):
        orch = self.caller("ORCH")
        brief = {"title": "tagged brief", "first_message": "work FAKE-SLOW 30", "engine": "claude", "size": "small",
                 "cloud": False, "tags": ["Brief-Tag"]}
        self.assertEqual(self.post_as(orch, "/api/threads/new", brief)["tags"], ["brief-tag"])
        self.post_as(orch, "/api/threads/new", {**brief, "tags": "not-a-list"}, expected=400)


class LazyPage(unittest.TestCase):
    def test_a_waiting_stub_keeps_its_tags(self):
        state = {"threads": {"T1": {"id": "T1", "title": "t", "status": "need", "driver": "board", "tags": ["x", "y"],
                                    "whereShort": "repo", "goal": "long goal"},
                             "T2": {"id": "T2", "title": "w", "status": "waiting", "tab": "waiting", "driver": "board",
                                    "tags": ["x"], "goal": "a goal"}},
                 "messages": [], "permissions": [], "alwaysAllowed": {"tools": []}}
        page = payload.page_state(state, lazy=True)
        self.assertEqual(page["threads"]["T1"]["tags"], ["x", "y"])
        self.assertIn("tags", payload._WAITING_STUB_KEYS)
        stub = payload._waiting_stub(state["threads"]["T2"])
        self.assertEqual((stub["tags"], stub["lazyStub"]), (["x"], True))
        self.assertNotIn("goal", stub)


if __name__ == "__main__":
    unittest.main()
