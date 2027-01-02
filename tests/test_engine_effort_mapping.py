"""How each engine takes a thread's effort, ultracode and speed (the research note's mapping, section 5 and 6):
Codex passes max and ultra through, Pi's one-shot passes max through, Codex's service tier follows the thread's speed
(normal unless a brief asks for fast; fast: ultrafast where the model advertises it, else priority; normal: none
sent), ultracode on Codex is effort ultra where the model offers it, and "tiny" is a size.

No agent runs: Codex's own model list is written to a home folder of the test's, and the command lines are built as
the board builds them. Run:  uv run pytest -q tests/test_engine_effort_mapping.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-mapping-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, brief, config, reviewgate, threads
from board.engines import oneshot
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

ASTRA, SOL, SOL2 = "gpt-6.3-astra", "gpt-6.1-sol", "gpt-6.2-sol"


def settings(**kw):
    return mock.patch.object(config, "setting", lambda name, default=None: kw.get(name, default))


class CodexModels:
    """~/.codex/models_cache.json as Codex writes it: each model's reasoning levels and service tiers."""

    def __init__(self, models):
        self.home = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "models_cache.json").write_text(json.dumps({"models": models}), encoding="utf-8")
        self.patch = mock.patch.object(pathlib.Path, "home", classmethod(lambda cls: self.home))

    def __enter__(self):
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()


def model(slug, efforts, tiers=None):
    m = {"slug": slug, "supported_reasoning_levels": [{"effort": e, "description": e} for e in efforts]}
    if tiers is not None:
        m["service_tiers"] = [{"id": x, "name": x, "description": x} for x in tiers]
    return m


CATALOG = [model(ASTRA, ["low", "medium", "high", "xhigh", "max"], ["priority"]),
           model(SOL, ["low", "medium", "high", "xhigh", "max", "ultra"], ["priority"]),
           model(SOL2, ["low", "medium", "high", "xhigh", "max", "ultra"], ["priority", "ultrafast"])]


def flag_after(args, prefix):
    return next((a for a in args if a.startswith(prefix)), None)


class Efforts(unittest.TestCase):
    def test_codex_takes_max_and_ultra_as_they_are(self):
        for e in ("low", "medium", "high", "xhigh", "max", "ultra"):
            self.assertEqual(agents.codex_effort(e), e)
        self.assertEqual(agents.codex_effort("turbo"), "high")
        self.assertEqual(agents.codex_effort(""), "high")

    def test_pi_s_one_shot_takes_max(self):
        self.assertEqual(oneshot.thinking("max"), "max")
        self.assertEqual(oneshot.thinking("ultra"), "max")
        self.assertEqual(oneshot.thinking("none"), "off")
        self.assertEqual(oneshot.thinking(""), "low")

    def test_a_brief_s_effort_wins_on_codex_and_an_older_written_high_does_not(self):
        with settings(), CodexModels(CATALOG):
            big = {"id": "T1", "engine": "codex", "size": "large", "cwd": str(TMP)}
            self.assertEqual(agents.thread_codex_effort(big, config.codex_model(big)), "medium")
            older = dict(big, effort="high")                     # every thread before #1341 carries this
            self.assertEqual(agents.thread_codex_effort(older, config.codex_model(older)), "medium")
            asked = dict(big, effort="max", briefEffort=True)
            self.assertEqual(agents.thread_codex_effort(asked, config.codex_model(asked)), "max")
            args = agents.codex_exec_args(asked, config.codex_model(asked), "hi", [])
            self.assertIn("model_reasoning_effort=max", args)


