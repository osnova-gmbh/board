"""Reconcile verified PR owners. Webhooks only accelerate a fresh GitHub read."""
import hashlib
import hmac
import json
import re
import threading
import time
from .db import SqliteBoardStore

from . import claims, config, events, ghcalls, ownbranches, policy, production, status, store, threads

BATCH = 16
LIMIT = 3
_lock = threading.Lock()
_next = 0.0


def track(repo, pr, tid, branch, base):
    if not branch or not base or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return
    SqliteBoardStore.track_pr(config.DATA, repo, pr, tid, branch, base)
    if tid and tid != "ORCH":
        with store.lock:
            t = store.state["threads"].get(tid)
            if isinstance(t, dict) and t.get("kind") not in ("review", "probe"):
                status.bind_pr(t, repo, pr, branch=branch, state="OPEN", verified=True)


def review_required(repo, pr, tid, head):
    repaired = SqliteBoardStore.repaired(config.DATA, repo, pr, tid)
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        if t.get("adoptedPr") != f"{repo}#{pr}" and not repaired:
            return False
        seen = (t.get("reviewOk") or {}).get("quality") or {}
        return not any(s.get("kind") == "pr" and str(s.get("pr")) == str(pr) and s.get("head") == head
                       and str(s.get("repo")).lower() == repo.lower() for s in seen.get("src", []))


def ejection(repo, pr, tid, head):
    if not head:
        return False
    return SqliteBoardStore.eject_pr(config.DATA, repo, pr, tid, head)


def webhook(raw, headers):
    secret = config.setting("github_webhook_secret", "")
    if not isinstance(secret, str) or not secret or not hmac.compare_digest(
            ("sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()).encode(),
            str(headers.get("X-Hub-Signature-256", "")).encode()):
        return 403, {"ok": False}
    try:
        payload = json.loads(raw)
        repo = payload["repository"]["full_name"].lower()
        event = payload.get("check_run") or payload.get("check_suite") or payload.get("workflow_run") or {}
        refs = [payload["pull_request"]] if payload.get("pull_request") else event.get("pull_requests", [])
        numbers = {p["number"] for p in refs if type(p.get("number")) is int and 0 < p["number"] < 2**63}
        SqliteBoardStore.signal_prs(config.DATA, repo, numbers, time.time())
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"ok": False}
    return 202, {"ok": True}


def due(now):
    return SqliteBoardStore.claim_prs(config.DATA, now, BATCH)


