"""Structural reliability watchdog for Board.

Runs five bounded, single-purpose invariant checkers so threads, PRs, cloud guards,
delivery receipts, and scheduled/nightly CI signals recover automatically instead of staying silently stranded:

  1. check_pr_recovery       - active-repo open/conflicted/ejected PR recovery
  2. check_cloud_observe     - stale cloud-observe guards and collected tombstones
  3. check_delivery_receipts - undelivered messages, pending inbox receipts, stale remoteWait
  4. check_stalled_threads   - orphaned working/running threads and 3-retry park/outage resurfacing
  5. check_nightly_ci        - scheduled/nightly fuzz, mutation, and video UAT failure auto-dispatch

Concurrency and isolation invariants:
  - store.lock is ALWAYS released before subprocess, git, network, or SQLite I/O.
  - Sibling Board instances (e.g., Main/Staging) and their processes/data folders are never
    signaled, stopped, or modified; process liveness probes are strictly read-only.
  - Every checker is bounded per round, fault-isolated, logged via store.log_decision, and
    observable via health().
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from . import (
    ciwatch,
    cloud,
    cloudmerge,
    cloudobserve,
    cloudturns,
    config,
    delivery,
    engines,
    holds,
    limits,
    measurements,
    mergequeue,
    ownbranches,
    policy,
    pr_recovery,
    pr_sweep,
    production,
    runs,
    senders,
    status,
    store,
    textrules,
    trunk_webhooks,
)
from .db import SqliteBoardStore
from .engines import codex_cloud

EVERY_S = 60.0
PR_BATCH = 16
CLOUD_BATCH = 8
DELIVERY_BATCH = 32
THREAD_BATCH = 64
ORPHAN_RUN_GRACE_S = 30.0
REMOTE_WAIT_ORPHAN_S = float(delivery.OBSERVE_SECONDS)
RETRY_EXHAUSTION_LIMIT = len(limits.RETRY_SECS_RUN)

_OBSERVING_PREFIX = "Observing active Codex Cloud turn"
_CLOUD_STALE_PREFIXES = ("Cloud request already collected/retired", cloudturns.WAIT, _OBSERVING_PREFIX)

CLOCK: Callable[[], float] = time.time

_busy = threading.Lock()
_health_lock = threading.Lock()
_next_mono = 0.0
_health_state: dict[str, Any] = {
    "lastRunAt": "",
    "inFlight": False,
    "runs": 0,
    "invariants": {},
}


def interval_s(settings: dict[str, Any] | None = None) -> float:
    """Periodic watchdog cadence in seconds (0 disables periodic ticks)."""
    env_raw = os.environ.get("BOARD_WATCHDOG_SECONDS")
    raw: Any = env_raw if (env_raw is not None and env_raw.strip() != "") else None
    if raw is None:
        cfg = config.settings() if settings is None else settings
        if isinstance(cfg, dict) and "watchdog_interval_seconds" in cfg:
            raw = cfg.get("watchdog_interval_seconds")
    if raw is None:
        return EVERY_S
    if isinstance(raw, bool):
        return EVERY_S if raw else 0.0
    try:
        secs = float(str(raw).strip())
    except ValueError:
        return EVERY_S
    return max(0.0, secs)


def _default_base(cwd: str) -> str:
    """Read origin's default branch name using safe git flags outside store.lock."""
    if not cwd:
        return "main"
    try:
        res = subprocess.run(
            ["git", *config.GIT_SAFE, "-C", cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if res.returncode == 0:
            ref = res.stdout.strip()
            if ref.startswith("origin/"):
                branch = ref.split("/", 1)[1].strip()
                if branch:
                    return branch
    except (OSError, subprocess.SubprocessError):
        pass
    return "main"


def _target_base(repo: str, cwd: str) -> str:
    """Resolve the repository's integration/target branch (e.g. staging) outside store.lock."""
    return mergequeue.target_branch_for(repo, default_branch=_default_base(cwd), cwd=cwd)


# ---- 1. Active-repo open/conflicted PR recovery ----------------------------------------------------------------------


_pr_probe_at: dict[str, float] = {}


def log_pr_recovery(report: dict[str, Any], dispatched_prs: list[str], pruned_keys: list[str], acted_prs: list[str]) -> bool:
    """Log what a PR recovery sweep did, unless it did something. The same PRs at the same heads and the same counts is the
    sweep's earlier answer: logged once. True when an entry was written."""
    if not (report["reconciled"] or report["pruned"] or report["trunkReconciled"] or report["prReconciled"] or report["prQueued"]):
        return False
    fingerprint = json.dumps([dispatched_prs, pruned_keys, acted_prs, report["reconciled"], report["trunkReconciled"],
                              report["prReconciled"], report["prQueued"]])
    return store.log_decision_once({
        "thread": "BOARD",
        "decision": "watchdog-pr-recovery",
        "source": "watchdog",
        "checked": report["checked"],
        "seeded": report["seeded"],
        "reconciled": report["reconciled"],
        "dispatched": dispatched_prs[:16],
        "pruned": pruned_keys[:16],
        "trunkReconciled": report["trunkReconciled"],
        "prReconciled": report["prReconciled"],
        "prQueued": report["prQueued"],
        "acted": acted_prs[:16],
    }, fingerprint)


def check_pr_recovery(now_s: float | None = None, *, limit: int = PR_BATCH) -> dict[str, Any]:
    """Bounded invariant checker for active-repo open/conflicted/ejected/green/merged PR recovery.

    Reuses pr_recovery, pr_sweep, trunk_webhooks, and rounds.prs_of without full-repo scans.
    Never holds store.lock across git, SQLite, or GitHub CLI I/O.
    """
    from .plugins.core.orchestration import decisions, rounds
    from . import ghcalls, startwhen, waits
    now = CLOCK() if now_s is None else now_s
    budget = max(1, int(limit))
    report: dict[str, Any] = {
        "checked": 0,
        "seeded": 0,
        "reconciled": 0,
        "pruned": 0,
        "trunkReconciled": 0,
        "prReconciled": 0,
        "prQueued": 0,
        "skipped": "",
    }
    if not pr_sweep.enabled():
        report["skipped"] = "disabled"
        return report

    # Snapshot active work threads under store.lock; perform all repo/git/SQLite work outside it. rounds.indexed():
    # prs_of reads each thread's messages from one grouping instead of scanning all of them per thread.
    with store.lock, rounds.indexed():
        active_threads: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None, list[str], bool]] = []
        episodes: dict[str, str] = {}
        for tid, t in store.state["threads"].items():
            if (
                tid == "ORCH"
                or not isinstance(t, dict)
                or t.get("status") == "done"
                or t.get("kind") in ("review", "probe")
                or t.get("hold")
                or t.get("adoptedPr")
            ):
                continue
            cwd = str(t.get("cwd") or "")
            if not cwd:
                continue
            tq = dict(t["trunkQueue"]) if isinstance(t.get("trunkQueue"), dict) else None
            bound_pr = dict(t["pr"]) if isinstance(t.get("pr"), dict) else None
            refs = rounds.prs_of(tid, t)
            if tq or bound_pr or refs:
                active_threads.append((tid, cwd, tq, bound_pr, refs, bool(t.get("complete"))))
                episodes[tid] = str(t.get("episodeId") or tid)
        tw_raw = store.state.get("trunkWebhooks")
        trunk_box = dict(tw_raw.get("tracked") or {}) if isinstance(tw_raw, dict) and isinstance(tw_raw.get("tracked"), dict) else {}

    origins: dict[str, str] = {}
    bases: dict[str, str] = {}
    seeded_keys: list[str] = []
    probe_candidates: list[tuple[str, str, str, int, bool, str]] = []
    for tid, cwd, tq, bound_pr, refs, is_complete in active_threads[:budget]:
        if cwd not in origins:
            origins[cwd] = policy.repo_identity(cwd)
        repo = origins[cwd]
        if not repo or pr_sweep.excluded(repo) or production.skip(repo, "PR recovery"):
            continue
        owned = [b for b in sorted(ownbranches.of(tid)) if b and not cloudmerge.PROTECTED.match(b)]
        if cwd not in bases:
            bases[cwd] = _target_base(repo, cwd)
        base = bases[cwd]

        if tq and tq.get("state") == "queued":
            tq_repo = str(tq.get("repo") or "").strip().lower()
            tq_branch = str(tq.get("branch") or "").strip()
            tq_pr = tq.get("pr")
            if (
                tq_repo == repo
                and isinstance(tq_pr, int)
                and tq_pr > 0
                and tq_branch in owned
                and not ownbranches.claimed_elsewhere(tid, tq_branch)
            ):
                pr_recovery.track(repo, tq_pr, tid, tq_branch, base)
                seeded_keys.append(f"{repo}#{tq_pr}")

        if bound_pr and str(bound_pr.get("state") or "").upper() != "MERGED":
            bp_repo = str(bound_pr.get("repo") or "").strip().lower()
            bp_num = bound_pr.get("number") or bound_pr.get("pr")
            bp_branch = str(bound_pr.get("headRefName") or bound_pr.get("branch") or "").strip()
            if bp_repo == repo and isinstance(bp_num, int) and bp_num > 0:
                if bp_branch and bp_branch in owned and not ownbranches.claimed_elsewhere(tid, bp_branch):
                    if f"{repo}#{bp_num}" not in seeded_keys:
                        pr_recovery.track(repo, bp_num, tid, bp_branch, base)
                        seeded_keys.append(f"{repo}#{bp_num}")
                elif len(owned) == 1 and not ownbranches.claimed_elsewhere(tid, owned[0]):
                    if f"{repo}#{bp_num}" not in seeded_keys:
                        pr_recovery.track(repo, bp_num, tid, owned[0], base)
                        seeded_keys.append(f"{repo}#{bp_num}")
                if not is_complete:
                    probe_candidates.append((tid, cwd, repo, bp_num, bool(bound_pr.get("verified")), base))

        if len(owned) == 1 and not ownbranches.claimed_elsewhere(tid, owned[0]):
            branch = owned[0]
            for ref in refs:
                ref_repo, _, num_s = ref.rpartition("#")
                if ref_repo.lower() == repo and num_s.isdigit():
                    pr_num = int(num_s)
                    if pr_num > 0 and f"{repo}#{pr_num}" not in seeded_keys:
                        pr_recovery.track(repo, pr_num, tid, branch, base)
                        seeded_keys.append(f"{repo}#{pr_num}")

        if not is_complete and refs:
            for ref in reversed(refs):
                ref_repo, _, num_s = ref.rpartition("#")
                if ref_repo.lower() == repo and num_s.isdigit():
                    pr_num = int(num_s)
                    if pr_num > 0:
                        probe_candidates.append((tid, cwd, repo, pr_num, False, base))
                        break

    report["seeded"] = len(seeded_keys)

    # Reconcile bounded due rows from pr-recovery.sqlite3 without racing pr_recovery.worker().
    pruned_keys: list[str] = []
    dispatched_prs: list[str] = []
    acted_prs: list[str] = []                    # PRs the sweep merged or queued, with the head it saw
    checked_keys: set[str] = set()
    if pr_recovery._lock.acquire(blocking=False):
        try:
            due_rows = SqliteBoardStore.claim_prs(config.DATA, now, min(budget, pr_recovery.BATCH))
            for row in due_rows:
                report["checked"] += 1
                row_key = f"{str(row.get('repo') or '').lower()}#{row.get('pr')}"
                tid = str(row.get("tid") or "")
                with store.lock:
                    exists = tid in store.state["threads"]
                    before_msgs = len(store.state["messages"])
                    before_complete = bool((store.state["threads"].get(tid) or {}).get("complete"))
                if not exists:
                    SqliteBoardStore.finish_pr(config.DATA, str(row["repo"]), int(row["pr"]))
                    pruned_keys.append(f"{row['repo']}#{row['pr']}")
                    checked_keys.add(row_key)
                    continue
                try:
                    pr_recovery.reconcile(row, now)
                    with store.lock:
                        after_msgs = len(store.state["messages"])
                        t_after = store.state["threads"].get(tid) or {}
                        after_complete = bool(t_after.get("complete") or t_after.get("status") == "done")
                        raw_bound = t_after.get("pr")
                        bound_after: dict[str, Any] = raw_bound if isinstance(raw_bound, dict) else {}
                        pr_done = str(bound_after.get("state") or "").upper() in ("MERGED", "CLOSED")
                    if after_msgs > before_msgs or (after_complete and not before_complete):
                        report["reconciled"] += 1
                        dispatched_prs.append(f"{row['repo']}#{row['pr']}")
                        checked_keys.add(row_key)
                    elif pr_done:
                        checked_keys.add(row_key)
                except Exception as exc:
                    store.log_decision({
                        "thread": tid or "BOARD",
                        "decision": "watchdog-error",
                        "source": "watchdog",
                        "check": "pr_recovery",
                        "pr": f"{row.get('repo')}#{row.get('pr')}",
                        "reason": type(exc).__name__,
                    })
        finally:
            pr_recovery._lock.release()
    report["pruned"] = len(pruned_keys)

    # Reconcile stale tracked Trunk-queued PRs (bounded, non-blocking coordination with trunk_webhooks).
    trunk_interval = trunk_webhooks.reconcile_interval_s()
    if trunk_interval > 0:
        tracked = trunk_webhooks.tracked_open_prs()
        stale_targets: list[dict[str, Any]] = []
        for item in tracked:
            key = f"{str(item.get('repo') or '').lower()}#{item.get('pr')}"
            raw_rec = trunk_box.get(key)
            rec: dict[str, Any] = raw_rec if isinstance(raw_rec, dict) else {}
            updated = store.ts(rec.get("updatedAt"))
            if not updated or now - updated >= trunk_interval:
                stale_targets.append(item)
            if len(stale_targets) >= budget:
                break
        if stale_targets and trunk_webhooks._reconcile_busy.acquire(blocking=False):
            try:
                for item in stale_targets:
                    key = f"{str(item.get('repo') or '').lower()}#{item.get('pr')}"
                    checked_keys.add(key)
                    res = trunk_webhooks.reconcile_pr(str(item["repo"]), int(item["pr"]), apply=True, now_s=now)
                    if res.get("ok"):
                        report["trunkReconciled"] += 1
            finally:
                trunk_webhooks._reconcile_busy.release()

    # Reconcile bound/referenced PRs on idle incomplete threads (merged -> complete/Accept, green+unqueued -> queue).
    probe_cadence = max(60.0, min(600.0, 60.0 * pr_sweep.threshold("pr_unqueued_minutes", 10)))
    seen_probe: set[str] = set()
    probed = 0
    observed_pr = False
    for tid, cwd, repo, pr_num, was_verified, base in probe_candidates:
        if probed >= budget:
            break
        key = f"{repo}#{pr_num}"
        if key in checked_keys or key in seen_probe:
            continue
        seen_probe.add(key)
        last_probe = _pr_probe_at.get(key, 0.0)
        if last_probe and 0.0 <= (now - last_probe) < probe_cadence:
            continue
        if ghcalls.low("core") or ghcalls.low("graphql"):
            break
        _pr_probe_at[key] = now
        probed += 1
        info = ghcalls.json_call(
            "watchdog",
            [
                "pr", "view", str(pr_num), "-R", repo, "--json",
                "number,state,headRefName,headRefOid,baseRefName,isCrossRepository,isDraft,"
                "mergeable,mergeStateStatus,reviewDecision,autoMergeRequest,updatedAt,createdAt,"
                "mergedAt,closedAt,mergeCommit,url,comments,statusCheckRollup",
            ],
            timeout=12,
        )
        if not isinstance(info, dict):
            continue
        pr_state = str(info.get("state") or "").upper()
        head = str(info.get("headRefOid") or "").strip().lower()
        branch = str(info.get("headRefName") or "").strip()
        mc = info.get("mergeCommit")
        merge_commit = str(mc.get("oid") or "").strip().lower() if isinstance(mc, dict) else ""
        merged_at = str(info.get("mergedAt") or "").strip()
        pr_url = str(info.get("url") or "").strip()
        is_verified = bool(
            was_verified
            or (branch and info.get("isCrossRepository") is False and branch in ownbranches.of(tid)
                and not ownbranches.claimed_elsewhere(tid, branch))
        )
        if pr_state == "MERGED":
            SqliteBoardStore.finish_pr(config.DATA, repo, pr_num)
            now_iso = store.now()
            with store.lock:
                live = store.state["threads"].get(tid)
                if isinstance(live, dict):
                    status.bind_pr(
                        live, repo, pr_num,
                        branch=branch if is_verified else "", head=head, state="MERGED",
                        merge_commit=merge_commit, merged_at=merged_at, url=pr_url, verified=is_verified, pr_times=info,
                    )
                    tq = live.get("trunkQueue")
                    if isinstance(tq, dict) and str(tq.get("repo") or "").lower() == repo and int(tq.get("pr") or 0) == pr_num:
                        tq.update(state="merged", mergedAt=merged_at or now_iso, updatedAt=now_iso)
                        if merge_commit:
                            tq["mergeCommit"] = merge_commit
                    park = live.get("parked")
                    if isinstance(park, dict) and park.get("why") == trunk_webhooks.TRUNK_PARK_WHY:
                        live.pop("parked", None)
                    live["updated"] = now_iso
            store.save_and_push()
            startwhen.apply_pr_state(key, "MERGED", checks="green", now_s=now)
            startwhen.due(now)
            waits.due(now)
            res_c = decisions.mark_complete_if_ready(
                tid,
                reason=f"PR {key} merged",
                source="watchdog",
                pr_merged=True,
                pr_ref=key,
                pr_verified=is_verified,
            )
            if res_c.get("changed"):
                report["prReconciled"] += 1
                acted_prs.append(f"merged {key}@{head[:12]}")
            continue
        if pr_state == "CLOSED" and is_verified:
            with store.lock:
                live = store.state["threads"].get(tid)
                if isinstance(live, dict):
                    status.bind_pr(live, repo, pr_num, branch=branch, head=head, state="CLOSED",
                                   url=pr_url, verified=True, pr_times=info)
                    observed_pr = True
        if pr_state != "OPEN" or info.get("isCrossRepository") is not False or info.get("isDraft"):
            continue
        # first-pass green is the first complete check run of the open pull request, seen here (outside store.lock),
        # not only once it reaches the merge gate: by then a red first run may have been fixed and pushed over
        measurements.emit_pr_observation(repo, pr_num, thread=tid, episode_id=episodes.get(tid) or tid, info=info,
                                         source="GitHub")
        with store.lock:
            live = store.state["threads"].get(tid)
            if isinstance(live, dict):
                status.bind_pr(
                    live, repo, pr_num,
                    branch=branch if is_verified else "", head=head, state="OPEN",
                    url=pr_url, verified=is_verified, pr_times=info,
                )
                observed_pr |= is_verified
        reason, _age = pr_sweep.classify(info, now, trunk_box.get(key, {}))
        if reason == "green and unqueued" and pr_sweep.own(repo):
            with store.lock:
                can_queue = pr_sweep.idle(tid, allow_parked=True, pr_key=key)
            if can_queue and pr_sweep.queue(repo, cwd, info, tid):
                report["prQueued"] += 1
                acted_prs.append(f"queued {key}@{head[:12]}")
        elif reason in ("merge conflict", "Trunk ejection") and is_verified and branch:
            pr_recovery.track(repo, pr_num, tid, branch, base)
            if reason == "Trunk ejection":
                pr_recovery.ejection(repo, pr_num, tid, head)
            else:
                SqliteBoardStore.signal_prs(config.DATA, repo, {pr_num}, 0.0)

    if observed_pr:
        store.persist()
    log_pr_recovery(report, dispatched_prs, pruned_keys, acted_prs)
    return report


