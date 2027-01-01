"""The daily morning PR management report: what merged, what merged only after retries, what is open and needs a
decision, and what went stale, grouped by the project tags of the threads that own the work.

Sources, cheapest first: the board's own threads (their PR binding, tags, status and last update), the PR recovery
table (``pr-recovery.sqlite3``: repair attempts, ejections, escalations), the merge queue's receipts, and, when asked
and available, ``gh pr list`` for the repositories those name (or the ``repos`` override), with a short timeout and a
quiet fallback when offline or without ``gh``. ``store.lock`` is released before any subprocess.

Categories: ``merged`` (merged within the window, no retry history), ``retried_merged`` (merged within the window after
repairs, ejections, or a reopen), ``not_merged`` (open and needing action: green_ready, ci_red, conflicts,
waiting_review, draft) and ``stale`` (open PRs or open idle threads untouched for ``pr_stale_hours``).

Persistence: ``<DATA>/plugins/morning-pr-report/data.json`` (atomic replace) holds the latest report, the local date of
the last scheduled report, snooze markers and the action history. Quick actions (merge, retry, close, snooze) log to
the decision log and answer ``{"ok", "action", "item_id", "result"}``."""
from __future__ import annotations

import contextlib
import copy
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

from . import cleanup, config, store, tags

PLUGIN_ID = "morning-pr-report"
CATEGORIES = ("merged", "retried_merged", "not_merged", "stale")
ACTIONS = ("merge", "retry", "close", "snooze")
OPEN_STATUSES = ("green_ready", "ci_red", "conflicts", "waiting_review", "draft")
DEFAULT_HOUR = 8
DEFAULT_WINDOW_H = 24.0
DEFAULT_STALE_H = 24.0
DEFAULT_SNOOZE_H = 24.0
MAX_REPOS = 12
GH_TIMEOUT_S = 20.0
GH_FIELDS = ("number,title,state,isDraft,mergedAt,updatedAt,createdAt,url,headRefName,mergeable,mergeStateStatus,"
             "statusCheckRollup,reviewDecision")
_RED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
_GREEN = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_lock = threading.RLock()

STATUS_REASON = {
    "green_ready": "checks green and mergeable: ready to merge",
    "ci_red": "checks failing: needs a fix round",
    "conflicts": "merge conflict with its base branch",
    "waiting_review": "waiting for checks or review",
    "draft": "still a draft",
    "stale": "no activity past the stale threshold",
}
STATUS_ACTIONS = {
    "green_ready": ["merge", "snooze"],
    "ci_red": ["retry", "close", "snooze"],
    "conflicts": ["retry", "close", "snooze"],
    "waiting_review": ["retry", "snooze"],
    "draft": ["retry", "close", "snooze"],
    "stale": ["retry", "close", "snooze"],
}


# ---- settings and persistence ----------------------------------------------------------------------------------------

def _plugin_settings() -> dict[str, Any]:
    raw = config.setting("plugins", {})
    mine = raw.get(PLUGIN_ID) if isinstance(raw, dict) else None
    return dict(mine) if isinstance(mine, dict) else {}


