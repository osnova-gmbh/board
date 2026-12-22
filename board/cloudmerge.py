"""Merging a cloud thread's green pull request from this PC.

A cloud session can't merge: `gh pr merge --admin` needs GitHub's GraphQL (blocked there, 403) and the REST merge is
refused with 405 because the ruleset wants an approving review (13 Dec: nine pull requests of T460..T481 were merged
by hand). A cloud session can't call this PC either, so the request is a line the thread ends its reply with:

    MERGE REQUEST: owner/repo#12 <the 40-character head sha>

When a cloud thread's run answers with that line, the board checks the request and, only when every check holds, runs
the configured merge or queue request here with this PC's gh login:
  - the thread runs in the cloud and its folder belongs to a repository named in the request. Bypasses require admin-merge.
  - the pull request is open, from a branch of that repository (no fork) that the thread made itself
    (board/ownbranches.py), never a main/master/staging/release/production branch, and its head is the sha named;
  - policy.pr_check says "green" for that exact head: every check passed, and the head contains the current base
    or is apart from it (no file it changes changed on the base since it branched), the check the board applies to
    agents' own admin merges;
  - in a public repository, no commit of the pull request carries an attribution line (attribution_refusal).
The thread gets the merge commit and instructions to watch the target branch, or a fixable refusal.
External blockers go to the orchestrator once per PR, head and reason."""
from urllib.parse import quote
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from . import events, mergequeue, ownbranches, policy, retries, status, store

REQUEST = re.compile(
    r"(?i)MERGE REQUEST[*_`]*[ \t]*:[ \t*_`]*\[?([\w.-]+/[\w.-]+)[ \t]*#[ \t]*(\d{1,7})(?:\]\([^)\s]+\))?[*_`]*[ \t]+[*_`]*([0-9a-f]{40})\b"
)
# What may stand before a request on its line. Its own line, as asked: only markup. The condensed session log that
# cloud_runner.py reads gives each message on one line, its line breaks turned into spaces (19 Dec: every cloud
# answer came that way and no request was found), so a request also counts after the end of a sentence or after a
# GOAL REACHED value. A request inside a sentence ("I would end with MERGE REQUEST: ...") or quoted inline
# (`MERGE REQUEST: ...`) stays a mention.
LINE_START = re.compile(r"[ \t>*_`-]*")
AFTER_SENTENCE = re.compile(r"(?i)(?:[.!?)]|\bGOAL REACHED[*_]*[ \t]*:[*_]*[ \t]*(?:yes|no)[*_]*)[ \t]+[*_]*\Z")
PROTECTED = re.compile(r"^(?:main|master|staging|production|prod|release.*)$", re.I)
PR_REFERENCE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d{1,7})\b", re.I)
MAX_REQUESTS = 3                  # requests taken from one answer
PROTECTION_WAITS = (0.5, 1.5)     # s before the 2nd and 3rd read of the branch's protection; then the refusal is temporary
# Attribution a public repository never receives (Claude Code adds these by default): a trailer at a line start, or a
# generated-by footer anywhere in a commit message. History is never rewritten, so the only remedy is before merging.
ATTRIBUTION = re.compile(r"(?im)^[ \t>]*(co-authored-by|claude-session)[ \t]*:|generated[ \t]+(?:with|by)[ \t]+\[?claude[ \t]+code")
COMMIT_PAGE = 100                 # GitHub lists at most 250 commits of a pull request, 100 per page
COMMIT_LIMIT = 250
_ATTRIBUTION_LOGGED: set[tuple[str, int, str]] = set()   # (repo, pull request, head) whose refusal is in the decision log
_LOOKING: set[tuple[str, int, str]] = set()   # (repo, pull request, head) with a board re-look already waiting