# ---- 2. Stale cloud-observe / tombstone collection -------------------------------------------------------------------


def _resolve_observe_exe(explicit: str | None = None) -> str:
    """Validate the standalone --board-observe executable outside store.lock."""
    candidate = explicit if explicit is not None else codex_cloud.executable()
    if not candidate or config.refused_exe(candidate):
        return ""
    if explicit is None and not codex_cloud.standalone(candidate):
        return ""
    try:
        if not pathlib.Path(candidate).is_file():
            return ""
        if cloudobserve.read(candidate, config.HERE) != "board-history-v1":
            return ""
    except (OSError, subprocess.SubprocessError):
        return ""
    return candidate


def check_cloud_observe(
    now_s: float | None = None,
    *,
    limit: int = CLOUD_BATCH,
    exe: str | None = None,
) -> dict[str, Any]:
    """Bounded invariant checker for stale cloud-observe guards and collected tombstones.

    - Migrates any legacy data/cloud-requests artifacts into board.db outside store.lock.
    - Releases orphaned active guards for deleted or done threads whose watcher is verifiably dead.
    - Reconciles collected/abandoned tombstones and observes stale active cloud guards via cloudobserve.
    - Clears stale observingCloud / WAIT banners when no guard or legacy receipt remains.
    """
    del now_s
    budget = max(1, int(limit))
    report: dict[str, Any] = {
        "migrated": 0,
        "releasedOrphanGuards": 0,
        "observed": 0,
        "tombstonesReconciled": 0,
        "staleBannersCleared": 0,
    }

    # 1. Migrate legacy cloud-requests files into board.db outside store.lock.
    try:
        report["migrated"] = cloudturns.migrate_legacy(config.STATE_FILE.parent)
    except OSError:
        report["migrated"] = 0

    # 2. Query active guards directly from SQLite (bounded, outside store.lock).
    repo = store.board_store()
    active_guards = repo.list_active_cloud_guards(limit=budget) if isinstance(repo, SqliteBoardStore) else []

    active_tids: list[str] = []
    for row in active_guards:
        tid = str(row.get("thread_id") or "")
        run_id = str(row.get("run_id") or "")
        try:
            rec = json.loads(str(row.get("payload_json") or ""))
        except ValueError:
            rec = {}
        record = rec if isinstance(rec, dict) else {}
        tid = tid or str(record.get("thread") or "")
        run_id = run_id or str(record.get("run") or "")
        if not tid:
            continue
        with store.lock:
            t = store.state["threads"].get(tid)
            t_snap = dict(t) if isinstance(t, dict) else None
            in_procs = tid in store.procs
        if in_procs or (t_snap is not None and t_snap.get("run") == "running"):
            continue
        if t_snap and t_snap.get("hold") and t_snap.get("status") == "done":
            continue
        if t_snap is None or t_snap.get("status") == "done":
            pid, started = cloudturns._watcher_identity(record, t_snap or {}, run_id)
            if not cloudturns._watcher_alive(pid, started):
                with store.lock:
                    cur = store.state["threads"].get(tid)
                    still_orphan = tid not in store.procs and (cur is None or (cur.get("status") == "done" and cur.get("run") != "running"))
                if still_orphan and cloudturns.release_guard(
                    tid, run_id or "orphan", state="dismissed", reason="watchdog-orphan-guard"
                ):
                    report["releasedOrphanGuards"] += 1
                    store.log_decision({
                        "thread": tid,
                        "decision": "watchdog-cloud-guard-released",
                        "source": "watchdog",
                        "run": run_id,
                        "reason": "orphaned active cloud guard on closed or deleted thread with dead watcher",
                    })
            continue
        active_tids.append(tid)

    # 3. Collect candidates with tombstoned queued messages or stale observingCloud / WAIT banners.
    with store.lock:
        banner_candidates: list[tuple[str, dict[str, Any]]] = []
        queued_candidates: list[str] = []
        queued_tids = {
            str(m.get("thread") or "")
            for m in store.state["messages"]
            if m.get("state") == "queued" and not m.get("review")
        }
        for tid, t in store.state["threads"].items():
            if (
                not isinstance(t, dict)
                or not t.get("cloud")
                or cloud.provider(t) != engines.CODEX
                or t.get("run") == "running"
                or tid in store.procs
                or t.get("status") == "done"
            ):
                continue
            needs = str(t.get("needs") or "")
            if tid in queued_tids or t.get("cutOff"):
                queued_candidates.append(tid)
            if t.get("cloudObservedPending") or t.get("observingCloud") or needs.startswith(_CLOUD_STALE_PREFIXES):
                banner_candidates.append((tid, dict(t)))

    obs_exe = _resolve_observe_exe(exe)
    tids_to_probe = list(dict.fromkeys([*active_tids, *queued_candidates, *(tid for tid, _ in banner_candidates)]))[:budget]

    if tids_to_probe and cloudobserve._busy.acquire(blocking=False):
        try:
            for tid in tids_to_probe:
                if cloudobserve._finish_observed(tid):
                    continue
                if cloudturns.has_guard(tid):
                    # Sessionless guards can expire without a history reader.
                    try:
                        cloudobserve.observe(tid, obs_exe)
                        report["observed"] += 1
                    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
                        store.log_decision({
                            "thread": tid,
                            "decision": "watchdog-error",
                            "source": "watchdog",
                            "check": "cloud_observe",
                            "reason": type(exc).__name__,
                        })
                else:
                    if cloudobserve._reconcile_collected(tid, obs_exe):
                        report["tombstonesReconciled"] += 1
                        continue
                    with store.lock:
                        t_cur = store.state["threads"].get(tid)
                        t_copy = dict(t_cur) if isinstance(t_cur, dict) else None
                    if t_copy and cloudturns.legacy_receipt(tid, t_copy) and obs_exe:
                        try:
                            cloudobserve.observe(tid, obs_exe)
                            report["observed"] += 1
                        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
                            store.log_decision({
                                "thread": tid,
                                "decision": "watchdog-error",
                                "source": "watchdog",
                                "check": "cloud_observe",
                                "reason": type(exc).__name__,
                            })
        finally:
            cloudobserve._busy.release()

    # 4. Clear stale observingCloud / WAIT banners when no guard and no legacy receipt remain.
    cleared: list[str] = []
    for tid, t_snap in banner_candidates[:budget]:
        if cloudturns.has_guard(tid) or cloudturns.legacy_receipt(tid, t_snap):
            continue
        with store.lock:
            t_live = store.state["threads"].get(tid)
            if not t_live or tid in store.procs or t_live.get("run") == "running" or t_live.get("hold"):
                continue
            has_waiting_msg = any(
                m.get("thread") == tid and m.get("state") == "queued" and m.get("remoteWait") and not m.get("dropped")
                for m in store.state["messages"]
            )
            if has_waiting_msg:
                continue
            changed = False
            if t_live.pop("observingCloud", None):
                changed = True
            if str(t_live.get("needs") or "").startswith(_CLOUD_STALE_PREFIXES):
                t_live["needs"] = ""
                changed = True
            if changed:
                t_live["updated"] = store.now()
                cleared.append(tid)
    if cleared:
        report["staleBannersCleared"] = len(cleared)
        for tid in cleared:
            store.log_decision({
                "thread": tid,
                "decision": "watchdog-cloud-observe",
                "source": "watchdog",
                "reason": "cleared stale cloud observation wait banner with no active guard or receipt",
            })
        store.save_and_push()

    return report


