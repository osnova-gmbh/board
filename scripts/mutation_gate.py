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
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
JS = "static/board.js"
ROW = "index_ui.py::WorkingTab::test_done_row_ignores_stale_fields"
PAGE = "page_payload.py::PageState::test_done_threads_lazy_load_messages_and_strip_internal_fields"
STDIN = "provider_stdin_security.py::ProviderStdin::test_private_decider_and_summary_text_reaches_only_stdin"


class Mutation(NamedTuple):
    name: str
    file: str
    old: str
    new: str
    test: str


MUTATIONS = [
    Mutation("M01 stale needs", JS, '(tab!=="need"&&!(tab==="waiting"&&snoozed(t)&&!t.complete))||nothing(t.needs)',
             'nothing(t.needs)', ROW),
    Mutation("M02 stale complete", JS, 'tab==="need"&&t.complete&&!perms.length?"complete · accept"',
             't.complete&&!perms.length?"complete · accept"', ROW),
    Mutation("M03 rising cost", JS, '"tokens per thread",false', '"tokens per thread",true',
             "index_ui.py::Dashboard::test_rising_turns_and_tokens_are_bad"),
    Mutation("M04 review title", JS, 'if(pt) return `${raw} — ${pt}`;', 'if(false) return `${raw} — ${pt}`;',
             "index_ui.py::WorkingTab::test_review_title_includes_parent"),
    Mutation("M05 closed panel", JS, 't.complete && !isOrch(t) && tabOf(t)==="need"', 't.complete && !isOrch(t)',
             "board_menu.py::NotDoneYet::test_page_offers_no_accept_on_a_closed_thread"),
    Mutation("M09 leaked fields", "board/payload.py", " if k not in THREAD_INTERNAL", "", PAGE),
    Mutation("M10 stale timestamp", "board/payload.py", 'nt["updated"] = done_last', 'pass', PAGE),
    Mutation("M11 eager history", "board/payload.py", 'is_done = t.get("status") == "done" and tid != "ORCH"',
             'is_done = False', PAGE),
    Mutation("M12 unknown event", "board/orch.py", "events.EVENT_WORDS.get(str(e.get('decision', '')), str(e.get('decision') or 'event'))",
             "events.EVENT_WORDS[e['decision']]", "fuzz_invariants.py::test_flush_unknown_events"),
    Mutation("M13 ignore origin", "board/web.py", 'if not self._origin_ok():', 'if False:', "fuzz_invariants.py::test_http"),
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
    Mutation("M24 hook error detail", "board/gates/policy_hook.py", "{type(error).__name__}{where}",
             "{type(error).__name__}: {error}{where}", "policy_hook.py::ErrorLog::test_the_hook_does_not_write_the_command"),
    Mutation("M25 missing source label", "board/taint.py", "({_source_labels(info)})", "(external text)",
             "guardrails_taint.py::I1AndTaintDecisionFlowTests::test_live_mid_run_taint_downgrades_permission_route_to_user_card"),
]


def _pytest_env(data: str) -> dict[str, str]:
    return dict(os.environ, BOARD_POLICY="strict", BOARD_DATA=data, TMPDIR=data, PYTHONDONTWRITEBYTECODE="1",
                PYTHONIOENCODING="utf-8")


def validate_mutations(
    root: Path,
    mutations: Sequence[Mutation] = MUTATIONS,
    *,
    check_selectors: bool = False,
) -> list[str]:
    """Check every sentinel's target file, unique mutation site, and optional pytest selector."""
    problems: list[str] = []
    for m in mutations:
        if m.old == m.new:
            problems.append(f"{m.name}: mutation old and new are identical")
        target = root / m.file
        if not target.is_file():
            problems.append(f"{m.name}: target file missing: {m.file}")
            continue
        count = target.read_text(encoding="utf-8").count(m.old)
        if count != 1:
            problems.append(f"{m.name}: expected 1 site in {m.file}, found {count}")
    if check_selectors and mutations:
        selectors = sorted({"tests/test_" + m.test for m in mutations})
        with tempfile.TemporaryDirectory() as data:
            run = subprocess.run(
                [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *selectors],
                cwd=root,
                env=_pytest_env(data),
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=120,
            )
        if run.returncode != 0:
            problems.append("selector collection failed:\n" + run.stdout.strip()[-1200:])
    return problems


def check(root: Path, tests: list[str]) -> tuple[str, str]:
    with tempfile.TemporaryDirectory() as data:
        report = Path(data) / "pytest.xml"
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
                              f"--junitxml={report}", *["tests/test_" + t for t in tests]], cwd=root, env=_pytest_env(data),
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


def evaluate(source: Path, mutation: Mutation) -> dict[str, Any]:
    row: dict[str, Any] = dict(name=mutation.name, file=mutation.file, test=mutation.test)
    with tempfile.TemporaryDirectory() as tmp:
        root = shutil.copytree(source, Path(tmp) / "board")
        path = root / mutation.file
        if not path.is_file():
            return dict(row, status="ERROR", detail=f"target file missing: {mutation.file}")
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


def _write_report(out: Path | None, payload: dict[str, Any]) -> None:
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def run_gate(
    repo_root: Path = ROOT,
    mutations: Sequence[Mutation] = MUTATIONS,
    *,
    min_kill: float = 85,
    out: Path | None = None,
    max_workers: int = 4,
) -> tuple[int, dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "head.tar"
        source = Path(tmp) / "source"
        subprocess.run(["git", "archive", "-o", str(archive), "HEAD"], cwd=repo_root, check=True)
        with tarfile.open(archive) as tar:
            tar.extractall(source, filter="data")
        problems = validate_mutations(source, mutations)
        if problems:
            detail = "\n".join(problems)
            payload: dict[str, Any] = dict(killed=0, total=len(mutations), kill_rate=0.0, error=detail, results=[])
            _write_report(out, payload)
            print("Mutation inventory invalid:\n" + detail, file=sys.stderr)
            return 1, payload
        baseline, output = check(source, sorted({m.test for m in mutations}))
        if baseline != "PASSED":
            detail = "Unmodified HEAD failed:\n" + output
            payload = dict(killed=0, total=len(mutations), kill_rate=0.0, error=detail[-2000:], results=[])
            _write_report(out, payload)
            print(detail, file=sys.stderr)
            return 1, payload
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            rows = list(pool.map(lambda m: evaluate(source, m), mutations))
    killed = sum(r["status"] == "KILLED" for r in rows)
    rate = (100 * killed / len(rows)) if rows else 0.0
    print("| Sentinel | Target | Result |\n|---|---|---|")
    for row in rows:
        print(f"| {row['name']} | {row['file']} | {row['status']} |")
        if "detail" in row:
            print(row["name"], row["detail"], file=sys.stderr)
    print(f"\n**{killed}/{len(rows)} killed ({rate:.2f}%)**")
    payload = dict(killed=killed, total=len(rows), kill_rate=rate, results=rows)
    _write_report(out, payload)
    code = int(not rows or rate < min_kill or any(r["status"] == "ERROR" for r in rows))
    return code, payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--min-kill", type=float, default=85)
    args = parser.parse_args()
    if not shutil.which("node"):
        parser.error("node is required for JavaScript sentinels")
    code, _ = run_gate(ROOT, MUTATIONS, min_kill=args.min_kill, out=args.out)
    return code


if __name__ == "__main__":
    sys.exit(main())
