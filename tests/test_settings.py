"""Personal values are settings (board-settings.json), not code: the Codex model and extra folders, the ledger, the
GitHub owner and the protected machine setup. The repository ships *.example files, copied on first start.
Run:  python -I -m pytest tests/test_settings.py
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-settings-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, prompts
assert config.DATA == TMP / "data", "tests must never touch the real data folder"


class WithSettings(unittest.TestCase):
    def setUp(self):
        self._files = config.SETTINGS_FILE, config.AUTHORITY_FILE, config.LOCAL_FILES
        self.dir = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        config.SETTINGS_FILE, config.AUTHORITY_FILE = self.dir / "board-settings.json", self.dir / "authority.md"
        config.LOCAL_FILES = ((config.SETTINGS_FILE, HERE / "board-settings.example.json"),
                              (config.AUTHORITY_FILE, HERE / "authority.example.md"))

    def tearDown(self):
        config.SETTINGS_FILE, config.AUTHORITY_FILE, config.LOCAL_FILES = self._files

    def use(self, **values):
        d = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        d.update(values)
        config.SETTINGS_FILE.write_text(json.dumps(d), encoding="utf-8")


class Examples(WithSettings):
    def test_first_start_copies_the_examples_once(self):
        self.assertEqual(sorted(config.copy_examples()), ["authority.md", "board-settings.json"])
        self.assertEqual(config.AUTHORITY_FILE.read_text(encoding="utf-8"),
                         (HERE / "authority.example.md").read_text(encoding="utf-8"))
        config.AUTHORITY_FILE.write_text("my own rules", encoding="utf-8")
        self.assertEqual(config.copy_examples(), [])
        self.assertEqual(config.authority_text(), "my own rules", "the user's copy is never overwritten")

    def test_examples_stand_in_until_copied(self):
        self.assertIn("The orchestrator decides", config.authority_text())
        self.assertEqual(config.setting("codex_model", "x"), config.CODEX_MODEL)
        self.assertEqual(config.setting("missing", 3), 3)

    def test_the_real_files_stay_out_of_git(self):
        ignored = (HERE / ".gitignore").read_text(encoding="utf-8").split()
        for name in ("authority.md", "board-settings.json", "BUGS.md", "prompts/decision-engine-REPORT.md"):
            self.assertIn(name, ignored)

    def test_example_settings_carry_no_personal_values(self):
        d = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        for k in ("ledger", "github_owner", "protected_setup"):
            self.assertEqual(d[k], "", k)
        self.assertEqual(d["codex_model"], config.CODEX_MODEL)   # the board's default, one the ChatGPT account takes
        self.assertEqual(d["codex_dirs"], [])


class Speed(WithSettings):
    def test_local_defaults_reload_from_disk_and_codex_override_wins(self):
        self.use(default_speed=" FAST ")
        for engine in ("codex", "claude", "", None):
            self.assertEqual(agents.thread_speed({"engine": engine}), "fast")
        self.use(default_speed="fast", codex_speed=" NORMAL ")
        self.assertEqual(agents.thread_speed({"engine": "codex"}), "normal")
        self.assertEqual(agents.thread_speed({"engine": "claude"}), "fast")
        self.use(default_speed="normal", codex_speed="fast")
        self.assertEqual(agents.thread_speed({"engine": "codex"}), "fast")
        self.assertEqual(agents.thread_speed({"engine": "claude"}), "normal")

    def test_brief_speed_and_legacy_codex_tier_keep_precedence(self):
        for default in ("normal", "fast"):
            self.use(default_speed=default, codex_speed=default)
            for engine in ("codex", "claude"):
                for speed in ("normal", "fast"):
                    self.assertEqual(agents.thread_speed({"engine": engine, "speed": speed, "tier": "ultrafast"}), speed)
            for tier, expected in (("ultrafast", "fast"), ("fast", "fast"), ("flex", "normal")):
                self.assertEqual(agents.thread_speed({"engine": "codex", "tier": tier}), expected)
        self.use(default_speed="normal")
        self.assertEqual(agents.thread_speed({"engine": "claude", "tier": "ultrafast"}), "normal")

    def test_invalid_missing_and_empty_settings_fall_back_safely(self):
        self.assertEqual(agents.thread_speed({"engine": "codex"}), "normal")
        for invalid in ("", "turbo", None, False, 7, [], {}):
            self.use(default_speed="fast", codex_speed=invalid)
            self.assertEqual(agents.thread_speed({"engine": "codex", "speed": "invalid"}), "fast")
            self.use(default_speed=invalid)
            self.assertEqual(agents.thread_speed({"engine": "claude"}), "normal")
        for text in ("{", "[]"):
            config.SETTINGS_FILE.write_text(text, encoding="utf-8")
            self.assertEqual(agents.thread_speed({"engine": "codex"}), "normal")

    def test_defaults_do_not_affect_cloud_or_other_engines(self):
        self.use(default_speed="fast", codex_speed="fast")
        for engine in ("codex", "claude", "pi", "antigravity"):
            self.assertEqual(agents.thread_speed({"engine": engine, "cloud": True}), "normal")
        for engine in ("pi", "antigravity"):
            self.assertEqual(agents.thread_speed({"engine": engine}), "normal")

    def test_claude_fast_mode_still_requires_a_supported_model(self):
        from board.engines.claude import ENGINE
        self.use(default_speed="fast")
        supported = {"engine": "claude", "model": agents.CLAUDE_FAST_MODELS[0]}
        self.assertTrue(ENGINE.fast("T1", supported))
        self.assertFalse(ENGINE.fast("T1", {"engine": "claude", "model": "sonnet"}))
        self.assertFalse(ENGINE.fast("T1", {**supported, "speed": "normal"}))


class Codex(WithSettings):
    def test_model_from_thread_then_setting_then_codex(self):
        self.use()
        with mock.patch.object(config, "codex_catalog", list):
            self.assertEqual(config.codex_model({}), config.CODEX_MODEL_SMALL)    # never '': Codex's own default can be refused
            self.use(codex_model_small="some-model")
            self.assertEqual(config.codex_model({}), "some-model")
        self.assertEqual(config.codex_model({"model": "own"}), "own")

    def test_dirs(self):
        self.use(codex_dirs=["/work/a", r"\\server\share", 5])
        self.assertEqual(config.codex_dirs({}), ["/work/a"], "no network paths, only names")
        self.assertEqual(config.codex_dirs({"dirs": ["/x"]}), ["/x"])

    def test_handover_names_the_ledger_only_when_set(self):
        t = {"title": "x", "cwd": str(TMP)}
        self.use()
        self.assertNotIn("Ledger", agents.codex_handover("T1", t))
        self.use(ledger="/notes/ledger.md")
        self.assertIn("Ledger of all threads: /notes/ledger.md", agents.codex_handover("T1", t))


class Rules(WithSettings):
    def test_generic_rules_without_settings(self):
        self.use()
        r = prompts.rules()
        self.assertIn("no changes to credentials, sign-ins or ssh-agent.", r)
        self.assertIn("check the owner the project's existing remotes use", r)
        self.assertNotIn("organisation", r)

    def test_owner_and_protected_setup(self):
        self.use(github_owner="acme", protected_setup="the Ubuntu setup")
        r = prompts.rules()
        self.assertIn("no changes to credentials, sign-ins, ssh-agent or the Ubuntu setup.", r)
        self.assertIn("gh repo create acme/<name> --private", r)
        self.assertIn("if it isn't acme, ask", r)
        args = agents.claude_args("T1", {"cwd": str(TMP)}, "x", "r1", resume=False)
        path = pathlib.Path(args[args.index("--append-system-prompt-file") + 1])
        self.assertIn("ssh-agent or the Ubuntu setup", path.read_text(encoding="utf-8"))

    def test_the_orchestrators_command_line_fits_windows(self):
        # 9 Dec: with its prompt on the command line every orchestrator run ended at its start ("The filename or
        # extension is too long": 33,400 characters, Windows takes 32,767)
        self.use()
        # A temporary root can itself be long (run_tmp nests it again). The 12,000 budget describes a real
        # short installation: C:\b-xxxxxxxx on Windows, /tmp/b-xxxxxxxx on POSIX, at most 16 characters.
        # Only this fixture uses the drive root or /tmp explicitly; both contexts remove their own files.
        short_parent = HERE.anchor if sys.platform == "win32" else "/tmp"
        echo = [sys.executable, "-I", "-c", "import json, sys; print(json.dumps(sys.argv[1:]))"]
        with tempfile.TemporaryDirectory(prefix="b-", dir=short_parent) as short, \
                tempfile.TemporaryDirectory(prefix="b-") as nested:
            self.assertLessEqual(len(short), 16, "the regression fixture must really be a short installation")
            installations = (("short", pathlib.Path(short)), ("nested", pathlib.Path(nested)),
                             ("long", pathlib.Path(nested) / ("long checkout \U0001f680 " + "x" * 90)))
            for name, home in installations:
                with self.subTest(installation=name, root=str(home)):
                    for source in (*agents.RUNTIME_FILES, "prompts/orchestrator-prompt.md"):
                        target = home / source
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(HERE / source, target)
                    data = home / "data"
                    data.mkdir()
                    with mock.patch.multiple(config, HERE=home, DATA=data, STATE_FILE=data / "state.json",
                                             PENDING=data / "pending", DECISIONS=data / "decisions"), \
                            mock.patch.object(agents, "_runtime", {}):
                        args = agents.claude_args("ORCH", {"cwd": str(home)}, "x", "r2", resume=False)
                    self.assertNotIn("--append-system-prompt", args)
                    prompt = pathlib.Path(args[args.index("--append-system-prompt-file") + 1])
                    prompt_text = prompt.read_text(encoding="utf-8")
                    self.assertIn("ORCHESTRATOR", prompt_text)
                    self.assertNotIn(prompt_text, args)
                    detail = f"root={home!s} ({len(str(home))} characters); argv={args!r}"
                    if name == "short":
                        self.assertLess(sum(len(a) + 3 for a in args), 12000, detail)
                    # Popen serializes argv with list2cmdline on Windows. CreateProcessW counts UTF-16 code
                    # units, including the terminating NUL, rather than the old per-argument estimate.
                    serialized = subprocess.list2cmdline(args)
                    self.assertLessEqual(len(serialized.encode("utf-16-le")) // 2 + 1, 32767, detail)
                    if name == "short":
                        # Recreate the original failure independently of path growth: an oversized inline prompt
                        # must breach both budgets even in the genuinely short installation.
                        inline = args[:]
                        index = inline.index("--append-system-prompt-file")
                        inline[index:index + 2] = ["--append-system-prompt", prompt_text + "\U0001f680" * 17000]
                        self.assertGreater(sum(len(a) + 3 for a in inline), 12000)
                        self.assertGreater(len(subprocess.list2cmdline(inline).encode("utf-16-le")) // 2 + 1, 32767)
                        if sys.platform == "win32":
                            with self.assertRaises(OSError) as rejected:
                                subprocess.run([*echo, *inline], capture_output=True, text=True, timeout=30, check=True)
                            self.assertEqual(rejected.exception.winerror, 206)
                    if sys.platform == "win32":
                        # Round-trip all arguments through a real Windows child, without starting Claude.
                        result = subprocess.run([*echo, *args],
                                                capture_output=True, text=True, timeout=30, check=True)
                        self.assertEqual(json.loads(result.stdout), args)

    def test_orchestrator_prompt_places(self):
        self.use()
        p = prompts.prompt_for("ORCH", {})
        self.assertIn(config.STATE_FILE.as_posix(), p)
        self.assertIn(f"http://127.0.0.1:{config.PORT}/api/send", p)
        self.assertNotIn("{ledger}", p)
        self.assertNotIn("History and decisions so far", p)
        self.assertIn("AUTHORITY", p)
        self.use(ledger="/notes/ledger.md")
        self.assertIn("History and decisions so far: /notes/ledger.md", prompts.prompt_for("ORCH", {}))


class StartScript(unittest.TestCase):
    def test_no_personal_python_path(self):
        cmd = (HERE / "start-board.cmd").read_text(encoding="utf-8")
        self.assertNotIn(r"C:\Users", cmd)
        self.assertIn("uv python find", cmd)

    def test_unix_script_matches(self):
        sh = (HERE / "start-board.sh").read_bytes()
        self.assertNotIn(b"\r", sh)                       # a CRLF line ending breaks the shebang
        text = sh.decode("utf-8")
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/home/", text)
        self.assertIn("uv python find 3.11", text)
        self.assertIn('exec "$PY" -I server.py', text)

    @unittest.skipIf(sys.platform == "win32" or not shutil.which("sh"), "needs a POSIX shell")
    def test_unix_script_prefers_project_venv(self):
        with tempfile.TemporaryDirectory(prefix="board launch ", dir=TMP) as root:
            d = pathlib.Path(root)
            shutil.copy(HERE / "start-board.sh", d)
            (d / "server.py").write_text("import sys\nprint(sys.prefix)\n")
            python = shutil.which("python3.12") or sys.executable
            subprocess.run([python, "-I", "-m", "venv", "--without-pip", str(d / ".venv")], check=True, timeout=60)
            out = subprocess.run(["sh", str(d / "start-board.sh")], cwd="/", capture_output=True, text=True, timeout=60,
                                 env={**os.environ, "BOARD_NO_BROWSER": "1"})
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(pathlib.Path(out.stdout.strip()).resolve(), d.resolve() / ".venv")

    @unittest.skipIf(sys.platform == "win32" or not shutil.which("sh"), "needs a POSIX shell")
    def test_unix_script_starts_server_isolated(self):
        import subprocess
        d = pathlib.Path(tempfile.mkdtemp(prefix="board-start-sh-", dir=TMP))
        shutil.copy(HERE / "start-board.sh", d / "start-board.sh")
        (d / "server.py").write_text("import os, sys\nprint('started', sys.flags.isolated, sys.version_info >= (3, 11), os.getcwd())\n")
        out = subprocess.run(["sh", str(d / "start-board.sh")], cwd="/", capture_output=True, text=True, timeout=60,
                             env={**os.environ, "BOARD_NO_BROWSER": "1"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["started", "1", "True", str(d.resolve())])


if __name__ == "__main__":
    unittest.main()
    shutil.rmtree(TMP, ignore_errors=True)
