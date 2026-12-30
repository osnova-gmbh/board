"""Token counts and day totals from real streams of 16 and 19 December 2026 (tests/fixtures/usage_streams/dec_2026_incident):
Antigravity (local session snapshots that cross midnight, cloud results), Codex (local exec session snapshots, Codex
Cloud), Claude (local result lines, cloud board_usage that crosses midnight). The logs are replayed through the real
TokenCount and usage.record_end into a throwaway ledger on disk, then read back with usage.load and tokenstats.window.
Expected numbers are written out here from the stream's own counters, not taken from the code under test.
Run:  python -I tests\\test_usage_real_streams.py
"""
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-real-streams-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, tokenstats, usage
assert config.DATA == TMP, "tests must never touch the real data folder"

FX = HERE / "tests" / "fixtures" / "usage_streams" / "dec_2026_incident"
RUNS = sorted((json.loads(line) for line in (FX / "runs.jsonl").read_text(encoding="utf-8").splitlines()),
              key=lambda d: d["at"])
BY_ID = {d["run"]: d for d in RUNS}

# What each run added, as (new input, output, cache read, cache write), worked out from the stream's own counters:
# - Antigravity local and Codex exec print the whole session's running total on every turn.completed (input includes the
#   cache reads), so a run's share is its snapshot minus the run before it: (input - cached, output, cached) each.
#   agylocal1 and codexlocal1 are the first runs of this excerpt: they book their whole snapshot, nothing is before them.
# - Antigravity cloud: result.usage, input without the cache reads.
# - Claude local: result.usage of the run (input, output, cache_read, cache_creation).
# - Claude cloud: result.board_usage.turn of the run ([input, output, cache write, cache read]).
# Codex Cloud and the two errored Claude runs of 16 December report no figures at all.
SHARE = {
    "agylocal1": (5_038_928, 170_080, 40_231_678, 0),      # the first snapshot of the excerpt, whole: input 45_270_606 - cached 40_231_678
    "agylocal2": (900_935, 11_868, 1_431_694, 0),          # 5_939_863 - 5_038_928, 181_948 - 170_080, 41_663_372 - 40_231_678
    "agylocal3": (483_363, 4_111, 478_745, 0),             # after midnight
    "agylocal4": (474_637, 2_343, 504_885, 0),
    "agycloud1": (24_171, 3_330, 136_877, 0),
    "agycloud2": (42_466, 2_463, 71_266, 0),               # the next morning, same session
    "codexlocal1": (9_478_081, 1_052_462, 456_648_456, 0),
    "codexlocal2": (38_238, 3_327, 1_728_948, 0),
    "codexlocal3": (59_348, 7_693, 3_924_699, 0),
    "claudelocal191": (12, 1_721, 248_916, 29_916),
    "claudelocal192": (14, 1_945, 301_787, 4_180),
    "claudelocal193": (20, 2_799, 523_317, 11_122),
    "claudecloud1": (4, 769, 289_026, 1_486),
    "claudecloud2": (5, 1_700, 894_017, 3_751),
    "claudecloud3": (6, 1_480, 618_327, 3_393),             # ends 00:00:39 on 20 December, started on the 19th
}
NO_FIGURES = ["codexcloud1", "codexcloud2", "claudelocal161", "claudelocal162"]

# The last cumulative counter each session printed: the sum of its runs' shares must be exactly this, never more.
SESSION_END = {
    "agylocal": (6_897_863, 188_402, 42_647_002),          # turn.completed of agylocal4: input 49_544_865 - cached 42_647_002
    "codexlocal": (9_575_667, 1_063_482, 462_302_103),     # turn.completed of codexlocal3: input 471_877_770 - cached 462_302_103
}

