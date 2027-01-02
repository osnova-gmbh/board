"""Capability profiles: the board owns the catalog (board/capabilities.py), a thread runs "minimal" unless the
orchestrator or the user picks another, and every launch gets exactly its profile's MCP servers, tools and skills.
In-process checks of the real command lines, then a live board over HTTP (tests/http_board.py) for the routes.
Run:  python -I tests/test_capability_profiles.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-capabilities-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, brief, capabilities, config, engines
from board.engines import pi
assert config.DATA == TMP, "tests must never touch the real data folder"

from fixtures.continuity.stand_in import FAKE, make_python_cli
from http_board import HTTPBoard, scratch_dir

CATALOG = {"mcp_servers": {"mail": {"command": "mail-mcp", "args": ["--stdio"], "env": {"MAIL_MODE": "read"}},
                           "browser": {"command": "browser-mcp", "args": [], "env": {}},
                           "leaky": {"command": "x-mcp", "args": [], "env": {"X_API_TOKEN": "abc"}}},
           "capability_profiles": {"comms": {"mcp_servers": ["mail", "leaky"]},
                                   "web": {"mcp_servers": ["browser"], "skills": ["research"]},
                                   "code": {"disallowed_tools": ["Bash"], "allowed_tools": ["WebFetch", "SendMessage"]}}}


def settings(cfg):
    return mock.patch.object(config, "setting", lambda name, default=None: cfg.get(name, default))


def flag(argv, name):
    return argv[argv.index(name) + 1]


class Catalog(unittest.TestCase):
    def test_six_builtin_profiles_and_the_minimal_default(self):
        self.assertEqual(capabilities.PROFILE_NAMES, ("minimal", "code", "review", "ops", "web", "comms"))
        self.assertEqual(set(capabilities.BUILTIN_PROFILES), set(capabilities.PROFILE_NAMES))
        self.assertEqual(capabilities.DEFAULT_PROFILE, "minimal")
        for name in capabilities.PROFILE_NAMES:
            prof = capabilities.resolve(name, settings={})
            self.assertEqual(prof["mcp_servers"], ["board"], name)
            self.assertTrue(prof["strict_mcp"], name)
            self.assertEqual(prof["disallowed_tools"][:2], ["SendMessage", "ListAgents"], name)

    def test_profile_names_are_checked(self):
        self.assertEqual(capabilities.normalize_profile(" Web "), "web")
        self.assertEqual(capabilities.normalize_profile(None), "minimal")
        for bad in ("admin", 3, ["web"]):
            with self.assertRaises(ValueError):
                capabilities.normalize_profile(bad)

    def test_profile_of_a_thread(self):
        self.assertEqual(capabilities.profile_of({}), "minimal")
        self.assertEqual(capabilities.profile_of({"kind": "review"}), "review")
        self.assertEqual(capabilities.profile_of({"capability_profile": "ops"}), "ops")
        self.assertEqual(capabilities.profile_of({"capability_profile": "bogus"}), "minimal")    # never wider

    def test_disallowed_tools_per_profile(self):
        no = {n: set(capabilities.disallowed_tools_for(n, settings={})) for n in capabilities.PROFILE_NAMES}
        self.assertTrue({"WebFetch", "WebSearch"} <= no["minimal"])
        self.assertFalse({"Edit", "Write", "Bash"} & no["minimal"])            # ordinary work stays possible
        self.assertTrue({"Edit", "MultiEdit", "Write", "NotebookEdit", "WebFetch", "WebSearch"} <= no["review"])
        self.assertFalse({"WebFetch", "WebSearch"} & no["web"])
        self.assertTrue({"Edit", "Write"} <= no["comms"])

    def test_settings_extend_but_never_lift_the_always_blocked_tools(self):
        no = capabilities.disallowed_tools_for("code", settings=CATALOG)
        self.assertIn("Bash", no)
        self.assertNotIn("WebFetch", no)                                       # lifted by allowed_tools
        self.assertIn("SendMessage", no)                                       # never lifted

    def test_mcp_allowlist_and_refused_credentials(self):
        base = {"board": {"command": "bridge"}}
        self.assertEqual(capabilities.mcp_servers_for("minimal", base, settings=CATALOG), base)
        comms = capabilities.mcp_servers_for("comms", base, settings=CATALOG)
        self.assertEqual(sorted(comms), ["board", "mail"])                     # "leaky" holds a raw token: refused
        self.assertEqual(comms["mail"]["args"], ["--stdio"])
        self.assertEqual(sorted(capabilities.mcp_servers_for("web", base, settings=CATALOG)), ["board", "browser"])
        view = capabilities.catalog_view(settings=CATALOG)
        self.assertEqual(view["default"], "minimal")
        self.assertFalse(view["mcp_servers"]["leaky"]["ok"])
        self.assertNotIn("command", json.dumps(view["mcp_servers"]))          # names only, never definitions

    def test_catalog_screen_refuses_credentials_however_they_are_named_or_passed(self):
        for bad in ({"env": {"OPENAI_KEY": "x"}}, {"env": {"GH_PAT": "x"}}, {"env": {"MODE": "sk-live-" + "a" * 20}},
                    {"args": ["--api-key", "x"]}, {"args": ["--token=abc"]}, {"args": ["ghp_" + "b" * 20]}):
            with self.subTest(bad=bad):
                self.assertNotEqual(capabilities.server_problem({"command": "x-mcp", **bad}), "")
        for good in ({"env": {"PATH": "/usr/bin", "MAIL_MODE": "read", "KEYBOARD_LAYOUT": "us"}},
                     {"args": ["--stdio", "--port", "8080", "--keep-alive"]}):
            with self.subTest(good=good):
                self.assertEqual(capabilities.server_problem({"command": "x-mcp", **good}), "")

    def test_skills(self):
        refs = [{"name": "research", "path": "/s/research"}, {"name": "other", "path": "/s/other"}]
        self.assertEqual(capabilities.skills_allowed("minimal", refs, settings={}), refs)   # linked in the message
        self.assertEqual(capabilities.skills_allowed("review", refs, settings={}), [])
        self.assertTrue(capabilities.loads_no_skills("minimal", settings={}))
        self.assertFalse(capabilities.loads_no_skills("web", settings=CATALOG))

    def test_the_brief_takes_the_field(self):
        base = {"title": "t", "first_message": "m", "engine": "claude", "size": "small", "cloud": False}
        self.assertEqual(brief.check({**base, "capability_profile": "web"}), "")
        self.assertIn("capability_profile", brief.check({**base, "capability_profile": "root"}))


class Launch(unittest.TestCase):
    def thread(self, **kw):
        return {"id": "T1", "cwd": str(TMP), "size": "small", "engine": "claude", **kw}

    def test_claude_gets_strict_mcp_and_only_its_profiles_servers(self):
        with settings(CATALOG):
            args = agents.claude_args("T1", self.thread(capability_profile="comms"), "x", "r1", resume=False)
        self.assertIn("--strict-mcp-config", args)
        servers = json.loads(flag(args, "--mcp-config"))["mcpServers"]
        self.assertEqual(sorted(servers), ["board", "mail"])
        no = flag(args, "--disallowedTools").split(",")
        self.assertTrue({"Edit", "Write", "WebFetch", "SendMessage", "ListAgents"} <= set(no))
        self.assertEqual(len(no), len(set(no)))

    def test_minimal_by_default_blocks_web_and_ambient_servers(self):
        with settings(CATALOG):
            args = agents.claude_args("T1", self.thread(), "x", "r1", resume=False)
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(list(json.loads(flag(args, "--mcp-config"))["mcpServers"]), ["board"])
        no = flag(args, "--disallowedTools").split(",")
        self.assertTrue({"WebFetch", "WebSearch"} <= set(no))
        self.assertNotIn("Edit", no)

    def test_review_blocks_edits_and_web_and_web_allows_web(self):
        with settings({}):
            review = flag(agents.claude_args("T1", self.thread(capability_profile="review"), "x", "r1", resume=False),
                          "--disallowedTools").split(",")
            web = flag(agents.claude_args("T1", self.thread(capability_profile="web"), "x", "r1", resume=False),
                       "--disallowedTools").split(",")
        self.assertTrue({"Edit", "MultiEdit", "Write", "NotebookEdit", "WebFetch", "WebSearch"} <= set(review))
        self.assertFalse({"WebFetch", "WebSearch"} & set(web))

    def test_review_runs_claude_in_plan_mode_it_cannot_leave_so_bash_cannot_write(self):
        with settings({}):
            review = agents.claude_args("T1", self.thread(capability_profile="review"), "x", "r1", resume=False)
            code = agents.claude_args("T1", self.thread(capability_profile="code"), "x", "r1", resume=False)
        self.assertEqual(flag(review, "--permission-mode"), "plan")
        self.assertIn("ExitPlanMode", flag(review, "--disallowedTools").split(","))
        self.assertNotEqual(flag(code, "--permission-mode"), "plan")
        self.assertNotIn("ExitPlanMode", flag(code, "--disallowedTools").split(","))

    def test_the_orchestrators_launch_and_old_callers_stay_as_they_were(self):
        with settings(CATALOG):
            args = agents.claude_args("ORCH", {"id": "ORCH", "cwd": str(TMP)}, "x", "r1", resume=False)
            self.assertEqual(list(json.loads(agents.mcp_config("T1", "r1"))["mcpServers"]), ["board"])
        self.assertNotIn("--strict-mcp-config", args)
        self.assertEqual(flag(args, "--disallowedTools"), "SendMessage,ListAgents")

    def pi_args(self, t):
        with mock.patch.object(config, "pi_command", return_value=["node", "cli.js"]):
            return pi.args("T1", t, "r1")

    def test_pi_loads_no_skills_and_review_only_reads(self):
        base = {"cwd": str(TMP), "pi_sid": "11111111-2222-3333-4444-555555555555", "effort": "high", "mode": "default"}
        with settings(CATALOG):
            minimal = self.pi_args(base)
            review = self.pi_args({**base, "capability_profile": "review"})
            web = self.pi_args({**base, "capability_profile": "web"})
        self.assertIn("--no-skills", minimal)
        self.assertNotIn("--tools", minimal)
        self.assertEqual(flag(review, "--tools"), "read,grep,find,ls")
        self.assertIn("--no-skills", review)
        self.assertNotIn("--no-skills", web)                  # its profile names a skill

    def test_codex_review_runs_in_the_read_only_sandbox(self):
        codex = engines.get("codex")
        with settings({}), mock.patch.object(agents, "find_codex", return_value="codex"):
            ro = codex.exec_args({"cwd": str(TMP), "capability_profile": "review"}, "", "-")
            rw = codex.exec_args({"cwd": str(TMP)}, "", "-")
        self.assertEqual(flag(ro, "-s"), "read-only")
        self.assertEqual(flag(rw, "-s"), "workspace-write")


NEW = "/api/threads/new"
PROFILE = "/api/threads/profile"


class ProfileRoutes(HTTPBoard):
    def prepare_environment(self, env):
        (self.data / "settings.json").write_text(json.dumps(CATALOG), encoding="utf-8")
        env.update(BOARD_CLAUDE=make_python_cli(self.data / "bin", FAKE, name="claude"),   # never started: the
                   BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0")                             # threads wait for T6

    def prepare_seed(self, seed):
        seed["threads"]["T6"]["run"] = "running"

    def brief(self, work, **kw):
        return {"title": "Check the parser", "goal": "Check the parser", "first_message": "Check the parser.",
                "cwd": str(work), "cloud": False, "engine": "claude", "size": "small",
                "start_when": [{"thread": "T6"}], **kw}

    def test_new_threads_default_to_minimal_and_keep_a_picked_profile(self):
        orch = self.caller("ORCH")
        work = self.enterContext(scratch_dir("profile-work-"))
        plain = self.post_as(orch, NEW, self.brief(work))["thread"]
        picked = self.post_as(orch, NEW, self.brief(work, capability_profile="web"))
        self.assertEqual(picked["capability_profile"], "web")
        self.post_as(orch, NEW, self.brief(work, capability_profile="root"), expected=400)
        worker = self.caller("T5")                           # a work thread's agent can't widen what a thread gets
        self.post_as(worker, NEW, self.brief(work, capability_profile="ops"), expected=403)
        saved = self.snapshot()["threads"]
        self.assertEqual(saved[plain]["capability_profile"], "minimal")
        self.assertEqual(saved[picked["thread"]]["capability_profile"], "web")

    def test_catalog_route(self):
        view = json.loads(self.request("/api/capabilities")[1])
        self.assertEqual(view["default"], "minimal")
        self.assertEqual(view["names"], list(capabilities.PROFILE_NAMES))
        self.assertEqual(view["profiles"]["comms"]["mcp_servers"], ["board", "mail", "leaky"])
        agent = json.loads(self.post_as(self.caller("T5"), "/api/capabilities", None, method="GET"))
        self.assertEqual(agent["default"], "minimal")

    def test_profile_route_checks_persists_and_refuses_running_threads(self):
        orch = self.caller("ORCH")
        self.post_as(orch, PROFILE, {"thread": "T5", "capability_profile": "admin"}, expected=400)
        self.post_as(orch, PROFILE, {"thread": "T6", "capability_profile": "code"}, expected=409)
        self.post_as(self.caller("T6"), PROFILE, {"thread": "T5", "capability_profile": "web"}, expected=403)
        self.assertEqual(self.post_as(orch, PROFILE, {"thread": "T5", "capability_profile": "code"}),
                         {"ok": True, "thread": "T5", "capability_profile": "code"})
        body = {"thread": "T5", "capability_profile": "ops"}                       # a verified relay, in its own name
        header = self.evaluate('from board import relay; print(json.dumps(relay.sign(relay.driver_key(sys.argv[2]),'
                               'sys.argv[2], "POST", sys.argv[3], sys.argv[4].encode())))', "test-relay", PROFILE, json.dumps(body))
        self.post_as(self.caller(), PROFILE, body, extra_headers={"X-Board-Relay": header})
        self.request(PROFILE, {"thread": "T5", "capability_profile": "Review"})     # the page
        saved = self.snapshot()["threads"]                   # read back from the database in a fresh process
        self.assertEqual(saved["T5"]["capability_profile"], "review")
        self.assertNotIn("capability_profile", saved["T6"])
        logged = [d for d in self.decisions() if d.get("decision") == "capability-profile"]
        self.assertEqual([d["source"] for d in logged], ["orchestrator", "supervisor:test-relay", "user"])


if __name__ == "__main__":
    unittest.main()
