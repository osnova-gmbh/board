"""Cooperative GitHub repair leases. See docs/design/multi-board-claims.md."""
import logging
import re
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from . import config, ghcalls, store

TTL = 3600
MARK = "<!-- board-repair-v1 "
LOG = logging.getLogger(__name__)


def api(args):
    return ghcalls.json_call("repair-claims", ["api", *args], timeout=15)


@dataclass
class Lease:
    repo: str
    scope: str
    sha: str
    token: str
    name: str
    until: int
    ident: int = 0

    @property
    def path(self):
        if self.sha:
            return f"repos/{self.repo}/commits/{self.sha}/statuses"
        return f"repos/{self.repo}/issues/{self.scope}/comments"

    def winner(self):
        # Status pages run newest first. Collapse renewals without changing priority.
        records: dict[str, tuple[int, int, int]] = {}
        page = 1
        while True:
            rows = api([f"{self.path}?per_page=100&page={page}"])
            if not isinstance(rows, list):
                raise ValueError("claim list unavailable")
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("invalid GitHub record")
                ident = int(row["id"])
                if self.sha:
                    prefix = f"board-repair/{self.scope}/"
                    context = row.get("context") or ""
                    if not isinstance(context, str) or not context.startswith(prefix):
                        continue
                    token = context[len(prefix):]
                    description = row.get("description") or ""
                else:
                    body = row.get("body") or ""
                    if not isinstance(body, str) or not body.startswith(MARK):
                        continue
                    token, _, description = body[len(MARK):].partition(" -->\n")
                match = re.fullmatch(r"Board [\w.-]+ until (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)", description)
                if not re.fullmatch("[a-f0-9]{32}", token):
                    continue
                try:
                    until = int(store.ts(match[1])) if match else 0
                except (ValueError, OverflowError):
                    continue
                if not self.sha and token in records:
                    continue  # PR comments are ordered oldest first. A copy cannot retire the original.
                first, last, expiry = records.get(token, (ident, 0, 0))
                records[token] = min(first, ident), max(last, ident), until if ident > last else expiry
            if len(rows) < 100:
                break
            page += 1
        now = time.time()
        return min(((first, token) for token, (first, _, expiry) in records.items()
                    if now < expiry <= now + TTL + 60), default=(0, ""))

    def publish(self, until):
        description = f"Board {self.name} " + (time.strftime("until %Y-%m-%dT%H:%M:%SZ", time.gmtime(until)) if until else "released")
        if self.sha:
            args = [f"repos/{self.repo}/statuses/{self.sha}", "-f", "state=success",
                    "-f", f"context=board-repair/{self.scope}/{self.token}", "-f", f"description={description}"]
        else:
            args = (["-X", "PATCH", f"repos/{self.repo}/issues/comments/{self.ident}"] if self.ident else [self.path])
            args += ["-f", f"body={MARK}{self.token} -->\n{description}"]
        result = api(args)
        if not isinstance(result, dict) or not result.get("id"):
            raise ValueError("claim write denied or unavailable")
        self.ident = self.ident or int(result["id"])
        self.until = until

    def bind(self, tid):
        """Under store.lock in the thread admission callback."""
        thread = store.state["threads"][tid]
        receipts = thread.setdefault("repairClaims", {})
        if not receipts:
            thread["title"] = f"[{self.name}] " + thread.get("title", "")
        receipts[self.token] = asdict(self)


@contextmanager
def claim(repo, scope, tid="", sha=""):
    """Yield a verified lease or None. Unbound candidates are retired on exit."""
    name = re.sub(r"[^\w.-]", "-", str(config.setting("board_name", "") or socket.gethostname()))[:48]
    lease = Lease(repo.lower(), str(scope), sha, uuid.uuid4().hex, name, 0)
    admitted = None
    try:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not (
            (not sha and lease.scope.isdecimal()) or
            (re.fullmatch("[0-9a-f]{40}", sha) and re.fullmatch(r"main|nightly-\d+-[\w-]+", lease.scope))
        ):
            raise ValueError("invalid claim target")
        first, token = lease.winner()
        if token:
            with store.lock:
                saved = (store.state["threads"].get(tid) or {}).get("repairClaims", {}).get(token)
                if saved and saved["ident"] == first and saved["until"] > time.time():
                    admitted = Lease(**saved)
        else:
            lease.publish(int(time.time()) + TTL)
            if lease.winner() == (lease.ident, lease.token):
                admitted = lease
    except (ValueError, KeyError, TypeError, OSError) as exc:
        LOG.warning("Deferring repair of %s %s: %s", repo, scope, exc)
    try:
        yield admitted
    finally:
        if lease.ident:
            with store.lock:
                bound = any(lease.token in t.get("repairClaims", {}) for t in store.state["threads"].values())
            if not bound:
                try:
                    lease.publish(0)
                except (ValueError, OSError):
                    LOG.warning("Unbound claim will expire for %s %s", repo, scope)


def maintain():
    with store.lock:
        work = [(tid, Lease(**receipt), t.get("status") == "done" or t.get("complete"))
                for tid, t in store.state["threads"].items() for receipt in t.get("repairClaims", {}).values()]
    changed = False
    for tid, lease, done in work:
        now = time.time()
        if not done and lease.until > now + TTL / 2:
            continue
        try:
            if done:
                lease.publish(0)
            elif lease.until > now + 30 and lease.winner() == (lease.ident, lease.token) and lease.until > time.time() + 15:
                lease.publish(int(time.time()) + TTL)
            else:
                lease.until = 0
        except (ValueError, KeyError, TypeError, OSError):
            LOG.warning("Cannot maintain repair lease for %s", tid)
            if lease.until > time.time():
                continue
            lease.until = 0
        with store.lock:
            thread = store.state["threads"].get(tid) or {}
            receipts = thread.get("repairClaims", {})
            if lease.token not in receipts:
                continue
            if lease.until:
                receipts[lease.token] = asdict(lease)
            else:
                del receipts[lease.token]
                if not receipts:
                    thread["title"] = thread.get("title", "").removeprefix(f"[{lease.name}] ")
            changed = True
    if changed:
        store.save_and_push()


_next = 0.0
_busy = threading.Lock()


def tick():
    global _next
    if time.monotonic() < _next or not _busy.acquire(False):
        return
    _next = time.monotonic() + 30

    def worker():
        try:
            maintain()
        finally:
            _busy.release()

    threading.Thread(target=worker, daemon=True).start()
