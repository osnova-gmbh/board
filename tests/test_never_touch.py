"""The user's never-touch paths (policy.json, never_touch): one list, compiled for Claude (deny rules), the Pi / Antigravity /
Codex file check (pi_gate.py), a Codex thread's sandbox and the command check. Every rule ships with match / not_match
example paths; the shipped example and the rules in docs/never-touch.md run here too. No model is called.
Run:  python -I tests\\test_never_touch.py
"""
import atexit
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-never-touch-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, policy, web
assert config.DATA == TMP, "tests must never touch the real data folder"

HOME = os.path.expanduser("~").replace("\\", "/")


def claude_spec(path):
    """A path in Claude's rule spelling: //root/x, and //c/x on Windows (lower case, as the board folds it)."""
    return ("//" + path[0] + path[2:]).lower() if os.name == "nt" else "//" + path.lstrip("/")
# each rule with the paths it covers and the ones it leaves alone (the style of Codex execpolicy)
RULES = [
    {"glob": "~/keys/**", "read": True, "match": ["~/keys/a.pem", "~/keys/deep/er/b.key"], "not_match": ["~/keys", "~/keys-old/a.pem", "~/other/keys/a.pem"]},
    {"glob": "**/.env", "match": ["/srv/app/.env", "/.env", "/srv/app/api/.env"], "not_match": ["/srv/app/.env.example", "/srv/app/env", "/srv/app/.env/x"]},
    {"glob": "/data/prod/*.db", "match": ["/data/prod/a.db"], "not_match": ["/data/prod/sub/a.db", "/data/prod/a.dbx", "/data/prod2/a.db"]},
    {"glob": "/srv/?/secret", "match": ["/srv/a/secret"], "not_match": ["/srv/ab/secret", "/srv/a/secrets"]},
]


def force(rules):
    policy.FORCED = {"preset": "balanced", "never_touch": rules}
    policy._cache.clear()


def tearDownModule():
    policy.FORCED = None


class TheRulesAndTheirExamples(unittest.TestCase):
    def test_every_rule_covers_its_match_paths_and_none_of_its_not_match_paths(self):
        rules, problems = policy.never_parse(RULES)
        self.assertEqual(problems, [])
        for r in rules:
            for p in r["match"]:
                self.assertTrue(policy.never_hit([r], p), f"{r['glob']} should cover {p}")
            for p in r["not_match"]:
                self.assertFalse(policy.never_hit([r], p), f"{r['glob']} should not cover {p}")

    def test_a_rule_whose_examples_do_not_hold_stays_in_force_and_is_named(self):
        rules, problems = policy.never_parse([{"glob": "/x/*.db", "match": ["/x/a/b.db"], "not_match": ["/x/c.db"]}])
        self.assertEqual(len(rules), 1)
        self.assertEqual(len(problems), 2)

    def test_a_glob_that_is_not_absolute_or_covers_everything_is_left_out(self):
        for bad in ("keys/**", "*.pem", "/**", "/**/*", "**/*", "c:/**", "C:/**", "C:\\**", "d:/**/*", "", 5, {"read": True}):
            rules, problems = policy.never_parse([bad])
            self.assertEqual((rules, len(problems)), ([], 1), bad)
        self.assertEqual(policy.never_parse("~/x")[0], [])         # not a list

    def test_reads_are_stopped_only_where_the_rule_says_so(self):
        rules, _ = policy.never_parse(RULES)
        self.assertTrue(policy.never_hit(rules, "~/keys/a.pem", reading=True))
        self.assertFalse(policy.never_hit(rules, "/srv/app/.env", reading=True))
        self.assertTrue(policy.never_hit(rules, "/srv/app/.env"))

    def test_the_shipped_example_and_the_documented_rules_hold(self):
        ex = json.loads((HERE / "policy.example.json").read_text(encoding="utf-8"))
        self.assertIn("never_touch", ex)
        self.assertEqual(policy.never_parse(ex["never_touch"])[1], [])
        for text in ((HERE / "docs" / "never-touch.md").read_text(encoding="utf-8"), (HERE / "README.md").read_text(encoding="utf-8")):
            for block in re.findall(r"```json\n(.*?)```", text, re.S):
                try:
                    listed = json.loads("{" + block + "}").get("never_touch") if '"never_touch"' in block else None
                except ValueError:
                    listed = None
                if listed:
                    rules, problems = policy.never_parse(listed)
                    self.assertEqual((len(rules), problems), (len(listed), []))
                    self.assertTrue(any(r["match"] and r["not_match"] for r in rules))


