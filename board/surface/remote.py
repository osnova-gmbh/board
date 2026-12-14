"""The remote listener: a second, optional HTTP server that serves only /remote/v1/* to drivers that sign their requests
(board/drivers.py, docs/design/remote-boards.md, migration step 2).

Off unless BOARD_REMOTE_PORT is set; it binds BOARD_REMOTE_BIND (default 127.0.0.1: the owner puts a carrier such as
Tailscale or a tunnel in front, or names an interface on purpose). It is never the page: no cookie counts here, no
X-Board-Relay, no other path. Every request needs a good X-Board-Driver signature (this board's name, a fresh, unused
nonce, the method, the path and the body in it), from a driver that is not revoked or expired.

What a driver is, here:
  owner    the user's words, marked as the user's relay is (message["relay"] = "remote:<driver>"): the same routes and the
           same refusals as the local relay. What only the page does (settings, standing approvals, accept as done,
           permission cards, drivers) is refused by the handlers it reaches, as for the relay.
  manager  the orchestrator's authority and never the user's: it is named "ORCH" to the handlers, so it gets what the
           orchestrator gets (from_orch, the orchestrator's go-ahead for what the orchestrator may give) and no more.
  customer the role exists in the table and is switched on later (step 7): refused here until then.
No role reaches production, deploy or a user-only step through a relayed call: the handlers decide those by who the
caller is, not by what the caller says.

A request from an agent run of this board (it can be looked up when it comes from this machine) that carries a driver
signature is refused and logged as the relay's is: the key alone makes nobody a driver."""
import io
import json
import os
import threading
import time
from collections import deque
from typing import Any
from urllib.parse import parse_qs, urlparse
from .. import config, drivers, payload, relay, store, textrules, threads, web

PREFIX = "/remote/v1/"
LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
BODY_MAX = web.AGENT_BODY_MAX
RATE = 120                                  # requests a minute per client address and per key
# route (after /remote/v1/) -> (the local path it reaches, the action the role table checks)
POSTS: dict[str, tuple[str, str]] = {
    "send": ("/api/send", "send"),
    "threads/new": ("/api/threads/new", "new-thread"),
    "threads/rename": ("/api/threads/rename", "orchestrate"),
    "threads/hold": ("/api/threads/hold", "orchestrate"),
    "threads/release": ("/api/threads/release", "orchestrate"),
    "threads/start-when": ("/api/threads/start-when", "orchestrate"),
    "threads/wait": ("/api/threads/wait", "orchestrate"),
    "threads/cloud": ("/api/threads/cloud", "orchestrate"),
    "threads/batch": ("/api/threads/batch", "orchestrate"),
    "threads/review-limit": ("/api/threads/review-limit", "orchestrate"),
    "threads/follow-ups": ("/api/threads/follow-ups", "orchestrate"),
}
# never remote, whoever signs: the orchestrator's own card and discard routes, repository rules, the permission bridge,
# stats, settings, everything else of the page (they are simply not in POSTS / GETS)
GETS = ("state", "messages", "history")
_hits: dict[str, deque[float]] = {}
_hits_lock = threading.Lock()


def too_many(key: str, now: float | None = None) -> bool:
    """RATE requests a minute per key (a client address or a key id); counts this one."""
    t = now if now is not None else time.time()
    with _hits_lock:
        q = _hits.setdefault(key, deque())
        while q and t - q[0] > 60:
            q.popleft()
        if len(q) >= RATE:
            return True
        q.append(t)
        if len(_hits) > 2000:
            for k in [k for k, v in _hits.items() if not v or t - v[-1] > 60]:
                _hits.pop(k, None)
    return False