# Per UTC day (a run counts on the day it ended): (new input, cache write, output, cache read) by engine label.
DAY_ENGINES = {
    "2026-12-16": {"antigravity": (5_939_863, 0, 181_948, 41_663_372), "antigravity cloud": (24_171, 0, 3_330, 136_877),
                   "codex": (9_575_667, 0, 1_063_482, 462_302_103)},
    "2026-12-17": {"antigravity": (958_000, 0, 6_454, 983_630), "antigravity cloud": (42_466, 0, 2_463, 71_266)},
    "2026-12-19": {"claude": (46, 45_218, 6_465, 1_074_020), "claude cloud": (9, 5_237, 2_469, 1_183_043)},
    "2026-12-20": {"claude cloud": (6, 3_393, 1_480, 618_327)},
}
DAY_WITHOUT_FIGURES = {"2026-12-16": 4, "2026-12-17": 0, "2026-12-19": 0, "2026-12-20": 0}
DAY_RUNS = {"2026-12-16": 10, "2026-12-17": 3, "2026-12-19": 5, "2026-12-20": 1}


def utc_day(t):
    return datetime.datetime.fromtimestamp(t, datetime.UTC).strftime("%Y-%m-%d")


def day_bounds(day):
    lo = datetime.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=datetime.UTC).timestamp()
    return lo, lo + 86400


def lines_of(run_id):
    return [json.loads(x) for x in (FX / "logs" / f"{run_id}.jsonl").read_text(encoding="utf-8").splitlines()]


def stage_logs(folder):
    """The fixture logs under the names the board gives its own: <thread>-<run>.jsonl."""
    folder.mkdir(parents=True, exist_ok=True)
    for d in RUNS:
        shutil.copy(FX / "logs" / f"{d['run']}.jsonl", folder / f"{d['thread']}-{d['run']}.jsonl")
    return folder


def start_row(d):
    return {"ev": "start", "run": d["run"], "thread": d["thread"], "at": d["at"], "engine": d["engine"],
            "model": d["model"], "effort": d["effort"], "where": d["where"], "kind": d["kind"]}


def play(ledger):
    """Every run as the board writes it: a start line, the log's lines through TokenCount, then record_end. Only the clock
    is pinned (to the run's real end) so the end line carries the real time."""
    usage.LEDGER = ledger
    usage._tokens_filled = usage._spend_filled = usage._use_filled = False
    for d in RUNS:
        usage._append([start_row(d)])
        tc = usage.TokenCount(resumed_codex=d["engine"] == "codex")
        for ev in lines_of(d["run"]):
            tc.see(ev)
        with mock.patch.object(usage, "now_s", return_value=d["end"]):
            usage.record_end(d["run"], {"state": d["outcome"], "cost": d["cost"]}, tc)


def shares(rows):
    """Each run's own (new input, output, cache read, cache write) from a loaded ledger."""
    out = {}
    for rid, r in rows.items():
        use = r.get("use") or {}
        out[rid] = (sum(u["in"] for u in use.values()), sum(u["out"] for u in use.values()),
                    sum(u["cr"] for u in use.values()), sum(u["cw"] for u in use.values())) if use else None
    return out