class ClaudeGetsDenyRules(unittest.TestCase):
    def test_edit_rules_and_the_settings_of_a_run_carry_the_list(self):
        force(RULES)
        deny = agents.edit_rules()["deny"]
        self.assertIn(f"Edit({claude_spec(HOME)}/keys/**)", deny)
        self.assertIn(f"Read({claude_spec(HOME)}/keys/**)", deny)
        self.assertIn("Edit(**/.env)", deny)
        self.assertNotIn("Read(**/.env)", deny)
        self.assertIn(f"Edit({claude_spec(os.path.splitdrive(os.getcwd())[0] + '/data/prod/*.db')})", deny)
        settings = json.loads(agents.claude_settings(hook=False))
        self.assertIn("Edit(**/.env)", settings["permissions"]["deny"])
        self.assertTrue(any(r.startswith("Edit(") and "live" not in r for r in settings["permissions"]["deny"]))

    def test_no_list_adds_no_rule(self):
        force([])
        self.assertEqual(agents.edit_rules()["deny"], agents.edit_rules(never=False)["deny"])


class ThePiGateBlocksAndEndsTheRun(unittest.TestCase):
    def gate(self):
        folder = agents.runtime()[0]
        sys.path.insert(0, str(folder))
        try:
            import pi_gate
        finally:
            sys.path.remove(str(folder))
        return pi_gate, json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])["rules"]

    def test_a_write_to_a_listed_path_is_blocked_with_terminate_and_a_read_where_the_rule_says(self):
        force(RULES)
        pi_gate, rules = self.gate()
        for tool, path, blocked in (("write", "/srv/app/.env", True), ("edit", "/srv/app/.env.example", False),
                                    ("write", HOME + "/keys/a.pem", True), ("read", HOME + "/keys/a.pem", True),
                                    ("read", "/srv/app/.env", False), ("write", "/data/prod/a.db", True),
                                    ("write", "/data/prod/sub/a.db", False)):
            asked = []
            bridge = mock.Mock(ask=lambda q, asked=asked: asked.append(q) or {"behavior": "deny", "message": "no"})   # (a .env is also a secret file: asked)
            with mock.patch.object(pi_gate, "load", return_value=bridge):
                out = pi_gate.gate({"tool": tool, "input": {"path": path}, "cwd": "/"}, rules)
            if blocked:
                self.assertEqual((out["block"], out.get("terminate"), asked), (True, True, []), (tool, path))
                self.assertIn("never-touch", out["reason"])
            else:
                self.assertNotEqual(out.get("terminate"), True, (tool, path))

    def test_the_gate_reads_every_glob_as_the_policy_does(self):
        force(RULES)
        pi_gate, rules = self.gate()
        parsed, _ = policy.never_parse(RULES)
        probes = [p for r in parsed for p in (*r["match"], *r["not_match"])] + ["/tmp/x", "/srv/a/secret", "/srv/app/.env"]
        for probe in probes:
            spelled = policy.never_spelled(probe)
            for reading in (False, True):
                self.assertEqual(pi_gate.never(spelled, rules["never_touch"], reading), bool(policy.never_hit(parsed, probe, reading=reading)), (probe, reading))

    def test_the_pi_extension_hands_terminate_on(self):
        self.assertIn("terminate", (HERE / "gates" / "pi_gate.ts").read_text(encoding="utf-8"))

    def test_the_list_is_not_in_the_edit_patterns_of_the_live_data(self):
        force(RULES)
        _, rules = self.gate()
        self.assertFalse(any(".env" in p for p in rules["deny_edit"]))


