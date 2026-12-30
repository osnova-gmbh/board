"""Edge cases of the offline cycle report (scripts/cycle_time_report.py over board.measurements and board.cycle):
an empty board, threads and runs that lack timestamps or tokens, aggregation across engines and sizes, and a
snapshot that is never written to. Every case runs the real script against a real SQLite board.db and ledgers.
"""
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
SCRIPT = HERE / "scripts" / "cycle_time_report.py"
BASE = 1_767_225_600
MIN = 60
ENGINES = ("antigravity", "claude", "codex")
SIZES = ("tiny", "small", "medium", "large")
LIFECYCLE = ("requestedAt", "firstStartedAt", "firstPrAt", "mergedAt")

_WRITER = """
import json, sys
from pathlib import Path
from board.db import SqliteBoardStore
payload = json.load(sys.stdin)
SqliteBoardStore(Path(payload["db"])).write_state(
    {"threads": {t["id"]: t for t in payload["threads"]}, "messages": [], "permissions": []})
"""


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def thread(n, minutes=20, **overrides):
    """A work thread requested at BASE and rejected `minutes` later; `overrides` set or (as None) drop a field."""
    body = {"id": f"T{n}", "uuid": f"00000000-0000-4000-8000-{n:012d}", "kind": "work", "status": "done",
            "created": iso(BASE), "requestedAt": BASE, "receivedAt": BASE + MIN, "firstStartedAt": BASE + 2 * MIN,
            "outcome": "rejected", "rejectedAt": BASE + minutes * MIN, "closedAt": BASE + minutes * MIN}
    body.update(overrides)
    return {k: v for k, v in body.items() if v is not None}


def start(run, tid, engine, size, at, tier="normal"):
    return {"ev": "start", "run": run, "thread": tid, "kind": "work", "engine": engine, "serviceTier": tier,
            "size": size, "sizeSource": "triage", "at": BASE + at * MIN}


def end(run, at, tokens=None):
    row = {"ev": "end", "run": run, "end": BASE + at * MIN, "outcome": "answered"}
    return {**row, "tokens": tokens} if tokens is not None else row


def make_snapshot(root, name, threads, ledger):
    data = root / name
    data.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "BOARD_DATA"}
    env.update(BOARD_DATA=str(root / (name + "-scratch")), BOARD_DOTENV="0")
    subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(HERE)!r})\n{_WRITER}"],
                   input=json.dumps({"db": str(data / "board.db"), "threads": threads}), env=env, text=True,
                   check=True, timeout=90)
    shutil.rmtree(root / (name + "-scratch"), ignore_errors=True)
    (data / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ledger), encoding="utf-8")
    (data / "decisions-2026-01.jsonl").write_text("", encoding="utf-8")
    return data


def run_report(data, *flags, tmp=None):
    env = {k: v for k, v in os.environ.items() if k != "BOARD_DATA"}
    if tmp is not None:
        env.update(TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp))
    return subprocess.run([sys.executable, "-I", str(SCRIPT), "--data", str(data), *flags], env=env, timeout=90,
                          capture_output=True, text=True)


def refuse_constant(name):
    raise AssertionError(f"{name} in report output")


def load(result):
    """Parse the report strictly: NaN and Infinity are not JSON, and no float may be non-finite."""
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout, parse_constant=refuse_constant)
    stack = [report]
    while stack:
        item = stack.pop()
        if isinstance(item, float):
            assert math.isfinite(item), item
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return report


def engine_row(report, name):
    [row] = [e for e in report["engines"] if e["engine"] == name]
    return row


def all_cells(report):
    return [c for e in report["engines"] for c in e["cells"]]


@pytest.fixture
def root(tmp_path):
    return tmp_path


# ---- empty and incomplete boards ---------------------------------------------------------------------------------