def _gh(args: list[str], cwd: str) -> tuple[int, str]:
    found = shutil.which("gh") if os.name == "nt" else None
    gh_bin = os.path.abspath(found) if found else "gh"
    try:
        p = subprocess.run([gh_bin, *args], cwd=cwd or None, capture_output=True, text=True, timeout=90,
                           encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return -1, "gh did not run"
    return p.returncode, (p.stdout or "") + (p.stderr or "")


# tests replace these: RUN(args, folder) -> (exit code, output) for the merge itself, VIEW(args, folder) -> parsed JSON
RUN: Callable[[list[str], str], tuple[int, str]] = _gh
VIEW: Callable[[list[str], str], Any] = policy._gh_json


def parse(answer: str) -> list[tuple[str, int, str]]:
    """The merge requests an answer holds: (repository, pull request number, head sha), each once, first ones."""
    out: list[tuple[str, int, str]] = []
    text = answer or ""
    for m in REQUEST.finditer(text):
        before = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        if not LINE_START.fullmatch(before) and not _ends_sentence(before):
            continue
        item = (m.group(1), int(m.group(2)), m.group(3).lower())
        if item not in out:
            out.append(item)
    return out[:MAX_REQUESTS]


def _ends_sentence(before: str) -> bool:
    """The text before a request on its line ends a sentence (or a GOAL REACHED value) and quotes nothing open."""
    return before.count("`") % 2 == 0 and AFTER_SENTENCE.search(before) is not None


def _failure_name(err: str) -> str:
    """What failed in a gh call, in words for a refusal."""
    text = (err or "").strip()
    if "timed out" in text.lower():
        return "the read timed out"
    if re.search(r"(?i)rate limit", text):
        return "GitHub's rate limit"
    if m := re.search(r"HTTP (\d{3})", text):
        code = m.group(1)
        return f"no permission (HTTP {code})" if code in ("401", "403") else f"HTTP {code}"
    return "gh could not read it" if text else "gh did not answer"


def _read_protection(repo: str, branch: str, cwd: str) -> tuple[bool | None, str]:
    """(the branch's protected flag, "") or (None, what failed). A failed or malformed read is never a flag. No lock is held."""
    from . import ghcalls
    path = f"repos/{repo}/branches/{quote(branch, safe='')}"
    why = ""
    for attempt in range(len(PROTECTION_WAITS) + 1):
        if attempt:
            time.sleep(PROTECTION_WAITS[attempt - 1])
        memo = policy._GH_MEMO.get()           # the request's own deadline, as for every other merge-check read
        remaining = memo["deadline"] - time.monotonic() if memo is not None else 25.0
        if remaining <= 0:
            return None, why or "the request ran out of time"
        out, err = ghcalls.call_with_error("merge-check", ["api", path], cwd=cwd or None, timeout=remaining)
        if out is None:
            why = _failure_name(err)
            continue
        try:
            data = json.loads(out or "null")
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("protected"), bool):
            return data["protected"], ""
        why = "GitHub's answer had no protected flag"
    return None, why


def _public(repo: str, cwd: str) -> bool | None:
    """True for a public repository, False for a private or internal one, None when GitHub's answer does not say."""
    meta = VIEW(["api", f"repos/{repo}"], cwd)
    if not isinstance(meta, dict):
        return None
    visibility = meta.get("visibility")
    if isinstance(visibility, str) and visibility.lower() in ("public", "private", "internal"):
        return visibility.lower() == "public"
    return (not meta["private"]) if isinstance(meta.get("private"), bool) else None