# ---- 3. Undelivered message / receipt recovery -----------------------------------------------------------------------


def check_delivery_receipts(now_s: float | None = None, *, limit: int = DELIVERY_BATCH) -> dict[str, Any]:
    """Bounded invariant checker for undelivered messages, pending inbox receipts, and stale remoteWait markers.

    Reuses delivery.backfill(), SqliteBoardStore.pending_recovery_entries(), cloudturns, and runs.sweep_queue().
    Releases store.lock before all SQLite/disk reads.
    """
    now = CLOCK() if now_s is None else now_s
    budget = max(1, int(limit))
    report: dict[str, Any] = {
        "replayedReceipts": 0,
        "backfillChanged": 0,
        "orphanRemoteWaitsCleared": 0,
        "queueUnstuck": 0,
    }

    # 1. Replay any uncollected settled-admission pending inbox recovery entries from SQLite (outside store.lock).
    repo = store.board_store()
    pending_entries = repo.pending_recovery_entries(limit=budget) if isinstance(repo, SqliteBoardStore) else []
    replayed_tids: list[str] = []
    if pending_entries:
        with store.lock:
            seen_ids = {str(m.get("id") or "") for m in store.state["messages"] if isinstance(m, dict)}
            for item in pending_entries:
                entry = item["entry"]
                msg = entry.get("message")
                if not isinstance(msg, dict) or not msg.get("id"):
                    continue
                mid = str(msg["id"])
                tid = str(msg.get("thread") or "")
                if mid in seen_ids:
                    continue
                if "newThread" in entry and isinstance(entry["newThread"], dict):
                    store.state["threads"].setdefault(tid, entry["newThread"])
                if tid not in store.state["threads"]:
                    continue
                thread = store.state["threads"][tid]
                if isinstance(entry.get("set"), dict):
                    thread.update(entry["set"])
                for key in entry.get("remove") or ():
                    thread.pop(key, None)
                if not msg.get("principal"):
                    msg["principal"] = senders.legacy(msg)
                store.state["messages"].append(msg)
                seen_ids.add(mid)
                replayed_tids.append(tid)
        if replayed_tids:
            report["replayedReceipts"] = len(replayed_tids)
            for tid in dict.fromkeys(replayed_tids):
                store.log_decision({
                    "thread": tid,
                    "decision": "watchdog-delivery-recovered",
                    "source": "watchdog",
                    "reason": "replayed uncollected pending inbox delivery receipt into state",
                })
            store.save_and_push()

    # 2. Run delivery.backfill() (manages store.lock internally around SQLite reads) and persist if state changed.
    def _delivery_snapshot() -> tuple[dict[str, Any], list[tuple[str, str, Any]]]:
        with store.lock:
            undel = {
                tid: (list(t["undelivered"]) if isinstance(t.get("undelivered"), list) else None, t.get("cutOff"), t.get("status"))
                for tid, t in store.state["threads"].items()
                if isinstance(t, dict)
            }
            waits = [
                (str(m.get("id") or ""), str(m.get("state") or ""), m.get("remoteWait"))
                for m in store.state["messages"]
                if isinstance(m, dict) and (m.get("remoteWait") or m.get("state") == "queued")
            ]
        return undel, waits

    before_snap = _delivery_snapshot()
    delivery.backfill()
    after_snap = _delivery_snapshot()
    if after_snap != before_snap:
        report["backfillChanged"] = 1
        changed_tids = [
            tid for tid, val in after_snap[0].items() if before_snap[0].get(tid) != val
        ]
        store.log_decision({
            "thread": changed_tids[0] if len(changed_tids) == 1 else "BOARD",
            "decision": "watchdog-delivery-recovered",
            "source": "watchdog",
            "threads": changed_tids[:16],
            "reason": "delivery backfill recovered refused cut-off, retired remoteWait, or undelivered owner instruction",
        })
        store.save_and_push()

    # 3. Clear orphaned remoteWait markers on queued messages when no active cloud guard or legacy receipt exists.
    with store.lock:
        rw_candidates: list[tuple[str, str, dict[str, Any]]] = []
        for m in store.state["messages"]:
            if not isinstance(m, dict) or m.get("state") != "queued" or not m.get("remoteWait") or m.get("dropped"):
                continue
            try:
                rw_since = float(m["remoteWait"])
            except (TypeError, ValueError):
                rw_since = 0.0
            if rw_since and now - rw_since < REMOTE_WAIT_ORPHAN_S:
                continue
            tid = str(m.get("thread") or "")
            t = store.state["threads"].get(tid)
            if not isinstance(t, dict) or tid in store.procs or t.get("run") == "running" or t.get("hold"):
                continue
            rw_candidates.append((tid, str(m.get("id") or ""), dict(t)))
            if len(rw_candidates) >= budget:
                break

    orphan_mids: list[tuple[str, str]] = []
    for tid, mid, t_snap in rw_candidates:
        if cloudturns.has_guard(tid) or cloudturns.legacy_receipt(tid, t_snap):
            continue
        orphan_mids.append((tid, mid))

    cleared_rw: list[str] = []
    if orphan_mids:
        with store.lock:
            for tid, mid in orphan_mids:
                t = store.state["threads"].get(tid)
                if not isinstance(t, dict) or tid in store.procs or t.get("run") == "running" or t.get("hold"):
                    continue
                msg = next(
                    (m for m in store.state["messages"] if m.get("id") == mid and m.get("thread") == tid and m.get("state") == "queued"),
                    None,
                )
                if not msg or not msg.get("remoteWait"):
                    continue
                for field in ("remoteWait", "blockingTurn", "alerted"):
                    msg.pop(field, None)
                if str(t.get("needs") or "").startswith(delivery.WAIT):
                    t["needs"] = ""
                t["updated"] = store.now()
                cleared_rw.append(tid)
        if cleared_rw:
            report["orphanRemoteWaitsCleared"] = len(cleared_rw)
            for tid in dict.fromkeys(cleared_rw):
                store.log_decision({
                    "thread": tid,
                    "decision": "watchdog-remote-wait-cleared",
                    "source": "watchdog",
                    "reason": "cleared orphaned remoteWait marker with no active cloud guard or receipt",
                })
            store.save_and_push()

    # 4. Kick stranded queued messages whenever delivery recovery unblocked work.
    if report["replayedReceipts"] or report["backfillChanged"] or report["orphanRemoteWaitsCleared"]:
        unstuck = runs.sweep_queue()
        report["queueUnstuck"] = len(unstuck)

    return report