class TheFixturesAreWhatTheyClaim(unittest.TestCase):
    def test_every_run_has_a_stream_and_the_figures_here_cover_all_of_them(self):
        self.assertEqual(sorted(BY_ID), sorted([*SHARE, *NO_FIGURES]))
        for d in RUNS:
            self.assertEqual(lines_of(d["run"])[0]["type"], "board.run", d["run"])
        self.assertEqual({utc_day(d["end"]) for d in RUNS}, set(DAY_ENGINES) | {"2026-12-16"})

    def test_the_day_figures_are_the_sum_of_the_run_shares(self):
        label = lambda d: d["engine"] + (" cloud" if d["where"] == "cloud" else "")
        sums = {}
        for rid, (n, o, cr, cw) in SHARE.items():
            d = BY_ID[rid]
            cell = sums.setdefault(utc_day(d["end"]), {}).setdefault(label(d), [0, 0, 0, 0])
            for i, v in enumerate((n, cw, o, cr)):
                cell[i] += v
        self.assertEqual({day: {k: tuple(v) for k, v in by.items()} for day, by in sums.items()}, DAY_ENGINES)

    def test_a_session_adds_up_to_its_last_running_total_and_no_more(self):
        for case, (new, out, cached) in SESSION_END.items():
            own = [SHARE[d["run"]] for d in RUNS if d["case"].replace("-", "") == case]
            self.assertEqual((sum(s[0] for s in own), sum(s[1] for s in own), sum(s[2] for s in own)), (new, out, cached), case)
            last = [e for e in lines_of(f"{case}{len(own)}") if e["type"] == "turn.completed"][-1]["usage"]
            self.assertEqual((last["input_tokens"] - last["cached_input_tokens"], last["output_tokens"], last["cached_input_tokens"]),
                             (new, out, cached), case)

    def test_the_streams_hold_counters_and_structure_only(self):
        """No prompt, answer, path, address or name: every string in them is a type, an engine, a model or an anonymous id."""
        allowed_keys = {"type", "subtype", "engine", "model", "provider", "effort", "source", "kind", "case", "run", "thread",
                        "where", "outcome", "id", "thread_id", "session", "stop_reason"}
        seen = []

        def walk(o, key=None):
            if isinstance(o, dict):
                for k, v in o.items():
                    walk(v, k)
            elif isinstance(o, list):
                for v in o:
                    walk(v, key)
            elif isinstance(o, str):
                seen.append((key, o))
        for path in [FX / "runs.jsonl", *sorted((FX / "logs").glob("*.jsonl"))]:
            for line in path.read_text(encoding="utf-8").splitlines():
                walk(json.loads(line))
        self.assertTrue(seen)
        for key, value in seen:
            self.assertIn(key, allowed_keys, (key, value))
            self.assertLess(len(value), 40, (key, value))
            self.assertNotRegex(value, r"[\\/@:]", (key, value))