def reconcile(row, now):
    from .plugins.core.orchestration import reviewgate
    from . import limits, retries
    repo, pr, tid = row["repo"], row["pr"], row["tid"]
    with store.lock:
        t = dict(store.state["threads"].get(tid) or {})
    from . import pr_sweep
    scope = f"repair:{repo}#{pr}"
    if not pr_sweep.enabled() or pr_sweep.excluded(repo) or t.get("adoptedPr") or production.skip(repo, "PR recovery"):
        return
    if tid == "ORCH" or not t or t.get("kind") in ("review", "probe") or t.get("status") == "done" or t.get("hold") or t.get("run") == "running":
        return
    info = ghcalls.json_call("pr_recovery", ["pr", "view", str(pr), "-R", repo, "--json",
        "state,headRefOid,headRefName,baseRefName,isCrossRepository,isDraft,mergeable,mergeStateStatus,statusCheckRollup,createdAt,updatedAt,closedAt,mergeCommit,mergedAt,url"], timeout=12)
    if not isinstance(info, dict):
        return
    from . import measurements
    ep = str(t.get("episodeId") or tid)
    measurements.emit_pr_observation(repo, int(pr), thread=tid, episode_id=ep, info=info, source="GitHub")
    pr_state = str(info.get("state") or "").upper()
    if pr_state in ("CLOSED", "MERGED"):
        if pr_state == "MERGED":
            mc0 = info.get("mergeCommit")
            commit0 = str(mc0.get("oid") or "") if isinstance(mc0, dict) else ""
            measurements.emit_merge_and_allocations(repo, int(pr), thread=tid, episode_id=ep, commit=commit0,
                                                    merged_at=store.ts(info.get("mergedAt")) or now, source="GitHub")
        SqliteBoardStore.finish_pr(config.DATA, repo, pr)
        mc = info.get("mergeCommit")
        merge_commit = str(mc.get("oid") or "").strip().lower() if isinstance(mc, dict) else ""
        merged_at = str(info.get("mergedAt") or "").strip()
        pr_url = str(info.get("url") or "").strip()
        head_sha = str(info.get("headRefOid") or "").strip().lower()
        now_iso = store.now()
        with store.lock:
            live = store.state["threads"].get(tid)
            if isinstance(live, dict):
                status.bind_pr(
                    live, repo, pr,
                    branch=row["branch"], head=head_sha, state=pr_state,
                    merge_commit=merge_commit, merged_at=merged_at, url=pr_url, verified=True, pr_times=info,
                )
                retries.reset(live, scope)
                tq = live.get("trunkQueue")
                if isinstance(tq, dict) and str(tq.get("repo") or "").lower() == repo.lower() and int(tq.get("pr") or 0) == int(pr):
                    tq.update(state=pr_state.lower(), updatedAt=now_iso)
                    if pr_state == "MERGED":
                        tq["mergedAt"] = merged_at or now_iso
                        if merge_commit:
                            tq["mergeCommit"] = merge_commit
                park = live.get("parked")
                from . import trunk_webhooks
                if isinstance(park, dict) and park.get("why") == trunk_webhooks.TRUNK_PARK_WHY:
                    live.pop("parked", None)
                live["updated"] = now_iso
        store.save_and_push()
        from . import startwhen, waits
        startwhen.apply_pr_state(f"{repo}#{pr}", pr_state, checks="green" if pr_state == "MERGED" else "", now_s=now)
        startwhen.due(now)
        waits.due(now)
        if pr_state == "MERGED":
            from .plugins.core.orchestration import decisions
            decisions.mark_complete_if_ready(
                tid,
                reason=f"PR {repo}#{pr} merged",
                source="pr_recovery",
                pr_merged=True,
                pr_ref=f"{repo}#{pr}",
                pr_verified=True,
            )
        return
    head = str(info.get("headRefOid") or "")
    if (pr_state != "OPEN" or info.get("isCrossRepository") is not False or info.get("isDraft")
            or row["branch"].startswith("exp/") or info.get("headRefName") != row["branch"] or info.get("baseRefName") != row["base"]
            or not re.fullmatch("[0-9a-f]{40,64}", head)):
        return
    with store.lock:
        live = store.state["threads"].get(tid)
        if isinstance(live, dict):
            status.bind_pr(
                live, repo, pr,
                branch=row["branch"], head=head, state="OPEN",
                url=str(info.get("url") or ""), verified=True, pr_times=info,
            )
    ci = reviewgate.ci_of(policy.latest_checks(info.get("statusCheckRollup")))
    reason = ("merge conflict" if info.get("mergeable") == "CONFLICTING" or info.get("mergeStateStatus") == "DIRTY" else
              "failed CI" if ci == "red" else "Trunk ejection" if head == row["ejected"] else "")
    if not reason and (not row["attempts"] or row["reviewed"] == head or ci != "green" or info.get("mergeable") != "MERGEABLE"):
        return
    if row["escalated"] or (reason and now < row["retry"]):
        return
    if policy.repo_identity(t.get("cwd") or "") != repo or row["branch"] not in ownbranches.of(tid):
        return
    if ownbranches.claimed_elsewhere(tid, row["branch"]):
        return
    ref = f"{repo}#{pr} at {head}"

    def eligible():
        current = store.state["threads"].get(tid) or {}
        park = current.get("parked")
        blocking_park = bool(park) and not (isinstance(park, dict) and park.get("on") in ("outside", "board"))
        return (current and current.get("cwd") == t.get("cwd") and current.get("status") != "done" and current.get("run") != "running" and tid not in store.procs
                and not blocking_park
                and not any(current.get(k) for k in ("waitingReview", "waitingProbe", "waitingWinVerify", "waitFor", "slotWait"))
                and not any(m["thread"] == tid and m.get("state") in ("queued", "running") for m in store.state["messages"]))

    if not reason:
        if (not review_required(repo, pr, tid, head) or reviewgate.empty_exhausted(t, "quality", head)
                or reviewgate.starts(t) >= reviewgate.MAX_REVIEWS):
            return
        msg = threads.enqueue(tid, f"Independently review repaired PR {ref}.", auto=True, review="quality",
                              reviewLevel="deep", recoveryHead=head, recoveryPr=pr, recoveryRepo=repo, eligible=eligible)
        if msg and msg.get("recoveryHead") == head and msg.get("reviewThread"):
            SqliteBoardStore.reviewed_pr(config.DATA, repo, pr, head)
        return
    spent = retries.count(t, scope, row["attempts"])
    if spent >= LIMIT:
        if not SqliteBoardStore.escalate_pr(config.DATA, repo, pr, tid):
            return
        with store.lock:
            live = store.state["threads"].get(tid)
            if live:
                retries.record(live, scope, "merge-repair", spent)["exhausted"] = scope
        events.record_event(tid, "pr-recovery", f"{ref} still has {reason} after {LIMIT} repairs", "now")
        store.save_and_push()
        return
    attempt = spent + 1
    text = (f"Repair {ref} ({reason}, attempt {attempt}/{LIMIT}). Confirm ownership, open state and exact head first. "
            "Stop if stale. Inspect failed checks, update from the base, rebase only if safe, preserve concurrent edits, "
            "run regression tests, push safely and verify CI. Never bypass checks or merge. Report the PR URL and new SHA. "
            "If resolving a semantic conflict requires judgement, end with PR RECOVERY: judgement.")

    def reserve():
        # Persist the budget before launch. A crash may consume an attempt but cannot grant extra attempts.
        due_at = now + 600 * 2**(attempt-1)
        SqliteBoardStore.reserve_repair(config.DATA, repo, pr, attempt, due_at, head)
        lease.bind(tid)
        retries.record(store.state["threads"][tid], scope, "merge-repair", attempt, limits._stamp(due_at))

    with claims.claim(repo, pr, tid) as lease:
        if lease:
            threads.enqueue(tid, text, auto=True, by_orch=True, eligible=eligible, on_admit=reserve,
                            repairPr=pr, repairRepo=repo, repairAttempt=attempt)


