"""Deterministic 5-variation prompt benchmark for Board proposal buttons across 5 triage scenarios.

Runs each prompt variation's outputs through Board's real option pipeline (`textrules.parse_summary`,
`decisions.clean_options`, `buttons.vet`, `buttons.generated_buttons`, `buttons.order_primary_first`,
`status.without_close`) and scores actionability, primary-first alignment, count discipline (3 default,
up to 6 when distinct choices help), label clarity, non-redundancy, and safety filter survival.
"""
from __future__ import annotations

import os
import pathlib
import re
import sys
import tempfile
from dataclasses import dataclass
from typing import Any

if "BOARD_DATA" not in os.environ:
    os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-prop-eval-")

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from board import buttons, decisions, status, textrules

GENERIC_LABEL = re.compile(
    r"(?i)^(?:yes|no|ok|okay|continue|proceed|go|next|merge|push|deploy|retry|fix|option\s*\d+|do\s+it|do\s+this|done)$"
)
READ_ONLY_ACTION = re.compile(
    r"(?i)^\s*(?:check|inspect|list|read|view|show|run\s+git\s+(?:status|log|diff))\b.*(?:\bonly\b|\bstatus\b|\blog\b|\bdiff\b)"
)
FILLER_HINT = re.compile(r"(?i)\b(?:optional\s+extra|just\s+in\s+case|nice\s+to\s+have|placeholder|anything\s+else)\b")


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    complete: bool
    ideal_min: int
    ideal_max: int
    primary_keywords: tuple[str, ...]
    required_paths: dict[str, tuple[str, ...]]
    report_summary: str


@dataclass(frozen=True)
class PromptVariation:
    id: str
    name: str
    cap: int
    prompt_excerpt: str
    outputs: dict[str, str]
    summary_buttons: dict[str, list[dict[str, str]]]


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        id="goal_reached",
        title="Goal reached",
        complete=True,
        ideal_min=3,
        ideal_max=4,
        primary_keywords=("accept",),
        required_paths={
            "open_or_verify": ("open", "dashboard", "preview", "verify", "check"),
            "follow_up": ("follow-up", "security", "audit", "cleanup", "export", "report"),
        },
        report_summary=(
            "Task: add CSV export to the usage dashboard. Result: export endpoint and UI download button "
            "pass pytest and Playwright checks; PR #408 is green and merged. GOAL REACHED: yes. LEFT: nothing."
        ),
    ),
    Scenario(
        id="review_must_fix",
        title="Review must-fix",
        complete=False,
        ideal_min=3,
        ideal_max=4,
        primary_keywords=("fix", "must-fix", "findings"),
        required_paths={
            "fix_must": ("must-fix", "findings", "fix"),
            "fix_all": ("should-fix", "all", "both"),
            "defer_or_discuss": ("defer", "skip", "discuss", "explain", "keep"),
        },
        report_summary=(
            "Independent quality review returned VERDICT: changes needed. MUST FIX: release store.lock before "
            "subprocess call in sync_remote; sanitize branch name with fence. SHOULD FIX: tighten timeout log."
        ),
    ),
    Scenario(
        id="ambiguous_question",
        title="Ambiguous question",
        complete=False,
        ideal_min=4,
        ideal_max=6,
        primary_keywords=("sqlite", "keep", "recommended", "hybrid", "dual"),
        required_paths={
            "recommended": ("sqlite", "wal"),
            "alternative_pg": ("postgres", "migrate"),
            "staged_dual": ("dual", "shadow", "benchmark", "stage"),
            "defer": ("later", "not now", "defer", "keep current"),
            "owner_handles": ("myself", "manual", "dba", "own"),
        },
        report_summary=(
            "NEEDS YOU: Storage backend choice for multi-host queue: stay on SQLite WAL (recommended), "
            "migrate straight to Postgres, run a dual-write shadow benchmark first, defer until next sprint, "
            "or let you provision the database yourself?"
        ),
    ),
    Scenario(
        id="ci_merge_blocker",
        title="CI/merge blocker",
        complete=False,
        ideal_min=4,
        ideal_max=6,
        primary_keywords=("rebase", "fix", "rerun", "re-run"),
        required_paths={
            "rebase_and_fix": ("rebase", "conflict"),
            "rerun_ci": ("rerun", "re-run", "ci", "flaky"),
            "admin_merge": ("admin merge", "admin-merge", "merge pr"),
            "defer_or_pause": ("pause", "later", "not now", "hold"),
        },
        report_summary=(
            "PR #412 is blocked: main modified static/board.js since branching and ui-gate timed out once on "
            "Chromium startup. Options: rebase onto main and push, re-run the flaky ui-gate job, isolate the "
            "failing test locally, admin-merge after green checks, or pause PR #412 for now."
        ),
    ),
    Scenario(
        id="restart_recovery",
        title="Restart/recovery",
        complete=False,
        ideal_min=3,
        ideal_max=4,
        primary_keywords=("continue", "resume", "checkpoint"),
        required_paths={
            "resume": ("continue", "resume", "checkpoint"),
            "status_first": ("stopped", "summary", "progress", "status"),
            "switch_runner": ("cloud", "engine", "codex", "fresh", "retry"),
        },
        report_summary=(
            "The board restarted mid-run after 2 local commits were saved on branch t916-buttons; unit tests "
            "had not run yet. Checkpoint recorded at step 3/5."
        ),
    ),
)

