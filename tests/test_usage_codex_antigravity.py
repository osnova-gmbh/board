"""Codex and Antigravity tokens, API-equivalent spend and cost caps, from real runner processes.

The real codex_runner.py and antigravity_cloud_runner.py are started; only the agent CLI behind them is a stand-in that
replays a captured protocol stream (tests/fixtures/usage_streams: codex-cli 0.177.4 app-server and agy 1.5.31 ACP
captures of 2026-12-15, values as T670 recorded them). Their log goes through the board's own ledger, and a live Board
server's /api/usage and /api/stats are read back."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from http_board import HTTPBoard, ROOT

FIX = ROOT / "tests" / "fixtures" / "usage_streams"
SID = "11111111-2222-3333-4444-555555555555"
posix_only = unittest.skipIf(sys.platform == "win32", "the stand-in agent CLIs are POSIX scripts")


def run_runner(script: str, cfg: dict, env: dict, tmp: Path) -> list[dict]:
    path = tmp / "run.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    done = subprocess.run([sys.executable, "-I", str(ROOT / "board" / "runners" / script), str(path)], env={**os.environ, **env}, cwd=str(tmp),
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    return [json.loads(x) for x in done.stdout.splitlines() if x.startswith("{")]


def codex_log(tmp: Path, model: str = "", served: str = "gpt-5.5-codex") -> tuple[Path, list[dict]]:
    tmp.mkdir(parents=True, exist_ok=True)
    cfg = {"codex": str(FIX / "fake_codex.py"), "cwd": str(tmp), "text": "go", "model": model, "steer_dir": str(tmp / "steer"),
           "stop_file": str(tmp / "stop")}
    events = run_runner("codex_runner.py", cfg, {"FIXTURE": str(FIX / "codex_app_server_turn.jsonl"), "SERVED_MODEL": served}, tmp)
    log = tmp / "codex.log"
    log.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return log, events


def agy_log(tmp: Path, fixture: str, model: str = "gemini-3-pro-high") -> tuple[Path, list[dict]]:
    tmp.mkdir(parents=True, exist_ok=True)
    cfg = {"agy": str(FIX / "fake_agy.py"), "cwd": str(tmp), "session": SID, "text": "go", "model": model,
           "stop_file": str(tmp / "stop")}
    events = run_runner("antigravity_cloud_runner.py", cfg, {"FIXTURE": str(FIX / fixture), "SID": SID}, tmp)
    log = tmp / "agy.log"
    log.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return log, events


@posix_only
class RunnerStreams(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-usage-streams-")))
        os.environ.setdefault("BOARD_DATA", str(self.tmp / "data"))
        sys.path.insert(0, str(ROOT))
        from board import usage
        self.usage = usage

    def test_codex_local_keeps_components_reasoning_and_the_served_model(self):
        log, events = codex_log(self.tmp / "c", model="gpt-5.5")
        lines = [e for e in events if e.get("type") == "board.usage"]
        self.assertEqual([(e["in"], e["cr"], e["out"], e["re"]) for e in lines], [(26, 15967, 74, 0), (144, 15990, 35, 0), (88, 16115, 200, 200)])
        self.assertTrue(all(e["model"] == "gpt-5.5-codex" for e in lines), "the served model, not the requested alias")
        got = self.usage.log_tokens(log)
        use = got["use"]["gpt-5.5-codex"]
        self.assertEqual((use["in"], use["cr"], use["out"], use["re"], use["cw"]), (258, 48072, 309, 200, 0))
        self.assertEqual(got["tokens"], 258 + 309, "cache reads are not new tokens; reasoning is inside output, not added again")
        want = round((258 * 1.25 + 309 * 10 + 48072 * 0.125) / 1e6, 6)
        self.assertEqual((use["usd"], got["spend"]), (want, want))

    def test_codex_without_a_known_price_is_unpriced_not_free(self):
        log, _ = codex_log(self.tmp / "c", served="gpt-private-9")
        got = self.usage.log_tokens(log)
        self.assertIsNone(got["use"]["gpt-private-9"]["usd"])
        self.assertNotIn("spend", got)

    def test_antigravity_acp_counts_one_report_with_all_six_fields(self):
        log, events = agy_log(self.tmp / "a", "agy_acp_cache_read.jsonl")
        self.assertEqual(len([e for e in events if e.get("type") == "board.usage"]), 1, "notification and result are one report")
        got = self.usage.log_tokens(log)
        use = got["use"]["gemini-3-pro-high"]
        self.assertEqual((use["in"], use["out"], use["cr"], use["cw"], use["re"]), (20042, 625, 15063, 0, 468))
        self.assertEqual(got["tokens"], 20042 + 625)
        self.assertEqual(use["usd"], round((20042 * 2.0 + 625 * 12.0 + 15063 * 0.2) / 1e6, 6))

    def test_antigravity_acp_without_cache(self):
        log, _ = agy_log(self.tmp / "a", "agy_acp_no_cache.jsonl")
        use = self.usage.log_tokens(log)["use"]["gemini-3-pro-high"]
        self.assertEqual((use["in"], use["out"], use["cr"], use["re"]), (19969, 22, 0, 14))


@posix_only
class LiveBoard(HTTPBoard):
    """A live Board server reading a ledger the real runners' logs produced."""

    def prepare_environment(self, env):
        self.work = self.data / "streams"
        self.work.mkdir()
        sys.path.insert(0, str(ROOT))
        os.environ["BOARD_DATA"] = os.environ.get("BOARD_DATA", str(self.data))
        self.logs = {"codex": codex_log(self.work / "c")[0], "antigravity": agy_log(self.work / "a", "agy_acp_cache_read.jsonl")[0]}
        (self.data / "settings.json").write_text(json.dumps({"continuity": {"enabled": True, "cost_caps_usd": {
            "pi": {"per_thread": 5, "per_day": 20}, "codex": {"per_day": 0.0001}}}}), encoding="utf-8")

    def prepare_seed(self, seed):
        pass

    def ledger(self):
        self.evaluate('''
from board import usage
from pathlib import Path
for n, (eng, thread) in enumerate((("codex", "T5"), ("antigravity", "T6"))):
    log = json.loads(sys.argv[2])[eng]
    run = "run-" + eng
    usage.record_start(thread, run, {"cwd": sys.argv[3], "engine": eng}, engine=eng, model="m", effort="high", kind="work")
    usage.record_end(run, {"state": "done", "thread": thread}, usage.TokenCount())
    row = {"ev": "end", "run": run, "end": usage.now_s(), "outcome": "done", "cost": None, **usage.log_tokens(Path(log))}
    usage._append([row])
print(json.dumps(True))
''', json.dumps({k: str(v) for k, v in self.logs.items()}), str(self.data))

    def get(self, path):
        return json.loads(self.request(path)[1])

    def test_usage_and_stats_agree_and_tag_subscription_versus_metered(self):
        self.ledger()
        u, s = self.get("/api/usage"), self.get("/api/stats?period=week")
        rows = {r["engine"]: r for r in u["engines"]}
        self.assertEqual(s["usage"]["engines"], u["engines"], "Settings and Stats read one summary")
        cx, ag, pi = rows["codex"], rows["antigravity"], rows["pi"]
        self.assertEqual((cx["input_tokens"], cx["cached_input_tokens"], cx["output_tokens"], cx["reasoning_tokens"]), (258, 48072, 309, 200))
        self.assertEqual((ag["input_tokens"], ag["cached_input_tokens"], ag["output_tokens"], ag["reasoning_tokens"]), (20042, 15063, 625, 468))
        self.assertGreater(cx["estimated_spend"], 0)
        self.assertGreater(ag["estimated_spend"], 0)
        for r in (cx, ag):
            self.assertEqual(r["billing"], "subscription")
            self.assertIn("not billed", r["spend_kind"])
        self.assertEqual(pi["billing"], "metered")
        self.assertEqual(pi["spend_kind"], "billed estimate")

    def test_a_configured_cost_cap_stops_the_subscription_engine_but_unset_ones_run(self):
        self.ledger()
        why = self.evaluate("from board import continuity; print(json.dumps([continuity.over_cap('codex','T5'), continuity.over_cap('antigravity','T6')]))")
        self.assertIn("codex reached its cost cap per day", why[0])
        self.assertEqual(why[1], "", "no cap set for antigravity: a subscription engine is not capped by default")


if __name__ == "__main__":
    unittest.main()
