"""Run behavior sentinels against disposable copies of committed HEAD."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
JS = "static/board.js"
ROW = "index_ui.py::WorkingTab::test_done_row_ignores_stale_fields"
PAGE = "page_payload.py::PageState::test_done_threads_lazy_load_messages_and_strip_internal_fields"
STDIN = "security.py::PromptsOnStdin::test_engine_and_summary_prompts_go_on_stdin"


class Mutation(NamedTuple):
    name: str
    file: str
    old: str
    new: str
    test: str


MUTATIONS = [
    Mutation("M01 stale needs", JS, 't.status==="done"||nothing(t.needs)', 'nothing(t.needs)', ROW),
    Mutation("M02 stale complete", JS, 't.status!=="done"&&t.complete?', 't.complete?', ROW),
    Mutation("M03 rising cost", JS, '"tokens per thread",false', '"tokens per thread",true',
             "index_ui.py::Dashboard::test_rising_turns_and_tokens_are_bad"),
    Mutation("M04 review title", JS, 'if(p&&p.title)', 'if(false)', "index_ui.py::WorkingTab::test_review_title_includes_parent"),
    Mutation("M05 closed panel", JS, 't.complete && !isOrch(t) && t.status!=="done"', 't.complete && !isOrch(t)',
             "board_menu.py::NotDoneYet::test_page_offers_no_accept_on_a_closed_thread"),
    Mutation("M06 stuck send", JS, 'finally{ sending=false;', 'finally{ sending=true;',
             "send_never_hangs.py::PageNeverStuck::test_send_button_and_box_never_depend_on_a_running_thread"),
    Mutation("M09 leaked fields", "board/payload.py", " if k not in THREAD_INTERNAL", "", PAGE),
    Mutation("M10 stale timestamp", "board/payload.py", 'nt["updated"] = done_last[tid]', 'pass', PAGE),
    Mutation("M11 eager history", "board/payload.py", 'if t.get("status") == "done" and tid != "ORCH":', "if False:", PAGE),
    Mutation("M12 unknown event", "board/orch.py", "events.EVENT_WORDS.get(str(e.get('decision', '')), str(e.get('decision') or 'event'))",
             "events.EVENT_WORDS[e['decision']]", "fuzz_invariants.py::test_flush_unknown_events"),
    Mutation("M13 ignore origin", "board/web.py", 'if self.headers.get("Origin") not in ORIGINS:', 'if False:', "fuzz_invariants.py::test_http"),
    Mutation("M14 accept wrong cookie", "board/web.py", "bool(got) and hmac.compare_digest(got.encode(), config.SESSION.encode())",
             "bool(got)", "fuzz_invariants.py::test_http"),
    Mutation("M15 outside reads", "board/permissions.py", 'return t == b or t.startswith(b.rstrip("\\\\/") + os.sep)', 'return True',
             "security.py::ReadsAndSecrets::test_reads_outside_the_folder_get_a_card"),
    Mutation("M16 stale stats", "board/web.py", "payload.feed.stats_version, *versions,", "0, *versions,", "stats.py::StatsCache"),
    Mutation("M17 ignore approval", "board/useronly.py", "def affirms_user_only(text: str | None) -> bool:",
             "def affirms_user_only(text: str | None) -> bool:\n    return False", "user_only_gates.py::GatedByTheUsersYes"),
    Mutation("M18 ignore prose", "board/textrules.py", "return _prose_hits(answer, OPEN_IN_PROSE)", 'return ""', "open_in_prose.py::OpenInProse"),
    Mutation("M19 closed question", "board/status.py", 'tid == "ORCH" or t.get("status") == "done" or t.get("deciding")',
             'tid == "ORCH" or t.get("deciding")', "open_in_prose.py::OpenInProse::test_done_clears_a_stale_question"),
    Mutation("M20 lost prompt", "board/decider.py", "claude.ENGINE.ask(prompt, cwd", 'claude.ENGINE.ask("", cwd', STDIN),
    Mutation("M21 stranded intake", "board/app.py", 'msg.get("state") not in ("running", "intake")', 'msg.get("state") != "running"',
             "startup_reconcile.py"),
    Mutation("M23 one pass", "board/fence.py", "        s = t\n", "        return t\n", "fence.py::Helper::test_removal_reconstructs_outer_end"),
]


def check(root: Path, tests: list[str]) -> tuple[str, str]:
    with tempfile.TemporaryDirectory() as data:
        env = dict(os.environ, BOARD_POLICY="strict", BOARD_DATA=data, TMPDIR=data, PYTHONDONTWRITEBYTECODE="1",
                   PYTHONIOENCODING="utf-8")
        report = Path(data) / "pytest.xml"
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
                              f"--junitxml={report}", *["tests/test_" + t for t in tests]], cwd=root, env=env,
                             encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        # A collection or fixture error must never earn a kill. Pytest also
        # records unittest subtest failures here, independent of console format.
        if report.exists():
            results = ET.parse(report)  # noqa: S314 - local pytest output in a fresh private directory
            if results.find(".//error") is None and results.find(".//skipped") is None:
                if run.returncode == 0:
                    return "PASSED", run.stdout
                if run.returncode == 1 and results.find(".//failure") is not None:
                    return "FAILED", run.stdout
        return "ERROR", run.stdout


def evaluate(source, mutation):
    row = dict(name=mutation.name, file=mutation.file, test=mutation.test)
    with tempfile.TemporaryDirectory() as tmp:
        root = shutil.copytree(source, Path(tmp) / "board")
        path = root / mutation.file
        original = path.read_text(encoding="utf-8")
        if original.count(mutation.old) != 1:
            return dict(row, status="ERROR", detail="expected exactly one mutation site")
        path.write_text(original.replace(mutation.old, mutation.new), encoding="utf-8")
        try:
            status, output = check(root, [mutation.test])
        except subprocess.TimeoutExpired:
            return dict(row, status="ERROR", detail="pytest timed out")
        if status == "PASSED":
            return dict(row, status="SURVIVED")
        if status == "FAILED":
            return dict(row, status="KILLED")
        return dict(row, status="ERROR", detail=output[-1200:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--min-kill", type=float, default=85)
    args = parser.parse_args()
    if not shutil.which("node"):
        parser.error("node is required for JavaScript sentinels")
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "head.tar"
        source = Path(tmp) / "source"
        subprocess.run(["git", "archive", "-o", str(archive), "HEAD"], cwd=ROOT, check=True)
        with tarfile.open(archive) as tar:
            tar.extractall(source, filter="data")
        baseline, output = check(source, sorted({m.test for m in MUTATIONS}))
        if baseline != "PASSED":
            sys.exit("Unmodified HEAD failed:\n" + output)
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda m: evaluate(source, m), MUTATIONS))
    killed = sum(r["status"] == "KILLED" for r in rows)
    rate = 100 * killed / len(rows)
    print("| Sentinel | Target | Result |\n|---|---|---|")
    for row in rows:
        print(f"| {row['name']} | {row['file']} | {row['status']} |")
        if "detail" in row:
            print(row["name"], row["detail"], file=sys.stderr)
    print(f"\n**{killed}/{len(rows)} killed ({rate:.2f}%)**")
    if args.out:
        args.out.write_text(json.dumps(dict(killed=killed, total=len(rows), kill_rate=rate, results=rows), indent=2) + "\n")
    return int(rate < args.min_kill or any(r["status"] == "ERROR" for r in rows))


if __name__ == "__main__":
    sys.exit(main())