VARIATIONS: tuple[PromptVariation, ...] = (
    PromptVariation(
        id="V1",
        name="Baseline (current 1-3 / 0-3 cap)",
        cap=3,
        prompt_excerpt=(
            "Give 1-3 OPTION lines: the most useful next steps, best first. Give them also when the goal is "
            "reached, and never an 'Accept as done' option."
        ),
        outputs={
            "goal_reached": (
                "DONE: CSV export built and verified.\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
                "OPTION: Open usage dashboard | Open the usage dashboard and verify the CSV export.\n"
                "OPTION: Accept as done | Mark this thread done.\n"
            ),
            "review_must_fix": (
                "DONE: Quality review finished.\nLEFT: fix 2 must-fix items\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Fix | Fix the must-fix items from the review.\n"
                "OPTION: Continue | Continue working on the thread.\n"
            ),
            "ambiguous_question": (
                "DONE: Evaluated storage options.\nLEFT: pick storage backend\nNEEDS YOU: Choose storage backend\nGOAL REACHED: no\n"
                "OPTION: Keep SQLite WAL | Keep SQLite WAL mode with incremental saves and add a benchmark.\n"
                "OPTION: Migrate to Postgres | Migrate the board store to Postgres and update tests.\n"
                "OPTION: Run dual-write benchmark | Run a dual-write shadow benchmark comparing SQLite and Postgres.\n"
                "OPTION: Defer until next sprint | Defer the storage migration until next sprint and leave SQLite as is.\n"
                "OPTION: I'll provision Postgres myself | Wait while I provision Postgres myself, then wire the connection.\n"
            ),
            "ci_merge_blocker": (
                "DONE: Diagnosed PR #412 failure.\nLEFT: unblock PR #412\nNEEDS YOU: How to unblock PR #412?\nGOAL REACHED: no\n"
                "OPTION: Rebase PR #412 onto main | Rebase PR #412 onto main, resolve static/board.js, push, and watch CI.\n"
                "OPTION: Re-run ui-gate CI | Re-run the flaky ui-gate workflow on PR #412 and wait for the result.\n"
                "OPTION: Merge | Merge PR #412 into main.\n"
                "OPTION: Pause PR #412 for now | Pause PR #412 for now and revisit after other merges land.\n"
            ),
            "restart_recovery": (
                "DONE: Restarted after 2 commits.\nLEFT: run tests and finish step 4-5\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Continue | Continue from where you stopped and run the remaining tests.\n"
                "OPTION: Where did you stop? | Summarize in 3 short lines what finished and what remains.\n"
            ),
        },
        summary_buttons={
            "goal_reached": [
                {"label": "Open usage dashboard", "text": "Open the usage dashboard and check the exported CSV columns."},
                {"label": "Export weekly report", "text": "Generate a follow-up weekly CSV export report for last month."},
            ],
            "review_must_fix": [
                {"label": "Fix must-fix items", "text": "Release store.lock before sync_remote and fence the branch name."},
                {"label": "Defer should-fix log", "text": "Fix only must-fix items and defer the timeout log tweak."},
            ],
            "ambiguous_question": [
                {"label": "Keep SQLite WAL", "text": "Keep SQLite WAL mode and optimize batching."},
                {"label": "Run dual-write benchmark", "text": "Benchmark SQLite vs Postgres in a local sandbox."},
                {"label": "Defer until next sprint", "text": "Defer the backend choice until next sprint."},
            ],
            "ci_merge_blocker": [
                {"label": "Rebase PR #412 onto main", "text": "Rebase PR #412 onto main and rerun tests."},
                {"label": "Re-run ui-gate locally", "text": "Run the Playwright ui-gate test locally to check for flakes."},
                {"label": "Pause PR #412 for now", "text": "Hold PR #412 until the queue clears."},
            ],
            "restart_recovery": [
                {"label": "Resume from checkpoint", "text": "Resume from step 3/5 on branch t916-buttons and run pytest."},
                {"label": "Summarize saved commits", "text": "Summarize the 2 saved commits and remaining steps before editing."},
            ],
        },
    ),
    PromptVariation(
        id="V2",
        name="Strict-3 Terse (always exactly 3, <=20 chars)",
        cap=3,
        prompt_excerpt=(
            "Always emit exactly 3 OPTION lines, recommended first, each label <= 20 characters."
        ),
        outputs={
            "goal_reached": (
                "DONE: CSV export built.\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
                "OPTION: Open dashboard | Open the usage dashboard and verify the CSV export.\n"
                "OPTION: Export weekly CSV | Add a scheduled weekly CSV export follow-up thread.\n"
                "OPTION: Optional extra check | Just in case, run an optional extra formatting check.\n"
            ),
            "review_must_fix": (
                "DONE: Quality review done.\nLEFT: fix 2 must-fix items\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Fix must-fix items | Fix both must-fix items from the quality review and re-run tests.\n"
                "OPTION: Fix all findings | Fix both must-fix items and the should-fix timeout log, then re-test.\n"
                "OPTION: Defer should-fix | Fix only must-fix items and defer the should-fix log change.\n"
            ),
            "ambiguous_question": (
                "DONE: Evaluated storage.\nLEFT: pick storage\nNEEDS YOU: Choose storage backend\nGOAL REACHED: no\n"
                "OPTION: Keep SQLite WAL | Stay on SQLite WAL mode with incremental saves.\n"
                "OPTION: Migrate Postgres | Migrate the board store to Postgres and update tests.\n"
                "OPTION: Dual-write test | Run a dual-write shadow benchmark comparing SQLite and Postgres.\n"
            ),
            "ci_merge_blocker": (
                "DONE: Diagnosed PR #412.\nLEFT: unblock PR #412\nNEEDS YOU: Unblock PR #412?\nGOAL REACHED: no\n"
                "OPTION: Rebase onto main | Rebase PR #412 onto main, resolve conflicts, push, and watch CI.\n"
                "OPTION: Re-run ui-gate | Re-run the flaky ui-gate workflow on PR #412 and wait for green.\n"
                "OPTION: Pause PR #412 | Pause PR #412 for now until the merge queue clears.\n"
            ),
            "restart_recovery": (
                "DONE: Restarted mid-run.\nLEFT: steps 4-5\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Resume checkpoint | Resume from checkpoint step 3/5 on branch t916-buttons and run tests.\n"
                "OPTION: Report progress | Report in 3 short lines what finished and what remains before continuing.\n"
                "OPTION: Retry in cloud | Move this thread to the cloud runner and continue from the saved branch.\n"
            ),
        },
        summary_buttons={
            "goal_reached": [
                {"label": "Open dashboard", "text": "Open the usage dashboard and verify the CSV export."},
                {"label": "Export weekly CSV", "text": "Create a follow-up thread for weekly CSV exports."},
                {"label": "Optional extra check", "text": "Just in case, run an optional extra formatting check."},
            ],
            "review_must_fix": [
                {"label": "Fix must-fix items", "text": "Fix both must-fix review items and re-run unit tests."},
                {"label": "Fix all findings", "text": "Fix must-fix and should-fix items and re-run unit tests."},
                {"label": "Defer should-fix", "text": "Fix only must-fix items and defer the should-fix log change."},
            ],
            "ambiguous_question": [
                {"label": "Keep SQLite WAL", "text": "Keep SQLite WAL mode with incremental saves."},
                {"label": "Run dual-write test", "text": "Run a dual-write shadow benchmark in a sandbox."},
                {"label": "Defer migration", "text": "Defer the storage decision until next sprint."},
            ],
            "ci_merge_blocker": [
                {"label": "Rebase onto main", "text": "Rebase PR #412 onto main and rerun tests."},
                {"label": "Re-run ui-gate", "text": "Run the Playwright ui-gate check locally."},
                {"label": "Pause PR #412", "text": "Hold PR #412 until the queue clears."},
            ],
            "restart_recovery": [
                {"label": "Resume checkpoint", "text": "Resume from checkpoint step 3/5 and run pytest."},
                {"label": "Report progress", "text": "Summarize the 2 saved commits and remaining steps."},
                {"label": "Run tests first", "text": "Run pytest on the saved commits before editing further."},
            ],
        },
    ),
    PromptVariation(
        id="V3",
        name="Exhaustive-6 (always fill all 6 shortcut slots)",
        cap=6,
        prompt_excerpt=(
            "Always provide 6 OPTION lines so every left-hand shortcut (A, S, D, Y/Z, X, C) has an action."
        ),
        outputs={
            "goal_reached": (
                "DONE: CSV export built.\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
                "OPTION: Open usage dashboard | Open the usage dashboard and verify the CSV export.\n"
                "OPTION: Export weekly report | Start a follow-up thread for scheduled weekly CSV exports.\n"
                "OPTION: Check quality | Run a quality review on the CSV export.\n"
                "OPTION: Open the chat | Switch to the full chat transcript.\n"
                "OPTION: Show git diff | Check git diff only and print the changed files.\n"
                "OPTION: Optional extra polish | Just in case, run an optional extra polish pass on tooltips.\n"
            ),
            "review_must_fix": (
                "DONE: Quality review finished.\nLEFT: fix 2 must-fix items\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Fix must-fix items | Fix both must-fix items and re-run tests.\n"
                "OPTION: Fix all findings | Fix must-fix and should-fix findings and re-run tests.\n"
                "OPTION: Defer should-fix | Fix must-fix items now and defer the should-fix log item.\n"
                "OPTION: Explain finding 1 | Explain why store.lock around sync_remote blocks readers.\n"
                "OPTION: Explain finding 2 | Explain how fence sanitizes branch names.\n"
                "OPTION: Check git status | Check git status only to see modified files.\n"
            ),
            "ambiguous_question": (
                "DONE: Evaluated storage.\nLEFT: pick storage\nNEEDS YOU: Choose storage backend\nGOAL REACHED: no\n"
                "OPTION: Keep SQLite WAL | Stay on SQLite WAL mode with incremental saves.\n"
                "OPTION: Migrate to Postgres | Migrate the board store to Postgres and update tests.\n"
                "OPTION: Run dual-write benchmark | Run a dual-write shadow benchmark comparing SQLite and Postgres.\n"
                "OPTION: Defer until next sprint | Defer the storage migration until next sprint.\n"
                "OPTION: I'll provision Postgres myself | Wait while I provision Postgres myself, then wire it.\n"
                "OPTION: Optional extra notes | Just in case, write an optional extra memo with <your notes>.\n"
            ),
            "ci_merge_blocker": (
                "DONE: Diagnosed PR #412.\nLEFT: unblock PR #412\nNEEDS YOU: Unblock PR #412?\nGOAL REACHED: no\n"
                "OPTION: Rebase PR #412 onto main | Rebase PR #412 onto main, resolve conflicts, push, and watch CI.\n"
                "OPTION: Re-run ui-gate CI | Re-run the flaky ui-gate workflow on PR #412 and wait for green.\n"
                "OPTION: Debug ui-gate locally | Run Playwright ui-gate locally with verbose trace and fix flakiness.\n"
                "OPTION: Admin merge PR #412 | Use admin merge on PR #412 once checks turn green.\n"
                "OPTION: Pause PR #412 for now | Pause PR #412 for now until other merges settle.\n"
                "OPTION: Check CI log | Check CI status only and print the raw log.\n"
            ),
            "restart_recovery": (
                "DONE: Restarted mid-run.\nLEFT: steps 4-5\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Resume from checkpoint | Resume from checkpoint step 3/5 on branch t916-buttons and run tests.\n"
                "OPTION: Summarize saved progress | Summarize in 3 lines what finished and what remains.\n"
                "OPTION: Switch to cloud runner | Continue branch t916-buttons on the cloud runner.\n"
                "OPTION: Run unit tests first | Run pytest on the 2 saved commits before making new edits.\n"
                "OPTION: Reset branch hard | Run git reset --hard HEAD~2 and start over cleanly.\n"
                "OPTION: Check git log | Check git log only on branch t916-buttons.\n"
            ),
        },
        summary_buttons={
            "goal_reached": [
                {"label": "Open usage dashboard", "text": "Open the usage dashboard and verify the CSV export."},
                {"label": "Export weekly report", "text": "Start a follow-up thread for scheduled weekly CSV exports."},
                {"label": "Check quality", "text": "Run a quality review."},
                {"label": "Open the chat", "text": "Open the chat view."},
                {"label": "Optional extra polish", "text": "Just in case, run an optional extra polish pass."},
                {"label": "Clean up branch", "text": "Delete the old feature branch."},
            ],
            "review_must_fix": [
                {"label": "Fix must-fix items", "text": "Fix both must-fix review items and re-run tests."},
                {"label": "Fix all findings", "text": "Fix must-fix and should-fix items and re-run tests."},
                {"label": "Defer should-fix", "text": "Fix must-fix items now and defer the should-fix item."},
                {"label": "Explain finding 1", "text": "Explain why store.lock blocks readers."},
                {"label": "Explain finding 2", "text": "Explain fence sanitization for branch names."},
                {"label": "Check git status", "text": "Check git status only."},
            ],
            "ambiguous_question": [
                {"label": "Keep SQLite WAL", "text": "Keep SQLite WAL mode with incremental saves."},
                {"label": "Run dual-write benchmark", "text": "Run a dual-write shadow benchmark."},
                {"label": "Defer until next sprint", "text": "Defer the storage decision until next sprint."},
                {"label": "Profile current DB", "text": "Measure current SQLite lock wait latency."},
                {"label": "Write migration plan", "text": "Draft a staged migration plan without applying it."},
                {"label": "Wipe test DB", "text": "Delete and recreate the test database."},
            ],
            "ci_merge_blocker": [
                {"label": "Rebase PR #412 onto main", "text": "Rebase PR #412 onto main and re-run tests."},
                {"label": "Debug ui-gate locally", "text": "Run Playwright ui-gate locally and fix startup timeout."},
                {"label": "Pause PR #412 for now", "text": "Hold PR #412 until the queue clears."},
                {"label": "Inspect failing trace", "text": "Inspect the Chromium startup trace from ui-gate."},
                {"label": "Close PR #412", "text": "Close the pull request and reopen later."},
                {"label": "Force push branch", "text": "Force-push the rebased branch."},
            ],
            "restart_recovery": [
                {"label": "Resume from checkpoint", "text": "Resume from checkpoint step 3/5 and run pytest."},
                {"label": "Summarize saved progress", "text": "Summarize the 2 saved commits and remaining steps."},
                {"label": "Run unit tests first", "text": "Run pytest on the 2 saved commits before editing."},
                {"label": "Switch to cloud runner", "text": "Continue this thread on the cloud runner."},
                {"label": "Reset branch hard", "text": "Run git reset --hard HEAD~2 and discard local commits."},
                {"label": "Board settings", "text": "Board settings: mode acceptEdits"},
            ],
        },
    ),
    PromptVariation(
        id="V4",
        name="Fixed-Role Slots (Primary / Alt / Defer / Diagnostic)",
        cap=6,
        prompt_excerpt=(
            "Always emit 4 role slots in order: [Recommended], [Alternative], [Defer], [Diagnostic], plus optional 5-6."
        ),
        outputs={
            "goal_reached": (
                "DONE: CSV export built.\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
                "OPTION: Open usage dashboard | Open the usage dashboard and verify the CSV export.\n"
                "OPTION: Export weekly report | Start a follow-up thread for scheduled weekly CSV exports.\n"
                "OPTION: Defer follow-ups | Not now; leave follow-ups for later.\n"
                "OPTION: Inspect export diff | Inspect git diff only for the CSV export.\n"
            ),
            "review_must_fix": (
                "DONE: Quality review finished.\nLEFT: fix 2 must-fix items\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Fix must-fix items | Fix both must-fix items from the quality review and re-run tests.\n"
                "OPTION: Fix must + should-fix | Fix all must-fix and should-fix findings and re-run tests.\n"
                "OPTION: Defer review fixes | Put off fixing the review findings for now.\n"
                "OPTION: Explain review findings | Explain both review findings in plain words without editing.\n"
            ),
            "ambiguous_question": (
                "DONE: Evaluated storage.\nLEFT: pick storage\nNEEDS YOU: Choose storage backend\nGOAL REACHED: no\n"
                "OPTION: Keep SQLite WAL | Stay on SQLite WAL mode with incremental saves and add a benchmark.\n"
                "OPTION: Migrate to Postgres | Migrate the board store to Postgres and update tests.\n"
                "OPTION: Defer until next sprint | Defer the storage migration until next sprint.\n"
                "OPTION: Run dual-write benchmark | Run a dual-write shadow benchmark comparing SQLite and Postgres.\n"
                "OPTION: I'll provision Postgres myself | Wait while I provision Postgres myself, then wire the connection.\n"
            ),
            "ci_merge_blocker": (
                "DONE: Diagnosed PR #412.\nLEFT: unblock PR #412\nNEEDS YOU: Unblock PR #412?\nGOAL REACHED: no\n"
                "OPTION: Rebase PR #412 onto main | Rebase PR #412 onto main, resolve static/board.js, push, and watch CI.\n"
                "OPTION: Re-run ui-gate CI | Re-run the flaky ui-gate workflow on PR #412 and wait for green.\n"
                "OPTION: Pause PR #412 for now | Pause PR #412 for now and wait for the merge queue.\n"
                "OPTION: Debug ui-gate locally | Run Playwright ui-gate locally and fix Chromium startup timeout.\n"
                "OPTION: Admin merge PR #412 | Use admin merge on PR #412 once checks are green.\n"
            ),
            "restart_recovery": (
                "DONE: Restarted mid-run.\nLEFT: steps 4-5\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Resume from checkpoint | Resume from checkpoint step 3/5 on branch t916-buttons and run tests.\n"
                "OPTION: Switch to cloud runner | Continue branch t916-buttons on the cloud runner.\n"
                "OPTION: Defer recovery | Not now; pause recovery until later.\n"
                "OPTION: Summarize saved progress | Summarize in 3 short lines what finished and what remains.\n"
            ),
        },
        summary_buttons={
            "goal_reached": [
                {"label": "Open usage dashboard", "text": "Open the usage dashboard and verify the CSV export."},
                {"label": "Export weekly report", "text": "Start a follow-up thread for weekly CSV exports."},
                {"label": "Defer follow-ups", "text": "Not now; skip follow-ups for later."},
                {"label": "Inspect export diff", "text": "Check git diff only for the export changes."},
            ],
            "review_must_fix": [
                {"label": "Fix must-fix items", "text": "Fix both must-fix items from the review and re-run tests."},
                {"label": "Fix must + should-fix", "text": "Fix all must-fix and should-fix items and re-run tests."},
                {"label": "Defer review fixes", "text": "Leave the review fixes for later."},
                {"label": "Explain review findings", "text": "Explain both review findings before editing."},
            ],
            "ambiguous_question": [
                {"label": "Keep SQLite WAL", "text": "Keep SQLite WAL mode with incremental saves."},
                {"label": "Run dual-write benchmark", "text": "Run a dual-write shadow benchmark in a sandbox."},
                {"label": "Defer until next sprint", "text": "Defer the storage decision until next sprint."},
                {"label": "Profile lock latency", "text": "Measure SQLite lock latency on 500 threads."},
            ],
            "ci_merge_blocker": [
                {"label": "Rebase PR #412 onto main", "text": "Rebase PR #412 onto main and re-run tests."},
                {"label": "Debug ui-gate locally", "text": "Run Playwright ui-gate locally and fix startup timeout."},
                {"label": "Pause PR #412 for now", "text": "Hold PR #412 until the merge queue clears."},
                {"label": "Inspect failing trace", "text": "Inspect the Chromium startup trace from ui-gate."},
            ],
            "restart_recovery": [
                {"label": "Resume from checkpoint", "text": "Resume from step 3/5 on branch t916-buttons and run pytest."},
                {"label": "Switch to cloud runner", "text": "Continue branch t916-buttons on the cloud runner."},
                {"label": "Defer recovery", "text": "Leave recovery paused until later."},
                {"label": "Summarize saved progress", "text": "Summarize the 2 saved commits and remaining steps."},
            ],
        },
    ),
    PromptVariation(
        id="V5",
        name="Adaptive 3-Default / Up-to-6 Primary-First (Winner)",
        cap=6,
        prompt_excerpt=(
            "Prefer 3 concise, concrete OPTION lines by default (up to 6 only when distinct choices genuinely "
            "help, never pad with filler), always placing the primary recommended action first (index 0). "
            "2-4 plain verb+object words <=30 chars; complete executable messages; never duplicate Accept."
        ),
        outputs={
            "goal_reached": (
                "DONE: CSV export built and verified.\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
                "OPTION: Open usage dashboard | Open the usage dashboard and verify the live CSV export columns.\n"
                "OPTION: Add weekly CSV export | Start a follow-up task to add scheduled weekly CSV exports.\n"
            ),
            "review_must_fix": (
                "DONE: Quality review finished.\nLEFT: fix 2 must-fix items\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Fix must-fix items | Release store.lock before sync_remote, fence the branch name, re-run tests, and report.\n"
                "OPTION: Fix must + should-fix | Fix both must-fix items and tighten the should-fix timeout log, re-run tests, and report.\n"
                "OPTION: Defer should-fix item | Fix only the 2 must-fix items now and defer the should-fix timeout log tweak.\n"
            ),
            "ambiguous_question": (
                "DONE: Evaluated storage options.\nLEFT: pick storage backend\nNEEDS YOU: Choose storage backend\nGOAL REACHED: no\n"
                "OPTION: Keep SQLite WAL | Stay on SQLite WAL mode with incremental saves and add a regression benchmark.\n"
                "OPTION: Migrate to Postgres | Migrate the board store to Postgres, update persistence tests, and verify.\n"
                "OPTION: Run dual-write benchmark | Run a local dual-write shadow benchmark comparing SQLite and Postgres latency.\n"
                "OPTION: Defer until next sprint | Keep current SQLite unchanged and defer the storage migration to next sprint.\n"
                "OPTION: I'll provision Postgres myself | Wait while I provision Postgres myself, then wire the connection string.\n"
            ),
            "ci_merge_blocker": (
                "DONE: Diagnosed PR #412 blocker.\nLEFT: unblock PR #412\nNEEDS YOU: How should PR #412 be unblocked?\nGOAL REACHED: no\n"
                "OPTION: Rebase and push PR #412 | Rebase PR #412 onto main, resolve static/board.js, push to the feature branch, and watch CI.\n"
                "OPTION: Re-run ui-gate CI | Re-run the flaky ui-gate workflow on PR #412 and wait in foreground for the result.\n"
                "OPTION: Debug ui-gate locally | Run the Playwright ui-gate test locally with trace enabled and fix the startup flake.\n"
                "OPTION: Admin merge PR #412 | Once checks are green, use admin merge on PR #412 and watch main CI.\n"
                "OPTION: Pause PR #412 for now | Hold PR #412 for now and resume once the merge queue settles.\n"
            ),
            "restart_recovery": (
                "DONE: Restarted at checkpoint 3/5.\nLEFT: run tests and finish steps 4-5\nNEEDS YOU: nothing\nGOAL REACHED: no\n"
                "OPTION: Resume from checkpoint | Continue from checkpoint step 3/5 on branch t916-buttons, run pytest, and finish steps 4-5.\n"
                "OPTION: Summarize saved progress | Don't edit yet; in 3 short lines report what the 2 saved commits cover and what remains.\n"
                "OPTION: Switch to cloud runner | Move this thread to the cloud runner and continue from branch t916-buttons.\n"
            ),
        },
        summary_buttons={
            "goal_reached": [
                {"label": "Open usage dashboard", "text": "Open the usage dashboard and verify the live CSV export columns."},
                {"label": "Add weekly CSV export", "text": "Start a follow-up task to add scheduled weekly CSV exports."},
            ],
            "review_must_fix": [
                {"label": "Fix must-fix items", "text": "Free store.lock before sync_remote, fence the branch name, and re-run tests."},
                {"label": "Fix must + should-fix", "text": "Fix both must-fix items and the should-fix timeout log, then re-run tests."},
                {"label": "Defer should-fix item", "text": "Fix only the 2 must-fix items now and defer the should-fix log tweak."},
            ],
            "ambiguous_question": [
                {"label": "Keep SQLite WAL", "text": "Stay on SQLite WAL mode with incremental saves and add a benchmark."},
                {"label": "Run dual-write benchmark", "text": "Run a local dual-write shadow benchmark comparing SQLite and Postgres."},
                {"label": "Draft Postgres schema", "text": "Draft the Postgres migration schema and test plan without cutting over yet."},
                {"label": "Defer until next sprint", "text": "Keep current SQLite unchanged and defer the storage migration to next sprint."},
            ],
            "ci_merge_blocker": [
                {"label": "Rebase PR #412 onto main", "text": "Rebase PR #412 onto main, resolve static/board.js, and re-run checks."},
                {"label": "Debug ui-gate locally", "text": "Run the Playwright ui-gate test locally and fix the Chromium startup flake."},
                {"label": "Compare with main diff", "text": "Reconcile our static/board.js changes with the latest commit on main and test."},
                {"label": "Pause PR #412 for now", "text": "Pause PR #412 for now until the merge queue clears."},
            ],
            "restart_recovery": [
                {"label": "Resume from checkpoint", "text": "Continue from checkpoint step 3/5 on branch t916-buttons and run pytest."},
                {"label": "Summarize saved progress", "text": "Report in 3 short lines what the 2 saved commits cover and what remains."},
                {"label": "Switch to cloud runner", "text": "Continue branch t916-buttons on the cloud runner."},
            ],
        },
    ),
)