class RealStreamsThroughTheLedger(unittest.TestCase):
    ledger = TMP / "usage-real-streams.jsonl"

    @classmethod
    def setUpClass(cls):
        play(cls.ledger)
        cls.rows = usage.load()[0]

    def setUp(self):
        usage.LEDGER = self.ledger

    def test_each_run_books_its_own_share_once(self):
        got = shares(self.rows)
        for rid, expected in SHARE.items():
            self.assertEqual(got[rid], expected, rid)
        self.assertEqual([rid for rid in BY_ID if self.rows[rid].get("cum") is not False and got[rid] is not None], [])
        for rid in SHARE:
            d = BY_ID[rid]
            self.assertEqual(self.rows[rid]["tokens"], SHARE[rid][0] + SHARE[rid][3] + SHARE[rid][1], rid)
            self.assertEqual(self.rows[rid]["end"], d["end"], rid)

    def test_what_the_board_booked_that_day_is_what_the_replay_books(self):
        """booked_live: the figures the running board wrote on the day (not used to compute anything above). They differ
        only for the two runs that start this excerpt and book a whole session snapshot here, not the share of a long one."""
        for d in RUNS:
            live = d["booked_live"]
            if d["run"] in ("agylocal1", "codexlocal1"):
                self.assertGreater(self.rows[d["run"]]["tokens"], live["tokens"] * 5)
                continue
            if d["case"] == "codex-cloud":
                self.assertEqual(self.rows[d["run"]].get("tokens"), None)       # booked as 0 then, no figure now: see the Codex Cloud test
                continue
            self.assertEqual(self.rows[d["run"]].get("tokens"), live["tokens"], d["run"])
            self.assertEqual(self.rows[d["run"]].get("cum"), live["cum"], d["run"])

    def test_sessions_that_cross_midnight_add_up_to_the_last_running_total(self):
        got = shares(self.rows)
        local = [got[f"agylocal{i}"] for i in (1, 2, 3, 4)]
        self.assertEqual((sum(s[0] for s in local), sum(s[1] for s in local), sum(s[2] for s in local)), SESSION_END["agylocal"])
        codex = [got[f"codexlocal{i}"] for i in (1, 2, 3)]
        self.assertEqual((sum(s[0] for s in codex), sum(s[1] for s in codex), sum(s[2] for s in codex)), SESSION_END["codexlocal"])
        self.assertEqual(self.rows["agylocal4"]["sessionUse"]["gemini-4-neon"]["in"], SESSION_END["agylocal"][0])

    def test_per_day_totals_by_engine(self):
        for day, by_engine in DAY_ENGINES.items():
            lo, hi = day_bounds(day)
            win = tokenstats.window(self.rows, [], [], lo, hi)
            got = {}
            for row in win["rows"]:
                cell = got.setdefault(row["engine"], [0, 0, 0, 0])
                for i, k in enumerate(("new", "cacheWrite", "output", "cacheRead")):
                    cell[i] += row[k]
            self.assertEqual({k: tuple(v) for k, v in got.items()}, by_engine, day)
            totals = win["totals"]
            self.assertEqual((totals["new"], totals["cacheWrite"], totals["output"], totals["cacheRead"]),
                             tuple(sum(v[i] for v in by_engine.values()) for i in range(4)), day)
            self.assertEqual(totals["tokens"], totals["new"] + totals["cacheWrite"] + totals["output"], day)
            self.assertEqual((totals["runs"], win["runsWithoutFigures"]), (DAY_RUNS[day], DAY_WITHOUT_FIGURES[day]), day)

    def test_the_run_that_ends_after_midnight_counts_on_the_day_it_ended(self):
        lo, hi = day_bounds("2026-12-19")
        self.assertLess(BY_ID["claudecloud3"]["at"], hi)
        self.assertGreaterEqual(BY_ID["claudecloud3"]["end"], hi)
        on_19 = tokenstats.window(self.rows, [], [], lo, hi)["totals"]
        on_20 = tokenstats.window(self.rows, [], [], hi, hi + 86400)["totals"]
        self.assertEqual((on_19["runs"], on_20["runs"]), (5, 1))
        self.assertEqual(on_19["cacheRead"] + on_20["cacheRead"], sum(SHARE[f"claude{c}"][2] for c in ("local191", "local192", "local193", "cloud1", "cloud2", "cloud3")))
        both = tokenstats.window(self.rows, [], [], lo, hi + 86400)["totals"]
        self.assertEqual((both["new"], both["cacheWrite"], both["output"], both["cacheRead"]),
                         tuple(on_19[k] + on_20[k] for k in ("new", "cacheWrite", "output", "cacheRead")))

    def test_the_same_log_counted_twice_gives_the_same_figures(self):
        for d in RUNS:
            first, second = (usage.log_tokens(FX / "logs" / f"{d['run']}.jsonl", resumed_codex=d["engine"] == "codex")
                             for _ in range(2))
            self.assertEqual(first, second, d["run"])

    def test_the_helper_calls_in_a_claude_cloud_log_are_no_part_of_the_run(self):
        lines = lines_of("claudecloud3")
        self.assertEqual([e["kind"] for e in lines if e["type"] == "board.usage"], ["cloud-helper", "cloud-helper"])
        tc = usage.TokenCount()
        for e in lines:
            tc.see(e)
        self.assertEqual(shares({"r": tc.fields()})["r"], SHARE["claudecloud3"])


