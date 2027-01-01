"""The context layer: a private index in the data folder (board/context_layer.py), pointed at by one line in every
thread's prompt and read only on demand through GET /api/context/index. The repository ships a generic template only.
Run:  python -I tests/test_context_layer.py
"""
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-context-test-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ.pop("BOARD_CONTEXT_INDEX", None)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, context_layer, policy, prompts
assert config.DATA == TMP, "tests must never touch the real data folder"

from http_board import HTTPBoard

SECRET_LINE = "PRIVATE-MARKER-4711 lives only in the index"
INDEX = f"""# My index

## Machine and routing overview

- {SECRET_LINE}

## Local and remote repositories

- acme/app at /work/app

## Curated Obsidian vault folders

- vault/projects
"""


def settings(**kw):
    return mock.patch.object(config, "setting", lambda name, default=None: kw.get(name, default))


class Resolving(unittest.TestCase):
    def setUp(self):
        os.environ.pop("BOARD_CONTEXT_INDEX", None)

    def test_default_env_and_setting(self):
        with settings():
            self.assertEqual(context_layer.index_path(), TMP / "context" / "index.md")
        with settings(context_index=str(TMP / "set.md")):
            self.assertEqual(context_layer.index_path(), TMP / "set.md")
            with mock.patch.dict(os.environ, {"BOARD_CONTEXT_INDEX": str(TMP / "env.md")}):
                self.assertEqual(context_layer.index_path(), TMP / "env.md")

    def test_template_is_copied_once_and_never_overwrites(self):
        target = TMP / "fresh" / "index.md"
        context_layer.ensure_template(target)
        self.assertIn("## On-demand lookup policy", target.read_text(encoding="utf-8"))
        target.write_text("mine", encoding="utf-8")
        context_layer.ensure_template(target)
        self.assertEqual(target.read_text(encoding="utf-8"), "mine")

    def test_reading_sections_and_truncation(self):
        with settings(context_index=str(TMP / "read.md")):
            self.assertFalse(context_layer.read_index()["exists"])
            (TMP / "read.md").write_text(INDEX, encoding="utf-8")
            whole = context_layer.read_index()
            self.assertTrue(whole["exists"])
            self.assertEqual([s["slug"] for s in whole["sections"]],
                             ["machine-and-routing-overview", "local-and-remote-repositories", "curated-obsidian-vault-folders"])
            one = context_layer.read_index(section="local-and-remote-repositories")
            self.assertIn("acme/app", one["content"])
            self.assertNotIn(SECRET_LINE, one["content"])
            self.assertIn("vault/projects", context_layer.read_index(section="Curated Obsidian Vault Folders")["content"])
            self.assertIn("error", context_layer.read_index(section="nope"))
            cut = context_layer.read_index(max_chars=40)
            self.assertTrue(cut["truncated"])
            self.assertLessEqual(len(cut["content"]), 40)

    def test_a_symlink_out_of_the_context_folder_is_refused(self):
        outside = TMP / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        link = TMP / "context" / "index.md"
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("no symlinks here")
        try:
            with settings():
                out = context_layer.read_index()
            self.assertIn("error", out)
            self.assertEqual(out["content"], "")
        finally:
            link.unlink()


class Template(unittest.TestCase):
    def test_sections_and_nothing_personal(self):
        text = (HERE / "context-index.example.md").read_text(encoding="utf-8")
        for heading in ("Machine and routing overview", "Local and remote repositories", "Information sources and links",
                        "Owner and company master profile", "Curated Obsidian vault folders", "On-demand lookup policy"):
            self.assertIn("## " + heading, text)
        self.assertIn("Do NOT preload", text)
        for pattern in (r"[A-Za-z]:\\", r"/home/", r"/Users/", r"\b[\w.+-]+@[\w-]+\.[\w.]+\b", r"osnova",
                        r"\b\d{1,3}(\.\d{1,3}){3}\b"):
            self.assertIsNone(re.search(pattern, text, re.I), pattern)


class PromptLine(unittest.TestCase):
    def test_one_line_pointer_never_the_contents(self):
        with settings(context_index=str(TMP / "prompt.md")):
            (TMP / "prompt.md").write_text(INDEX, encoding="utf-8")
            text = prompts.prompt_for("T5", {"cwd": str(TMP), "prompt": "own words"})
            line = context_layer.prompt_line("T5", {})
        self.assertIn(line, text)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertIn(str(TMP / "prompt.md"), line)
        self.assertIn("/api/context/index", line)
        self.assertIn("do NOT preload", line)
        for word in ("repositories", "information sources", "master profile", "Obsidian"):
            self.assertIn(word, line)
        self.assertNotIn(SECRET_LINE, text)
        self.assertNotIn("acme/app", text)
        self.assertEqual(context_layer.prompt_line("ORCH", {}), "")


class ShellLookup(unittest.TestCase):
    def test_an_agents_curl_to_the_index_is_its_own_business(self):
        for route in ("context/index?section=local-and-remote-repositories", "context/index", "capabilities"):
            self.assertEqual(policy.board_own(f"curl -s http://127.0.0.1:{config.PORT}/api/{route}"), [], route)


class ContextRoute(HTTPBoard):
    def prepare_environment(self, env):
        (self.data / "context").mkdir()
        (self.data / "context" / "index.md").write_text(INDEX, encoding="utf-8")

    def test_page_and_board_agents_read_it_on_demand(self):
        page = json.loads(self.request("/api/context/index")[1])
        self.assertTrue(page["exists"])
        self.assertIn(SECRET_LINE, page["content"])
        agent = json.loads(self.post_as(self.caller("T5"), "/api/context/index?section=local-and-remote-repositories",
                                        None, method="GET"))
        self.assertEqual(agent["section"], "local-and-remote-repositories")
        self.assertIn("acme/app", agent["content"])
        self.assertNotIn(SECRET_LINE, agent["content"])
        orch = json.loads(self.post_as(self.caller("ORCH"), "/api/context/index", None, method="GET"))
        self.assertEqual(len(orch["sections"]), 3)

    def test_unnamed_callers_are_refused_and_nothing_is_written(self):
        self.post_as(self.caller(), "/api/context/index", None, method="GET", expected=403)
        self.request("/api/context/index", {}, expected=403, auth=False)
        self.assertEqual((self.data / "context" / "index.md").read_text(encoding="utf-8"), INDEX)


if __name__ == "__main__":
    unittest.main()
