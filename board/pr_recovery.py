"""Reconcile verified PR owners. Webhooks only accelerate a fresh GitHub read."""
import hashlib
import hmac
import json
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

from . import config, events, ghcalls, ownbranches, policy, reviewgate, store, threads

BATCH = 16
LIMIT = 3
_lock = threading.Lock()
_next = 0.0


@contextmanager
def database():
    config.DATA.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(config.DATA / "pr-recovery.sqlite3")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS prs(
            repo TEXT, pr INTEGER, tid TEXT, branch TEXT, base TEXT, due REAL,
            attempts INTEGER DEFAULT 0, retry REAL DEFAULT 0, ejected TEXT DEFAULT '',
            reviewed TEXT DEFAULT '', escalated INTEGER DEFAULT 0, PRIMARY KEY(repo,pr))""")
        db.execute("CREATE INDEX IF NOT EXISTS schedule ON prs(due)")
        yield db


def track(repo, pr, tid, branch, base):
    if not branch or not base or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return
    with database() as db:
        db.execute("INSERT OR IGNORE INTO prs(repo,pr,tid,branch,base,due) VALUES(?,?,?,?,?,0)",
                   (repo.lower(), pr, tid, branch, base))


def review_required(repo, pr, tid, head):
    with database() as db:
        row = db.execute("SELECT attempts FROM prs WHERE repo=? AND pr=? AND tid=?", (repo.lower(), pr, tid)).fetchone()
    if not row or not row["attempts"]:
        return False
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        seen = (t.get("reviewOk") or {}).get("quality") or {}
        return not any(s.get("kind") == "pr" and str(s.get("pr")) == str(pr) and s.get("head") == head
                       and str(s.get("repo")).lower() == repo.lower() for s in seen.get("src", []))


def ejection(repo, pr, tid, head):
    if not head:
        return False
    with database() as db:
        return bool(db.execute("UPDATE prs SET due=0,ejected=? WHERE repo=? AND pr=? AND tid=?",
                               (head, repo.lower(), pr, tid)).rowcount)


def webhook(raw, headers):
    secret = config.setting("github_webhook_secret", "")
    if not isinstance(secret, str) or not secret or not hmac.compare_digest(
            ("sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()).encode(),
            str(headers.get("X-Hub-Signature-256", "")).encode()):
        return 403, {"ok": False}
    try:
        payload = json.loads(raw)
        repo = payload["repository"]["full_name"].lower()
        number = (payload.get("pull_request") or {}).get("number")
        with database() as db:
            if type(number) is int:
                db.execute("UPDATE prs SET due=0 WHERE repo=? AND pr=?", (repo, number))
            else:
                # A base push or a repository-wide check may affect many branches.
                db.execute("UPDATE prs SET due=min(due,?) WHERE repo=? AND due>?", (time.time(), repo, time.time()))
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"ok": False}
    return 202, {"ok": True}


def due(now):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT * FROM prs WHERE due<=? ORDER BY due,rowid LIMIT ?", (now, BATCH)).fetchall()
        db.executemany("UPDATE prs SET due=? WHERE repo=? AND pr=?", [(now+600, r["repo"], r["pr"]) for r in rows])
        return rows


def reconcile(row, now):
    repo, pr, tid = row["repo"], row["pr"], row["tid"]
    key = (repo, pr)
    with store.lock:
        t = dict(store.state["threads"].get(tid) or {})
    if not t or t.get("status") == "done" or t.get("hold") or t.get("held") or t.get("run") == "running":
        return
    info = ghcalls.json_call("pr_recovery", ["pr", "view", str(pr), "-R", repo, "--json",
        "state,headRefOid,headRefName,baseRefName,isCrossRepository,isDraft,mergeable,statusCheckRollup"], timeout=12)
    if not isinstance(info, dict):
        return
    if info.get("state") in ("CLOSED", "MERGED"):
        with database() as db:
            db.execute("DELETE FROM prs WHERE repo=? AND pr=?", key)
        return
    head = str(info.get("headRefOid") or "")
    if (info.get("state") != "OPEN" or info.get("isCrossRepository") is not False or info.get("isDraft")
            or info.get("headRefName") != row["branch"] or info.get("baseRefName") != row["base"]
            or not re.fullmatch("[0-9a-f]{40}", head)):
        return
    ci = reviewgate.ci_of(policy.latest_checks(info.get("statusCheckRollup")))
    reason = ("merge conflict" if info.get("mergeable") == "CONFLICTING" else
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
        return (current.get("status") != "done" and current.get("run") != "running" and tid not in store.procs
                and not any(current.get(k) for k in ("waitingReview", "waitingProbe", "waitFor", "held", "slotWait", "parked"))
                and not any(m["thread"] == tid and m.get("state") in ("queued", "running") for m in store.state["messages"]))

    if not reason:
        msg = threads.enqueue(tid, f"Independently review repaired PR {ref}.", auto=True, review="quality",
                              recoveryHead=head, recoveryPr=pr, recoveryRepo=repo, eligible=eligible)
        if msg and msg.get("recoveryHead") == head and msg.get("reviewThread"):
            with database() as db:
                db.execute("UPDATE prs SET reviewed=? WHERE repo=? AND pr=?", (head, *key))
        return
    if row["attempts"] >= LIMIT:
        with database() as db:
            db.execute("UPDATE prs SET escalated=1 WHERE repo=? AND pr=?", key)
        events.record_event(tid, "pr-recovery", f"{ref} still has {reason} after {LIMIT} repairs", "now")
        store.save_and_push()
        return
    attempt = row["attempts"] + 1
    text = (f"Repair {ref} ({reason}, attempt {attempt}/{LIMIT}). Confirm ownership, open state and exact head first. "
            "Stop if stale. Inspect failed checks, update from the base, rebase only if safe, preserve concurrent edits, "
            "run regression tests, push safely and verify CI. Never bypass checks or merge. Report the PR URL and new SHA. "
            "If resolving a semantic conflict requires judgement, end with PR RECOVERY: judgement.")
    msg = threads.enqueue(tid, text, auto=True, by_orch=True, eligible=eligible, repairPr=pr, repairRepo=repo, repairAttempt=attempt)
    if msg and msg.get("repairAttempt") == attempt:
        with database() as db:
            db.execute("UPDATE prs SET attempts=?,retry=?,ejected='',reviewed='' WHERE repo=? AND pr=?",
                       (attempt, now + 600 * 2**(attempt-1), *key))


def judgement(tid, msg):
    if msg.get("repairPr") and re.search(r"(?im)^PR RECOVERY: judgement\s*$", msg.get("answer") or ""):
        with database() as db:
            changed = db.execute("UPDATE prs SET escalated=1 WHERE repo=? AND pr=? AND tid=? AND escalated=0",
                                 (msg["repairRepo"], msg["repairPr"], tid)).rowcount
        if changed:
            events.record_event(tid, "pr-recovery", "PR repair needs semantic judgement", "now")


def worker():
    try:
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
    if time.monotonic() >= _next and _lock.acquire(False):
        _next = time.monotonic() + 30
        threading.Thread(target=worker, daemon=True).start()