# ---- 4. Stalled / orphaned working/waiting threads & 3-retry park/outage resurfacing ---------------------------------


def _exhausted_park_reason(tid: str, t: dict[str, Any], msgs: list[dict[str, Any]]) -> str:
    """Return a concise escalation reason when a thread is stuck in an unrecoverable 3-retry park/outage state, else ''."""
    parked = t.get("parked") if isinstance(t.get("parked"), dict) else None
    lim = t.get("limit") if isinstance(t.get("limit"), dict) else None

    # Managed timers belong to limits.resume_due. Only legacy parks without
    # a retry record need the watchdog's recovery buttons.
    if lim and (t.get("retry") or {}).get("nextTry") == lim.get("until") and lim.get("until"):
        return ""
    if parked:
        try:
            park_retries = int(parked.get("retries") or 0)
        except (TypeError, ValueError):
            park_retries = 0
        if park_retries >= RETRY_EXHAUSTION_LIMIT:
            note = textrules.short(parked.get("note") or parked.get("why") or "repeated failures", 180)
            return f"Unrecoverable after {park_retries} retries ({note}). Please decide how to continue."

    try:
        outage_retries = int(t.get("outageRetries") or 0)
    except (TypeError, ValueError):
        outage_retries = 0
    if outage_retries >= RETRY_EXHAUSTION_LIMIT:
        note = textrules.short((parked or {}).get("note") or (lim or {}).get("why") or "provider outage", 180)
        return f"Unrecoverable outage after {outage_retries} retries ({note}). Please decide how to continue."

    if lim and lim.get("rest") == "retry":
        lim_msg = next((m for m in reversed(msgs) if m.get("id") == lim.get("msg")), None)
        tries = int((lim_msg or {}).get("retryTry") or 0)
        if tries >= RETRY_EXHAUSTION_LIMIT:
            why = textrules.short(lim.get("why") or "run broke off repeatedly", 180)
            return f"Automatic retries exhausted ({tries} attempts: {why}). Please decide how to continue."

    if status.is_outside_limit(t) or (parked and parked.get("on") == "outside"):
        if t.get("status") != "need" or textrules.is_none(t.get("needs")) or not t.get("options"):
            note = textrules.short(
                (lim or {}).get("why") or (parked or {}).get("note") or (parked or {}).get("why") or "external outage/limit",
                180,
            )
            return f"Blocked on external outage/limit ({note}). Start it with a button, retry, or move it to done."

    return ""