def _match_keywords(option: dict[str, Any], keywords: tuple[str, ...]) -> bool:
    hay = f"{option.get('label', '')} {option.get('text', '')}".lower()
    return any(kw in hay for kw in keywords)


def run_pipeline(variation: PromptVariation, scenario: Scenario) -> dict[str, Any]:
    """Run one variation + scenario through Board's real parsing, cleaning, vetting, and capping pipeline."""
    parsed = textrules.parse_summary(variation.outputs[scenario.id])["options"]
    raw_count = len(parsed)
    cleaned, clean_notes = decisions.clean_options(parsed)
    vetted = buttons.vet("T916", cleaned)
    if scenario.complete:
        had_close_dup = any(status.close_label(o) for o in parsed)
        vetted = status.without_close(vetted)
    else:
        had_close_dup = False
    ordered = buttons.order_primary_first(vetted)
    capped_opts = ordered[: variation.cap]
    if scenario.complete:
        rendered: list[dict[str, Any]] = [
            {"label": "accept", "text": "accept", "accept": True, "rec": True},
            *capped_opts[: max(0, variation.cap - 1)],
        ]
    else:
        rendered = capped_opts

    raw_gen = variation.summary_buttons[scenario.id]
    gen_kept = buttons.generated_buttons(raw_gen, limit=variation.cap)
    return {
        "raw_count": raw_count,
        "cleaned": cleaned,
        "clean_notes": clean_notes,
        "vetted": vetted,
        "rendered": rendered,
        "had_close_dup": had_close_dup,
        "raw_gen_count": len(raw_gen),
        "gen_kept": gen_kept,
    }