def test_empty_board_reports_zero_in_every_view(root):
    data = make_snapshot(root, "empty", [], [])
    plain = load(run_report(data))
    assert plain["episodes"] == 0 and plain["groups"] == []
    split = load(run_report(data, "--by-engine", "--json"))
    assert split["episodes"] == 0 and split["mixedEngineEpisodes"] == 0
    assert [e["engine"] for e in split["engines"]] == ["claude", "codex", "antigravity"]
    for row in split["engines"]:
        assert (row["status"], row["cells"], row["starts"], row["tokens"], row["activeMinutes"]) == ("not measured", [], 0, None, None)
        assert row["pooledTokensPerMinute"] is None and row["pooledMinutesPerMillionTokens"] is None
    assert split["reconciliation"] == {"ok": True, "problems": [], "cellsChecked": 0}
    table = run_report(data, "--by-engine")
    assert table.returncode == 0, table.stderr
    assert "episodes 0" in table.stdout and "reconciliation ok" in table.stdout


def test_missing_ledgers_are_the_same_as_empty_ledgers(root):
    data = make_snapshot(root, "no-ledgers", [thread(1)], [])
    (data / "usage.jsonl").unlink()
    (data / "decisions-2026-01.jsonl").unlink()
    report = load(run_report(data, "--by-engine", "--json"))
    assert report["episodes"] == 1
    assert all(row["status"] == "not measured" for row in report["engines"])


def test_unusable_ledger_lines_are_skipped_not_fatal(root):
    data = make_snapshot(root, "junk-ledger", [thread(1)], [])
    good = [start("c1", "T1", "claude", "small", 2), end("c1", 12, 5000)]
    (data / "usage.jsonl").write_text("{broken\n[]\n\n42\n\"text\"\n" + "".join(json.dumps(r) + "\n" for r in good) + '{"ev": "end", "run"',
                                      encoding="utf-8")
    report = load(run_report(data, "--by-engine", "--json"))
    cell = engine_row(report, "claude")["cells"][0]
    assert (cell["starts"], cell["measuredRuns"], cell["tokens"]) == (1, 1, 5000)


@pytest.mark.parametrize("missing", [(), *[(k,) for k in LIFECYCLE], LIFECYCLE])
def test_threads_missing_lifecycle_timestamps_never_crash_or_emit_non_numbers(root, missing):
    row = thread(1, **dict.fromkeys(missing))
    ledger = [start("c1", "T1", "claude", "small", 2), end("c1", 12, 6000)]
    data = make_snapshot(root, "missing-" + "-".join(missing or ("none",)), [row], ledger)
    plain = load(run_report(data))
    split = load(run_report(data, "--by-engine", "--json"))
    assert split["reconciliation"]["ok"], split["reconciliation"]
    assert plain["episodes"] == split["episodes"]
    # the run's own measurements do not depend on the thread's lifecycle stamps
    cell = engine_row(split, "claude")["cells"][0]
    assert (cell["starts"], cell["measuredRuns"], cell["tokens"], cell["activeMinutes"]) == (1, 1, 6000, 10)
    shown = run_report(data, "--by-engine")
    assert shown.returncode == 0, shown.stderr
    assert "nan" not in shown.stdout.lower() and "inf" not in shown.stdout.lower()


def test_a_thread_never_requested_is_outside_a_dated_window_but_inside_the_open_one(root):
    data = make_snapshot(root, "unrequested", [thread(1, requestedAt=None), thread(2)],
                         [start("c1", "T2", "claude", "small", 2), end("c1", 12, 100)])
    assert load(run_report(data, "--json"))["episodes"] == 2
    windowed = load(run_report(data, "--json", "--from", iso(BASE - 3600), "--to", iso(BASE + 3600)))
    assert windowed["episodes"] == 1


def test_a_thread_with_no_launch_has_no_end_to_end_and_status_not_measured(root):
    data = make_snapshot(root, "no-launch", [thread(1, firstStartedAt=None)], [])
    report = load(run_report(data, "--by-engine", "--json"))
    assert all(row["starts"] == 0 and row["tokens"] is None for row in report["engines"])
    assert report["reconciliation"]["ok"]


# ---- zero and unreported tokens ----------------------------------------------------------------------------------