def check_stalled_threads(now_s: float | None = None, *, limit: int = THREAD_BATCH) -> dict[str, Any]:
    """Bounded invariant checker for stalled/orphaned working/waiting threads and 3-retry park/outage resurfacing.

    - Recovers orphaned run='running' threads whose recorded PID+start timestamp is verifiably gone
      (read-only liveness check via store.gone outside store.lock; never signals sibling processes).
    - Reconciles exhausted 3-round handoffs via rounds.reconcile_handoffs(), and continues (then escalates to Super)
      orphaned handoffs no round listed.
    - Resurfaces expired snoozes, stagnant holds/brakes/parks, and unrecoverable 3-retry park/outage states
      to Needs You with recovery options.
    - Clears dangling waitingReview / waitingProbe links and resurfaces long-idle phantom 'working' threads.
    - Runs the decision engine's pass over finished-but-open threads (decisions.reconcile_complete_threads).
    """
    from .plugins.core.orchestration import decisions, rounds
    now = CLOCK() if now_s is None else now_s
    budget = max(1, int(limit))
    report: dict[str, Any] = {
        "orphanRunsRecovered": 0,
        "handoffsEscalated": 0,
        "snoozesResurfaced": 0,
        "stagnantSurfaced": 0,
        "exhaustedSurfaced": 0,
        "staleDecidingRecovered": 0,
        "idleWorkingSurfaced": 0,
        "completeReconciled": 0,
    }

    # 1. Resurface expired snoozes first (before any later save_and_push clears them implicitly).
    resurfaced_snoozes = status.resurface_expired_snoozes(now_s=now)
    report["snoozesResurfaced"] = len(resurfaced_snoozes)

    # 2. Orphaned run='running' threads (check store.gone outside store.lock; never signal any process).
    with store.lock:
        run_candidates: list[tuple[str, dict[str, Any]]] = []
        for tid, t in store.state["threads"].items():
            if (
                not isinstance(t, dict)
                or t.get("run") != "running"
                or tid in store.procs
                or tid in runs._starting
            ):
                continue
            updated_at = store.ts(t.get("updated"))
            if updated_at and now - updated_at < ORPHAN_RUN_GRACE_S:
                continue
            if isinstance(t.get("pid"), int) and t.get("pidStarted"):
                run_candidates.append((tid, dict(t)))
            if len(run_candidates) >= budget:
                break

    dead_runs: list[tuple[str, int, Any]] = []
    for tid, t_snap in run_candidates:
        if store.gone(t_snap):
            dead_runs.append((tid, int(t_snap["pid"]), t_snap.get("pidStarted")))

    recovered_orphans: list[str] = []
    if dead_runs:
        with store.lock:
            for tid, expected_pid, expected_started in dead_runs:
                t = store.state["threads"].get(tid)
                if (
                    not isinstance(t, dict)
                    or t.get("run") != "running"
                    or tid in store.procs
                    or tid in runs._starting
                    or t.get("pid") != expected_pid
                    or t.get("pidStarted") != expected_started
                ):
                    continue
                t["run"] = "idle"
                if t.get("status") == "working":
                    t["status"] = "need"
                t["updated"] = store.now()
                msgs = store.state["messages"]
                for m in msgs:
                    if isinstance(m, dict) and m.get("thread") == tid and m.get("state") in ("running", "intake"):
                        phase = m.get("state")
                        m.pop("live", None)
                        if m.get("answer"):
                            m["state"] = "answered"
                        else:
                            m["state"] = "stopped"
                            latest = next(
                                (x for x in reversed(msgs) if isinstance(x, dict) and x.get("thread") == tid and x.get("state") != "deleted"),
                                None,
                            )
                            if phase == "running" and m.get("id") and latest is m and t.get("cwd"):
                                m["answer"] = store.CUT_OFF_ANSWER
                                m["answeredAt"] = m.get("answeredAt") or store.now()
                                if (
                                    t.get("status") != "done"
                                    and t.get("kind") != "probe"
                                    and t.get("driver") in ("board", None)
                                    and not holds.hold_of(t)
                                ):
                                    t["cutOff"] = m["id"]
                recovered_orphans.append(tid)
        if recovered_orphans:
            report["orphanRunsRecovered"] = len(recovered_orphans)
            for tid in recovered_orphans:
                store.log_decision({
                    "thread": tid,
                    "decision": "watchdog-orphan-run-recovered",
                    "source": "watchdog",
                    "reason": "recorded run process is verifiably gone with no active local watcher; marked idle for recovery",
                })
            store.save_and_push()

    # 2b. The decision engine's pass over finished-but-open threads, before any handoff is continued: merged, superseded
    #     and verified complete ones are closed or surfaced, held or unexplained ones escalated to Super, and stale PR
    #     states refreshed (ci_watch on), so a thread whose PR merged meanwhile is closed rather than sent another run.
    finished: dict[str, Any] = {}
    decisions.reconcile_complete_threads(now_s=now, limit=budget, probe_prs=ciwatch.on(), report=finished)
    report["completeReconciled"] = int(finished.get("completeRepaired") or 0)
    report["finishedClosed"] = int(finished.get("closed") or 0)
    report["finishedSurfaced"] = int(finished.get("surfaced") or 0)
    report["finishedEscalated"] = int(finished.get("escalated") or 0)
    report["prsProbed"] = int(finished.get("prsProbed") or 0)

    # 3. Reconcile exhausted 3-round handoffs, stagnant parks/holds/brakes, 3-retry park/outages, and idle-working rows.
    dirty = False
    exhausted_tids: list[str] = []
    idle_working_tids: list[str] = []
    ready = cloud.available_providers()          # probed outside the lock (CLI checks)
    continues: list[dict[str, Any]] = []
    with store.lock:
        handoffs_before = {tid for tid, t in store.state["threads"].items() if isinstance(t, dict) and t.get("handoff")}
        if rounds.reconcile_handoffs(now, available_cloud=ready, continues=continues):
            handoffs_after = {tid for tid, t in store.state["threads"].items() if isinstance(t, dict) and t.get("handoff")}
            report["handoffsEscalated"] = len(handoffs_before - handoffs_after) - len(continues)
            dirty = True

        stagnant = status.surface_stagnant_at_start()
        parked_moved = status.parked_to_needs()
        if stagnant or parked_moved:
            report["stagnantSurfaced"] = len(set(stagnant) | set(parked_moved))
            dirty = True

        msgs = store.state["messages"]
        last_non_review: dict[str, dict[str, Any]] = {}
        for m in msgs:
            if isinstance(m, dict) and m.get("state") != "deleted" and not m.get("review") and not m.get("reviewThread"):
                mtid = m.get("thread")
                if isinstance(mtid, str):
                    last_non_review[mtid] = m
        checked = 0
        for tid, t in store.state["threads"].items():
            if checked >= budget:
                break
            if (
                tid == "ORCH"
                or not isinstance(t, dict)
                or t.get("status") == "done"
                or t.get("run") == "running"
                or tid in store.procs
                or t.get("deciding")
                or t.get("kind") in ("review", "probe")
            ):
                continue
            checked += 1

            # Drop dangling waitingReview (via status.waiting_review) or dangling waitingProbe.
            had_review = bool(t.get("waitingReview"))
            if had_review and not status.waiting_review(t):
                dirty = True
            probe_id = str(t.get("waitingProbe") or "")
            if probe_id:
                probe = store.state["threads"].get(probe_id)
                if not isinstance(probe, dict) or (probe.get("status") == "done" and probe.get("run") != "running" and probe_id not in store.procs):
                    t.pop("waitingProbe", None)
                    dirty = True

            # Skip threads actively snoozed, explicitly held, or holding a legitimate active wait condition.
            if store.ts(t.get("snoozeUntil")) > now or holds.hold_of(t):
                continue
            if any(t.get(k) for k in ("startWhen", "waitFor", "handoff", "waitingReview", "waitingProbe", "waitingWinVerify")):
                continue
            if isinstance(t.get("trunkQueue"), dict) and t["trunkQueue"].get("state") == "queued":
                continue
            if t.get("complete"):
                continue

            # Adopt old exhausted timers into the shared retry record.
            reason = _exhausted_park_reason(tid, t, msgs)
            if reason and not status.asks_user(tid, t, last_msg=last_non_review.get(tid)):
                raw_parked = t.get("parked")
                parked: dict[str, Any] = raw_parked if isinstance(raw_parked, dict) else {}
                raw_lim = t.get("limit")
                lim: dict[str, Any] = raw_lim if isinstance(raw_lim, dict) else {}
                is_hard_exhausted = (
                    int(parked.get("retries") or 0) >= RETRY_EXHAUSTION_LIMIT
                    or int(t.get("outageRetries") or 0) >= RETRY_EXHAUSTION_LIMIT
                    or (lim.get("rest") == "retry")
                )
                note = str(parked.get("note") or parked.get("why") or lim.get("why") or reason)
                t["status"] = "need"
                t["complete"] = False
                if is_hard_exhausted:
                    from . import retries
                    msg = last_non_review.get(tid) or {}
                    outage = int(t.pop("outageRetries", 0) or 0)
                    attempts = max(outage, int(parked.get("retries") or 0), int(msg.get("retryTry") or 0))
                    retries.exhaust(tid, t, msg, "outage" if outage else "run", "legacy-retry",
                                    attempts, note, "legacy retry budget exhausted")
                else:
                    if textrules.is_none(t.get("needs")):
                        t["needs"] = reason
                    if not t.get("options"):
                        t["options"] = status.recovery_options(note, t.get("options"), rec=False)
                t["updated"] = store.now()
                exhausted_tids.append(tid)
                dirty = True
                continue

            # Phantom 'working' thread with nothing running or waiting for >= IDLE_WORKING_MIN.
            if t.get("status") == "working" and not t.get("slotWait") and rounds.idle_working(tid, t, now):
                t["status"] = "need"
                if textrules.is_none(t.get("needs")):
                    t["needs"] = "Thread was marked working with no active run or wait. Continue or inspect its last report."
                if not t.get("options"):
                    t["options"] = status.recovery_options("idle working thread", t.get("options"), rec=False)
                t["updated"] = store.now()
                idle_working_tids.append(tid)
                dirty = True

    if exhausted_tids:
        from . import limits
        limits.flush_rest_events()
        report["exhaustedSurfaced"] = len(exhausted_tids)
        for tid in exhausted_tids:
            store.log_decision({
                "thread": tid,
                "decision": "watchdog-stalled-surfaced",
                "source": "watchdog",
                "reason": "processed stalled park or outage",
            })
    if idle_working_tids:
        report["idleWorkingSurfaced"] = len(idle_working_tids)
        for tid in idle_working_tids:
            store.log_decision({
                "thread": tid,
                "decision": "watchdog-idle-working-surfaced",
                "source": "watchdog",
                "reason": "surfaced phantom working thread with no active run, queue, or wait",
            })
    if dirty:
        store.save_and_push()
    if continues:                                # orphaned handoffs go on through the decision engine (outside the lock)
        report["handoffsContinued"] = len(decisions.continue_handoffs(continues))

    # 4. Recover rows stuck saying "the orchestrator is deciding this…" (reuses decisions.stale_deciding).
    stale_dec = decisions.stale_deciding()
    report["staleDecidingRecovered"] = len(stale_dec)

    return report