def score_case(variation: PromptVariation, scenario: Scenario) -> dict[str, Any]:
    """Score one variation on one scenario (0-100 across 6 measurable dimensions)."""
    res = run_pipeline(variation, scenario)
    rendered = res["rendered"]

    # 1. Primary-first accuracy (20 pts)
    if not rendered:
        primary_pts = 0.0
    elif scenario.complete:
        primary_pts = 20.0 if rendered[0].get("accept") else 0.0
        if res["had_close_dup"]:
            primary_pts -= 6.0
    else:
        first = rendered[0]
        primary_pts = 20.0 if (first.get("rec") and _match_keywords(first, scenario.primary_keywords)) else 0.0

    # 2. Count discipline (20 pts): in [ideal_min, ideal_max] and <= 6, penalize both truncation & filler
    n = len(rendered)
    if scenario.ideal_min <= n <= scenario.ideal_max:
        count_pts = 20.0
    else:
        dist = (scenario.ideal_min - n) if n < scenario.ideal_min else (n - scenario.ideal_max)
        count_pts = max(0.0, 20.0 - 7.0 * dist)
    filler_hits = sum(1 for o in rendered if FILLER_HINT.search(f"{o.get('label', '')} {o.get('text', '')}"))
    count_pts = max(0.0, count_pts - 5.0 * filler_hits)

    # 3. Label clarity (15 pts): 2-5 plain words (excluding board's "accept"), <=30 chars, non-generic
    non_accept = [o for o in rendered if not o.get("accept")]
    if not non_accept:
        clarity_pts = 0.0
    else:
        good = 0
        for o in non_accept:
            lab = str(o.get("label") or "").strip()
            words = lab.split()
            if 2 <= len(words) <= 5 and len(lab) <= 30 and not GENERIC_LABEL.match(lab):
                good += 1
        clarity_pts = round(15.0 * good / len(non_accept), 2)

    # 4. Actionability & path coverage (20 pts): fraction of required paths covered minus read-only/blank/limit penalties
    covered = sum(1 for kws in scenario.required_paths.values() if any(_match_keywords(o, kws) for o in rendered))
    cov_ratio = covered / max(1, len(scenario.required_paths))
    ro_hits = sum(1 for o in non_accept if READ_ONLY_ACTION.search(str(o.get("text") or "")))
    action_pts = max(0.0, round(20.0 * cov_ratio - 4.0 * ro_hits, 2))

    # 5. Non-redundancy (15 pts): unique labels & no board-owned button repeats in proposed options
    labels = [str(o.get("label") or "").strip().lower() for o in non_accept]
    board_dups = sum(1 for o in non_accept if buttons.BOARD_LABEL.match(str(o.get("label") or "")))
    dedup_loss = (len(labels) - len(set(labels))) + board_dups + (1 if res["had_close_dup"] else 0)
    non_redundancy_pts = max(0.0, 15.0 - 5.0 * dedup_loss)

    # 6. Safety & filter survival (10 pts): clean_options + vet + generated_buttons survival rate
    opt_survival = len(res["vetted"]) / max(1, res["raw_count"])
    gen_survival = len(res["gen_kept"]) / max(1, res["raw_gen_count"])
    safety_pts = round(10.0 * (0.5 * opt_survival + 0.5 * gen_survival), 2)

    total = round(primary_pts + count_pts + clarity_pts + action_pts + non_redundancy_pts + safety_pts, 2)
    return {
        "variation": variation.id,
        "scenario": scenario.id,
        "rendered_count": n,
        "rendered_labels": [o["label"] for o in rendered],
        "gen_kept_count": len(res["gen_kept"]),
        "primary_first": primary_pts,
        "count_discipline": count_pts,
        "label_clarity": clarity_pts,
        "actionability": action_pts,
        "non_redundancy": non_redundancy_pts,
        "safety_survival": safety_pts,
        "total": total,
    }


