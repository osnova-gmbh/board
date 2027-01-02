"""Cooperative GitHub repair leases. See docs/design/multi-board-claims.md."""
import logging
import re
import threading
import time
import uuid
from itertools import count
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import lru_cache

from . import ghcalls, production, store
from .core import config

TTL = 3600
MARK = "<!-- board-repair-v1 "
LOG = logging.getLogger(__name__)


def api(args):
    return ghcalls.json_call("repair-claims", ["api", *args], timeout=15)


TRACKER = "<!-- board-repair-tracker-v1 -->"


def _pages(path):
    for page in count(1):
        rows = api([f"{path}&per_page=100&page={page}"])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("claim list unavailable")
        yield from rows
        if len(rows) < 100:
            return


def _find_tracker(repo):
    # Avoid eventually indexed search. Closed issues remain canonical too.
    path = f"repos/{repo}/issues?state=all&sort=created&direction=asc"
    return min((int(row["number"]) for row in _pages(path)
                if "pull_request" not in row and str(row.get("body") or "").startswith(TRACKER)), default=0)


@lru_cache(maxsize=256)
def _tracker(repo):
    number = _find_tracker(repo)
    if not number:
        body = TRACKER + "\nBoard repair leases for main and nightly CI. Keep this issue available for coordination."
        result = api([f"repos/{repo}/issues", "-f", "title=Board repair leases", "-f", f"body={body}"])
        if not isinstance(result, dict) or not result.get("number"):
            raise ValueError("tracker creation denied")
        # A concurrent creator may have obtained an earlier issue number.
        number = _find_tracker(repo)
        if not number or number > int(result["number"]):
            raise ValueError("tracker creation unconfirmed")
    return number


@dataclass
class Lease:
    repo: str
    scope: str
    sha: str
    token: str
    name: str
    until: int
    ident: int = 0
    issue: int = 0

    @property
    def path(self):
        return f"repos/{self.repo}/issues/{self.issue or int(self.scope)}/comments"

    @property
    def marker(self):
        return MARK + (self.scope + " " if self.issue else "")

    def winner(self):
        # Explicit ID ordering also breaks ties between comments created in the same second.
        live = []
        for row in _pages(self.path + "?sort=created&direction=asc"):
            body = str(row.get("body") or "")
            if not body.startswith(self.marker):
                continue
            token, _, description = body[len(self.marker):].partition(" -->\n")
            match = re.fullmatch(r"Board [\w.-]+ until (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)", description)
            if match and re.fullmatch("[a-f0-9]{32}", token):
                now = time.time()
                if now < store.ts(match[1]) <= now + TTL + 60:
                    live.append((int(row["id"]), token))
        return min(live, default=(0, ""))

    def publish(self, until):
        description = f"Board {self.name} " + (time.strftime("until %Y-%m-%dT%H:%M:%SZ", time.gmtime(until)) if until else "released")
        args = (["-X", "PATCH", f"repos/{self.repo}/issues/comments/{self.ident}"] if self.ident else [self.path])
        args += ["-f", f"body={self.marker}{self.token} -->\n{description}"]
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
    name = config.board_name()
    lease = Lease(repo.lower(), str(scope), sha, uuid.uuid4().hex, name, 0)
    admitted = None
    try:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not (
            (not sha and lease.scope.isdecimal()) or
            (re.fullmatch("[0-9a-f]{40,64}", sha) and re.fullmatch(r"main|nightly-\d+-[\w-]+", lease.scope))
        ):
            raise ValueError("invalid claim target")
        if production.skip(lease.repo, "repair lease"):
            raise ValueError("production repository")      # no tracker issue, no lease comment there
        if sha:
            lease.issue = _tracker(lease.repo)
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
        if lease.sha and not lease.issue:
            # Legacy status receipts expire in place. Never PATCH a status ID as a comment.
            lease.until = 0
        if not done and lease.until > now + TTL / 2:
            continue
        try:
            if done and lease.until:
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