def _num(value: Any, default: float, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    num = float(value)
    if num != num or num < lo or num > hi:
        return default
    return num


def report_hour() -> int:
    mine = _plugin_settings()
    raw = mine.get("hour", config.setting("morning_report_hour", DEFAULT_HOUR))
    return int(_num(raw, DEFAULT_HOUR, 0, 23))


def window_hours_default() -> float:
    return _num(_plugin_settings().get("window_hours"), DEFAULT_WINDOW_H, 1, 24 * 31)


def stale_hours() -> float:
    return _num(config.setting("pr_stale_hours", DEFAULT_STALE_H), DEFAULT_STALE_H, 0, 8760)


def data_file() -> pathlib.Path:
    return config.DATA / "plugins" / PLUGIN_ID / "data.json"


def load_data() -> dict[str, Any]:
    try:
        raw = json.loads(data_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_data(data: Mapping[str, Any]) -> None:
    path = data_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            with contextlib.suppress(OSError):
                os.remove(tmp)


# ---- sources ---------------------------------------------------------------------------------------------------------

def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _ts(value: Any) -> float:
    if not isinstance(value, str) or not value:
        return 0.0
    got = store.ts(value)
    if got:
        return float(got)
    with contextlib.suppress(ValueError):          # GitHub's and receipts' ISO forms with fractions or offsets
        import datetime
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    return 0.0


def _thread_snapshot() -> dict[str, dict[str, Any]]:
    """The fields of every work thread the report reads, copied under the lock."""
    keep = ("id", "title", "status", "run", "kind", "tags", "pr", "updated", "cwd", "whereShort", "snoozeUntil",
            "reopenedAt", "hold", "startWhen", "driver", "complete")
    out: dict[str, dict[str, Any]] = {}
    with store.lock:
        for tid, t in store.state["threads"].items():
            if tid == "ORCH" or not isinstance(t, dict) or t.get("kind") in ("review", "probe"):
                continue
            row = {k: copy.deepcopy(t.get(k)) for k in keep if k in t}
            row["id"] = tid
            row["inProc"] = tid in store.procs
            out[tid] = row
    return out


def _recovery_rows() -> dict[tuple[str, int], dict[str, Any]]:
    """PR recovery history by (repo, number), read-only; {} when the table does not exist yet."""
    path = config.DATA / "pr-recovery.sqlite3"
    if not path.is_file():
        return {}
    out: dict[tuple[str, int], dict[str, Any]] = {}
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            for row in db.execute("SELECT repo, pr, tid, attempts, ejected, escalated FROM prs"):
                out[(str(row["repo"]).lower(), int(row["pr"]))] = {
                    "tid": row["tid"] or "", "attempts": int(row["attempts"] or 0),
                    "ejected": bool(row["ejected"]), "escalated": bool(row["escalated"])}
    except sqlite3.Error:
        return {}
    return out


def _receipts() -> dict[tuple[str, int], dict[str, Any]]:
    try:
        raw = json.loads((config.DATA / "trunk-queue-receipts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[tuple[str, int], dict[str, Any]] = {}
    if isinstance(raw, dict):
        for key, rec in raw.items():
            repo, _, num = str(key).rpartition("#")
            if repo and num.isdigit() and isinstance(rec, dict):
                out[(repo.lower(), int(num))] = rec
    return out


def _gh_available() -> bool:
    return shutil.which("gh") is not None


def github_default() -> bool:
    """Live GitHub reads are on unless turned off; a test board (data in the temp folder) never calls GitHub."""
    env = (os.environ.get("BOARD_MORNING_GH") or "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return not cleanup.is_test_data()


def _gh_list(repo: str) -> tuple[list[dict[str, Any]], str]:
    cmd = ["gh", "pr", "list", "--repo", repo, "--state", "all", "--limit", "50", "--json", GH_FIELDS]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=GH_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"{type(exc).__name__}"
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        return [], (lines[-1][:160] if lines else "gh failed")
    try:
        rows = json.loads(proc.stdout or "[]")
    except ValueError:
        return [], "gh answered something that is not JSON"
    return ([r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []), ""


def _own_orgs() -> set[str]:
    from . import policy
    try:
        return {str(o).lower() for o in policy.load().get("own_orgs") or []}
    except Exception:
        return set()


def discover_repos(threads_map: Mapping[str, Mapping[str, Any]], recovery: Iterable[tuple[str, int]],
                   receipts: Iterable[tuple[str, int]], override: Iterable[str] | None = None) -> list[str]:
    """The repositories to ask GitHub about: the override, else those the board's threads, recovery rows and queue
    receipts name, kept to the user's organizations when own_orgs is set."""
    if override:
        picked = [str(r).strip().lower() for r in override if isinstance(r, str) and "/" in r]
        return list(dict.fromkeys(picked))[:MAX_REPOS]
    found: list[str] = []
    for t in threads_map.values():
        pr = t.get("pr")
        if isinstance(pr, dict) and pr.get("repo"):
            found.append(str(pr["repo"]).lower())
    found += [repo for repo, _ in recovery] + [repo for repo, _ in receipts]
    orgs = _own_orgs()
    kept = [r for r in dict.fromkeys(found) if "/" in r and (not orgs or r.split("/")[0] in orgs)]
    return kept[:MAX_REPOS]


# ---- classification --------------------------------------------------------------------------------------------------

def ci_state(rollup: Any) -> str:
    """green, red, pending or unknown from a statusCheckRollup list."""
    if not isinstance(rollup, list) or not rollup:
        return "unknown"
    pending = False
    for c in rollup:
        if not isinstance(c, dict):
            continue
        concl = str(c.get("conclusion") or "").upper()
        state = str(c.get("state") or "").upper()
        status = str(c.get("status") or "").upper()
        if concl in _RED or state in ("FAILURE", "ERROR"):
            return "red"
        if concl in _GREEN or state == "SUCCESS":
            continue
        if status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED") or state in ("PENDING", "EXPECTED") or not concl:
            pending = True
    return "pending" if pending else "green"


def open_status(pr: Mapping[str, Any]) -> str:
    if pr.get("isDraft") or str(pr.get("mergeStateStatus") or "").upper() == "DRAFT":
        return "draft"
    if str(pr.get("mergeable") or "").upper() == "CONFLICTING" or str(pr.get("mergeStateStatus") or "").upper() == "DIRTY":
        return "conflicts"
    ci = str(pr.get("ci") or "") or ci_state(pr.get("statusCheckRollup"))
    if ci == "red":
        return "ci_red"
    if ci == "green" and str(pr.get("mergeable") or "MERGEABLE").upper() in ("MERGEABLE", "UNKNOWN") \
            and str(pr.get("reviewDecision") or "").upper() not in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
        return "green_ready"
    return "waiting_review"


def _retry_history(t: Mapping[str, Any] | None, rec: Mapping[str, Any] | None, pr: Mapping[str, Any]) -> list[str]:
    why: list[str] = []
    if rec:
        if int(rec.get("attempts") or 0) >= 1:
            why.append(f"{int(rec['attempts'])} repair attempt(s)")
        if rec.get("ejected"):
            why.append("ejected from the merge queue")
        if rec.get("escalated"):
            why.append("escalated")
    retries = pr.get("retries")
    if isinstance(retries, int) and not isinstance(retries, bool) and retries > 0:
        why.append(f"{retries} retr{'y' if retries == 1 else 'ies'}")
    if t and t.get("reopenedAt"):
        why.append("thread reopened")
    return why


def _group(item_tags: list[str], repo: str) -> str:
    return item_tags[0] if item_tags else (repo.split("/")[-1] if repo else "untagged")


def _thread_for(threads_map: Mapping[str, Mapping[str, Any]], repo: str, number: int, branch: str) -> str:
    for tid, t in threads_map.items():
        pr = t.get("pr")
        if not isinstance(pr, dict):
            continue
        same_repo = str(pr.get("repo") or "").lower() == repo
        if same_repo and int(pr.get("number") or pr.get("pr") or 0) == number:
            return tid
        if same_repo and branch and branch in (pr.get("branch"), pr.get("headRefName")):
            return tid
    return ""


def classify_items(threads_map: Mapping[str, Mapping[str, Any]], gh_prs: Mapping[str, list[dict[str, Any]]], *,
                   recovery: Mapping[tuple[str, int], Mapping[str, Any]] | None = None,
                   receipts: Mapping[tuple[str, int], Mapping[str, Any]] | None = None,
                   snoozes: Mapping[str, float] | None = None, now: float | None = None,
                   window_hours: float = DEFAULT_WINDOW_H, stale_after_hours: float = DEFAULT_STALE_H) -> list[dict[str, Any]]:
    """Every report item, classified. Pure: reads only what it is given."""
    now = time.time() if now is None else now
    recovery = recovery or {}
    receipts = receipts or {}
    snoozes = snoozes or {}
    window_s, stale_s = window_hours * 3600.0, stale_after_hours * 3600.0
    prs: dict[tuple[str, int], dict[str, Any]] = {}
    t: Mapping[str, Any] | None
    for tid, t in threads_map.items():                 # the board's own bindings first
        pr = t.get("pr")
        if isinstance(pr, dict) and pr.get("repo") and int(pr.get("number") or pr.get("pr") or 0) > 0:
            key = (str(pr["repo"]).lower(), int(pr.get("number") or pr.get("pr") or 0))
            prs[key] = {"repo": key[0], "number": key[1], "title": t.get("title") or "", "url": pr.get("url") or "",
                        "state": str(pr.get("state") or "OPEN").upper(), "mergedAt": pr.get("mergedAt") or "",
                        "updatedAt": pr.get("updatedAt") or t.get("updated") or "", "branch": pr.get("branch") or "",
                        "isDraft": bool(pr.get("isDraft")), "mergeable": pr.get("mergeable") or "",
                        "mergeStateStatus": pr.get("mergeStateStatus") or "", "ci": pr.get("ci") or "",
                        "statusCheckRollup": pr.get("statusCheckRollup"), "reviewDecision": pr.get("reviewDecision") or "",
                        "retries": pr.get("retries"), "thread": tid, "source": "board"}
    for repo, rows in gh_prs.items():                  # live GitHub data wins where it has the field
        for p in rows:
            try:
                number = int(p.get("number") or 0)
            except (TypeError, ValueError):
                continue
            if number <= 0:
                continue
            key = (repo.lower(), number)
            cur = prs.get(key, {"repo": key[0], "number": number, "thread": "", "source": "github"})
            cur.update({k: p[k] for k in ("title", "url", "mergedAt", "updatedAt", "isDraft", "mergeable", "mergeStateStatus",
                                          "statusCheckRollup", "reviewDecision") if p.get(k) not in (None, "")})
            cur["state"] = str(p.get("state") or cur.get("state") or "OPEN").upper()
            cur["branch"] = p.get("headRefName") or cur.get("branch") or ""
            cur["ci"] = ""                                # recompute from the live rollup
            if cur.get("source") == "board":
                cur["source"] = "board+github"
            prs[key] = cur

    items: list[dict[str, Any]] = []
    pr_threads: set[str] = set()
    for key, p in prs.items():
        tid = p.get("thread") or _thread_for(threads_map, key[0], key[1], str(p.get("branch") or ""))
        rec = recovery.get(key)
        if not tid and rec and rec.get("tid") in threads_map:
            tid = str(rec["tid"])
        t = threads_map.get(tid) if tid else None
        if tid:
            pr_threads.add(tid)
        item_tags = tags.thread_tags(dict(t)) if t else []
        item_id = f"pr:{key[0]}#{key[1]}"
        updated = max(_ts(p.get("updatedAt")), _ts((t or {}).get("updated")))
        base = {"id": item_id, "kind": "pr", "repo": key[0], "number": key[1], "ref": f"{key[0]}#{key[1]}",
                "url": p.get("url") or f"https://github.com/{key[0]}/pull/{key[1]}", "title": p.get("title") or "",
                "thread": tid, "threadTitle": (t or {}).get("title") or "", "tags": item_tags,
                "group": _group(item_tags, key[0]), "updatedAt": _iso(updated) if updated else "",
                "ageHours": round((now - updated) / 3600.0, 1) if updated else None, "source": p.get("source"),
                "queued": key in receipts}
        if rec:
            base["attempts"] = int(rec.get("attempts") or 0)
        state = str(p.get("state") or "OPEN").upper()
        if state == "MERGED":
            merged_at = _ts(p.get("mergedAt"))
            if not merged_at or now - merged_at > window_s:
                continue
            history = _retry_history(t, rec, p)
            items.append({**base, "category": "retried_merged" if history else "merged", "status": "merged",
                          "mergedAt": _iso(merged_at), "reason": "; ".join(history) or "merged cleanly", "actions": []})
            continue
        if state != "OPEN":
            continue
        if t and t.get("status") == "done" and not gh_prs:
            continue                                  # a closed thread's binding without live data says nothing new
        status = open_status(p)
        stale = bool(updated) and now - updated >= stale_s and status != "green_ready"
        cat, st = ("stale", "stale") if stale else ("not_merged", status)
        reason = STATUS_REASON[st] if not stale else f"no activity for {int((now - updated) // 3600)} h ({STATUS_REASON[status]})"
        items.append({**base, "category": cat, "status": st, "prStatus": status, "reason": reason,
                      "actions": list(STATUS_ACTIONS[st])})

    for tid, t in threads_map.items():                 # idle open work threads with no PR of their own
        if tid in pr_threads or t.get("status") == "done" or t.get("run") == "running" or t.get("inProc") \
                or t.get("startWhen"):
            continue
        updated = _ts(t.get("updated"))
        if not updated or now - updated < stale_s:
            continue
        item_tags = tags.thread_tags(dict(t))
        repo = str(t.get("whereShort") or "")
        items.append({"id": f"thread:{tid}", "kind": "thread", "repo": repo, "number": 0, "ref": tid, "url": "",
                      "title": t.get("title") or tid, "thread": tid, "threadTitle": t.get("title") or "",
                      "tags": item_tags, "group": _group(item_tags, repo), "updatedAt": _iso(updated),
                      "ageHours": round((now - updated) / 3600.0, 1), "source": "board", "queued": False,
                      "category": "stale", "status": "stale",
                      "reason": f"open thread untouched for {int((now - updated) // 3600)} h",
                      "actions": list(STATUS_ACTIONS["stale"])})

    for item in items:
        until = float(snoozes.get(item["id"]) or 0.0)
        owner = threads_map.get(item["thread"]) if item["thread"] else None
        until = max(until, _ts((owner or {}).get("snoozeUntil")))
        if until > now:
            item["snoozedUntil"] = _iso(until)
    order = {c: i for i, c in enumerate(CATEGORIES)}
    items.sort(key=lambda i: (order[i["category"]], -(i.get("ageHours") or 0.0), i["id"]))
    return items


# ---- the report ------------------------------------------------------------------------------------------------------

def is_decision(item: Mapping[str, Any]) -> bool:
    return item.get("category") in ("not_merged", "stale") and not item.get("snoozedUntil") and not item.get("actionStatus", {}).get("done")


def summarize(items: list[dict[str, Any]], *, tag: str = "") -> dict[str, Any]:
    tag = str(tag or "").strip().lower()
    shown = [i for i in items if not tag or tag in (i.get("tags") or [])]
    counts = {c: sum(1 for i in shown if i["category"] == c) for c in CATEGORIES}
    counts["decision_points"] = sum(1 for i in shown if is_decision(i))
    tag_counts: dict[str, int] = {}
    for i in items:
        for x in i.get("tags") or []:
            tag_counts[x] = tag_counts.get(x, 0) + 1
    return {"items": shown, "counts": counts, "tag": tag,
            "tags": [{"tag": k, "count": v} for k, v in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
            "sections": {c: [i["id"] for i in shown if i["category"] == c] for c in CATEGORIES}}


def digest(report: Mapping[str, Any]) -> str:
    """A compact markdown digest, one or two screens."""
    c = report.get("counts") or {}
    head = (f"# Morning PR report · {report.get('date', '')}\n\n"
            f"Last {int(float(report.get('windowHours') or DEFAULT_WINDOW_H))} h: **{c.get('merged', 0)}** merged, "
            f"**{c.get('retried_merged', 0)}** merged after retries, **{c.get('not_merged', 0)}** open, "
            f"**{c.get('stale', 0)}** stale · **{c.get('decision_points', 0)}** decision point(s)"
            + (f" · tag `{report['tag']}`" if report.get("tag") else "") + "\n")
    items = report.get("items") or []
    titles = {"not_merged": "Decision points: not merged", "stale": "Decision points: stale work",
              "retried_merged": "Retried & merged", "merged": "Merged"}
    parts = [head]
    for cat in ("not_merged", "stale", "retried_merged", "merged"):
        rows = [i for i in items if i["category"] == cat]
        if not rows:
            continue
        parts.append(f"\n## {titles[cat]} ({len(rows)})\n")
        for i in rows[:12]:
            tag_s = f" [{', '.join(i['tags'])}]" if i.get("tags") else ""
            acts = f" → {' / '.join(i['actions'])}" if i.get("actions") and is_decision(i) else ""
            parts.append(f"- `{i['ref']}` {i['title'][:70]}{tag_s}: {i['reason']}{acts}\n")
        if len(rows) > 12:
            parts.append(f"- … and {len(rows) - 12} more\n")
    return "".join(parts)


def generate(*, repos: Iterable[str] | None = None, window_hours: float | None = None, include_github: bool | None = None,
             now: float | None = None, persist: bool = True, scheduled: bool = False) -> dict[str, Any]:
    """Collect, classify and (by default) persist a fresh report. Never raises for an unreachable GitHub."""
    now = time.time() if now is None else now
    window = _num(window_hours, window_hours_default(), 1, 24 * 31) if window_hours is not None else window_hours_default()
    threads_map = _thread_snapshot()
    recovery = _recovery_rows()
    receipts = _receipts()
    use_gh = github_default() if include_github is None else bool(include_github)
    override = list(repos) if repos else (_plugin_settings().get("repos") or None)
    repo_list = discover_repos(threads_map, recovery, receipts, override if isinstance(override, list) else None)
    gh_prs: dict[str, list[dict[str, Any]]] = {}
    gh_errors: dict[str, str] = {}
    if use_gh and repo_list:
        if not _gh_available():
            gh_errors["*"] = "gh is not installed"
        else:
            for repo in repo_list:                     # no store.lock is held here
                rows, err = _gh_list(repo)
                if err:
                    gh_errors[repo] = err
                else:
                    gh_prs[repo] = rows
    with _lock:
        data = load_data()
        snoozes = {k: float(v) for k, v in (data.get("snoozes") or {}).items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > now}
        items = classify_items(threads_map, gh_prs, recovery=recovery, receipts=receipts, snoozes=snoozes, now=now,
                               window_hours=window, stale_after_hours=stale_hours())
        raw_history = data.get("actions")
        history: dict[str, Any] = raw_history if isinstance(raw_history, dict) else {}
        for item in items:
            done = history.get(item["id"])
            if isinstance(done, dict) and now - _ts(done.get("at")) < window * 3600.0:
                item["actionStatus"] = done
        summary = summarize(items)
        report = {"ok": True, "generatedAt": _iso(now), "date": time.strftime("%Y-%m-%d", time.localtime(now)),
                  "windowHours": window, "staleHours": stale_hours(), "scheduled": scheduled,
                  "sources": {"threads": len(threads_map), "recovery": len(recovery), "receipts": len(receipts),
                              "repos": repo_list, "github": {"used": bool(use_gh and gh_prs), "errors": gh_errors}},
                  "allItems": items, **{k: v for k, v in summary.items() if k != "items"}, "items": summary["items"]}
        report["digest"] = digest(report)
        if persist:
            data["latest"] = report
            data["snoozes"] = snoozes
            save_data(data)
    return report


def view(report: Mapping[str, Any], *, tag: str = "") -> dict[str, Any]:
    """The report, optionally sliced by one project tag (counts, sections and digest follow the slice)."""
    items = list(report.get("allItems") or report.get("items") or [])
    out = {k: v for k, v in report.items() if k != "allItems"}
    out.update(summarize(items, tag=tag))
    out["digest"] = digest(out)
    return out


def latest(*, tag: str = "", refresh: bool = False, window_hours: float | None = None) -> dict[str, Any]:
    """The persisted report (made now when there is none, when refresh is asked, or for another window)."""
    with _lock:
        rep = load_data().get("latest")
    if refresh or not isinstance(rep, dict) or (window_hours is not None and float(rep.get("windowHours") or 0) != float(window_hours)):
        rep = generate(window_hours=window_hours)
    return view(rep, tag=tag)


def maybe_generate_scheduled(now: float | None = None) -> dict[str, Any]:
    """Once per local calendar day, at or after the configured hour: make and keep the morning report."""
    now = time.time() if now is None else now
    local = time.localtime(now)
    today = time.strftime("%Y-%m-%d", local)
    hour = report_hour()
    with _lock:
        last = str(load_data().get("last_report_date") or "")
    if last == today:
        return {"generated": False, "date": today, "reason": "already made today"}
    if local.tm_hour < hour:
        return {"generated": False, "date": today, "reason": f"waits for {hour:02d}:00"}
    rep = generate(now=now, scheduled=True)
    with _lock:
        data = load_data()
        data["last_report_date"] = today
        save_data(data)
    return {"generated": True, "date": today, "counts": rep.get("counts")}


# ---- quick actions ---------------------------------------------------------------------------------------------------

def _run_gh(cmd: list[str]) -> dict[str, Any]:
    if not _gh_available():
        return {"ran": False, "error": "gh is not installed"}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=GH_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ran": False, "error": type(exc).__name__}
    out = (proc.stdout or proc.stderr or "").strip()[-300:]
    return {"ran": True, "exitCode": proc.returncode, "output": out, **({"error": out or "gh failed"} if proc.returncode else {})}


def _production(repo: str) -> bool:
    from . import policy
    try:
        return bool(repo) and bool(policy.is_production_repo(repo))
    except Exception:
        return True                                     # unsure: treat it as production, never act


def _thread_state(tid: str) -> dict[str, Any]:
    with store.lock:
        t = store.state["threads"].get(tid)
        if not isinstance(t, dict):
            return {}
        return {"status": t.get("status"), "run": t.get("run"), "running": t.get("run") == "running" or tid in store.procs}


def _nudge(tid: str, text: str) -> dict[str, Any]:
    from . import threads
    msg = threads.enqueue(tid, text, auto=True, orch_kind="morning-report")
    return {"thread": tid, "queued": msg is not None,
            **({} if msg is not None else {"why": "the thread did not take the message (held, waiting or asking you)"})}


def _snooze_thread(tid: str, until: float) -> bool:
    with store.lock:
        t = store.state["threads"].get(tid)
        if not isinstance(t, dict) or tid == "ORCH":
            return False
        t["snoozeUntil"] = _iso(until)
    store.save_and_push(tids=(tid,))
    return True


def _close_thread(tid: str, actor: str) -> dict[str, Any]:
    from . import cycle, grants
    with store.lock:
        t = store.state["threads"].get(tid)
        if not isinstance(t, dict) or tid == "ORCH":
            return {"closed": False, "why": "no such thread"}
        if t.get("run") == "running" or tid in store.procs:
            return {"closed": False, "why": "it is running"}
        if t.get("status") == "done":
            return {"closed": True, "why": "already closed"}
        cycle.close(tid, t, "morning-report", actor == "user", actor=actor)
        store.invalidate_decision(t)
        t["status"], t["complete"], t["updated"] = "done", False, store.now()
        t.pop("snoozeUntil", None)
        t.pop("parked", None)
        grants.closed(t)
    store.save_and_push(tids=(tid,))
    return {"closed": True}


def _find(item_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data = load_data()
    rep = data.get("latest")
    if not isinstance(rep, dict):
        raise KeyError(item_id)
    for item in rep.get("allItems") or []:
        if isinstance(item, dict) and item.get("id") == item_id:
            return data, item
    raise KeyError(item_id)


def execute_action(item_id: str, action: str, *, actor: str = "user", params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Run one quick action on a report item. KeyError: no such item. ValueError: an action that does not apply."""
    params = dict(params or {})
    action = str(action or "").strip().lower()
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    raw_dry = params.get("dry_run", False)
    if not isinstance(raw_dry, bool):
        raise ValueError("dry_run must be a boolean")
    dry = raw_dry
    with _lock:
        _, item = _find(str(item_id or ""))
    tid, repo, number = str(item.get("thread") or ""), str(item.get("repo") or ""), int(item.get("number") or 0)
    is_pr = item.get("kind") == "pr" and number > 0 and "/" in repo
    now = time.time()
    result: dict[str, Any] = {"dryRun": dry}

    if action == "merge":
        if not is_pr or item.get("category") != "not_merged" or item.get("status") != "green_ready":
            raise ValueError("merge is only for an open PR whose checks are green")
        if _production(repo):
            raise ValueError(f"{repo} is a production repository: merge it yourself through its own process")
        if tid and _thread_state(tid):
            text = (f"Morning PR report: {item['ref']} is green and ready to merge. Land it through the board's merge "
                    "pipeline (your MERGE REQUEST line with the head sha), or say why it should wait.")
            result.update({"via": "thread", "thread": tid, "message": text})
            if not dry:
                result.update(_nudge(tid, text))
        else:
            cmd = ["gh", "pr", "merge", str(number), "--repo", repo, "--auto", "--squash"]
            result.update({"via": "gh", "command": " ".join(cmd)})
            if not dry:
                from . import pr_sweep
                if not pr_sweep.own(repo):
                    raise ValueError(f"{repo} is not one of your own repositories (own_orgs): merge it on GitHub")
                result.update(_run_gh(cmd))
    elif action == "retry":
        if item.get("category") not in ("not_merged", "stale"):
            raise ValueError("retry is for open or stale work")
        if tid and _thread_state(tid):
            st = _thread_state(tid)
            text = (f"Morning PR report: {item['ref']} needs another round ({item.get('reason', '')}). Pick it up: fix "
                    "what blocks it, push, and report where it stands.")
            result.update({"via": "thread", "thread": tid, "message": text})
            if st.get("running"):
                result.update({"queued": False, "why": "already running"})
            elif not dry:
                result.update(_nudge(tid, text))
        if is_pr:
            result["recoveryTrigger"] = True
            if not dry:
                from .db import SqliteBoardStore
                with contextlib.suppress(sqlite3.Error, OSError):
                    SqliteBoardStore.signal_prs(config.DATA, repo, {number}, now)
        if "via" not in result and not is_pr:
            raise ValueError("nothing to retry: no owning thread and no PR")
    elif action == "close":
        if item.get("category") not in ("not_merged", "stale"):
            raise ValueError("close is for open or stale work")
        if is_pr:
            if _production(repo):
                raise ValueError(f"{repo} is a production repository: close it yourself")
            cmd = ["gh", "pr", "close", str(number), "--repo", repo, "--comment", "Closed from the board's morning PR report."]
            result.update({"via": "gh", "command": " ".join(cmd[:6])})
            if not dry:
                result.update(_run_gh(cmd))
        elif tid:
            result.update({"via": "thread", "thread": tid})
            if not dry:
                result.update(_close_thread(tid, actor))
        else:
            raise ValueError("nothing to close")
    else:  # snooze
        hours = _num(params.get("hours", DEFAULT_SNOOZE_H), DEFAULT_SNOOZE_H, 0.1, 24 * 62)
        until = now + hours * 3600.0
        result.update({"hours": hours, "until": _iso(until)})
        if not dry:
            if tid:
                result["threadSnoozed"] = _snooze_thread(tid, until)

    ok = not result.get("error")
    status_rec = {"action": action, "ok": ok, "at": _iso(now), "by": actor, "dryRun": dry,
                  "done": bool(ok and not dry and action in ("merge", "close", "snooze", "retry"))}
    if not dry:
        with _lock:
            data, _ = _find(item["id"])
            if action == "snooze" and ok:
                data.setdefault("snoozes", {})[item["id"]] = until
            data.setdefault("actions", {})[item["id"]] = status_rec
            for it in (data.get("latest") or {}).get("allItems") or []:
                if isinstance(it, dict) and it.get("id") == item["id"]:
                    it["actionStatus"] = status_rec
                    if action == "snooze" and ok:
                        it["snoozedUntil"] = _iso(until)
            latest_rep = data.get("latest")
            if isinstance(latest_rep, dict):
                latest_rep.update({k: v for k, v in summarize(latest_rep.get("allItems") or []).items() if k != "items"})
                latest_rep["items"] = latest_rep.get("allItems") or []
                latest_rep["digest"] = digest(latest_rep)
            save_data(data)
    store.log_decision({"thread": tid or "BOARD", "decision": "morning-report-action", "source": actor,
                        "message": f"{action}{' (dry run)' if dry else ''} {item['ref']}: "
                                   f"{'ok' if ok else result.get('error', 'failed')}"[:200],
                        "item": item["id"], "action": action, "dryRun": dry})
    return {"ok": ok, "action": action, "item_id": item["id"], "result": result, "actionStatus": status_rec}
