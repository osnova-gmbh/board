"""T465: a restart never hurts the runs that go on through it (docs/plans/restarts-never-hurt.md, part 4).

One restart of a throwaway board on a copy of the data, with eight live fake runs (tests/restart_e2e.py): their
questions go through the real permission bridge and the real command hook while the board restarts under them. Each
test below is one row of that check, so a failure names what a restart broke: a refusal, a run started twice, a log
read again from its start, a slow start. The restart itself runs once for the whole file (about 10 s).
Linux only: the runs' marks and start times are read from /proc, as the board reads them there.
Run:  python -m pytest tests/test_restart_never_hurts.py -q      (or python -I tests/restart_e2e.py for the table)
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import restart_e2e

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                reason="Linux only: the runs' marks and start times come from /proc")


@pytest.fixture(scope="module")
def check():
    c = restart_e2e.Check()
    c.run()
    print(c.table())
    return {name: (ok, evidence) for name, ok, evidence in c.rows}, c


def row(check, name):
    rows, c = check
    if "harness" in rows and not rows["harness"][0]:
        pytest.fail("the check itself did not work: " + rows["harness"][1] + f" (folder {c.root})", pytrace=False)
    got = next((v for k, v in rows.items() if k.startswith(name)), None)
    assert got is not None, f"no row {name!r}: {list(rows)}"
    ok, evidence = got
    assert ok, f"{name}: {evidence} (folder {c.root})"


def test_the_check_itself_worked(check):
    """The board started, the fake runs ran, the restart happened and some questions went out in its window."""
    row(check, "harness")


def test_the_new_board_answers_within_10_s(check):
    row(check, "startup")


def test_every_run_goes_on_as_the_threads_run(check):
    """Re-attached (or adopted): same process, same run id, still "running"."""
    row(check, "runs kept")


def test_no_thread_gets_a_second_run(check):
    row(check, "one run per thread")


def test_no_question_is_refused_or_left_without_an_answer(check):
    row(check, "no refusals")
    row(check, "all answered")


def test_a_go_ahead_still_lets_the_step_through(check):
    row(check, "go-ahead kept")


def test_logs_are_not_read_again_from_their_start(check):
    row(check, "no re-read")
    row(check, "live text once")


def test_each_result_is_recorded_once(check):
    row(check, "results once")


if __name__ == "__main__":
    raise SystemExit(pytest.main(["-q", __file__]))