class ReplayAndReopen(unittest.TestCase):
    def test_reading_the_ledger_again_adds_nothing_and_changes_nothing(self):
        ledger = TMP / "usage-reopen.jsonl"
        logs = stage_logs(TMP / "reopen-logs")
        play(ledger)
        before = usage.load()[0]
        before_shares = shares(before)
        before_resolved = usage.resolve_own_runs(before)
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
        size = ledger.stat().st_size
        self.assertEqual(shares(usage.load()[0]), before_shares)
        usage._tokens_filled = usage._spend_filled = usage._use_filled = False        # as a restart does
        usage._reconcile_v2_ledger = ""
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
        self.assertEqual(ledger.stat().st_size, size)                                  # the second pass writes nothing
        after = usage.load()[0]
        self.assertEqual(shares(after), before_shares)
        self.assertEqual(usage.resolve_own_runs(after), before_resolved)
        kinds = [json.loads(x)["ev"] for x in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((kinds.count("start"), kinds.count("end")), (len(RUNS), len(RUNS)))   # no run twice
        self.assertEqual(kinds.count("update"), 0)

    def test_a_fresh_process_reading_the_file_gets_the_same_totals(self):
        ledger = TMP / "usage-fresh-process.jsonl"
        play(ledger)
        here = shares(usage.load()[0])
        code = ("import json, pathlib, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from board import usage, tokenstats\n"
                "usage.LEDGER = pathlib.Path(sys.argv[2])\n"
                "rows = usage.load()[0]\n"
                "lo = float(sys.argv[3])\n"
                "win = tokenstats.window(rows, [], [], lo, lo + 86400)['totals']\n"
                "print(json.dumps({'tokens': {k: r.get('tokens') for k, r in rows.items()}, 'day': [win['new'], win['cacheWrite'], win['output'], win['cacheRead']]}))\n")
        lo = day_bounds("2026-12-16")[0]
        done = subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(ledger), str(lo)], capture_output=True, text=True,
                              timeout=120, env={**os.environ, "BOARD_DATA": str(TMP / "fresh-process-data")})
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        out = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(out["tokens"], {k: r.get("tokens") for k, r in usage.load()[0].items()})
        self.assertEqual(out["day"], [sum(v[i] for v in DAY_ENGINES["2026-12-16"].values()) for i in (0, 1, 2, 3)])
        self.assertEqual({k: v for k, v in here.items() if v}, {k: SHARE[k] for k in SHARE})

    def test_every_ledger_line_written_twice_still_counts_each_run_once(self):
        ledger = TMP / "usage-doubled.jsonl"
        play(ledger)
        once = shares(usage.load()[0])
        text = ledger.read_text(encoding="utf-8")
        ledger.write_text(text + text, encoding="utf-8")
        self.assertEqual(shares(usage.load()[0]), once)

    def test_a_ledger_that_kept_no_figures_gets_the_same_ones_back_from_the_logs_once(self):
        ledger = TMP / "usage-no-figures.jsonl"
        logs = stage_logs(TMP / "no-figures-logs")
        rows = []
        for d in RUNS:
            rows += [start_row(d), {"ev": "end", "run": d["run"], "end": d["end"], "outcome": d["outcome"], "cost": d["cost"]}]
        rows += [{"ev": marker} for marker in ("backfill", "tokens-filled", "spend-filled")]
        ledger.write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")
        usage.LEDGER = ledger
        usage._tokens_filled = usage._spend_filled = usage._use_filled = False
        usage._reconcile_v2_ledger = ""
        with mock.patch.object(config, "LOGS", logs):
            usage.ensure_backfill()
            size = ledger.stat().st_size
            usage.ensure_backfill()
            usage._use_filled = False
            usage._repair_sessions()
        self.assertEqual(ledger.stat().st_size, size)
        got = shares(usage.load()[0])
        for rid, expected in SHARE.items():
            self.assertEqual(got[rid], expected, rid)
        text = ledger.read_text(encoding="utf-8")
        self.assertEqual((text.count('"use-filled"'), text.count('"session-deltas"')), (1, 1))