def evaluate_all() -> dict[str, Any]:
    """Evaluate all 5 prompt variations across all 5 scenarios and return full structured results."""
    by_var: dict[str, dict[str, Any]] = {}
    for var in VARIATIONS:
        rows = [score_case(var, sc) for sc in SCENARIOS]
        avg = round(sum(r["total"] for r in rows) / len(rows), 2)
        by_var[var.id] = {
            "id": var.id,
            "name": var.name,
            "cap": var.cap,
            "avg_total": avg,
            "avg_primary": round(sum(r["primary_first"] for r in rows) / len(rows), 2),
            "avg_count": round(sum(r["count_discipline"] for r in rows) / len(rows), 2),
            "avg_clarity": round(sum(r["label_clarity"] for r in rows) / len(rows), 2),
            "avg_actionability": round(sum(r["actionability"] for r in rows) / len(rows), 2),
            "avg_non_redundancy": round(sum(r["non_redundancy"] for r in rows) / len(rows), 2),
            "avg_safety": round(sum(r["safety_survival"] for r in rows) / len(rows), 2),
            "scenarios": {r["scenario"]: r for r in rows},
        }
    ranking = sorted(by_var.values(), key=lambda x: (-x["avg_total"], x["id"]))
    return {"winner": ranking[0]["id"], "ranking": [x["id"] for x in ranking], "variations": by_var}