def _pr_commits(repo: str, pr: int, sha: str, cwd: str) -> tuple[list[dict] | None, str]:
    """(every commit of the pull request, "") or (None, what failed). The list must end at the pinned head."""
    commits: list[dict] = []
    for page in range(1, COMMIT_LIMIT // COMMIT_PAGE + 2):
        got = VIEW(["api", f"repos/{repo}/pulls/{pr}/commits?per_page={COMMIT_PAGE}&page={page}"], cwd)
        if not isinstance(got, list) or not all(isinstance(c, dict) and isinstance((c.get("commit") or {}).get("message"), str)
                                                 for c in got):
            return None, "GitHub did not list its commits"
        commits += got
        if len(got) < COMMIT_PAGE:
            break
    if len(commits) >= COMMIT_LIMIT:
        return None, f"it has more commits than GitHub lists ({COMMIT_LIMIT})"
    if not commits or str(commits[-1].get("sha") or "").lower() != sha:
        return None, "its listed commits do not end at the requested head"
    return commits, ""


def attribution_refusal(repo: str, pr: int, sha: str, cwd: str, target: str,
                        pr_info: dict | None = None, tid: str = "") -> str:
    """'' when the pull request may land as far as attribution goes, else the reason. A public repository never gets a
    commit with a Co-Authored-By:/Claude-Session: trailer or a generated-by footer; private repositories are not
    checked. An unreadable visibility or commit list is temporary: nothing merges and the board looks again itself."""
    public = _public(repo, cwd)
    if public is False:
        return ""
    commits, failed = _pr_commits(repo, pr, sha, cwd) if public else (None, "")
    if commits is None:
        if pr_info is not None:
            pr_info["mergeTemporary"] = True
        what = "whether the repository is public" if public is None else f"the commits of pull request #{pr} ({failed})"
        return f"the board could not read {what}; it looks again by itself"
    found = []
    for c in commits:
        m = ATTRIBUTION.search(str(c["commit"]["message"]))
        if m:
            found.append((str(c.get("sha") or "")[:10], f"{m.group(1)}:" if m.group(1) else "a generated-by footer"))
    if not found:
        return ""
    key = (repo.lower(), int(pr), sha)
    if key not in _ATTRIBUTION_LOGGED:
        _ATTRIBUTION_LOGGED.add(key)
        store.log_decision({"thread": tid or "BOARD", "decision": "cloud-merge-attribution-refused", "source": "rule",
                            "repo": repo, "pr": pr, "head": sha, "commits": [c for c, _ in found]})
    listed = ", ".join(f"{c} ({what})" for c, what in found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
    return (f"{repo} is public and commits of pull request #{pr} carry attribution lines: {listed}. Such lines never "
            "land in a public repository, and its history is never rewritten. Rebuild the same change as clean commits "
            f"(no Co-Authored-By:, Claude-Session: or generated-by lines) on a new branch from the current {target}, "
            f"open a new pull request into {target} and close #{pr}; never force-push this branch.")


def _handoff(pr_info: dict | None, notice: str) -> None:
    """Keep instructions and remote branch names out of orchestrator events."""
    if pr_info is not None:
        pr_info["mergeHandoff"] = notice


def _native_owner(tid: str, thread: dict, repo: str, pr: int, info: dict, target: str) -> bool:
    cwd = str(thread.get("cwd") or "")
    branch = str(info.get("headRefName") or "")
    if (not branch or PROTECTED.match(branch) or branch == target or info.get("isCrossRepository") is not False
            or not thread.get("created") or not info.get("createdAt") or not info.get("commits")
            or policy.repo_identity(cwd) != repo.lower() or ownbranches.claimed_elsewhere(tid, branch)):
        return False
    user = VIEW(["api", "user"], cwd)
    # Query fields as gh's own -f pairs: no `&` or `%` in an argument a Windows shell wrapper could split or expand.
    changes = VIEW(["api", "-X", "GET", f"repos/{repo}/activity", "-f", "ref=refs/heads/" + branch,
                    "-f", "per_page=1"], cwd)
    if not isinstance(user, dict) or not isinstance(changes, list) or not changes or not isinstance(changes[0], dict):
        return False
    return ownbranches.verify_cloud(tid, thread, repo, pr, info, str(user.get("login") or ""),
                                    activity=changes[0], target=target)


def refusal(tid: str, repo: str, pr: int, sha: str, *, pr_info: dict | None = None) -> tuple[str, str]:
    """('', the landing mode) when the thread's pull request may be merged now, else (the reason, '')."""
    with store.lock:
        t = dict(store.state["threads"].get(tid) or {})
    if not t or tid == "ORCH":
        return "the board does not know this thread", ""
    if not t.get("cloud"):
        return "only a thread that runs in the cloud merges this way; on this PC the thread merges itself", ""
    cwd = str(t.get("cwd") or "")
    pol = policy.load()
    rules = [r for r in policy.rules_for(cwd, repo, pol) if "admin-merge" in r["allow"]]
    if not rules and policy.repo_identity(cwd) != repo.lower():
        _handoff(pr_info, "no admin-merge rule")
        return (f"{repo} has no admin-merge rule for this thread's folder: the user adds it under \"who decides\", "
                "repository rules, and until then the pull request is merged by the user or the orchestrator"), ""
    info = VIEW(["pr", "view", str(pr), "-R", repo, "--json",
                 "state,headRefName,headRefOid,isCrossRepository,baseRefName,mergeable,mergeStateStatus,statusCheckRollup,createdAt,author,commits"], cwd)
    if not isinstance(info, dict):
        return f"the board could not read pull request #{pr} of {repo} from GitHub; ask again in a minute", ""
    # Merge only into the repository's configured integration/target branch (staging by default for
    # osnova-gmbh/board when origin/staging exists, otherwise the repository's default branch).
    meta = VIEW(["api", f"repos/{repo}"], cwd)
    default = str(meta.get("default_branch") or "") if isinstance(meta, dict) else ""
    if not default:
        return f"the board could not read the default branch of {repo} from GitHub; ask again in a minute", ""
    target = mergequeue.target_branch_for(repo, default_branch=default, cwd=cwd)
    base = str(info.get("baseRefName") or "")
    if info.get("state") == "MERGED":
        _handoff(pr_info, "already merged")
        return f"pull request #{pr} is not open (it is merged)", ""
    if base != target:
        if target != default:
            return (f"pull request #{pr} goes into {base or '(unknown)'}, not into {target}: the board "
                    f"merges feature/fix pull requests into {target} (promotions into {default} stay explicit); "
                    f"retarget this pull request to {target}"), ""
        return (f"pull request #{pr} goes into {base or '(unknown)'}, not into {target}: the board "
                f"merges only into {target}; the user or the orchestrator merges this one"), ""
    if info.get("state") != "OPEN":
        return f"pull request #{pr} is not open (it is {str(info.get('state') or 'unknown').lower()})", ""
    if str(info.get("headRefOid") or "").lower() != sha:
        return (f"the head of pull request #{pr} is {str(info.get('headRefOid'))[:10]}, not {sha[:10]}: it moved; "
                "wait for green on the new head and ask again with its sha"), ""
    branch = str(info.get("headRefName") or "")
    unowned = (f"pull request #{pr} is not this thread's own: its branch {branch or '(unknown)'} is not one "
               "this thread made and pushed")
    if info.get("isCrossRepository") is not False or PROTECTED.match(branch) or not branch or branch in (target, default):
        return unowned, ""
    from . import cloud
    native = cloud.provider(t) in ("codex", "antigravity")
    if native:
        owned = _native_owner(tid, t, repo, pr, info, target)
    else:
        owned = branch in ownbranches.of(tid)
    if ownbranches.claimed_elsewhere(tid, branch):
        _handoff(pr_info, "branch claimed by another thread")
        return (f"pull request #{pr} is not this thread's own: another thread already claims {branch}. "
                "Leave that branch and its ownership records intact. Push the task commits to a fresh "
                "feature branch from this thread and open a new pull request."), ""
    if native and not owned:
        _handoff(pr_info, "not this thread’s own PR")
        return (f"pull request #{pr} is not this thread's own: no matching saved successful origin-push evidence for "
                f"{branch or '(unknown)'} and GitHub update for this head during a native run. PR authorship, dates and names do not prove "
                "ownership. Use this same thread's assigned fresh feature branch or a command-reporting runner to push a branch "
                "carrying the task commits (local execution requires the user's choice); do not replay commands or "
                "edit ownership records. If saved commands exist, check the thread/run/repository launch binding "
                "and matching command completion."), ""
    if not owned:
        _handoff(pr_info, "not this thread’s own PR")
        return unowned, ""
    from . import measurements, pr_recovery, winverify
    pr_recovery.track(repo, pr, tid, branch, target)
    measurements.emit_pr_observation(repo, pr, thread=tid, episode_id=str(t.get("episodeId") or tid), info=info, source="GitHub")
    with store.lock:
        live_t = store.state["threads"].get(tid)
        if isinstance(live_t, dict):
            status.bind_pr(live_t, repo, pr, branch=branch, head=sha, state="OPEN", verified=True)
    if pr_recovery.review_required(repo, pr, tid, sha):
        return "the repaired head needs an independent quality review before landing", ""
    win_why = winverify.merge_gate_reason(tid, repo, pr, sha, info)
    if win_why:
        return win_why, ""
    mode = mergequeue.mode_for(repo, pr_info=info, base_branch=target, default_branch=default)
    return landing_gate(repo, pr, sha, cwd, target, rules, info, mode, pr_info, tid=tid)


def landing_gate(repo, pr, sha, cwd, default, rules, info, mode, pr_info, tid=""):
    """Shared attribution, protection, base freshness and CI gates after the caller verifies authority."""
    if why := attribution_refusal(repo, pr, sha, cwd, default, pr_info, tid):
        return why, ""
    # GitHub's protected flag covers classic protection and applicable rulesets.
    protected, failed = _read_protection(repo, default, cwd)
    if protected is None and (mode == "direct" or not rules):
        # Unknown is neither protected nor unprotected: nothing merges, and the board looks again by itself.
        if pr_info is not None:
            pr_info["mergeTemporary"] = True
        return f"the board could not verify branch protection: {failed}; it looks again by itself", ""
    ordinary = protected is False
    state, base = policy.pr_check(str(pr), repo, cwd, sha, pr_data=info if isinstance(info, dict) else None)
    if not rules and (not ordinary or mode == "trunk-direct"):
        _handoff(pr_info, "no admin-merge rule")
        return f"{repo} has no admin-merge rule and ordinary landing eligibility was not verified", ""
    if pr_info is not None:
        pr_info.update(info, ordinary=ordinary)
        # An active queue check can itself be pending. Only acknowledge it, never issue a new command.
        if state == "pending" and mergequeue.is_trunk_mode(mode) and mergequeue.trunk_running(info, sha):
            return "", mode
    if state == "pending":
        _handoff(pr_info, "checks pending or absent, wait for green")
    if state in policy.MERGE_REFUSED:
        return policy.MERGE_REFUSED[state].format(base=base or "main").replace("The board refuses this merge: ", ""), ""
    if state == "moved":
        return f"pull request #{pr} was closed or its head moved: ask again with the current head sha", ""
    if state != "green":
        return f"the board could not tell whether the checks of pull request #{pr} are green; ask again in a minute", ""
    return "", mode


def approved(t, repo, pr, sha):
    """Match the actual independent quality snapshot, including multi-PR reviews."""
    seen = (t.get("reviewOk") or {}).get("quality") or {}
    return (seen.get("verdict") == "approve" and not t.get("waitingReview") and not t.get("reviewPending")
            and not t.get("reviewFix")
            and any(src.get("kind") == "pr" and str(src.get("repo")).lower() == repo.lower()
                    and str(src.get("pr")) == str(pr) and src.get("head") == sha for src in seen.get("src", [])))


def request(tid: str, repo: str, pr: int, sha: str, *, _info_out: dict[str, Any] | None = None) -> dict[str, Any]:
    """Check one request and land or enqueue its verified head."""
    sha = sha.lower()
    info: dict[str, Any] = {}
    with policy.gh_memo(timeout_s=30.0):
        why, mode = refusal(tid, repo, pr, sha, pr_info=info)
        if _info_out is not None:
            _info_out.update(info)
        if why:
            return {"ok": False, "reason": why, "commit": ""}
        with store.lock:
            current = store.state["threads"].get(tid) or {}
            if not approved(current, repo, pr, sha):
                pending = current.get("reviewPending") or {}
                if pending:
                    items = ", ".join(f"{r}.{n}" for r, numbers in pending.items() for n in numbers)
                    return {"ok": False, "reason": f"answer each finding with RESOLUTION <id>: fixed <sha> or unfixed <why> ({items})", "commit": ""}
                return {"ok": False, "reason": "an independent approval is required on this head", "commit": "", "review": True}
            cwd = str(current.get("cwd") or "")
        return land_verified(tid, repo, pr, sha, cwd, mode, info)


def land_verified(tid, repo, pr, sha, cwd, mode, info):
    with policy.gh_memo(timeout_s=30.0):
        res = mergequeue.land(repo, pr, sha, cwd, run=RUN, view=VIEW, mode=mode, pr_info=info)
    if res["ok"]:
        store.log_decision({"thread": tid or "BOARD", "decision": "cloud-merge-queued" if res["queued"] else "cloud-merge",
                            "queue": res["queue"], "source": "rule", "repo": repo, "pr": pr,
                            "head": sha, "commit": res["commit"]})
        if not res["queued"]:
            from . import measurements
            with store.lock:
                ep = str((store.state["threads"].get(tid) or {}).get("episodeId") or tid or "")
            measurements.emit_merge_and_allocations(
                repo, int(pr), thread=str(tid or ""), episode_id=ep, commit=str(res.get("commit") or ""), source="GitHub")
        if tid and tid != "ORCH":
            with store.lock:
                live_t = store.state["threads"].get(tid)
                if isinstance(live_t, dict):
                    status.bind_pr(
                        live_t, repo, pr,
                        branch=str(info.get("headRefName") or ""),
                        head=sha,
                        state="OPEN" if res["queued"] else "MERGED",
                        merge_commit=str(res.get("commit") or ""),
                        verified=True,
                    )
        if res["queued"] and mergequeue.is_trunk_mode(res["queue"]):
            from . import trunk_webhooks
            trunk_webhooks.record_queued(
                repo, pr,
                head_sha=sha,
                branch=str(info.get("headRefName") or ""),
                tid=tid,
                source="cloudmerge",
                park=False,
                log=False,
            )
    if res["queue"] == "direct":
        return {key: res[key] for key in ("ok", "reason", "commit")}
    return res


def watch_text(repo: str, commit: str, branch: str = "main") -> str:
    """How the thread follows the push run of the target branch that holds its merge, with REST only."""
    target = branch.strip() or "main"
    return (f"Watch {target}'s run for it in the foreground, through REST: "
            f"`gh api \"repos/{repo}/actions/runs?branch={quote(target, safe='')}&event=push&per_page=20\" --jq "
            f"'.workflow_runs[] | select(.head_sha==\"{commit}\") | [.id,.status,.conclusion]'` "
            "(not there yet: look again in a minute), then repeat `gh api repos/" + repo + "/actions/runs/<id> --jq "
            "'[.status,.conclusion]'` every 30 seconds in one Bash call of up to 10 minutes until it is completed. "
            f"If that run was cancelled because a newer merge superseded it, watch the next run of {target} whose head_sha "
            "contains your merge commit. Report green, or red with the failing job and its first error lines; a red "
            f"{target} after your merge is the first thing to fix.")


def reply_text(repo: str, pr: int, sha: str, res: dict[str, Any], branch: str = "main") -> str:
    target = branch.strip() or "main"
    if res["ok"]:
        if res.get("queued"):
            queue = "Trunk" if mergequeue.is_trunk_mode(res["queue"]) else "GitHub"
            verb = "is already" if res.get("already") else "was"
            return (f"Pull request #{pr} of {repo} (head {sha[:10]}) {verb} enqueued in the {queue} Merge Queue. "
                    f"Watch for the PR to merge, then verify that {target}'s run stays green.")
        c = res["commit"]
        return (f"The board merged pull request #{pr} of {repo} (head {sha[:10]}) from the PC"
                + (f"; the merge commit is {c}. " + watch_text(repo, c, target) if c else
                   ". Its merge commit was not readable yet: get it with `gh pr view " + str(pr) + " -R " + repo +
                   f" --json mergeCommit`. Then watch {target}'s run as above through REST (gh api repos/" + repo +
                   f"/actions/runs?branch={quote(target, safe='')})."))
    return (f"The board did not merge pull request #{pr} of {repo}: {res['reason']} "
            "Fix that, then end your reply with a new MERGE REQUEST line (the head's current sha). "
            "Do not merge it any other way.")


def handle(tid: str, msg: dict[str, Any]) -> bool:
    """Called with a finished cloud run: starts the work for each merge request its answer holds (once per message).
    True when there was one."""
    reqs = parse(str(msg.get("answer") or "")) if msg.get("state") == "answered" else []
    if msg.get("repairPr"):
        from . import pr_recovery
        pr_recovery.judgement(tid, msg)
        return False
    if msg.get("state") == "answered" and not msg.get("ownershipChecked"):
        refs = list(dict.fromkeys((m.group(1), int(m.group(2))) for m in PR_REFERENCE.finditer(str(msg.get("answer") or ""))))
        if refs:
            msg["ownershipChecked"] = True
            threading.Thread(target=_attribute_references, args=(tid, refs[:MAX_REQUESTS]), daemon=True).start()
    if not reqs or msg.get("mergeAsked"):
        return False
    msg["mergeAsked"] = True
    threading.Thread(target=_work, args=(tid, reqs, msg), daemon=True).start()
    return True


def _work(tid: str, reqs: list[tuple[str, int, str]], msg: dict[str, Any] | None = None) -> None:
    from . import limits
    from . import threads                       # (threads imports runs, which imports this module)
    parts = []
    exhausted = []
    reserved = []
    for repo, pr, sha in reqs:
        info_out: dict[str, Any] = {}
        try:
            res = request(tid, repo, pr, sha, _info_out=info_out)
        except Exception as e:                  # a failed look is an answer too: the thread must hear something
            res = {"ok": False, "reason": f"the board hit an error ({type(e).__name__}); ask again", "commit": ""}
        if res.get("review"):
            from . import pr_sweep, reviewgate
            with store.lock:
                current = store.state["threads"].get(tid) or {}
                if current.get("waitingReview"):
                    continue
                can_start = (not reviewgate.empty_exhausted(current, "quality", sha)
                             and reviewgate.starts(current) < reviewgate.MAX_REVIEWS)
            if can_start:
                if not pr_sweep._queue_review(tid, repo.lower(), pr, sha, "quality"):
                    continue
                _handoff(info_out, "saved review does not provide independent approval for this thread")
            else:
                _handoff(info_out, "independent approval required, review limit reached")
        if not res["ok"] and info_out.get("mergeTemporary"):
            _look_again(tid, repo, pr, sha, res["reason"])
            continue
        duplicate = False
        if not res["ok"]:
            notice_key = [repo.lower(), pr, sha.lower(), res["reason"]]
            with store.lock:
                t = store.state["threads"].get(tid)
                if t is None:
                    continue
                notices = t.setdefault("mergeRefusals", [])
                duplicate = notice_key in notices
                if not duplicate:
                    notices.append(notice_key)
            if notice := info_out.get("mergeHandoff"):
                if duplicate:
                    continue
                events.record_event(tid, "handoff", f"{repo}#{pr} at {sha} refused: {notice}", "soon")
                continue
            if not duplicate:
                reserved.append(notice_key)
        # Each new request still passes every live gate. An unchanged refusal
        # on the same head cannot send the agent around indefinitely.
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t:
                return
            key = f"merge:{repo.lower()}#{pr}"
            if res.get("ok"):
                retries.reset(t, key)
                retries.reset(t, f"merge-look:{repo.lower()}#{pr}")
                t.get("retry", {}).get("mergeRefusals", {}).pop(key, None)
            elif tid != "ORCH":
                r = retries.state(t)
                refused = r.setdefault("mergeRefusals", {})
                signature = [sha, str(res.get("reason", ""))[:300]]
                n = retries.count(t, key) if refused.get(key) == signature else 0
                if not n:
                    retries.reset(t, key)
                if key not in refused and len(refused) >= 12:
                    oldest = next(iter(refused))
                    refused.pop(oldest)
                    retries.reset(t, oldest)
                refused[key] = signature
                if n >= len(limits.RETRY_SECS_RUN):
                    exhausted.append((key, f"{repo}#{pr} at {sha}"))
                    continue
                retries.record(t, key, "merge-refused", n + 1, store.now())
        branch = str(info_out.get("baseRefName") or "main")
        if not duplicate:
            parts.append(reply_text(repo, pr, sha, res, branch=branch))
    if exhausted:
        with store.lock:
            latest = next((m for m in reversed(store.state["messages"])
                           if m["thread"] == tid and m.get("state") != "deleted"), None)
            if msg is not None and latest is msg and t.get("status") != "done" and not t.get("hold"):
                key = exhausted[0][0]
                retries.exhaust(tid, t, msg, key, "merge-refused", retries.count(t, key) + 1,
                                "Repeated merge refusal for " + ", ".join(ref for _, ref in exhausted),
                                "merge retries exhausted")
        limits.flush_rest_events()
        store.save_and_push()
    if parts and not threads.enqueue(tid, "\n\n".join(parts), auto=True, by_orch=True):
        # A hold can block admission. Let a later request deliver the missing feedback.
        with store.lock:
            notices = (store.state["threads"].get(tid) or {}).get("mergeRefusals", [])
            for notice_key in reserved:
                if notice_key in notices:
                    notices.remove(notice_key)


def _look_again(tid: str, repo: str, pr: int, sha: str, reason: str) -> None:
    """A temporary refusal goes to no agent: the board asks again itself after the usual waits, then hands off once."""
    from . import limits
    scope, ref = f"merge-look:{repo.lower()}#{pr}", (repo.lower(), pr, sha.lower())
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is None:
            return
        seen = retries.state(t).setdefault("mergeLook", {})
        if seen.get(scope) != sha.lower():
            retries.reset(t, scope)
            seen[scope] = sha.lower()
        n = retries.count(t, scope)
        if ref in _LOOKING:
            return
        if n < len(limits.RETRY_SECS_RUN):
            wait = limits.RETRY_SECS_RUN[n]
            retries.record(t, scope, "merge-lookup-failed", n + 1, store.now())
            _LOOKING.add(ref)
        else:
            wait = -1
            notices = t.setdefault("mergeRefusals", [])
            notice_key = [repo.lower(), pr, sha.lower(), reason]
            if notice_key in notices:
                return
            notices.append(notice_key)
    if wait < 0:
        events.record_event(tid, "handoff", f"{repo}#{pr} {reason}", "soon")
        return

    def again() -> None:
        _LOOKING.discard(ref)
        _work(tid, [(repo, pr, sha)])
    timer = threading.Timer(wait, again)
    timer.daemon = True
    timer.start()


def _attribute_references(tid: str, refs: list[tuple[str, int]]) -> None:
    """Record explicit PR links in a cloud reply without requesting a landing operation."""
    from . import cloud
    with store.lock:
        thread = dict(store.state["threads"].get(tid) or {})
    if not thread.get("cloud"):
        return
    cwd = str(thread.get("cwd") or "")
    for repo, pr in refs:
        try:
            if policy.repo_identity(cwd) != repo.lower():
                continue
            info = VIEW(["pr", "view", str(pr), "-R", repo, "--json",
                         "state,headRefName,headRefOid,isCrossRepository,baseRefName,createdAt,author,commits,mergeCommit,mergedAt,url"], cwd)
            meta = VIEW(["api", f"repos/{repo}"], cwd)
            pr_state = str(info.get("state") or "").upper() if isinstance(info, dict) else ""
            default = str(meta.get("default_branch") or "") if isinstance(meta, dict) else ""
            target = mergequeue.target_branch_for(repo, default_branch=default, cwd=cwd) if default else ""
            if (isinstance(info, dict) and isinstance(meta, dict)
                    and pr_state in ("OPEN", "MERGED") and target
                    and info.get("baseRefName") == target and info.get("headRefName") not in (default, target)):
                from . import pr_recovery
                branch = str(info.get("headRefName") or "")
                head = str(info.get("headRefOid") or "")
                mc = info.get("mergeCommit")
                merge_commit = str(mc.get("oid") or "").strip().lower() if isinstance(mc, dict) else ""
                merged_at = str(info.get("mergedAt") or "").strip()
                pr_url = str(info.get("url") or "").strip()
                if cloud.provider(thread) in ("codex", "antigravity"):
                    owned = _native_owner(tid, thread, repo, pr, info, target)
                else:
                    owned = (info.get("isCrossRepository") is False and not PROTECTED.match(branch)
                             and branch in ownbranches.of(tid) and not ownbranches.claimed_elsewhere(tid, branch))
                if owned:
                    with store.lock:
                        live_t = store.state["threads"].get(tid)
                        if isinstance(live_t, dict):
                            status.bind_pr(
                                live_t, repo, pr,
                                branch=branch, head=head, state=pr_state,
                                merge_commit=merge_commit, merged_at=merged_at, url=pr_url, verified=True,
                            )
                    if pr_state == "OPEN":
                        pr_recovery.track(repo, pr, tid, branch, str(info.get("baseRefName") or target))
                    elif pr_state == "MERGED":
                        from . import decisions
                        decisions.mark_complete_if_ready(
                            tid,
                            reason=f"PR {repo}#{pr} merged",
                            source="cloudmerge",
                            pr_merged=True,
                            pr_ref=f"{repo}#{pr}",
                            pr_verified=True,
                        )
                elif info.get("isCrossRepository") is False:
                    with store.lock:
                        live_t = store.state["threads"].get(tid)
                        if isinstance(live_t, dict):
                            status.bind_pr(
                                live_t, repo, pr,
                                head=head, state=pr_state,
                                merge_commit=merge_commit, merged_at=merged_at, url=pr_url, verified=False,
                            )
                    if pr_state == "MERGED":
                        from . import decisions
                        decisions.mark_complete_if_ready(
                            tid,
                            reason=f"PR {repo}#{pr} merged",
                            source="cloudmerge",
                            pr_merged=True,
                            pr_ref=f"{repo}#{pr}",
                            pr_verified=False,
                        )
        except Exception as exc:
            store.log_decision({"thread": tid, "decision": "cloud-branch-attribution-refused", "source": "rule",
                                "repo": repo, "pr": pr, "reason": type(exc).__name__})
