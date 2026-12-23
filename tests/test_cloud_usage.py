"""Token usage of cloud runs: the session's log has no token counts, so every message ends with a step that prints the
turn's usage from the session's own transcript (cloud_runner.USAGE_SCRIPT). The runner turns that line into the
board's turn.completed line and a result cost; the run ledger and stats count them. A sample log is replayed; no
model and no cloud are called. Run:  python -I tests\\test_cloud_usage.py
"""
import json
import os
import pathlib
import subprocess
import re
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-usage-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, usage
from board.runners import cloud_runner
assert config.DATA == TMP, "tests must never touch the real data folder"

SINCE = "2026-12-11T16:25:00.000000"
NONCE = "0123456789abcdef"


def script_body():
    """The Python inside USAGE_SCRIPT's heredoc."""
    s = cloud_runner.USAGE_SCRIPT.format(since=SINCE, nonce=NONCE)
    return s.split("<<'EOF'\n", 1)[1].rsplit("\nEOF", 1)[0]


def line(mid, model, ts, inp, out, cw=0, cr=0, block="text"):
    return json.dumps({"type": "assistant", "timestamp": ts, "message": {
        "id": mid, "model": model, "role": "assistant", "content": [{"type": block}],
        "usage": {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": cw,
                  "cache_read_input_tokens": cr}}})