def test_zero_tokens_and_zero_duration_do_not_divide_by_zero(root):
    ledger = [start("z1", "T1", "claude", "small", 2), end("z1", 12, 0),          # measured, zero tokens
              start("z2", "T1", "claude", "small", 3), end("z2", 3, 900),         # ends the minute it starts' clock reads
              start("z3", "T1", "claude", "small", 4), end("z3", 2, 900)]         # ends before it starts
    data = make_snapshot(root, "zeros", [thread(1)], ledger)
    report = load(run_report(data, "--by-engine", "--json"))
    cell = engine_row(report, "claude")["cells"][0]
    assert cell["starts"] == 3
    assert cell["tokens"] == 0 and cell["measuredRuns"] == 1
    assert cell["pooledTokensPerMinute"] == 0
    assert cell["pooledMinutesPerMillionTokens"] is None          # 10 minutes per zero tokens is unknown, not infinite
    assert cell["exclusions"] == {"invalidDuration": 2}
    row = engine_row(report, "claude")
    assert row["pooledMinutesPerMillionTokens"] is None and row["pooledTokensPerMinute"] == 0
    assert report["reconciliation"]["ok"]
    assert "-" in run_report(data, "--by-engine").stdout


@pytest.mark.parametrize("tokens", [None, "many", "9", -5, float("inf"), [1], {"in": 1}])
def test_unreported_or_unusable_tokens_are_named_unreported(root, tokens):
    finish = end("u1", 12)
    if tokens is not None:
        finish["tokens"] = tokens
    data = make_snapshot(root, "tokens-" + type(tokens).__name__, [thread(1)], [start("u1", "T1", "antigravity", "large", 2), finish])
    report = load(run_report(data, "--by-engine", "--json"))
    row = engine_row(report, "antigravity")
    [cell] = row["cells"]
    assert (row["status"], row["tokens"], row["activeMinutes"], row["pooledTokensPerMinute"]) == ("unreported", None, None, None)
    assert (cell["status"], cell["starts"], cell["measuredRuns"], cell["tokens"]) == ("unreported", 1, 0, None)
    assert cell["exclusions"] == {"tokensUnreported": 1}
    assert cell["perRun"]["tokensPerMinute"]["n"] == 0 and cell["perRun"]["tokensPerMinute"]["median"] is None
    assert report["reconciliation"]["ok"]


def test_a_run_that_never_ended_is_counted_as_a_start_only(root):
    data = make_snapshot(root, "never-ended", [thread(1)], [start("n1", "T1", "codex", "medium", 2)])
    report = load(run_report(data, "--by-engine", "--json"))
    [cell] = engine_row(report, "codex")["cells"]
    assert (cell["starts"], cell["measuredRuns"], cell["tokens"], cell["exclusions"]) == (1, 0, None, {"endUnreported": 1})
    assert cell["status"] == "unreported"


def test_a_cycle_with_no_runs_at_all_is_an_unreported_engine_not_a_crash(root):
    data = make_snapshot(root, "threads-only", [thread(1), thread(2, 40)], [])
    report = load(run_report(data, "--by-engine", "--json"))
    assert report["episodes"] == 2
    names = [e["engine"] for e in report["engines"]]
    assert names[:3] == ["claude", "codex", "antigravity"]
    assert report["reconciliation"]["ok"]


# ---- aggregation across engines and sizes ------------------------------------------------------------------------

@pytest.fixture
def fleet(root):
    """Three engines x four sizes, one thread each (T1..T12); run lengths and token counts are all distinct."""
    threads, ledger, expected = [], [], {}
    n = 0
    for engine in ENGINES:
        for size in SIZES:
            n += 1
            minutes, tokens = 5 + 5 * n, 1000 * n
            threads.append(thread(n, 30 + n))
            ledger += [start(f"r{n}", f"T{n}", engine, size, 2), end(f"r{n}", 2 + minutes, tokens)]
            expected[engine, size] = dict(thread=n, minutes=minutes, tokens=tokens, e2e=30 + n)
    data = make_snapshot(root, "fleet", threads, ledger)
    return data, expected


