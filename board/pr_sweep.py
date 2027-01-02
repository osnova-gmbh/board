"""Standing recovery for same-repository PRs in Board's own organizations."""
import hashlib
import logging
import os
import re
import subprocess
import time

from . import agents, claims, cloud, cloudmerge, config, continuity, events, fence, ghcalls, mergequeue, ownbranches, policy, pr_recovery, production, status, store, threads, trunk_webhooks

BOARD_REPO = "osnova-gmbh/board"
EXCLUDED_CLIENT_REPOS = {"opera"}


def excluded(repo):
    names = set(EXCLUDED_CLIENT_REPOS)
    names.update(re.split(r"[,;\s]+", os.getenv("EXCLUDED_CLIENT_REPOS", "")))
    settings = config.settings()
    for key in ("excluded_client_repos", "EXCLUDED_CLIENT_REPOS"):
        values = settings.get(key, [])
        names.update(values if isinstance(values, list) else str(values).split(","))
    repo = repo.lower()
    return bool({repo, *repo.split("/")} & {str(n).strip().lower() for n in names} - {""})


def own(repo):
    """The sweep may act in the repository on its own: one of the user's organizations, not excluded, and not one of
    their production repositories (production.skip)."""
    return (repo.split("/")[0].lower() in {o.lower() for o in policy.load()["own_orgs"]} and not excluded(repo)
            and not production.skip(repo, "PR sweep"))


def cloud_folder(repo):
    """Provide an isolated origin for cloud-only work. No checkout, fetch or local agent run."""
    if not own(repo) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*/[a-z0-9_.-]+", repo) or repo.split("/")[1] in (".", ".."):
        return ""
    folder = config.DATA / "pr-remotes" / hashlib.sha256(repo.encode()).hexdigest()
    try:
        if not (folder / ".git").exists():
            folder.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=folder, check=True, timeout=10)
            subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/{repo}.git"],
                           cwd=folder, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return str(folder) if policy.repo_identity(str(folder)) == repo else ""


def enabled():
    with store.lock:
        orch = store.state["threads"].get("ORCH") or {}
        return config.setting("ci_watch", True) is not False and not orch.get("hold")


def threshold(name, default):
    return threshold_value(config.setting(name, default), default)


def threshold_value(value, default):
    """Only numeric JSON values activate a custom sweep threshold."""
    return value if type(value) in (float, int) and value >= 0 else default


def classify(p, now, tracked):
    reason, age, _ = _classification(p, now, tracked)
    return reason, age


def _classification(p, now, tracked):
    """Return the action, inactivity in seconds and, if no action is due, the reason to wait."""
    from .plugins.core.orchestration import reviewgate
    checks = policy.latest_checks(p.get("statusCheckRollup"))
    ci = reviewgate.ci_of(checks)
    age = max(0, now - (store.ts(p.get("updatedAt")) or store.ts(p.get("createdAt")) or now))
    queue = trunk_webhooks.parse_pr_status("", p)["status"]
    unqueued_s = 60 * threshold("pr_unqueued_minutes", 10)
    if queue == "unsubmitted":
        queue = "open"                    # Trunk's box is unticked: a local "queued" record is wrong, not just stale
    elif tracked.get("head") == p["headRefOid"] and queue == "open":
        # Do not let a stale local "queued" record hide an ejection once unqueued age passes with no live Trunk check.
        if tracked.get("state") != "queued" or age < unqueued_s:
            queue = tracked.get("state")
    if p.get("mergeable") == "CONFLICTING" or p.get("mergeStateStatus") == "DIRTY":
        return "merge conflict", age, ""
    if queue in ("removed", "failed"):
        return "Trunk ejection", age, ""
    if ci == "red":
        return "failed CI", age, ""
    if queue == "queued":
        return "", age, "already in the merge queue, the sweep watches for ejection"
    if p.get("autoMergeRequest"):
        return "", age, "automatic merge is already enabled"
    if ci == "green" and p.get("mergeable") in ("MERGEABLE", "UNKNOWN") and p.get("mergeStateStatus") not in ("DIRTY", "DRAFT"):
        latest = max((store.ts(c.get("completedAt")) for c in checks), default=0)
        if min(age, now - latest) >= unqueued_s:
            return "green and unqueued", age, ""
    if age >= 3600 * threshold("pr_stale_hours", 24):
        return "stale", age, ""
    if ci == "green":
        if p.get("mergeable") not in ("MERGEABLE", "UNKNOWN") or p.get("mergeStateStatus") == "DRAFT":
            return "", age, "green but merge eligibility is unconfirmed, the sweep will retry"
        return "", age, "green, waiting for the configured delay after the latest update or check"
    return "", age, "waiting for its checks, the sweep acts again if they stall"


REPO_META_TTL = 300.0
_ORIG_REST = ghcalls.rest


def _is_merged(info):
    return isinstance(info, dict) and str(info.get("state") or "").upper() == "MERGED"


def _rest_cached(path, ttl=REPO_META_TTL):
    if ghcalls.rest is _ORIG_REST:
        return ghcalls.rest("ciwatch", path, ttl=ttl)
    return ghcalls.rest("ciwatch", path)