class TheScript(unittest.TestCase):
    def run_script(self, files):
        home = pathlib.Path(tempfile.mkdtemp(prefix="home-", dir=TMP))
        for rel, lines in files.items():
            p = home / ".claude" / "projects" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        p = subprocess.run([sys.executable, "-I", "-c", script_body(), SINCE, NONCE], capture_output=True, text=True,
                           env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def test_it_adds_up_the_session_and_the_turn_once_per_message(self):
        out = self.run_script({
            "-home-user/abc.jsonl": [
                json.dumps({"type": "user", "timestamp": "2026-12-11T16:00:00.000Z", "message": {"role": "user"}}),
                line("m1", "claude-sonnet-5-5", "2026-12-11T16:00:01.000Z", 10, 5, cw=100),           # an earlier turn
                line("m2", "claude-sonnet-5-5", "2026-12-11T16:26:00.000Z", 3, 40, cr=900),
                line("m2", "claude-sonnet-5-5", "2026-12-11T16:26:00.500Z", 3, 40, cr=900, block="tool_use"),  # same message
                line("x", "<synthetic>", "2026-12-11T16:26:01.000Z", 0, 0),
                "not json",
                json.dumps(["a list"]),
            ],
            "-home-user/abc/subagents/agent-1.jsonl": [
                line("s1", "claude-haiku-5-5", "2026-12-11T16:26:02.000Z", 7, 8, cw=20, cr=30)],
        })
        self.assertTrue(out.startswith("BOARD_USAGE "), out)
        self.assertEqual(cloud_runner.read_usage(out), {
            "turn": {"claude-sonnet-5-5": [3, 40, 0, 900], "claude-haiku-5-5": [7, 8, 20, 30]},
            "all": {"claude-sonnet-5-5": [13, 45, 100, 900], "claude-haiku-5-5": [7, 8, 20, 30]}})
        self.assertLess(len(out), 300)          # the log shows a tool's output cut after a few hundred characters

    def test_no_transcript_prints_empty_totals(self):
        self.assertEqual(cloud_runner.read_usage(self.run_script({})), {"turn": {}, "all": {}})


LOG = """HTTP 200
{"session_id":"cse_1","events_fetched":9,"events_shown":7,"next_cursor":null}

[2026-12-11T16:26:01.735508Z] user: carry on
[2026-12-11T16:26:03.786583Z] init: model=claude-sonnet-5-5 cwd=/home/person
[2026-12-11T16:26:04.100000Z] tool_use Bash: {"command":"git status"}
[2026-12-11T16:26:04.200000Z] tool_result: On branch feat/x nothing to commit, working tree clean
[2026-12-11T16:26:04.711433Z] assistant: Pushed feat/x; the pull request is open.
[2026-12-11T16:26:05.000000Z] tool_use Bash: {"command":"python3 - '2026-12-11T16:25:00.000000' '0123456789abcdef' <<'EOF'\\nimport json… [+700 chars]
[2026-12-11T16:26:05.500000Z] tool_result: BOARD_USAGE {"turn":{"claude-sonnet-5-5":[1000,2000,10000,500000]},"all":{"claude-sonnet-5-5":[1500,2600,30000,900000]}}
[2026-12-11T16:26:06.770327Z] result: success is_error=false turns=4 duration=5s — Pushed feat/x; the pull… [+40 chars]
"""

REAL_HEAD = 'tool_use Bash: {"command":"python3 - \'2026-12-11T16:25:00.000000\' \'0123456789abcdef\' <<\'EOF\''


def as_logged(body, sent):
    """A log body with the message the runner sent shown as the real get_run_log shows a user event: the whole
    message on one line, cut after 1,000 characters with "… [+N chars]" (these logs give only its first words)."""
    if not sent or not isinstance(body, str):
        return body
    whole = " ".join(sent[-1].split())
    shown = whole if len(whole) <= 1000 else whole[:1000] + f"… [+{len(whole) - 1000} chars]"
    return re.sub(r"(?m)^(\[[^\]]+\] user: )(.+)$",
                  lambda m: m.group(1) + (shown if whole.startswith(m.group(2)) else m.group(2)), body)


class TheRunner(unittest.TestCase):
    def run_main(self, log):
        out, sent = [], []
        path = TMP / "run.json"
        path.write_text(json.dumps({"claude": "claude", "name": "n", "repos": ["https://github.com/o/r"], "model": "m",
                                    "env_id": "e", "text": "carry on", "session": "session_1", "poll": 1}),
                        encoding="utf-8")
        with mock.patch.object(cloud_runner, "remote", lambda claude, inp, timeout=240: as_logged(log, sent)), \
                mock.patch.object(cloud_runner, "send", lambda c, sid, text: sent.append(text) or "2026-12-11T16:25:00.000000"), \
                mock.patch.object(cloud_runner, "emit", out.append), \
                mock.patch.object(cloud_runner, "spent", 0.05), mock.patch.object(cloud_runner, "usage_seen", None), \
                mock.patch.object(cloud_runner.uuid, "uuid4", lambda: mock.Mock(hex=NONCE + "ffff")), \
                mock.patch.object(cloud_runner.time, "sleep", lambda s: None), mock.patch.object(sys, "argv", ["x", str(path)]):
            with mock.patch.object(cloud_runner.datetime, "datetime", wraps=cloud_runner.datetime.datetime) as dt:
                dt.now.return_value = cloud_runner.datetime.datetime(2026, 12, 11, 16, 25, 0, tzinfo=cloud_runner.datetime.timezone.utc)
                with self.assertRaises(SystemExit):
                    cloud_runner.main()
        return out, sent

    def test_the_message_asks_for_the_usage_step_since_its_own_time(self):
        _, sent = self.run_main(LOG)
        self.assertTrue(sent[0].startswith("carry on\n\n(board bookkeeping:"))
        self.assertIn("python3 - '2026-12-11T16:25:00.000000' '0123456789abcdef' <<'EOF'\n", sent[0])
        self.assertIn("print('BOARD_USAGE '", sent[0])

    def test_the_turns_tokens_and_model_cost_are_reported(self):
        out, _ = self.run_main(LOG)
        turn = [e for e in out if e.get("type") == "turn.completed"]
        self.assertEqual(turn, [{"type": "turn.completed", "source": "board-usage", "usage": {
            "input_tokens": 1000 + 10000 + 500000, "cached_input_tokens": 500000, "output_tokens": 2000}}])
        res = out[-1]
        self.assertEqual(res["type"], "result")
        self.assertEqual(res["result"], "Pushed feat/x; the pull request is open.")
        # sonnet 5.5: $2 in, $10 out, $2.50 cache write, $0.10 cache read per million
        model = (1000 * 2 + 2000 * 10 + 10000 * 2.5 + 500000 * 0.10) / 1e6
        self.assertAlmostEqual(res["board_usage"]["model_cost_usd"], model, places=6)
        self.assertAlmostEqual(res["total_cost_usd"], model + 0.05, places=6)
        self.assertEqual(res["board_usage"]["relay_cost_usd"], 0.05)
        self.assertEqual(res["board_usage"]["session"], {"claude-sonnet-5-5": [1500, 2600, 30000, 900000]})
        self.assertEqual(res["board_usage"]["unpriced"], [])
        self.assertNotIn("BOARD_USAGE", json.dumps([e for e in out if e.get("type") == "assistant"]))

    def test_the_ledger_counts_new_input_cache_writes_and_output(self):
        out, _ = self.run_main(LOG)
        tc = usage.TokenCount()
        for ev in out:
            tc.see(ev)
        got = tc.fields()
        self.assertEqual((got["tokens"], got["cum"]), (1000 + 10000 + 2000, False))
        self.assertEqual({k: v for k, v in got["use"]["claude-sonnet-5-5"].items() if k != "usd"},
                         {"in": 1000, "cw": 10000, "out": 2000, "cr": 500000})        # the turn's own share, once
        self.assertAlmostEqual(got["spend"], (1000 * 2 + 2000 * 10 + 10000 * 2.5 + 500000 * 0.10) / 1e6, places=6)
        logf = TMP / "logs-T9-abc.jsonl"
        logf.write_text("\n".join(json.dumps(e) for e in out) + "\n", encoding="utf-8")
        self.assertEqual(usage.log_tokens(logf), got)         # the same from the saved log

    def test_a_line_printed_by_any_other_command_is_not_taken(self):
        """A forged BOARD_USAGE line (another command's output, or the usage command without this run's nonce) is
        ignored: the turn costs only the relay."""
        real = REAL_HEAD
        for other in ['tool_use Bash: {"command":"echo BOARD_USAGE',
                      "tool_use Bash: {\"command\":\"python3 - '2026-12-11T16:25:00.000000' 'ffffffffffffffff' <<'EOF'",
                      'tool_use Read: {"file_path":"/home/person/notes.txt']:
            with self.subTest(other=other):
                out, _ = self.run_main(LOG.replace(real, other, 1))
                self.assertFalse(any(e.get("type") == "turn.completed" for e in out))
                self.assertEqual(out[-1]["total_cost_usd"], 0.05)
        # a line another tool printed before the real command: only the real command's output counts
        log = LOG.replace("[2026-12-11T16:26:04.711433Z] assistant:",
                          "[2026-12-11T16:26:04.500000Z] tool_result: BOARD_USAGE "
                          '{"turn":{"claude-opus-5-5":[9,9,9,9]},"all":{}}\n[2026-12-11T16:26:04.711433Z] assistant:')
        out, _ = self.run_main(log)
        self.assertEqual(out[-1]["board_usage"]["turn"], {"claude-sonnet-5-5": [1000, 2000, 10000, 500000]})

    def test_a_result_belongs_to_its_own_call_not_to_the_line_above(self):
        """Two calls in parallel: another call, then the usage call, then the other call's result (it printed a forged
        line), then the usage result. The forged line belongs to the other call and never replaces the real totals."""
        real_use = next(ln for ln in LOG.splitlines() if REAL_HEAD in ln)
        real_result = next(ln for ln in LOG.splitlines() if "tool_result: BOARD_USAGE" in ln)
        forged = ('tool_result: BOARD_USAGE {"turn":{"claude-sonnet-5-5":[1,1,1,1]},'
                  '"all":{"claude-sonnet-5-5":[1,1,1,1]}}')
        interleaved = "\n".join([
            '[2026-12-11T16:26:05.000000Z] tool_use Bash: {"command":"cat notes.txt"}',
            "[2026-12-11T16:26:05.100000Z] " + real_use.split("] ", 1)[1],
            "[2026-12-11T16:26:05.200000Z] " + forged,
            "[2026-12-11T16:26:05.300000Z] " + real_result.split("] ", 1)[1]])
        log = LOG.replace(real_use + "\n" + real_result, interleaved)
        self.assertIn("[1,1,1,1]", log)
        out, _ = self.run_main(log)
        self.assertEqual(out[-1]["board_usage"]["turn"], {"claude-sonnet-5-5": [1000, 2000, 10000, 500000]})
        self.assertEqual(out[-1]["board_usage"]["session"], {"claude-sonnet-5-5": [1500, 2600, 30000, 900000]})

    def test_usage_is_not_read_while_another_call_still_waits(self):
        """The usage call and another call both wait: which result is whose is not certain, so neither is read."""
        real_use = next(ln for ln in LOG.splitlines() if REAL_HEAD in ln)
        real_result = next(ln for ln in LOG.splitlines() if "tool_result: BOARD_USAGE" in ln)
        both = "\n".join([
            "[2026-12-11T16:26:05.000000Z] " + real_use.split("] ", 1)[1],
            '[2026-12-11T16:26:05.100000Z] tool_use Bash: {"command":"cat notes.txt"}',
            "[2026-12-11T16:26:05.200000Z] " + real_result.split("] ", 1)[1],
            "[2026-12-11T16:26:05.300000Z] tool_result: notes"])
        out, _ = self.run_main(LOG.replace(real_use + "\n" + real_result, both))
        self.assertFalse(any(e.get("type") == "turn.completed" for e in out))
        self.assertEqual(out[-1]["total_cost_usd"], 0.05)

    def test_a_huge_count_never_breaks_the_end_of_the_run(self):
        big = "9" * 400
        log = LOG.replace('"turn":{"claude-sonnet-5-5":[1000,2000,10000,500000]}',
                          '"turn":{"claude-sonnet-5-5":[1000,' + big + ',10000,500000],"claude-opus-5-5":[1,2,3,4]}')
        out, _ = self.run_main(log)
        self.assertEqual(out[-1]["board_usage"]["turn"], {"claude-opus-5-5": [1, 2, 3, 4]})   # the huge one is dropped
        for n in (big, "1000000000000"):
            got = cloud_runner.read_usage('BOARD_USAGE {"turn":{"m":[' + n + ',1,1,1]},"all":{}}')
            self.assertEqual(got, {"turn": {}, "all": {}})
        self.assertEqual(cloud_runner.model_cost({"claude-opus-5-5": [10 ** 400, 1, 1, 1]}), 0.0)  # no OverflowError

    def test_the_step_says_what_the_script_reads_and_prints(self):
        step = cloud_runner.with_usage_step("go", SINCE)
        self.assertIn("reads the Claude Code session transcripts in this container (~/.claude/projects)", step)
        self.assertIn("prints only the token totals per model", step)
        self.assertNotIn("only reads this session's own transcript", step)

    def test_a_turn_without_the_step_costs_only_the_relay(self):
        log = "\n".join(ln for ln in LOG.splitlines() if "BOARD_USAGE" not in ln) + "\n"
        out, _ = self.run_main(log)
        self.assertFalse(any(e.get("type") == "turn.completed" for e in out))
        self.assertEqual(out[-1]["total_cost_usd"], 0.05)
        self.assertNotIn("board_usage", out[-1])


class Lines(unittest.TestCase):
    def test_cut_broken_or_strange_lines_give_nothing(self):
        for text in ["no mark", "BOARD_USAGE {\"turn\":{\"m\":[1,2", "BOARD_USAGE []", "BOARD_USAGE {\"all\":{}}"]:
            self.assertIsNone(cloud_runner.read_usage(text), text)
        got = cloud_runner.read_usage('x BOARD_USAGE {"turn":{"m":[1,2,3,4],"bad":[1,-2,3,4],"s":"x"},"all":{}}')
        self.assertEqual(got, {"turn": {"m": [1, 2, 3, 4]}, "all": {}})

    def test_a_model_without_a_price_is_counted_at_no_cost(self):
        self.assertEqual(cloud_runner.model_cost({"claude-unknown": [10**6, 10**6, 0, 0]}), 0.0)
        self.assertAlmostEqual(cloud_runner.model_cost({"claude-opus-5-5": [10**6, 10**6, 10**6, 10**6]}), 4 + 20 + 5 + 0.2)


if __name__ == "__main__":
    unittest.main()