def test_every_engine_and_size_gets_its_own_cell_with_exact_figures(fleet):
    data, expected = fleet
    report = load(run_report(data, "--by-engine", "--json"))
    assert report["episodes"] == 12 and report["mixedEngineEpisodes"] == 0
    assert report["reconciliation"] == {"ok": True, "problems": [], "cellsChecked": 4}   # one per tier x size group, not per engine
    assert sorted(e["engine"] for e in report["engines"]) == sorted(ENGINES)
    for engine in ENGINES:
        row = engine_row(report, engine)
        assert row["status"] == "measured" and len(row["cells"]) == 4
        by_size = {c["complexity"]: c for c in row["cells"]}
        assert sorted(by_size) == sorted(SIZES)
        for size in SIZES:
            want, cell = expected[engine, size], by_size[size]
            assert (cell["threads"], cell["starts"], cell["measuredRuns"]) == (1, 1, 1)
            assert (cell["tokens"], cell["activeMinutes"]) == (want["tokens"], want["minutes"])
            assert cell["pooledTokensPerMinute"] == pytest.approx(want["tokens"] / want["minutes"])
            assert cell["pooledMinutesPerMillionTokens"] == pytest.approx(want["minutes"] * 1e6 / want["tokens"])
            assert cell["endToEndMinutes"]["median"] == want["e2e"] == cell["endToEndMinutes"]["p90"]
        assert row["tokens"] == sum(expected[engine, s]["tokens"] for s in SIZES)
        assert row["activeMinutes"] == sum(expected[engine, s]["minutes"] for s in SIZES)
        assert row["pooledTokensPerMinute"] == pytest.approx(row["tokens"] / row["activeMinutes"])
        assert row["starts"] == row["measuredRuns"] == row["episodes"] == 4


def test_engine_totals_equal_the_unsplit_report_totals(fleet):
    data, _ = fleet
    split = load(run_report(data, "--by-engine", "--json"))
    plain = load(run_report(data, "--json"))
    for key in ("starts", "measuredRuns", "tokens"):
        assert sum(e[key] or 0 for e in split["engines"]) == sum(g["burn"][key] or 0 for g in plain["groups"])
    assert plain["episodes"] == split["episodes"] == 12
    assert sorted({g["complexity"] for g in plain["groups"]}) == sorted(SIZES)


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_filter_keeps_only_that_engine_and_still_reconciles(fleet, engine):
    data, expected = fleet
    report = load(run_report(data, "--by-engine", "--json", "--engine", engine))
    assert [e["engine"] for e in report["engines"]] == [engine]
    assert report["engines"][0]["tokens"] == sum(expected[engine, s]["tokens"] for s in SIZES)
    assert report["reconciliation"]["ok"]


@pytest.mark.parametrize("size", SIZES)
def test_size_filter_keeps_one_complexity_across_all_engines(fleet, size):
    data, _ = fleet
    report = load(run_report(data, "--by-engine", "--json", "--size", size))
    assert {c["complexity"] for c in all_cells(report)} == {size}
    assert sorted(e["engine"] for e in report["engines"] if e["cells"]) == sorted(ENGINES)
    assert report["reconciliation"]["ok"]


def test_json_output_is_identical_with_and_without_the_json_flag_for_the_plain_report(fleet):
    data, _ = fleet
    assert json.loads(run_report(data).stdout) == json.loads(run_report(data, "--json").stdout)


def test_table_has_one_line_per_cell_plus_header_and_footer(fleet):
    data, _ = fleet
    lines = run_report(data, "--by-engine").stdout.splitlines()
    assert len(lines) == 1 + 12 + 1
    assert lines[0].split()[0] == "engine" and lines[-1].startswith("episodes 12")
    for engine in ENGINES:
        assert sum(line.startswith(engine) for line in lines) == 4


def test_a_mixed_engine_thread_is_counted_once_and_flagged(root):
    ledger = [start("m1", "T1", "claude", "small", 2), end("m1", 6, 1000),
              start("m2", "T1", "codex", "small", 7), end("m2", 12, 2000),
              start("a1", "T2", "antigravity", "tiny", 2), end("a1", 5, None)]
    data = make_snapshot(root, "mixed", [thread(1), thread(2)], ledger)
    report = load(run_report(data, "--by-engine", "--json"))
    assert report["episodes"] == 2 and report["mixedEngineEpisodes"] == 1
    assert sum(e["episodes"] for e in report["engines"]) == 1
    assert sum(e["starts"] for e in report["engines"]) == 3
    assert report["reconciliation"]["ok"]


def test_an_unknown_engine_filter_value_reads_not_measured(root):
    data = make_snapshot(root, "unknown-engine", [thread(1)], [start("c1", "T1", "claude", "small", 2), end("c1", 12, 100)])
    report = load(run_report(data, "--by-engine", "--json", "--engine", "gpt"))
    assert [(e["engine"], e["status"], e["cells"]) for e in report["engines"]] == [("gpt", "not measured", [])]