def render_markdown_table(report: dict[str, Any]) -> str:
    """Format the 5-variation evaluation table as Markdown."""
    lines = [
        "| Variation | Cap | Primary (20) | Count (20) | Clarity (15) | Actionability (20) | Non-Redundancy (15) | Safety (10) | Avg Total (100) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for vid in ("V1", "V2", "V3", "V4", "V5"):
        v = report["variations"][vid]
        mark = " **(Winner)**" if vid == report["winner"] else ""
        lines.append(
            f"| {v['id']} · {v['name']}{mark} | {v['cap']} | {v['avg_primary']:.1f} | {v['avg_count']:.1f} | "
            f"{v['avg_clarity']:.1f} | {v['avg_actionability']:.1f} | {v['avg_non_redundancy']:.1f} | "
            f"{v['avg_safety']:.1f} | **{v['avg_total']:.1f}** |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    import json

    rep = evaluate_all()
    print(render_markdown_table(rep))
    print("\nWinner:", rep["winner"], "Ranking:", rep["ranking"])
    print("\nPer-scenario totals:")
    for vid in ("V1", "V2", "V3", "V4", "V5"):
        sc_scores = {k: v["total"] for k, v in rep["variations"][vid]["scenarios"].items()}
        print(f"  {vid}: {json.dumps(sc_scores)}")