def _has_local_commit(cwd, head):
    if not cwd or not re.fullmatch("[0-9a-f]{40,64}", str(head or "")):
        return False
    try:
        result = subprocess.run(
            ["git", *config.GIT_SAFE, "cat-file", "-e", f"{head}^{{commit}}"],
            cwd=cwd, timeout=5, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def conflicts(repo, cwd, p):
    """Use exact commits if the clone has them, otherwise label GitHub's changed paths as candidates."""
    path = f"repos/{repo}/pulls/{p['number']}"
    if _has_local_commit(cwd, p.get("headRefOid")):
        data = ghcalls.rest("ciwatch", path)
        base = (data.get("base") or {}).get("sha") if isinstance(data, dict) else ""
        if re.fullmatch("[0-9a-f]{40,64}", base or ""):
            try:
                result = subprocess.run(["git", *config.GIT_SAFE, "merge-tree", "--write-tree", "--name-only", str(base), p["headRefOid"]],
                                        cwd=cwd, timeout=10, capture_output=True, encoding="utf-8", errors="replace")
                paths = result.stdout.partition("\n\n")[0].splitlines()[1:]
                if result.returncode == 1 and paths:
                    return "Conflicts: " + ", ".join(paths)
            except (OSError, subprocess.SubprocessError):
                pass
    files = ghcalls.rest("ciwatch", path + "/files?per_page=100")
    names = [str(f["filename"]) for f in files if isinstance(f, dict) and f.get("filename")] if isinstance(files, list) else []
    return "Changed files to check for conflicts: " + ", ".join(names) if names else ""


def evidence(repo, cwd, p, reason):
    from .plugins.core.orchestration import reviewgate
    from . import ciwatch
    lines = []
    for check in policy.latest_checks(p.get("statusCheckRollup")):
        if reviewgate.ci_of([check]) != "red":
            continue
        lines.append(str(check.get("name") or check.get("context") or "failed check"))
        match = ciwatch.RUN_URL.search(check.get("detailsUrl") or check.get("targetUrl") or "")
        if match:
            jobs, errors = ciwatch._failure(repo, match[1])
            lines.extend([*(jobs or []), errors])
            break
    if reason == "merge conflict":
        lines.insert(0, conflicts(repo, cwd, p))
    elif reason == "Trunk ejection":
        info = (
            p if isinstance(p.get("comments"), list) and "statusCheckRollup" in p
            else ghcalls.json_call("ciwatch", ["pr", "view", str(p["number"]), "-R", repo, "--json",
                "number,state,headRefOid,headRefName,comments,statusCheckRollup"])
        )
        if isinstance(info, dict):
            parsed = trunk_webhooks.parse_pr_status(repo, info)
            for val in (parsed.get("reason"), parsed.get("temp_pr_url"), parsed.get("trunk_url")):
                if val:
                    lines.append(str(val))
    return fence.block("GitHub evidence", "\n".join(lines)[:3000], fence.new_marker()) if lines else ""


def _wait_only_this_pr(t, pr_key):
    if not pr_key:
        return False
    wf = t.get("waitFor")
    if not isinstance(wf, dict):
        return False
    conds = wf.get("conds") or []
    return len(conds) == 1 and isinstance(conds[0], dict) and str(conds[0].get("pr") or "").strip().lower() == pr_key.lower()


def _owner_wait(tid, *, allow_parked=False, pr_key=""):
    """Under the lock, explain the same decision to both the sweep and its last pre-merge check."""
    from . import ciwatch
    if not tid:
        return ""
    t = store.state["threads"].get(tid)
    if not t:
        return "the owning thread is missing"
    if ciwatch.running(tid):
        return "the owner is running, deciding or has work queued"
    if t.get("status") == "done":
        return "the owning thread is closed"
    if status.asks_user(tid, t):
        return "the owner is waiting for the user's answer"
    if t.get("hold"):
        return "the owner is on hold"
    for field, what in (("waitingReview", "a review"), ("waitingProbe", "a probe"),
                        ("waitingWinVerify", "verification"), ("slotWait", "a free slot")):
        if t.get(field):
            return f"the owner is waiting for {what}"
    if t.get("waitFor") and not (allow_parked and _wait_only_this_pr(t, pr_key)):
        return "the owner is waiting for a dependency"
    parked = t.get("parked")
    if parked and (not allow_parked or not isinstance(parked, dict) or parked.get("on") not in ("orchestrator", "outside", "board")):
        return "the owner is parked"
    return ""


def idle(tid, *, allow_parked=False, pr_key=""):
    return not _owner_wait(tid, allow_parked=allow_parked, pr_key=pr_key)


NO_REPAIR_ENGINE = "no engine of the configured order can run a cloud thread"


def repair_hold(repo, p, now, *, owned=False, state_verified=False):
    """Why this board must not start a repair thread for the pull request, or "" when it may. A board repairs a pull
    request when one of its own threads has it (owned), or when nobody does: another board's thread cannot be seen
    from here, so a pull request nobody here owns counts as free only once nothing touched it for pr_stale_hours
    (updatedAt is never older than the last push). A merged or closed pull request is never repaired. Unreadable
    data holds the repair back."""
    if owned:
        return ""
    state = str(p.get("state") or "").upper()
    if state in ("MERGED", "CLOSED"):
        return f"it is already {state.lower()}"
    touched = store.ts(p.get("updatedAt"))
    limit = threshold("pr_stale_hours", 24)
    if not touched:
        return "when it was last pushed is unknown"
    if now - touched < 3600 * limit:
        return (f"no thread of this board has it and it changed {max(0, int((now - touched) / 3600))} h ago, "
                f"within the {int(limit)} h stale limit: a thread on another board may own it")
    if not state_verified:
        info = ghcalls.json_call("ciwatch", ["pr", "view", str(p["number"]), "-R", repo, "--json", "state"],
                                 final=_is_merged)
        state = str(info.get("state") or "").upper() if isinstance(info, dict) else ""
        if state in ("MERGED", "CLOSED"):
            return f"it is already {state.lower()}"
    return ""


REPORTED_PER_HEAD = 20               # bound: reasons remembered for one head of a pull request


def _first_for_head(memory, key, head, sig):
    """True the first time this head of the pull request reaches sig. Only a new head resets the memory, so a step
    that flips back and forth (review required, mergeability unknown, review required) is reported once. Under the
    lock."""
    seen = memory.get(key)
    if not isinstance(seen, dict) or seen.get("head") != head:
        seen = memory[key] = {"head": head, "sigs": []}
    if sig in seen["sigs"]:
        return False
    seen["sigs"] = [*seen["sigs"], sig][-REPORTED_PER_HEAD:]
    return True


def _log_hold(key, head, why):
    """Say once per head why a pull request was left alone."""
    from . import ciwatch
    sig = head + re.sub(r"[0-9]+", "n", why)          # the same reason with a newer hour count is no new decision
    with store.lock:
        seen = ciwatch.box().setdefault("repairHeld", {})
        if seen.get(key) == sig:
            return
        seen[key] = sig
    store.log_decision({"thread": "BOARD", "decision": "pr-repair-skipped", "reason": f"{key}: {why}"})


def _repair_engine(exclude: set[str] | None = None) -> tuple[str, str]:
    """Choose a healthy cloud engine for PR repair from the configured engines only: the primary engine and the
    continuity order for work. ("", "") when none of them can run a cloud thread (the caller skips and says why).
    An engine the settings left out is never started here."""
    blocked = {str(x or "").strip().lower() for x in (exclude or set()) if x}
    primary = agents.agents_engine()
    order = continuity.order("work") if continuity.enabled() else []
    candidates = list(dict.fromkeys([primary, *order]))
    cloud_candidates = [e for e in candidates if e in cloud.PROVIDERS and e not in blocked]
    if not blocked and primary in cloud_candidates and not (continuity.enabled() and continuity.is_out(primary)):
        return primary, primary
    for eng in cloud_candidates:
        if continuity.enabled() and continuity.is_out(eng):
            continue
        if not agents.engine_missing(eng):
            return eng, eng
    for eng in cloud_candidates:
        if not (continuity.enabled() and continuity.is_out(eng)):
            return eng, eng
    # every configured engine is out: the thread starts on the first and waits for its reset like any thread
    return (cloud_candidates[0], cloud_candidates[0]) if cloud_candidates else ("", "")


def repair(repo, cwd, p, reason, key, tid, *, exclude_engines: set[str] | None = None, owned: bool | None = None,
           held: list[str] | None = None, state_verified: bool = False):
    """owned: one of this board's threads has the pull request (default: tid names it). held: gets repair_hold's reason
    when that is what kept the repair back (a wait on purpose, not a failed admission)."""
    if production.skip(repo, "PR repair"):
        return ""
    why_held = repair_hold(repo, p, time.time(), owned=bool(tid) if owned is None else owned,
                           state_verified=state_verified)
    if why_held:
        _log_hold(key, str(p.get("headRefOid") or ""), why_held)
        if held is not None:
            held.append(why_held)
        return ""
    number, head = p["number"], p["headRefOid"]
    branch = str(p.get("headRefName") or "")
    base = str(p.get("baseRefName") or "")
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        is_adopted = bool(tid and t.get("adoptedPr") == key)
        if tid and is_adopted and (t.get("adoptedHead") == head or not t.get("cloud") or t.get("cloudProvider") not in cloud.PROVIDERS):
            return tid
        if tid and not is_adopted:
            if reason not in ("merge conflict", "Trunk ejection", "behind base with overlapping changes"):
                return tid
            if t.get("sweepRepairHead") == head:
                return tid
    if tid and not is_adopted:
        owned_branch = bool(branch and branch in ownbranches.of(tid) and not ownbranches.claimed_elsewhere(tid, branch))
        if owned_branch and base:
            pr_recovery.track(repo, number, tid, branch, base)
            if reason == "Trunk ejection":
                pr_recovery.ejection(repo, number, tid, head)
                return tid
            if reason == "merge conflict":
                from .db import SqliteBoardStore
                SqliteBoardStore.signal_prs(config.DATA, repo.lower(), {int(number)}, 0.0)
                return tid
        # Owned PR behind base with overlapping changes (or untracked cloud branch): wake owning thread once per head.
        def eligible_owned():
            cur = store.state["threads"].get(tid) or {}
            return enabled() and idle(tid, pr_key=key) and cur.get("sweepRepairHead") != head

        with store.lock:
            if not eligible_owned():
                return ""

        def mark_owned():
            lease.bind(tid)
            store.state["threads"][tid]["sweepRepairHead"] = head

        with claims.claim(repo, number, tid) as lease:
            if not lease:
                return ""
            text = (f"Repair https://github.com/{repo}/pull/{number} ({reason}) at {head}. Verify the open same-repo head "
                    "before editing. Stop if it moved. Fetch the base, rebase or merge cleanly, fix any failures, "
                    "preserve concurrent changes, run tests and push to this PR only. Never merge or bypass gates. "
                    f"When green end with MERGE REQUEST: {repo}#{number} <full new head SHA>.\n" + evidence(repo, cwd, p, reason))
            msg = threads.enqueue(tid, text, auto=True, by_orch=True, eligible=eligible_owned, on_admit=mark_owned,
                                  repairPr=number, repairRepo=repo)
        return tid if msg else ""

    def eligible():
        return enabled() and idle(tid) and (bool(tid) or not any(
            t.get("adoptedPr") == key and t.get("status") != "done" for t in store.state["threads"].values()))

    with store.lock:
        if not eligible():
            return ""
    eng, prov = ("", "")
    if not tid:
        eng, prov = _repair_engine(exclude=exclude_engines)
        if not eng:
            logging.getLogger(__name__).warning("repair of %s skipped: %s", key, NO_REPAIR_ENGINE)
            return ""

    with claims.claim(repo, number, tid) as lease:
        if not lease:
            return ""
        text = (f"Repair https://github.com/{repo}/pull/{number} ({reason}) at {head}. Verify the open same-repo head "
                "before editing. Stop if it moved. Fetch the base, identify conflicts with git merge-tree, rebase safely, "
                "fix failures, preserve concurrent changes, run tests and push to this PR only. Never merge or bypass gates. "
                f"When green end with MERGE REQUEST: {repo}#{number} <full new head SHA>.\n" + evidence(repo, cwd, p, reason))
        if tid:
            def adopted():
                lease.bind(tid)
                t["adoptedHead"] = head

            msg = threads.enqueue(tid, text, auto=True, by_orch=True, eligible=eligible, on_admit=adopted)
            return tid if msg else ""
        return threads.new_thread(f"Repair {key}", f"Restore https://github.com/{repo}/pull/{number}", cwd, text,
                                  engine=eng, cloud=True, cloudProvider=prov, adoptedPr=key, adoptedHead=head,
                                  on_created=lease.bind, eligible=eligible, msg_flags={"auto": True, "by_orch": True})


def _queue_review(tid, repo, number, head, kind, level="deep"):
    """Return whether a saved verdict prevented admission, so merge requests can flag stale approvals."""
    existing_verdict = False

    def matches(seen):
        return any(str(src.get("repo")).lower() == repo.lower() and str(src.get("pr")) == str(number)
                   and src.get("head") == head for src in [seen, *seen.get("src", [])])

    def eligible():
        from .plugins.core.orchestration import reviewgate
        nonlocal existing_verdict
        # Admission runs under store.lock. A failed launch or empty verdict can still be retried.
        t = store.state["threads"].get(tid)
        if not t or reviewgate.empty_exhausted(t, kind, head):
            return False
        if any(m.get("recoveryHead") == head and m.get("recoveryPr") == number
               and m.get("recoveryRepo") == repo and m.get("review") == kind
               and m.get("state") in ("queued", "running") for m in store.state["messages"]):
            return False
        verdict = matches(t.get("reviewOk", {}).get(kind, {})) or matches(t.get("reviewFix", {}).get(kind, {}).get("seen", {}))
        for child in store.state["threads"].values():
            if child.get("reviewKind") != kind or not matches(child.get("reviewSeen") or {}):
                continue
            if child.get("reviewVerdict"):
                verdict = True
            elif not child.get("reviewDone") and child.get("status") != "done":
                return False
        existing_verdict = verdict
        return not verdict

    threads.enqueue(tid, f"Review https://github.com/{repo}/pull/{number} at {head}.",
                    auto=True, review=kind, reviewLevel=level, recoveryHead=head, recoveryPr=number,
                    recoveryRepo=repo, eligible=eligible)
    return existing_verdict


def queue(repo, cwd, p, tid, *, default_branch="", steps=None):
    """The sweep's authority is scoped to an own repo and its configured target branch, never a branch claim."""
    from .plugins.core.orchestration import reviewgate
    number, head = p["number"], p["headRefOid"]
    key = f"{repo}#{number}"

    def defer(reason, *, owner=tid, stuck=False, topic=""):
        """topic: the reason without its changing details (GitHub's error text), so a repeat is no new decision."""
        if steps is not None:
            _note(steps, key, owner, reason, stuck=stuck)
            steps[key]["deferred"] = True
            if topic:
                steps[key]["topic"] = topic
            return False
        # The watchdog calls queue without a sweep ledger. Keep its decisions visible too, once per head and reason.
        from . import ciwatch
        with store.lock:
            first = _first_for_head(ciwatch.box().setdefault("deferLogged", {}), key, head,
                                    f"{owner or ''}\n{topic or reason}")
        if first:
            store.log_decision_once({"thread": owner or "BOARD", "decision": "pr-merge-deferred",
                                     "repo": repo, "pr": number, "head": head, "reason": reason},
                                    f"{key}:{head}:{topic or reason}")
        return False

    def handoff(reason, current, *, state_verified=False):
        held: list[str] = []
        owner = repair(repo, cwd, current, reason, key, tid, held=held, state_verified=state_verified)
        if owner:
            return defer(f"{reason}: {owner} owns the repair", owner=owner)
        if held:
            # Left alone on purpose (another board may have it, or it is no longer open): no open item of this board.
            from . import ciwatch
            with store.lock:
                ciwatch.box().setdefault("hanging", {}).pop(key, None)
            # the hours since its last push change with every look, the reason does not
            stable = re.sub(r"[0-9]+", "n", held[0])
            return defer(f"{reason}: left alone, {held[0]}", topic=f"{reason}: left alone, {stable}")
        return defer(f"{reason}: no repair was admitted, the sweep will retry", stuck=not tid)

    def review(kind, level="deep"):
        from .plugins.core.orchestration import reviewgate
        if reviewgate.empty_exhausted(t, kind, head) or reviewgate.starts(t) >= reviewgate.MAX_REVIEWS:
            return defer(f"{kind} approval required, automatic review limit reached", stuck=True)
        if _queue_review(tid, repo, number, head, kind, level):
            return defer(f"the saved {kind} verdict does not approve this head", stuck=True)
        return defer(f"waiting for independent {kind} approval on this head")

    with ghcalls.memo():
        with store.lock:
            t = dict(store.state["threads"].get(tid) or {})
        base_branch = str(p.get("baseRefName") or "")
        ci_state = reviewgate.ci_of(policy.latest_checks(p.get("statusCheckRollup")))
        with ghcalls.pin_pr_diff(repo, number, head, base=base_branch, ci_state=ci_state):
            if not tid and reviewgate.setting_on():
                # No thread report exists. Measure this PR directly before deciding whether it needs review.
                diff = reviewgate.pr_diff(cwd, str(number))
                if (diff.get("head") != head or str(diff.get("repo")).lower() != repo or not diff.get("diffHash")
                        or not diff.get("files") or diff.get("ci") != "green"):
                    return defer("could not verify the diff and green checks for this unowned head, the sweep will retry")
                if reviewgate.judge(diff, "")["reviews"]:
                    return handoff("independent review required before landing", p)
            if tid and pr_recovery.review_required(repo, number, tid, head):
                if t.get("adoptedPr") and t.get("sweepReview") != head:
                    return review("quality")
                if reviewgate.empty_exhausted(t, "quality", head) or reviewgate.starts(t) >= reviewgate.MAX_REVIEWS:
                    return defer("quality approval required, automatic review limit reached", stuck=True)
                return defer("PR recovery requires independent quality approval of the repaired head")
            gate = reviewgate.gate(tid, t) if tid else {}
        if gate.get("review"):
            return review(gate["review"], gate.get("level") or "deep")
        if gate.get("stop"):
            return defer(gate["stop"], stuck=True)
        with policy.gh_memo(timeout_s=30.0):
            info = ghcalls.json_call("ciwatch", ["pr", "view", str(number), "-R", repo, "--json",
                "state,headRefOid,headRefName,baseRefName,isCrossRepository,isDraft,mergeable,mergeStateStatus,reviewDecision,autoMergeRequest,comments,statusCheckRollup"])
            if not isinstance(info, dict) or not info.get("state"):
                return defer("could not read the current pull request, the sweep will retry")
            if info["state"] != "OPEN":
                return defer("the pull request is no longer open")
            if info.get("headRefOid") != head:
                return defer("the head changed or could not be verified, recheck the new head")
            if info.get("headRefName") != p["headRefName"] or info.get("baseRefName") != p["baseRefName"]:
                return defer("the source or target branch changed, recheck the pull request")
            if info.get("isCrossRepository") is not False or info.get("isDraft") is not False or info.get("mergeStateStatus") == "DRAFT":
                return defer("could not confirm a non-draft pull request from this repository")
            if info.get("mergeable") == "CONFLICTING" or info.get("mergeStateStatus") == "DIRTY":
                return handoff("merge conflict", {**p, **info}, state_verified=True)
            if info.get("autoMergeRequest"):
                return defer("automatic merge is already enabled")
            if info.get("reviewDecision") == "CHANGES_REQUESTED":
                return defer("reviewers requested changes before merge", stuck=True)
            if info.get("mergeable") != "MERGEABLE" or info.get("mergeStateStatus") == "UNKNOWN":
                return defer("mergeability is not confirmed, the sweep will retry")
            if tid and tid != "ORCH":
                with store.lock:
                    live_t = store.state["threads"].get(tid)
                    if isinstance(live_t, dict):
                        status.bind_pr(live_t, repo, number, branch=p["headRefName"], head=head, state="OPEN", verified=True, pr_times=p)
            parsed = trunk_webhooks.parse_pr_status(repo, info)
            if parsed["status"] == "queued":
                trunk_webhooks.record_queued(
                    repo, number, head_sha=head, branch=p["headRefName"], tid=tid, source="pr_sweep",
                    trunk_url=parsed["trunk_url"], temp_pr=parsed["temp_pr"], temp_pr_url=parsed["temp_pr_url"],
                    park=False, log=False,
                )
                return True
            if parsed["status"] in ("removed", "failed"):
                return handoff("Trunk ejection", {**p, **info}, state_verified=True)
            if gate.get("checks_required"):
                checks = policy.latest_checks(info.get("statusCheckRollup"))
                if reviewgate.ci_of(checks) != "green" or not any(
                        c.get("conclusion") == "SUCCESS" or c.get("state") == "SUCCESS" for c in checks):
                    return defer("required checks have no confirmed green result for this head")
            if policy.repo_identity(cwd) != repo or not own(repo):
                return defer("the checkout or repository is no longer eligible for automatic merge")
            rules = [r for r in policy.rules_for(cwd, repo) if "admin-merge" in r["allow"]]
            settings = config.settings()
            if not default_branch:
                meta = _rest_cached(f"repos/{repo}")
                default_branch = str(meta.get("default_branch") or "") if isinstance(meta, dict) else ""
            explicit_mq = bool(os.getenv("BOARD_MERGE_QUEUE")) or (
                isinstance(settings.get("merge_queue"), dict)
                and any(k.lower() == repo.lower() for k in (settings["merge_queue"].get("repos") or {}))
            ) or ("merge_queue" in settings and not isinstance(settings.get("merge_queue"), dict))
            if base_branch and default_branch and base_branch != default_branch:
                mode = mergequeue.mode_for(repo, settings, pr_info=info, base_branch=base_branch, default_branch=default_branch)
            elif explicit_mq or repo != BOARD_REPO:
                mode = mergequeue.mode_for(repo, settings, pr_info=info, base_branch=base_branch, default_branch=default_branch)
            else:
                mode = "trunk-direct" if mergequeue.trunk_direct_for(repo, {**settings, "merge_queue": "trunk-direct"}) else "trunk"
            # Board's authorized Trunk app satisfies branch protection in the queue (docs/merge-queue.md).
            if mode == "direct" and not rules:
                if info.get("reviewDecision") == "REVIEW_REQUIRED":
                    return defer("review approval is required before direct merge", stuck=True)
                if info.get("mergeStateStatus") == "BLOCKED":
                    return defer("direct merge is blocked by branch rules", stuck=True)
            why, _ = cloudmerge.landing_gate(repo, number, head, cwd, base_branch, rules, info, mode, info)
        if why:
            if "does not contain the current" in why:
                return handoff("behind base with overlapping changes", {**p, **info}, state_verified=True)
            # landing_gate marks its reasons on info: a missing admin-merge rule needs the user, an unverified branch
            # protection is temporary and its text carries GitHub's changing error
            temporary = bool(info.get("mergeTemporary"))
            return defer(why, stuck=info.get("mergeHandoff") == "no admin-merge rule",
                         topic="branch protection could not be verified" if temporary else "")
        with store.lock:
            wait = _owner_wait(tid, allow_parked=True, pr_key=key) if enabled() else "the sweep is off"
        if wait:
            return defer(wait)
        with ghcalls.no_memo():
            res = cloudmerge.land_verified(tid, repo, number, head, cwd, mode, info)
        if res["ok"] and not res.get("queued"):
            ghcalls.clear_memo()
        if not res["ok"]:
            # Command output can contain outside text. Keep it out of recovery instructions.
            reason = str(res.get("reason") or "merge failed").split(":", 1)[0]
            return defer(f"{mode} merge failed: {reason}", stuck=True)
        if not res.get("queued") and steps is not None:
            _note(steps, key, tid, "merged directly")
        if not res.get("queued") and tid and tid != "ORCH":
            from .plugins.core.orchestration import decisions
            decisions.mark_complete_if_ready(
                tid,
                reason=f"PR {repo}#{number} merged",
                source="pr_sweep",
                pr_merged=True,
                pr_ref=key,
                pr_verified=True,
            )
        return True


def _target_branch(repo, cwd, default_branch, prs):
    settings = config.settings()
    configured = mergequeue._configured_target_branch(repo, settings)
    if configured:
        return configured
    origin_staging = None
    if repo.lower() == BOARD_REPO:
        if cwd and mergequeue.has_origin_branch(cwd, mergequeue.DEFAULT_INTEGRATION_BRANCH):
            origin_staging = True
        elif prs:
            br_meta = _rest_cached(f"repos/{repo}/branches/{mergequeue.DEFAULT_INTEGRATION_BRANCH}")
            origin_staging = isinstance(br_meta, dict) and bool(br_meta.get("name") or br_meta.get("commit"))
        else:
            origin_staging = False
    return mergequeue.target_branch_for(repo, settings, default_branch=default_branch, cwd=cwd, origin_staging=origin_staging)


REFRESH_PER_SWEEP = 5                # bound: threads' pull requests re-read from GitHub in one sweep of a repository


def _number(value):
    """A pull request number from saved state, 0 when it is not a plain positive integer (never an exception)."""
    if type(value) is int:
        return max(value, 0)
    text = str(value or "").strip().lstrip("#")
    return int(text) if text.isascii() and text.isdigit() else 0


def refresh_bindings(repo, open_numbers):
    """A thread's saved pull request still says OPEN, but GitHub's list of open pull requests no longer holds it: read
    it and save what it is now (merged or closed), so the board never shows a closed pull request as open. Reads at
    most REFRESH_PER_SWEEP unique pull requests per call, the rest on the next sweep. No lock is held during gh."""
    want = repo.lower()
    by_pr: dict[int, list[str]] = {}
    with store.lock:
        for tid, t in store.state["threads"].items():
            if not (isinstance(t, dict) and isinstance(t.get("pr"), dict)):
                continue
            pr_rec = t["pr"]
            num = _number(pr_rec.get("number"))
            if (str(pr_rec.get("repo") or "").lower() == want
                    and str(pr_rec.get("state") or "").upper() == "OPEN"
                    and num > 0 and num not in open_numbers):
                by_pr.setdefault(num, []).append(tid)
    done = 0
    for number, tids in list(by_pr.items())[:REFRESH_PER_SWEEP]:
        if ghcalls.low("core") or ghcalls.low("graphql"):
            break
        info = ghcalls.json_call("ciwatch", ["pr", "view", str(number), "-R", repo, "--json",
                                             "state,headRefOid,headRefName,mergeCommit,mergedAt,createdAt,closedAt,updatedAt,url"],
                                 final=_is_merged)
        state = str(info.get("state") or "").upper() if isinstance(info, dict) else ""
        if state not in ("MERGED", "CLOSED"):
            continue                                   # still open (the list was cut short) or unreadable: leave it
        mc = info.get("mergeCommit")
        mc_oid = str(mc.get("oid") or "") if isinstance(mc, dict) else ""
        head_oid = str(info.get("headRefOid") or "")
        merged_at = str(info.get("mergedAt") or "")
        pr_url = str(info.get("url") or "")
        with store.lock:
            for tid in tids:
                live = store.state["threads"].get(tid)
                if isinstance(live, dict):
                    status.bind_pr(live, repo, number, head=head_oid, state=state,
                                   merge_commit=mc_oid, merged_at=merged_at, url=pr_url, verified=True, pr_times=info)
        done += len(tids)
        if state == "MERGED":
            from .plugins.core.orchestration import decisions
            for tid in tids:
                decisions.mark_complete_if_ready(tid, reason=f"PR {repo}#{number} merged", source="pr_sweep",
                                                 pr_merged=True, pr_ref=f"{repo}#{number}", pr_verified=True)
    if done:
        store.save_and_push()
    return done


def _note(steps, key, owner, text, *, stuck=False):
    """What happens next to a pull request and who has it. stuck: nobody can act on it (it needs a person or a fix of
    the board's setup), so it stays an open item and the orchestrator hears of it once per head and step."""
    steps[key] = {"owner": owner or "", "next": text, "stuck": bool(stuck)}


def next_steps():
    """Every open pull request the last sweeps looked at: {"repo#n": {"owner", "next", "stuck", "head", "at"}}."""
    from . import ciwatch
    with store.lock:
        return {k: dict(v) for k, v in ciwatch.box().get("prNext", {}).items()}


def _record_steps(repo, steps, prs, now):
    """Save the step of every pull request this sweep looked at (those it did not reach keep their earlier step),
    drop the ones that are no longer open, and tell the orchestrator once per head and step about a stuck one: it is
    also an open item of the review round, so it is not forgotten."""
    from . import ciwatch
    by_key = {f"{repo}#{pr['number']}": pr for pr in prs}
    told = []
    deferred = []
    with store.lock:
        box = ciwatch.box()
        ledger = box.setdefault("prNext", {})
        hanging = box.setdefault("hanging", {})
        told_before = box.setdefault("prTold", {})
        logged_before = box.setdefault("prLogged", {})
        for memory in (ledger, told_before, logged_before, box.setdefault("deferLogged", {})):
            for key in [k for k in memory if k.startswith(repo + "#") and k not in by_key]:
                del memory[key]
        for key, step in steps.items():
            pr = by_key.get(key)
            if pr is None:                                # not one of this repository's open pull requests
                continue
            head = pr["head"]
            topic = step.get("topic") or step["next"]     # the step without its changing details
            sig = head + topic
            prev = ledger.get(key) or {}
            old = prev.get("told")                        # an earlier version kept only the step told last
            if isinstance(old, str) and old.startswith(head):
                _first_for_head(told_before, key, head, old)
            if step.get("deferred") and _first_for_head(logged_before, key, head, f"{step['owner']}\n{topic}"):
                deferred.append({"thread": step["owner"] or "BOARD", "decision": "pr-merge-deferred",
                                 "repo": repo, "pr": pr["number"], "head": head, "reason": step["next"]})
            ledger[key] = {**step, "head": head, "at": now}
            if not step["stuck"] and (hanging.get(key) or {}).get("stuck"):
                del hanging[key]                          # it moved on: no longer an open item of ours
            if step["stuck"] and enabled():
                updated = store.ts((pr.get("raw") or {}).get("updatedAt"))
                age = f", inactive {max(0, int((now - updated) / 60))} min" if updated else ""
                hanging[key] = {"line": f"{key} {step['next']}{age}", "sig": sig, "owner": step["owner"], "sweep": True,
                                "stuck": True}
                if _first_for_head(told_before, key, head, sig):
                    told.append((step["owner"], f"{key} {step['next']}"))
    for entry in deferred:
        store.log_decision(entry)
    for owner, line in told:
        events.record_event(owner, "pr-recovery", line, "soon")


def _note_rest(repo, w, prs, steps, now, text):
    """The sweep cannot act on these pull requests now: every one it has no step for yet gets this one (a stuck step
    an earlier sweep recorded stays), so an early exit never leaves a pull request without a step."""
    from . import ciwatch
    with store.lock:
        kept = {k: v.get("head") for k, v in ciwatch.box().get("prNext", {}).items() if v.get("stuck")}
    for pr in prs:
        key = f"{repo}#{pr['number']}"
        if key in steps or kept.get(key) == pr["head"]:
            continue
        owner = ciwatch._owner(w, pr["number"], pr["branch"]) if pr.get("branch") else ""
        _note(steps, key, owner, text)
    _record_steps(repo, steps, prs, now)


def sweep(repo, w, prs, now):
    from . import ciwatch
    if not enabled():
        _note_rest(repo, w, prs, {}, now, "the sweep is off (CI watch off or the orchestrator on hold): nothing acts until it is on")
        return
    if not own(repo):
        _note_rest(repo, w, prs, {}, now, "not a repository the board acts in: its pull requests are left to their authors")
        return
    with ghcalls.memo():
        refresh_bindings(repo, {_number(pr.get("number")) for pr in prs})
        meta = _rest_cached(f"repos/{repo}") if prs else None
        if prs and (not isinstance(meta, dict) or not meta.get("default_branch")):
            _note_rest(repo, w, prs, {}, now, "GitHub's data for the repository could not be read: the sweep looks again at the next look")
            return
        default_branch = str((meta or {}).get("default_branch") or "")
        target_branch = _target_branch(repo, str(w.get("cwd") or ""), default_branch, prs) if prs else ""
        with store.lock:
            hanging = ciwatch.box().setdefault("hanging", {})
            sent = ciwatch.box().setdefault("landed", {})
            sent_at = ciwatch.box().setdefault("landedAt", {})
            tracked = dict(store.state.get("trunkWebhooks", {}).get("tracked", {}))
        seen = set()
        steps: dict[str, dict] = {}                       # key: who has the pull request and what happens next
        budget = pr_recovery.BATCH
        recheck_s = max(mergequeue.TRUNK_RECEIPT_STALE_S, 2.0 * 60.0 * threshold("pr_unqueued_minutes", 10))
        with store.lock:
            turns = ciwatch.box().setdefault("sweepTurn", {})
            start = turns.get(repo, 0) % len(prs) if prs else 0
        rest = ""                                         # why the sweep stopped early, for the pull requests it left
        checked_cwd: tuple[str, str] = ("", "")
        for i, pr in enumerate(prs[start:] + prs[:start]):
            p = pr.get("raw")
            key = f"{repo}#{pr['number']}"
            if not p:
                owner = ciwatch._owner(w, pr["number"], pr.get("branch") or "")
                _note(steps, key, owner, "missing pull request details, the sweep will retry")
                continue
            if pr["fork"] or pr["branch"].startswith(("exp/", "trunk-merge/")):
                seen.add(key)
                _note(steps, key, "", "left to its author: a fork, an experiment or a merge-queue branch")
                continue
            if not pr["branch"] or cloudmerge.PROTECTED.match(pr["branch"]) or not re.fullmatch("[0-9a-f]{40,64}", pr["head"]):
                seen.add(key)
                _note(steps, key, "", "not a feature-branch pull request: the board leaves it to its author")
                continue
            if p.get("baseRefName") != target_branch:
                seen.add(key)
                tid = ciwatch._owner(w, pr["number"], pr["branch"])
                _note(steps, key, tid, f"goes into {p.get('baseRefName') or '(unknown)'}, not into {target_branch}: "
                      f"retarget it to {target_branch} or close it", stuck=bool(tid))
                continue
            seen.add(key)
            tid = ciwatch._owner(w, pr["number"], pr["branch"])
            if tid and tid != "ORCH":
                with store.lock:
                    live_t = store.state["threads"].get(tid)
                    if isinstance(live_t, dict) and live_t.get("kind") not in ("review", "probe"):
                        status.bind_pr(
                            live_t, repo, pr["number"],
                            branch=pr["branch"], head=pr["head"], state="OPEN",
                            url=str(pr.get("url") or ""), verified=True, pr_times=p,
                        )
            if pr["draft"]:
                age = max(0, now - (store.ts(p.get("updatedAt")) or store.ts(p.get("createdAt")) or now))
                dirty = p.get("mergeable") == "CONFLICTING" or p.get("mergeStateStatus") == "DIRTY"
                with store.lock:
                    owner_t = store.state["threads"].get(tid) or {} if tid else {}
                    draft_stale = age >= 3600 * threshold("pr_stale_hours", 24) or (dirty and status.cloud_blocked(owner_t))
                    if not draft_stale:
                        hanging.pop(key, None)
                        _note(steps, key, tid, f"draft: the board reports it if it stays idle for {int(threshold('pr_stale_hours', 24))} h")
                        continue
                    sig = pr["head"] + "stale-draft"
                    line = f"{key} stale draft ({'conflicting, ' if dirty else ''}owner {tid or 'none'}), inactive {int(age/60)} min"
                    notified = hanging.get(key, {}).get("notified")
                    hanging[key] = {"line": line, "sig": sig, "owner": tid, "sweep": True, "notified": sig if notified == sig else notified}
                    if notified != sig and enabled():
                        events.record_event(tid or "", "pr-recovery", line, "now")
                        hanging[key]["notified"] = sig
                _note(steps, key, tid, "stale draft reported to the orchestrator: mark it ready or close it")
                continue
            reason, age, wait = _classification(p, now, tracked.get(key, {}))
            cloud_stuck_eng = ""
            with store.lock:
                recently_sent = (
                    sent.get(key) == pr["head"]
                    and key in sent_at
                    and (now - float(sent_at.get(key) or 0.0)) < recheck_s
                )
                if not reason or (reason == "green and unqueued" and recently_sent):
                    hanging.pop(key, None)
                    _note(steps, key, tid, wait or "recently submitted for merge, waiting before checking the queue again")
                    continue
                sig = pr["head"] + reason
                notified = hanging.get(key, {}).get("notified")
                hanging[key] = {"line": f"{key} {reason}, inactive {int(age/60)} min", "sig": sig, "owner": tid, "sweep": True, "notified": notified}
                if reason == "Trunk ejection":
                    sent.pop(key, None)
                    sent_at.pop(key, None)
                owner_wait = _owner_wait(tid, allow_parked=(reason == "green and unqueued"), pr_key=key)
                if owner_wait:
                    owner_t = store.state["threads"].get(tid) or {} if tid else {}
                    if reason in ("merge conflict", "failed CI", "Trunk ejection", "stale") and status.cloud_blocked(owner_t):
                        if budget and not any(t.get("adoptedPr") == key and t.get("status") != "done" for t in store.state["threads"].values()):
                            cloud_stuck_eng = str(cloud.provider(owner_t) or owner_t.get("engine") or "")
                        if notified != sig and enabled():
                            events.record_event(tid, "pr-recovery", f"{key} {reason}: {tid} is blocked on unresolved cloud request", "now")
                            hanging[key]["notified"] = sig
                    elif (reason != "green and unqueued" and tid and owner_t and owner_t.get("run") != "running"
                          and not ciwatch.running(tid) and notified != sig and enabled()):
                        events.record_event(tid, "pr-recovery", hanging[key]["line"] + f" ({tid} stuck/waiting)", "now")
                        hanging[key]["notified"] = sig
                    if not cloud_stuck_eng:
                        # A closed or missing owner never lands or repairs its pull request: the orchestrator hears of
                        # it once per head (for a closed owner's broken one the event above already told it), and a
                        # green one's wait is logged as a deferred merge.
                        gone = bool(tid) and not ciwatch.running(tid) and (not owner_t or owner_t.get("status") == "done")
                        green = reason == "green and unqueued"
                        _note(steps, key, tid, f"{reason}: {owner_wait}" + (
                            ", so nobody acts on it until the thread is reopened or the pull request is handed over or closed"
                            if gone else ""), stuck=gone and (green or not owner_t))
                        if gone and green:
                            steps[key]["deferred"] = True
                        continue
                elif not budget:
                    _note(steps, key, tid, f"{reason}: the sweep's batch for this look is used up, next look")
                    continue
                if not cloud_stuck_eng and reason != "green and unqueued" and tid and store.state["threads"][tid].get("adoptedHead") == pr["head"]:
                    _note(steps, key, tid, f"{reason}: {tid} repairs it")
                    continue
                turns[repo] = start + i + 1
            if not own(repo):
                rest = "not a repository the board acts in: its pull requests are left to their authors"
                break
            if not w["cwd"]:
                w["cwd"] = cloud_folder(repo)
            if checked_cwd[0] != w["cwd"]:
                checked_cwd = (w["cwd"], policy.repo_identity(w["cwd"]))
            if checked_cwd[1] != repo:
                _note(steps, key, tid, f"{reason}: the board has no checkout of {repo} to act from", stuck=True)
                continue
            if not enabled():
                rest = "the sweep is off, it will retry when enabled"
                break
            if ghcalls.low("core") or ghcalls.low("graphql"):
                _note(steps, key, tid, f"{reason}: GitHub's rate limit is low, the sweep acts again at the next look")
                continue
            if not tid and not cloud_stuck_eng and ownbranches.claimed_elsewhere("", pr["branch"]):
                _note(steps, key, "", f"{reason}: its branch is claimed by another thread, which repairs it", )
                continue
            verified_open = False
            if reason != "green and unqueued" and not tid:
                why_held = repair_hold(repo, p, now)
                if why_held:
                    with store.lock:
                        hanging.pop(key, None)
                    _log_hold(key, pr["head"], why_held)
                    _note(steps, key, "", f"{reason}: left alone, {why_held}")
                    continue
                verified_open = True
            budget -= 1
            if reason == "green and unqueued":
                if queue(repo, w["cwd"], p, tid, default_branch=default_branch, steps=steps):
                    with store.lock:
                        sent[key] = pr["head"]
                        sent_at[key] = now
                        hanging.pop(key, None)
                    if key not in steps:
                        _note(steps, key, tid, "queued to merge, the sweep checks the queue")
            else:
                target_tid = "" if cloud_stuck_eng else tid
                why_reason = f"{reason} (owner {tid} stuck on unresolved cloud guard)" if cloud_stuck_eng else reason
                owner = repair(repo, w["cwd"], p, why_reason, key, target_tid, exclude_engines={cloud_stuck_eng} if cloud_stuck_eng else None,
                               owned=bool(tid), state_verified=verified_open)
                with store.lock:
                    if not owner:
                        hanging.pop(key, None)  # No lease or admission. Do not ask ORCH to duplicate it in the review round.
                        _note(steps, key, tid, f"{reason}: no repair could start (a claim is held or no engine can run a cloud "
                              "thread); the sweep tries again at the next look", stuck=not tid)
                        continue
                    _note(steps, key, owner, f"{reason}: {owner} repairs it")
                    hanging[key]["owner"] = owner
                    if not cloud_stuck_eng and tid and notified != sig and reason != "failed CI" and not store.state["threads"][tid].get("adoptedPr"):
                        events.record_event(tid, "pr-recovery", hanging[key]["line"], "now")
                        hanging[key]["notified"] = sig
    if rest:
        # the pull requests this look did not reach keep what the board knows of them: only closed ones are dropped
        seen.update(f"{repo}#{pr['number']}" for pr in prs)
        _note_rest(repo, w, prs, steps, now, rest)
    else:
        _record_steps(repo, steps, prs, now)
    with store.lock:
        for items in (hanging, sent, sent_at):
            for key in list(items):
                if key.startswith(repo + "#") and key not in seen:
                    del items[key]