def judgement(tid, msg):
    if msg.get("repairPr") and re.search(r"(?im)^PR RECOVERY: judgement\s*$", msg.get("answer") or ""):
        if SqliteBoardStore.escalate_pr(config.DATA, msg["repairRepo"], msg["repairPr"], tid):
            events.record_event(tid, "pr-recovery", "PR repair needs semantic judgement", "now")


def discover():
    """Cycle over saved branch claims, then page open PRs once per repository.

    Never derive ownership from a webhook body or a PR title. Revalidate each claim at dispatch.
    """
    from .cloudmerge import PROTECTED
    while True:
        origins: dict[str, str] = {}
        repo_cwds: dict[str, str] = {}
        claims: dict[str, dict[str, str]] = {}
        for i, path in enumerate((config.DATA / "own-branches").glob("*.json")):
            if i and i % 256 == 0:
                yield
            tid = path.stem
            with store.lock:
                t = store.state["threads"].get(tid) or {}
                cwd = t.get("cwd") if t.get("status") != "done" and t.get("kind") not in ("review", "probe", "orch") else ""
            if not cwd or tid == "ORCH":
                continue
            if cwd not in origins:
                if len(origins) % 32 == 31:
                    yield
                origins[cwd] = policy.repo_identity(cwd)
            repo = origins[cwd]
            if repo:
                repo_cwds.setdefault(repo, cwd)
                owners = claims.setdefault(repo, {})
                for branch in ownbranches.of(tid):
                    if branch and not PROTECTED.match(branch):
                        owners[branch] = "" if branch in owners else tid
        from . import mergequeue, pr_sweep
        for repo, owners in claims.items():
            if pr_sweep.excluded(repo) or production.skip(repo, "PR recovery"):
                continue
            page = 1
            while owners:
                items = ghcalls.json_call("pr_recovery", ["api", f"repos/{repo}/pulls?state=open&per_page=100&page={page}"], timeout=12)
                if not isinstance(items, list):
                    break
                for item in items:
                    head, base = item.get("head") or {}, item.get("base") or {}
                    branch = str(head.get("ref") or "")
                    owner = owners.get(branch)
                    default_branch = str((base.get("repo") or {}).get("default_branch") or "")
                    target_branch = mergequeue.target_branch_for(repo, default_branch=default_branch, cwd=repo_cwds.get(repo, ""))
                    if (owner and str((head.get("repo") or {}).get("full_name")).lower() == repo and
                            target_branch and base.get("ref") == target_branch and type(item.get("number")) is int):
                        track(repo, item["number"], owner, branch, base.get("ref"))
                if len(items) < 100:
                    break
                page += 1
                yield
            yield
        # Avoid continually rereading the entire ledger when it is small.
        for _ in range(20):
            yield


_scan = discover()


def worker():
    global _scan
    try:
        try:
            next(_scan)
        except Exception as exc:
            _scan = discover()
            store.log_decision({"thread": "BOARD", "decision": "pr-discovery-error", "reason": type(exc).__name__})
        now = time.time()
        for row in due(now):
            try:
                reconcile(row, now)
            except Exception as exc:
                store.log_decision({"thread": row["tid"], "decision": "pr-reconcile-error", "reason": type(exc).__name__})
    finally:
        _lock.release()


def tick():
    global _next
    from . import pr_sweep
    if not pr_sweep.enabled():
        return
    if time.monotonic() >= _next and _lock.acquire(False):
        _next = time.monotonic() + 30
        threading.Thread(target=worker, daemon=True).start()