class Speed(unittest.TestCase):
    def test_speed_is_normal_unless_a_brief_asks_for_fast(self):
        # the owner's decision (22 Dec): normal on every engine unless the brief says fast
        for engine in ("codex", "claude", "pi", "antigravity"):
            self.assertEqual(agents.thread_speed({"engine": engine}), "normal", engine)
            self.assertEqual(agents.thread_speed({"engine": engine, "speed": "fast"}), "fast", engine)
            self.assertEqual(agents.thread_speed({"engine": engine, "tier": "ultrafast", "speed": "normal"}), "normal")

    def test_an_older_codex_thread_keeps_its_saved_ultrafast_and_no_other_engine_takes_it(self):
        self.assertEqual(agents.thread_speed({"engine": "codex", "tier": "ultrafast"}), "fast")
        self.assertEqual(agents.thread_speed({"engine": "codex", "tier": "fast"}), "fast")
        self.assertEqual(agents.thread_speed({"engine": "codex", "tier": "flex"}), "normal")
        for engine in ("claude", "pi", "antigravity"):
            self.assertEqual(agents.thread_speed({"engine": engine, "tier": "ultrafast"}), "normal", engine)
        with settings(), CodexModels(CATALOG):
            self.assertEqual(agents.tier_of({"id": "T1", "engine": "codex", "model": SOL2, "tier": "ultrafast"}), "ultrafast")

    def test_codex_s_service_tier_follows_the_speed_and_what_the_model_advertises(self):
        with settings(), CodexModels(CATALOG):
            fast_astra = {"id": "T1", "engine": "codex", "model": ASTRA, "speed": "fast"}
            self.assertEqual(agents.tier_of(fast_astra), "priority")          # astra advertises no ultrafast
            fast_sol2 = {"id": "T1", "engine": "codex", "model": SOL2, "speed": "fast"}
            self.assertEqual(agents.tier_of(fast_sol2), "ultrafast")
            normal = {"id": "T1", "engine": "codex", "model": SOL2, "cwd": str(TMP)}
            self.assertEqual(agents.tier_of(normal), "")
            args = agents.codex_exec_args(normal, SOL2, "hi", [])
            self.assertIsNone(flag_after(args, "service_tier="))               # none sent: the model's default
            args = agents.codex_exec_args(dict(fast_sol2, cwd=str(TMP)), SOL2, "hi", [])
            self.assertEqual(flag_after(args, "service_tier="), "service_tier=ultrafast")
        # no list to read: ultrafast when fast is asked for, as the board sent before
        with settings(), mock.patch.object(config, "_codex_model_info", return_value=None):
            self.assertEqual(agents.tier_of({"id": "T1", "engine": "codex", "model": ASTRA, "speed": "fast"}), "ultrafast")

    def test_new_threads_carry_no_tier(self):
        from board import store
        store.state["threads"], store.state["messages"] = {}, []
        with mock.patch.object(threads.runs, "start_run"), mock.patch.object(store, "save_and_push"), settings():
            tid = threads.new_thread("x", "y", str(TMP), "do it", engine="codex", size="small", cloud_launch=True)
        self.assertNotIn("tier", store.state["threads"][tid])
        self.assertEqual(agents.thread_speed(store.state["threads"][tid]), "normal")


class Ultracode(unittest.TestCase):
    def test_on_codex_it_is_effort_ultra_where_the_model_offers_it_and_refused_where_not(self):
        with settings(), CodexModels(CATALOG):
            for cloud in (False, True):
                with self.subTest(cloud=cloud):
                    why, fields, notes = brief.plan("codex", cloud, {"ultracode": True, "effort": "high"}, SOL)
                    self.assertEqual((why, fields.get("ultracode")), ("", True))
                    self.assertIn("effort ultra (in place of effort high)", notes[0])
                    t = {"id": "T1", "engine": "codex", "model": SOL, **fields}
                    self.assertEqual(agents.codex_effort(agents.thread_codex_effort(t, SOL)), "ultra")
                    why, _, _ = brief.plan("codex", cloud, {"effort": "ultracode"}, ASTRA)
                    self.assertIn("doesn't offer it", why)


class TinySize(unittest.TestCase):
    def test_tiny_is_a_size_on_sonnet_and_reviewed_as_small(self):
        self.assertIn("tiny", threads.SIZES)
        self.assertIn("tiny", brief.SIZES)
        self.assertEqual(reviewgate.SIZE_WORDS["tiny"], "small")
        with settings():
            t = {"id": "T1", "engine": "claude", "size": "tiny"}
            self.assertEqual((agents.claude_model("T1", t), agents.thread_effort("T1", t)), ("claude-sonnet-5-5", "high"))
            self.assertEqual(config.codex_model({"id": "T1", "engine": "codex", "size": "tiny"}), SOL)


if __name__ == "__main__":
    unittest.main()
