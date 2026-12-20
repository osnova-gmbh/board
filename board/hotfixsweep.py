"""The 24-hour revert/hotfix horizon of merged pull requests.

A merge row counts toward the cost per clean merged PR and the 24h revert-or-hotfix rate only once its 24 hours were
checked (hotfixThrough >= at + 24h, measurements.delivery). This timer does that check: for every merge older than 24
hours without the horizon, it reads the pull requests merged in the same repository since then (one gh call per repo),
records a confirmed hotfix for each one that reverts or hotfixes the merge inside its 24 hours, and writes the merge row
again with hotfixThrough. A repository GitHub could not answer for stays unchecked, so it counts as missing, never clean.

What counts as a revert or hotfix of PR #N (merge commit C), merged within 24 hours after it:
- a revert: its title starts with "Revert" and it names #N or C (GitHub's own revert PR says "Reverts owner/repo#N");
- a hotfix: its branch starts with hotfix/ or hotfix-, or its title says hotfix, and it names #N or C.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import ghcalls, measurements, quality

DAY = measurements.DAY
EVERY = 1800                 # seconds between sweeps
LOOKBACK = 14 * DAY          # merges older than this that never got their horizon are left as they are
LIMIT = 1000                 # merged pull requests read per repository and sweep; a full page means "not sure", no horizon
_lock = threading.Lock()
_next = 0.0

Row = dict[str, Any]


def _ledger_rows(ledger: Path) -> list[Row]:
    """The merge and hotfix rows of the measurement ledger (every month's file), latest observation per event."""
    rows: list[Row] = []
    for path in [*sorted(ledger.parent.glob(ledger.stem + "-????-??.jsonl")), ledger]:
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"merge"' not in line and '"hotfix"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("metric") in ("merge", "hotfix"):
                        rows.append(row)
        except OSError:
            continue
    return measurements.unique(rows)


def due_merges(rows: list[Row], now: float) -> list[Row]:
    """Merges whose 24 hours are over but not yet checked, newest LOOKBACK only."""
    out = []
    for r in rows:
        if r.get("metric") != "merge" or not isinstance(r.get("repo"), str) or type(r.get("pr")) is not int:
            continue
        at = r["at"]
        if not (now - LOOKBACK <= at <= now - DAY):
            continue
        through = r.get("hotfixThrough")
        if measurements.number(through) and through >= at + DAY:
            continue
        out.append(r)
    return out


def _names(text: str, pr: int, commit: str) -> bool:
    if re.search(rf"(?<![\w/])(?:[\w.-]+/[\w.-]+)?#{pr}\b", text):
        return True
    return bool(commit) and len(commit) >= 7 and commit[:7].lower() in text.lower()


def impact(merge: Row, candidate: Row) -> str:
    """'revert' or 'hotfix' when the merged pull request candidate undoes or patches merge, else ''."""
    pr = merge["pr"]
    if candidate.get("number") == pr:
        return ""
    at = merge["at"]
    merged = candidate.get("_at")
    if not measurements.number(merged) or not (at <= merged < at + DAY):
        return ""
    title = str(candidate.get("title") or "")
    text = title + "\n" + str(candidate.get("body") or "")
    commit = str(merge.get("commit") or "")
    if not _names(text, pr, commit):
        return ""
    if re.match(r"\s*revert\b", title, re.I):
        return "revert"
    branch = str(candidate.get("headRefName") or "")
    if re.match(r"hotfix[/-]", branch, re.I) or re.search(r"\bhot-?fix", title, re.I):
        return "hotfix"
    return ""


def merged_since(repo: str, since: float) -> list[Row] | None:
    """The pull requests merged in repo since `since`, each with its merge time as _at; None when GitHub did not answer
    or the answer may be cut off."""
    day = time.strftime("%Y-%m-%d", time.gmtime(since))
    got = ghcalls.json_call("hotfixsweep", ["pr", "list", "-R", repo, "--state", "merged", "--limit", str(LIMIT),
                                            "--search", f"merged:{day}..*", "--json",
                                            "number,title,body,headRefName,mergedAt"], timeout=60)
    if not isinstance(got, list) or len(got) >= LIMIT:
        return None
    from . import store
    out = []
    for item in got:
        if isinstance(item, dict) and type(item.get("number")) is int:
            out.append({**item, "_at": store.ts(item.get("mergedAt"))})
    return out


def sweep(now: float | None = None, *, ledger: Path | None = None) -> dict[str, int]:
    """One pass: check every due merge's 24 hours and record the result. Returns counts for the log and tests."""
    now = time.time() if now is None else now
    rows = _ledger_rows(ledger or quality.LEDGER)
    due = due_merges(rows, now)
    report = {"due": len(due), "checked": 0, "hotfixes": 0, "unanswered": 0}
    by_repo: dict[str, list[Row]] = {}
    for m in due:
        by_repo.setdefault(m["repo"], []).append(m)
    for repo, merges in sorted(by_repo.items()):
        merged = merged_since(repo, min(m["at"] for m in merges))
        if merged is None:
            report["unanswered"] += len(merges)
            continue
        for m in merges:
            for c in merged:
                kind = impact(m, c)
                if not kind:
                    continue
                measurements.emit_idempotent("hotfix", f"{m['eventId']}:by:{c['number']}", c["_at"], "GitHub",
                                             repo=repo, pr=m["pr"], confirmed=True, byPr=c["number"], kind=kind,
                                             thread=m.get("thread"), episodeId=m.get("episodeId"))
                report["hotfixes"] += 1
            keep = {k: v for k, v in m.items()
                    if k not in ("schema", "metric", "eventId", "at", "source", "observedAt", "hotfixThrough")}
            measurements.emit_idempotent("merge", m["eventId"], m["at"], m["source"], **keep, hotfixThrough=m["at"] + DAY)
            report["checked"] += 1
    return report


def worker() -> None:
    try:
        report = sweep()
        if report["due"]:
            from . import store
            store.log_decision({"decision": "hotfix-sweep", **report})
    except Exception as exc:  # a timer must never take the board down; the next sweep tries again
        from . import store
        store.log_decision({"decision": "hotfix-sweep-error", "reason": type(exc).__name__})
    finally:
        _lock.release()


def tick() -> None:
    global _next
    from . import pr_sweep, store
    if store.CANARY or not pr_sweep.enabled():
        return
    if time.monotonic() >= _next and _lock.acquire(False):
        _next = time.monotonic() + EVERY
        threading.Thread(target=worker, daemon=True, name="hotfix-sweep").start()