class CodexRunsReadOnly(unittest.TestCase):
    def test_a_folder_inside_or_holding_a_listed_path_runs_read_only(self):
        proj = TMP / "proj"
        (proj / "app").mkdir(parents=True)
        (proj / "app" / ".env").write_text("x", encoding="utf-8")
        elsewhere = TMP / "clean"
        elsewhere.mkdir()
        force([{"glob": "**/.env"}, {"glob": f"{HOME}/keys/**"}])
        ro = lambda cwd: agents.codex_read_only({"cwd": str(cwd), "mode": "auto"})
        self.assertTrue(ro(proj))                                  # holds proj/app/.env
        self.assertFalse(ro(elsewhere))
        self.assertTrue(ro(HOME))                                  # holds ~/keys
        self.assertTrue(ro(HOME + "/keys/sub"))                    # inside a listed folder
        args = agents.codex_exec_args({"cwd": str(proj), "mode": "auto"}, "m", "go")
        self.assertIn("sandbox_mode=read-only", args)
        self.assertNotIn("sandbox_mode=workspace-write", args)
        self.assertNotIn("sandbox_mode=read-only", agents.codex_exec_args({"cwd": str(elsewhere), "mode": "auto"}, "m", "go"))

    def test_no_list_changes_nothing(self):
        force([])
        self.assertFalse(agents.codex_read_only({"cwd": HOME, "mode": "auto"}))


class CommandsThatNameAListedPathAreRefused(unittest.TestCase):
    def test_refuse_for_every_way_a_command_names_one(self):
        force(RULES)
        for cmd in ("cat ~/keys/a.pem", f"rm -r {HOME}/keys", "echo x > /srv/app/.env", "cp a /srv/app/.env", "sed -i s/a/b/ ./.env",
                    "VAR=/data/prod/a.db sqlite3 $VAR", "ls /data/prod/*.db", "git add . && cat ~/keys/b.key"):
            v = policy.command_verdict(cmd, cwd="/srv/app")
            self.assertEqual((v.action, v.classes), ("refuse", ["never-touch"]), cmd)
            self.assertIn("never-touch", v.why)

    def test_other_commands_are_left_alone(self):
        force(RULES)
        for cmd in ("ls ~", "cat /srv/app/.env.example", "ls ~/keys-old", "echo done", "git status"):
            self.assertNotEqual(policy.command_verdict(cmd, cwd="/tmp").action, "refuse", cmd)

    def test_no_go_ahead_moves_it(self):
        force(RULES)
        v = policy.command_verdict("cat ~/keys/a.pem", granted={c.id: "user" for c in policy.CLASSES})
        self.assertEqual(v.action, "refuse")

    def test_a_path_made_up_at_run_time_is_not_seen(self):        # the speed bump the docs name
        force(RULES)
        self.assertNotEqual(policy.command_verdict('cat "$(echo ~/ke)ys/a.pem"', cwd="/tmp").action, "refuse")