# ---- 5. Scheduled/nightly CI failure signal -> follow-up thread auto-dispatch ----------------------------------------


def check_nightly_ci(
    now_s: float | None = None,
    *,
    limit: int = PR_BATCH,
    force: bool = False,
) -> dict[str, Any]:
    """Bounded invariant checker connecting scheduled/nightly CI failures to Board follow-up fix threads.

    Detects failures in nightly fuzzing, mutation gate, nightly video UAT / Gemini review, or
    nightly Windows workflows and creates or notifies a deduplicated follow-up fix thread.
    Releases store.lock before all GitHub CLI / REST / git I/O.
    """
    now = CLOCK() if now_s is None else now_s
    budget = max(1, int(limit))
    return ciwatch.check_nightly_signals(now, limit=budget, force=force)


# ---- Watchdog orchestration, cadence, and health telemetry -----------------------------------------------------------


INVARIANTS: tuple[tuple[str, Callable[..., dict[str, Any]]], ...] = (
    ("pr_recovery", check_pr_recovery),
    ("cloud_observe", check_cloud_observe),
    ("delivery_receipts", check_delivery_receipts),
    ("stalled_threads", check_stalled_threads),
    ("nightly_ci", check_nightly_ci),
)


def _action_count(result: dict[str, Any]) -> int:
    total = 0
    for key, val in result.items():
        if key in ("checked", "skipped", "detected", "duplicatesSkipped", "prsProbed"):
            continue
        if isinstance(val, int) and not isinstance(val, bool):
            total += val
    return total