class RH(web.H):
    """The handler of the remote listener. The same handlers as the local routes, reached by a signature only."""
    _principal: drivers.Principal | None = None
    _remote_agent: str | None = ""

    # no page, no cookie, no host or origin pages: the signature is the only credential
    def _signed_in(self) -> bool:
        return False

    def _host_ok(self) -> bool:
        return True

    def _origin_ok(self) -> bool:
        return True

    def _agent(self) -> str | None:
        return self._remote_agent

    def _log_refused(self, why: str, code: int) -> None:
        store.log_decision({"thread": "BOARD", "decision": "driver-refused", "source": "board", "status": code,
                            "message": textrules.short(f"{why} {self.path.split('?', 1)[0]}", 160)})

    def _deny(self, code: int, why: str):
        self._log_refused(why, code)
        return self._refuse(code, why)

    def _caller_is_agent_run(self) -> str | None:
        """None: not an agent run of this board (or not from this machine, where the signature is the identity);
        otherwise what to log. A caller from this machine is looked up as the relay's is, and where it can't be, the
        request is refused."""
        client = getattr(self, "client_address", None)
        if not isinstance(client, tuple) or str(client[0]) not in LOOPBACK:
            return None
        who = web.H._agent(self)
        if who is None:
            return "a caller the board can't look up"
        if who:
            self._agent_refused(who, "an agent run presented a driver signature at")
            return "a driver signature from an agent run of this board"
        return None

    def _authenticate(self, method: str, raw: bytes) -> bool:
        """Check the signature and the role. True: self._principal is set. False: the answer is sent."""
        client = getattr(self, "client_address", None)
        addr = str(client[0]) if isinstance(client, tuple) else "?"
        if too_many("ip:" + addr):
            self._deny(429, "too many requests")
            return False
        if self.headers.get(relay.HEADER):
            self._deny(403, "the user's local relay is not taken here")
            return False
        header = str(self.headers.get(drivers.HEADER) or "")
        if not header:
            self._deny(401, "a driver signature is needed")
            return False
        why = self._caller_is_agent_run()
        if why:
            self._refuse(403, why)
            return False
        p, why = drivers.verify(header, method, self.path, raw)
        if not p:
            self._deny(403, "the driver signature is refused: " + why)
            return False
        if too_many("kid:" + p.kid):
            self._deny(429, "too many requests")
            return False
        if p.role not in ("owner", "manager"):
            self._deny(403, f"the {p.role} role is not switched on on this board")
            return False
        self._principal = p
        return True

    def _begin(self, p: drivers.Principal) -> None:
        """What the handlers see: an owner is the user's relay (marked), a manager is the orchestrator. Never the page."""
        if p.role == "owner":
            self._via_driver, self._remote_agent = f"remote:{p.driver}", ""
        else:
            self._via_driver, self._remote_agent = "", "ORCH"

    def do_GET(self):
        url = urlparse(self.path)
        if not url.path.startswith(PREFIX) or url.path[len(PREFIX):] not in GETS:
            return self._deny(404, "no such route")
        if not self._authenticate("GET", b""):
            return None
        p = self._principal
        if p is None:
            return self._deny(403, "no driver")
        ok, why = drivers.allowed(p, "read")
        if not ok:
            return self._deny(403, why)
        route, pq = url.path[len(PREFIX):], parse_qs(url.query)
        store.log_decision({"thread": "BOARD", "decision": "driver-read", "message": route, **p.log()})
        if route == "state":
            with store.lock:
                store.clear_expired_snoozes()
                page = payload.page_state(store.state)
            return self._json(200, page)
        tid = (pq.get("thread") or [""])[0]
        with store.lock:
            t = store.state["threads"].get(tid)
            view = payload.thread_view(store.state, tid) if t else None
        if view is None or t is None:
            return self._json(404, {"error": "no such thread"})
        if route == "messages":
            return self._json(200, view)
        try:
            return self._json(200, {"thread": tid, "items": threads.history(t)})
        except Exception as e:
            return self._json(500, {"error": f"could not read the conversation: {type(e).__name__}"})

    def do_POST(self):
        url = urlparse(self.path)
        route = url.path[len(PREFIX):] if url.path.startswith(PREFIX) else ""
        if route not in POSTS or url.query:
            return self._deny(404, "no such route")
        try:
            size = max(0, int(self.headers.get("Content-Length", 0) or 0))
        except ValueError:
            return self._deny(400, "bad request")
        if size > BODY_MAX:
            return self._deny(413, "too large")
        raw = self.rfile.read(size) if size else b""
        if not self._authenticate("POST", raw):
            return None
        p = self._principal
        if p is None:
            return self._deny(403, "no driver")
        local, action = POSTS[route]
        try:
            body: Any = json.loads(raw or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad request"})
        if not isinstance(body, dict):
            return self._json(400, {"error": "bad request"})
        tid = str(body.get("thread") or "")
        ok, why = drivers.allowed(p, action, thread=tid, folder=str(body.get("cwd") or ""))
        if not ok:
            return self._deny(403, why)
        store.log_decision({"thread": tid[:20] or "BOARD", "decision": "driver-call", "message": route, **p.log()})
        self._begin(p)
        self.path, self.rfile = local, io.BytesIO(raw)
        try:
            return web.H.do_POST(self)
        finally:
            self._principal = None


def port() -> int:
    """BOARD_REMOTE_PORT as set (0: off). The board's own port is never taken."""
    try:
        got = int(os.environ.get("BOARD_REMOTE_PORT") or 0)
    except ValueError:
        return 0
    return got if 0 < got < 65536 and got != config.PORT else 0


def bind() -> str:
    """Where the remote listener binds: 127.0.0.1 unless the owner names an interface (BOARD_REMOTE_BIND)."""
    return str(os.environ.get("BOARD_REMOTE_BIND") or "127.0.0.1").strip() or "127.0.0.1"