class OnlyTheUsersBrowserChangesTheList(unittest.TestCase):
    def setUp(self):
        policy.FORCED = None
        policy._cache.clear()
        self.file = TMP / "own-policy.json"
        self.file.unlink(missing_ok=True)
        self.env = mock.patch.dict(os.environ, {"BOARD_POLICY": str(self.file)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(policy._cache.clear)

    def test_save_writes_the_list_and_load_reads_it(self):
        before = policy.signature()
        rule = {"glob": "/srv/x/**", "read": True, "match": ["/srv/x/a"], "not_match": ["/srv/y/a"]}
        self.assertEqual(policy.save({"never_touch": [rule]}), "")
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["never_touch"], [rule])
        self.assertEqual(policy.describe()["never_touch"][0]["glob"], "/srv/x/**")
        self.assertNotEqual(policy.signature(), before)
        self.assertEqual(policy.save({"preset": "strict"}), "")            # another save keeps the list
        self.assertEqual(len(policy.load()["never_touch"]), 1)
        self.assertEqual(policy.save({"never_touch": []}), "")
        self.assertEqual(policy.load()["never_touch"], [])

    def test_save_refuses_a_rule_without_examples_or_with_wrong_ones(self):
        for bad in ([{"glob": "/srv/x/**"}], [{"glob": "/srv/x/**", "match": ["/srv/x/a"]}], [{"glob": "rel/**", "match": ["a"], "not_match": ["b"]}],
                    [{"glob": "/srv/x/**", "match": ["/srv/y/a"], "not_match": ["/srv/z"]}], "/srv", [5]):
            self.assertNotEqual(policy.save({"never_touch": bad}), "", bad)
        self.assertFalse(self.file.exists())

    def test_no_agent_route_reaches_the_policy(self):
        for path in ("/api/policy", "/api/policy/never-touch"):
            self.assertNotIn(path, web.AGENT_PATHS)
        self.assertIn("/api/policy/repo-rules", web.AGENT_PATHS)           # (the one policy route an agent has: repository rules)
        edits = agents.edit_rules()["ask"]
        self.assertTrue(any(r.endswith("policy.json)") or str(self.file.name) in r for r in edits))


class LinksDoNotEscape(unittest.TestCase):
    """A link under a listed folder that points elsewhere (the reviewer's case), and a listed folder that is a link."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="nt-links-", dir=TMP))
        (self.root / "keys").mkdir()
        (self.root / "outside").mkdir()
        (self.root / "real").mkdir()
        try:
            os.symlink(self.root / "outside", self.root / "keys" / "out", target_is_directory=True)
            os.symlink(self.root / "real", self.root / "linked", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("no links on this system")
        self.keys = (self.root / "keys").as_posix()

    def test_a_path_under_the_folder_that_resolves_outside_is_still_covered(self):
        rules, _ = policy.never_parse([f"{self.keys}/**"])
        escape = f"{self.keys}/out/escape.pem"
        self.assertTrue(policy.never_hit(rules, escape))
        self.assertTrue(policy.never_hit(rules, "out/escape.pem", cwd=self.keys))
        force([f"{self.keys}/**"])
        self.assertEqual(policy.command_verdict(f"rm {escape}", cwd=str(self.root)).action, "refuse")
        pi_gate = ThePiGateBlocksAndEndsTheRun().gate()
        rules_for_gate = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])["rules"]
        out = pi_gate[0].gate({"tool": "write", "input": {"path": escape}, "cwd": "/"}, rules_for_gate)
        self.assertEqual((out["block"], out.get("terminate")), (True, True))

    def test_a_rule_for_a_folder_that_is_a_link_holds_for_both_names_and_can_be_saved(self):
        link, real = (self.root / "linked").as_posix(), (self.root / "real").as_posix()
        rules, problems = policy.never_parse([{"glob": f"{link}/**", "match": [f"{link}/a"], "not_match": [f"{self.keys}/a"]}])
        self.assertEqual(problems, [])
        self.assertTrue(policy.never_hit(rules, f"{real}/a"))
        self.assertTrue(policy.never_hit(rules, f"{link}/a"))
        force([f"{link}/**"])
        deny = agents.edit_rules()["deny"]
        for path in (link, pathlib.Path(real).resolve().as_posix()):
            # The target rule uses the canonical path (Windows may expand runner~1 to runneradmin).
            # Claude's absolute Windows rule is //d/folder, not D:/folder. Both link names must be denied exactly.
            spec = "//" + path[0].lower() + path[2:].lower() if os.name == "nt" else "/" + path
            self.assertIn(f"Edit({spec}/**)", deny)

    def test_a_bare_word_is_a_path_only_when_it_is_written_or_exists(self):
        force([{"glob": "**/.env"}])
        here = str(self.root)
        self.assertNotEqual(policy.command_verdict("grep -r .env src/", cwd=here).action, "refuse")
        self.assertEqual(policy.command_verdict("echo x > .env", cwd=here).action, "refuse")
        (self.root / ".env").write_text("x", encoding="utf-8")
        self.assertEqual(policy.command_verdict("cat .env", cwd=here).action, "refuse")


if __name__ == "__main__":
    unittest.main()
