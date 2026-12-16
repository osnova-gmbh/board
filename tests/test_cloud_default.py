"""New threads run in the cloud by default (board-settings.json "default_where"), unless the work needs this PC: an
engine other than Claude, a folder that is no git repository with a GitHub remote, or the board's own folder or data.
The request's own "cloud" wins. No model and no cloud are called. Run:  python -I tests\\test_cloud_default.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-default-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import cloud, config, runs, store, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"
config.DATA.mkdir(parents=True, exist_ok=True)

REPO = TMP / "repo"                  # a folder the fake git calls a clone of a GitHub repository
REPO.mkdir()
PLAIN = TMP / "plain"                # a folder with no GitHub remote
PLAIN.mkdir()


def fake_git(cwd, *args):
    return "git@github.com:example-org/app.git" if pathlib.Path(cwd) == REPO and args[:2] == ("remote", "get-url") else ""


class FakeRequest(web.H):
    def _browser(self):
        return True

    def __init__(self, path, body, signed=False, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile, self.who = path, io.BytesIO(raw), agent
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if signed:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _agent(self):
        return self.who

    def _json(self, code, obj):
        self.out = (code, obj)

    def _refuse(self, code, why):
        self.out = (code, {"error": why})


def new(body, engine="claude", setting=None, **kw):
    """POST /api/threads/new as the orchestrator (or as kw says); the thread it made, and the answer."""
    settings = {} if setting is None else {"default_where": setting}
    r = FakeRequest("/api/threads/new", {"first_message": "build it", "size": "small", **body},
                    **({"agent": "ORCH"} | kw))
    with mock.patch.object(runs, "start_run"), mock.patch.object(cloud, "_git", fake_git), \
            mock.patch.object(web.agents, "pick_engine", return_value=(engine, "", "")), \
            mock.patch.object(config, "setting", lambda name, default=None: settings.get(name, default)), \
            mock.patch.object(store, "save_and_push"):
        r.do_POST()
    code, out = r.out
    assert code == 200, out
    return store.state["threads"][out["thread"]], out


class TheDefault(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []

    def test_a_thread_whose_request_says_nothing_goes_to_the_cloud(self):
        t, out = new({"cwd": str(REPO)})
        self.assertTrue(t.get("cloud"))
        self.assertNotIn("localWhy", t)
        self.assertEqual(out["where"], "cloud")
        self.assertNotIn("local_why", out)

    def test_also_without_the_setting_and_with_it_set_to_cloud(self):
        for setting in (None, "cloud", "CLOUD", ""):
            t, _ = new({"cwd": str(REPO)}, setting=setting)
            self.assertTrue(t.get("cloud"), setting)

    def test_the_setting_local_keeps_it_here_and_says_so(self):
        t, out = new({"cwd": str(REPO)}, setting="local")
        self.assertNotIn("cloud", t)
        self.assertIn("default_where", t["localWhy"])
        self.assertEqual((out["where"], out["local_why"]), ("this PC", t["localWhy"]))

    def test_the_cloud_model_follows_the_size_as_on_this_pc(self):
        for size, want in (("small", "claude-sonnet-5-5"), ("medium", "claude-sonnet-5-5"),
                           ("large", "claude-opus-5-5"), ("hierarchical", "claude-opus-5-5")):
            t, _ = new({"cwd": str(REPO), "size": size})
            self.assertEqual(cloud.model(t), want, size)

    def test_a_named_model_wins_over_the_size(self):
        t, _ = new({"cwd": str(REPO), "size": "small", "cloud_model": "opus"})
        self.assertEqual(cloud.model(t), "claude-opus-5-5")
        store.state["threads"].clear()
        t, _ = new({"cwd": str(REPO), "size": "large", "cloud": True})
        self.assertEqual(cloud.model(t), "claude-opus-5-5")

    def test_the_user_form_and_another_agent_get_the_default_too(self):
        t, _ = new({"cwd": str(REPO), "via": "typed"}, signed=True, agent="")
        self.assertTrue(t.get("cloud"))
        t, _ = new({"cwd": str(REPO)}, agent="T07")
        self.assertTrue(t.get("cloud"))


class WorkThatNeedsThisPC(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []

    def test_a_folder_with_no_github_remote_stays_here(self):
        t, out = new({"cwd": str(PLAIN)})
        self.assertNotIn("cloud", t)
        self.assertIn("no git repository with a GitHub remote", t["localWhy"])
        self.assertEqual(out["where"], "this PC")
        self.assertEqual(out["local_why"], t["localWhy"])

    def test_the_boards_own_folder_and_its_data_stay_here(self):
        with mock.patch.object(cloud, "_git", return_value="https://github.com/example-org/board"):
            self.assertIn("board's live folder", cloud.needs_this_pc(str(config.HERE), "claude"))
            self.assertIn("board's live folder", cloud.needs_this_pc(str(config.HERE / "board"), "claude"))
            self.assertIn("board's data", cloud.needs_this_pc(str(config.DATA), "claude"))
            # a clone elsewhere of the same repository is no live folder
            self.assertEqual(cloud.needs_this_pc(str(REPO), "claude"), "")
            # a folder whose name only starts like the board's is not inside it
            self.assertEqual(cloud.needs_this_pc(str(config.HERE) + "-wt", "claude"), "")

    def test_another_engine_stays_here(self):
        t, out = new({"cwd": str(REPO)}, engine="pi")
        self.assertNotIn("cloud", t)
        self.assertIn("pi", t["localWhy"])
        self.assertEqual(out["where"], "this PC")

    def test_codex_defaults_to_subscription_cloud_without_changing_its_engine(self):
        from board.engines import codex_cloud
        with mock.patch.object(codex_cloud, "missing", return_value=""):
            t, out = new({"cwd": str(REPO)}, engine="codex")
        self.assertTrue(t["cloud"])
        self.assertEqual((t["engine"], t["cloudProvider"], out["where"]), ("codex", "codex", "cloud"))

    def test_codex_with_a_declared_pc_dependency_stays_local(self):
        t, out = new({"cwd": str(REPO), "local_why": "needs the Windows desktop"}, engine="codex")
        self.assertFalse(t.get("cloud"))
        self.assertEqual((t["localWhy"], out["where"]), ("needs the Windows desktop", "this PC"))

    def test_antigravity_defaults_to_its_subscription_cloud(self):
        from board.engines import antigravity_cloud
        with mock.patch.object(antigravity_cloud, "missing", return_value=""):
            t, out = new({"cwd": str(REPO)}, engine="antigravity")
        self.assertTrue(t["cloud"])
        self.assertEqual((t["cloudProvider"], out["where"]), ("antigravity", "cloud"))

    def test_antigravity_without_a_supported_native_client_stays_local_with_the_reason(self):
        from board.engines import antigravity_cloud
        with mock.patch.object(antigravity_cloud, "missing", return_value="install the native cloud client"):
            t, out = new({"cwd": str(REPO)}, engine="antigravity")
        self.assertFalse(t.get("cloud"))
        self.assertIn("install the native cloud client", t["localWhy"])
        self.assertEqual(out["where"], "this PC")


class TheRequestWins(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []

    def test_cloud_false_stays_here_with_the_callers_reason(self):
        t, out = new({"cwd": str(REPO), "cloud": False, "local_why": "it drives the scanner on this PC"})
        self.assertNotIn("cloud", t)
        self.assertEqual(t["localWhy"], "it drives the scanner on this PC")
        self.assertEqual(out["local_why"], "it drives the scanner on this PC")

    def test_cloud_false_without_a_reason_says_the_request_asked(self):
        t, _ = new({"cwd": str(REPO), "cloud": False})
        self.assertEqual(t["localWhy"], "the request asked for this PC")

    def test_cloud_true_goes_to_the_cloud_even_with_the_setting_local(self):
        t, out = new({"cwd": str(REPO), "cloud": True, "cloud_model": "haiku"}, setting="local")
        self.assertTrue(t["cloud"])
        self.assertEqual(cloud.model(t), "claude-haiku-5-5")
        self.assertEqual(out["where"], "cloud")

    def test_moving_a_local_thread_to_the_cloud_forgets_why_it_was_here(self):
        t, _ = new({"cwd": str(PLAIN)})
        self.assertIn("localWhy", t)
        with mock.patch.object(store, "log_decision"):
            self.assertEqual(cloud.set_cloud(t["id"], True, ["example-org/app"]), "")
        self.assertNotIn("localWhy", t)
        self.assertEqual(cloud.model(t), "claude-sonnet-5-5")     # small: by its size, as on this PC


class ThePlace(unittest.TestCase):
    def test_place_in_short(self):
        with mock.patch.object(cloud, "_git", fake_git), \
                mock.patch.object(config, "setting", lambda name, default=None: default):
            self.assertEqual(cloud.place(None, str(REPO), "claude"), (True, ""))
            self.assertEqual(cloud.place(True, str(PLAIN), "claude"), (True, ""))
            self.assertFalse(cloud.place(None, str(PLAIN), "claude")[0])
            self.assertEqual(cloud.place(False, str(REPO), "claude", "  needs\nthe printer "), (False, "needs the printer"))


if __name__ == "__main__":
    unittest.main()