def test_an_engine_name_outside_the_known_three_still_gets_a_row(root):
    data = make_snapshot(root, "extra-engine", [thread(1)], [start("p1", "T1", "pi", "small", 2), end("p1", 12, 2400)])
    report = load(run_report(data, "--by-engine", "--json"))
    assert engine_row(report, "pi")["tokens"] == 2400
    assert report["reconciliation"]["ok"]


# ---- the snapshot is read-only -----------------------------------------------------------------------------------

def fingerprint(folder):
    return {p.name: (p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(folder.iterdir())}


def test_the_report_never_writes_beside_the_snapshot(fleet):
    data, _ = fleet
    before = fingerprint(data)
    for flags in ((), ("--json",), ("--by-engine",), ("--by-engine", "--json"), ("--reconcile",)):
        assert run_report(data, *flags).returncode == 0, flags
        assert fingerprint(data) == before, flags


def test_a_read_only_snapshot_folder_and_files_still_report(fleet):
    data, _ = fleet
    if os.name == "nt":
        pytest.skip("POSIX permission bits")
    modes = {p: p.stat().st_mode for p in [data, *data.iterdir()]}
    try:
        for p in data.iterdir():
            p.chmod(0o444)
        data.chmod(0o555)
        report = load(run_report(data, "--by-engine", "--json"))
        assert report["episodes"] == 12 and report["reconciliation"]["ok"]
    finally:
        for p, mode in modes.items():
            p.chmod(mode)


def test_a_live_wal_database_is_untouched_and_its_uncheckpointed_rows_are_read(root):
    data = make_snapshot(root, "live", [thread(1), thread(2)], [start("c1", "T1", "claude", "small", 2), end("c1", 12, 5000)])
    window = ("--json", "--from", iso(BASE - 3600), "--to", iso(BASE + 3600))
    assert load(run_report(data, *window))["episodes"] == 2
    live = sqlite3.connect(data / "board.db")
    try:
        assert live.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        live.execute("PRAGMA wal_autocheckpoint=0")
        # T2 is re-requested a year later; that change lives only in the WAL, beside a database in use
        live.execute("UPDATE threads SET body_json = json_set(body_json, '$.requestedAt', ?) WHERE display_id = 'T2'", (BASE + 365 * 86400,))
        live.commit()
        assert (data / "board.db-wal").stat().st_size > 0, "fixture must leave the change only in the WAL"
        # a reader of a live WAL database registers in board.db-shm (the WAL's index, rebuilt from the WAL, no data):
        # the database and its WAL must stay byte for byte as they were, and no other file may appear
        data_files = lambda: {k: v for k, v in fingerprint(data).items() if k != "board.db-shm"}
        before = data_files()
        report = load(run_report(data, *window))
        assert data_files() == before
        assert report["episodes"] == 1, "a change that exists only in the WAL is part of the snapshot"
    finally:
        live.close()


def test_a_wal_less_database_gets_no_side_files(fleet):
    data, _ = fleet
    names = sorted(p.name for p in data.iterdir())
    assert not any(n.endswith(("-wal", "-shm", "-journal")) for n in names), names
    assert run_report(data, "--by-engine", "--json").returncode == 0
    assert sorted(p.name for p in data.iterdir()) == names


def test_temporary_copies_are_closed_and_removed_so_windows_can_delete_them(fleet, tmp_path_factory):
    data, _ = fleet
    scratch = tmp_path_factory.mktemp("report-tmp")
    for flags in (("--by-engine", "--json"), ("--json",), ("--by-engine", "--from", "yesterday")):
        run_report(data, *flags, tmp=scratch)
        assert list(scratch.iterdir()) == [], f"left behind after {flags}"
    # the snapshot itself can be removed straight away: no handle on board.db survives the run
    shutil.rmtree(data)
    assert not data.exists()


@pytest.mark.parametrize("content", [b"", b"this is not sqlite" * 30])
def test_an_empty_or_corrupt_database_exits_two_with_a_message(root, content):
    data = root / "bad-db"
    data.mkdir()
    (data / "board.db").write_bytes(content)
    for flags in ((), ("--by-engine",)):
        result = run_report(data, *flags)
        assert result.returncode == 2 and result.stdout == ""
        assert "board.db unavailable" in result.stderr


def test_a_database_that_is_a_directory_or_absent_exits_two(root):
    absent = root / "absent"
    absent.mkdir()
    assert run_report(absent).returncode == 2
    (absent / "board.db").mkdir()
    result = run_report(absent, "--by-engine")
    assert result.returncode == 2 and "board.db unavailable" in result.stderr


# ---- board/cycle.py reducers on degenerate input -----------------------------------------------------------------

_CYCLE_PROBE = """
import json, os, sys, tempfile
os.environ.update(BOARD_DATA=tempfile.mkdtemp(prefix="board-cycle-edges-"), BOARD_DOTENV="0")
sys.path.insert(0, sys.argv[1])
from board import cycle
from board.measurements import DAY
episode = dict(thread="T1", episodeId="T1", states=[], progress=[], work=[], prs={}, reopened=False, created=100.0)
merge = dict(metric="merge", at=150.0, repo="r", pr=1)
quota = dict(metric="quota", at=5.0, used=0.5, reset=7 * DAY, start=0.0, provider="Claude", pool="p", family="f")
out = {
    "empty": cycle.clocks([], [], 0, DAY),
    "empty_window": cycle.clocks([dict(episode, done=100.0)], [merge], 100, 100),
    "inverted_window": cycle.clocks([dict(episode, done=100.0)], [merge], 200, 100),
    "wip_empty": cycle.snapshot([], 1000),
    "wip_no_dimensions": cycle.snapshot([episode], 1000),
    "backtest_empty": cycle.backtest([], 1000),
    "quota_empty": cycle.quota([], 0, 1),
    "quota_single": cycle.quota([quota], 0, 10),
    "quota_same_instant": cycle.quota([quota, dict(quota, used=0.9)], 0, 10),
    "quota_flat": cycle.quota([quota, dict(quota, at=6.0)], 0, 10),
    "quota_rising": cycle.quota([quota, dict(quota, at=DAY // 2, used=0.6)], 0, DAY),
}
print(json.dumps(out, allow_nan=False))
"""


@pytest.fixture(scope="module")
def probe():
    result = subprocess.run([sys.executable, "-I", "-c", _CYCLE_PROBE, str(HERE)], capture_output=True, text=True, timeout=90,
                            env={k: v for k, v in os.environ.items() if k != "BOARD_DATA"})
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout, parse_constant=refuse_constant)