def run_once(
    now_s: float | None = None,
    *,
    only: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Run all (or selected) watchdog invariant checkers once with per-checker fault isolation."""
    now = CLOCK() if now_s is None else now_s
    selected = set(only) if only is not None else None
    results: dict[str, Any] = {}
    with _health_lock:
        _health_state["inFlight"] = True
    try:
        for name, checker in INVARIANTS:
            if selected is not None and name not in selected:
                continue
            t0 = time.monotonic()
            error = ""
            res: dict[str, Any] = {}
            try:
                res = checker(now)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"[:300]
                res = {"error": error}
                store.log_decision({
                    "thread": "BOARD",
                    "decision": "watchdog-error",
                    "source": "watchdog",
                    "check": name,
                    "reason": error,
                })
            duration_ms = round((time.monotonic() - t0) * 1000)
            finished_at = store.now()
            results[name] = res
            with _health_lock:
                inv = _health_state["invariants"].setdefault(name, {
                    "lastRunAt": "",
                    "durationMs": None,
                    "runs": 0,
                    "recoveries": 0,
                    "consecutiveFailures": 0,
                    "lastError": "",
                    "lastResult": {},
                })
                inv["lastRunAt"] = finished_at
                inv["durationMs"] = duration_ms
                inv["runs"] = int(inv.get("runs") or 0) + 1
                inv["lastResult"] = dict(res)
                if error:
                    inv["consecutiveFailures"] = int(inv.get("consecutiveFailures") or 0) + 1
                    inv["lastError"] = error
                else:
                    inv["consecutiveFailures"] = 0
                    inv["lastError"] = ""
                    inv["recoveries"] = int(inv.get("recoveries") or 0) + _action_count(res)
    finally:
        finished = store.now()
        with _health_lock:
            _health_state["inFlight"] = False
            _health_state["lastRunAt"] = finished
            _health_state["runs"] = int(_health_state.get("runs") or 0) + 1
    return results


def tick(now_s: float | None = None, *, force: bool = False) -> dict[str, Any] | None:
    """Periodic callback wired into orch.WATCHES. Single-flight and cadence-limited."""
    global _next_mono
    if store.CANARY:
        return None
    cadence = interval_s()
    if not force and cadence <= 0:
        return None
    mono = time.monotonic()
    if not force and mono < _next_mono:
        return None
    if not _busy.acquire(blocking=False):
        return None
    try:
        _next_mono = time.monotonic() + cadence
        return run_once(now_s=now_s)
    finally:
        _busy.release()


def startup() -> bool:
    """Launch one non-blocking startup watchdog pass from app._run_startup_deferred()."""
    if store.CANARY or interval_s() <= 0:
        return False
    if not _busy.acquire(blocking=False):
        return False

    def _startup_worker() -> None:
        global _next_mono
        try:
            _next_mono = time.monotonic() + interval_s()
            run_once()
        except Exception as exc:
            print("watchdog startup:", type(exc).__name__, exc, flush=True)
        finally:
            _busy.release()

    threading.Thread(target=_startup_worker, daemon=True, name="watchdog-startup").start()
    return True


def health() -> dict[str, Any]:
    """Thread-safe snapshot of structural watchdog health for /api/update and tests."""
    cadence = interval_s()
    with _health_lock:
        return {
            "intervalSeconds": cadence,
            "inFlight": bool(_health_state.get("inFlight")),
            "lastRunAt": str(_health_state.get("lastRunAt") or ""),
            "runs": int(_health_state.get("runs") or 0),
            "invariants": {k: dict(v) for k, v in (_health_state.get("invariants") or {}).items()},
        }