class CodexCloud(unittest.TestCase):
    """Native Codex Cloud, as `codex exec --cloud --json` printed it on 16 December: a finished stream whose only usage
    record is all zeros. Board books no figures for it (not zero, not a guess)."""
    ledger = TMP / "usage-codex-cloud.jsonl"

    def test_the_streams_are_complete_so_the_zero_is_what_codex_reported(self):
        for rid in ("codexcloud1", "codexcloud2"):
            d = BY_ID[rid]
            types = [e["type"] for e in lines_of(rid)]
            self.assertEqual((d["engine"], d["where"], d["outcome"]), ("codex", "cloud", "answered"))
            self.assertIn("board.cloud", types)
            self.assertEqual(types[types.index("board.cloud") + 1:][:1], ["turn.started"])
            self.assertIn("agent_message", [e.get("item", {}).get("type") for e in lines_of(rid)])
            self.assertEqual(types[-3:], ["turn.completed", "board.remote-request", "board.finished"])
            self.assertEqual([e for e in lines_of(rid) if e["type"] == "board.remote-request"][-1]["pending"], False)
            done = [e for e in lines_of(rid) if e["type"] == "turn.completed"]
            self.assertEqual(len(done), 1)
            self.assertEqual(sorted(done[0]["usage"]), ["cache_write_input_tokens", "cached_input_tokens", "input_tokens",
                                                       "output_tokens", "reasoning_output_tokens"])
            self.assertEqual(set(done[0]["usage"].values()), {0})
            self.assertNotIn("token_count", types)

    def test_the_parser_and_the_ledger_book_no_figures_for_it(self):
        usage.LEDGER = self.ledger
        usage._tokens_filled = usage._spend_filled = usage._use_filled = False
        for rid in ("codexcloud1", "codexcloud2"):
            d = BY_ID[rid]
            expected = {"usageStatus": "unreported", "usageReason": "cloud zero placeholder"}
            self.assertEqual(usage.log_tokens(FX / "logs" / f"{rid}.jsonl", resumed_codex=True), expected)
            usage._append([start_row(d)])
            tc = usage.TokenCount(resumed_codex=True)
            for ev in lines_of(rid):
                tc.see(ev)
            self.assertEqual(tc.fields(), expected)
            with mock.patch.object(usage, "now_s", return_value=d["end"]):
                usage.record_end(rid, {"state": "answered", "cost": None}, tc)
        rows = usage.load()[0]
        for rid in ("codexcloud1", "codexcloud2"):
            row = rows[rid]
            self.assertNotIn("tokens", row)
            self.assertNotIn("use", row)
            self.assertNotIn("spend", row)
            self.assertEqual((row["usageStatus"], row["usageReason"]), ("unreported", "cloud zero placeholder"))
            self.assertEqual(row["outcome"], "answered")
        lo, hi = day_bounds("2026-12-16")
        win = tokenstats.window(rows, [], [], lo, hi)
        self.assertEqual((win["runsWithoutFigures"], win["runsWithoutFiguresByEngine"]), (2, {"codex cloud": 2}))
        self.assertEqual((win["totals"]["tokens"], win["totals"]["spend"], win["rows"]), (None, None, []))
        self.assertEqual((win["coverage"][0]["unreported"], win["coverage"][0]["reported"]), (2, 0))

    def test_a_cloud_stream_that_never_completed_is_no_more_a_zero(self):
        """What a missing completion (or a failed login) looks like: the same empty result, so a zero is never proven by
        the absence of a log; only the finished stream above says the usage was zero."""
        for cut in ("turn.completed", "board.cloud"):
            events = [e for e in lines_of("codexcloud1")]
            events = events[:[e["type"] for e in events].index(cut)]
            tc = usage.TokenCount(resumed_codex=True, engine="codex", where="cloud")
            for ev in events:
                tc.see(ev)
            self.assertEqual(tc.fields(), {"usageStatus": "unreported", "usageReason": "no token counters"}, cut)

    def test_explicit_local_zero_and_cache_only_cloud_are_measured(self):
        local = usage.TokenCount(engine="codex", where="local", model="gpt-5", service_tier="normal")
        local.see({"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}})
        self.assertEqual((local.fields()["tokens"], local.fields()["spend"], local.fields()["usageStatus"]), (0, 0.0, "reported"))
        cloud = usage.TokenCount(engine="codex", where="cloud")
        for ev in lines_of("codexcloud1"):
            cloud.see(ev)
        cloud.see({"type": "turn.completed", "usage": {"input_tokens": 5, "cached_input_tokens": 5, "output_tokens": 0}})
        self.assertEqual((cloud.fields()["tokens"], cloud.fields()["processedTokens"], cloud.fields()["usageStatus"]), (0, 5, "reported"))


if __name__ == "__main__":
    unittest.main()