def test_delivery_rates_over_an_empty_or_inverted_window_are_unknown_not_a_crash(probe):
    for name in ("empty_window", "inverted_window"):
        for metric in ("mergedPerDay", "acceptedPerDay"):
            assert probe[name]["metrics"][metric]["value"] is None, (name, metric)
    assert probe["empty"]["metrics"]["mergedPerDay"]["samples"] == 0
    assert probe["empty"]["seconds"] == {}


def test_work_in_progress_and_backtest_of_nothing_is_empty(probe):
    assert probe["wip_empty"] == [] and probe["backtest_empty"] == []
    [item] = probe["wip_no_dimensions"]
    assert (item["phase"], item["bucket"], item["stalledAge"]) == ("unknown", "<1h", None)
    assert item["eta"]["pr"]["p50"] is None and item["eta"]["pr"]["status"] == "insufficient comparable history"


def test_quota_burn_is_only_computed_from_distinct_rising_readings(probe):
    assert probe["quota_empty"] == {"Claude": [], "Codex": [], "Gemini": []}
    for name in ("quota_single", "quota_same_instant"):
        [pool] = probe[name]["Claude"]
        assert pool["burn"] is None and pool["exhaustion"] is None, name
    [flat] = probe["quota_flat"]["Claude"]
    assert flat["burn"] == 0 and flat["exhaustion"] is None       # no consumption: it never runs out
    [pool] = probe["quota_rising"]["Claude"]
    assert pool["burn"] == pytest.approx(20, rel=1e-3)      # 10 points of the window in about half a day
    assert pool["target"] == pytest.approx(100 / 7)
    assert math.isfinite(pool["exhaustion"])
