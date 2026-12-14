"""The HTTP side: the board page, the API routes (class H) and server-sent events. Only on 127.0.0.1."""
import hashlib
import collections
import hmac
import json
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from http import cookies as _cookies
from http.server import BaseHTTPRequestHandler
from typing import Any
from collections.abc import Callable
from . import pagefiles
from . import filelinks
from .. import adopt              # (apart: runs the board doesn't hold, T461)
from .. import agents, batches, cleanup, cloud, config, decisions, discard, followups, grants, holds, intake, orch, orders

from . import payload

from .. import peers, periods

from . import relay

from .. import permissions, policy, probes, quiet, reviewgate, rounds, runs, selfupdate, startwhen, status, steer, stats

from . import statsview

from .. import store, textrules, threads, tokenstats, usage, useronly, waits, bulk
from .. import actors
from .. import looking      # the thread the user is looking at (the orchestrator's own window)

ORIGINS = {f"http://127.0.0.1:{config.PORT}", f"http://localhost:{config.PORT}"}
HOSTS = {f"127.0.0.1:{config.PORT}", f"localhost:{config.PORT}"}   # any other Host header is a DNS-rebinding page: refused, also for reads
# No sign-in (4 Dec, the user's call): opening the board page hands the browser the session cookie. The cookie
# marks requests from the board page apart from agents' curl calls (which carry none), so agents' messages stay marked
# as theirs. An agent can't get it or use it: the operating system says which process asks (board/peers.py), and a
# process that descends from a running agent run gets no cookie, and a cookie it shows counts for nothing. Websites
# stay out: the Host check (DNS rebinding), the Origin check on every POST, and
# SameSite=Strict, so another site's request never carries the cookie.
# The user's own assistant session (a Claude desktop session, a terminal they started) has no cookie and is no board run:
# scripts/relay.py signs its requests with the board's relay key (board/relay.py), and the board takes them as the user's
# words only from a caller that no agent run started. docs/relay.md.
# The cookie carries the port in its name: browsers keep cookies per host, not per port, so two boards on this PC (a
# test board beside the real one) would otherwise overwrite each other's and sign each other's page out.
COOKIE = f"board_session_{config.PORT}"
COOKIE_MAX_AGE = 365 * 86400


# The only POST endpoints a caller without the session may use (ORCH's curl, helper scripts): sending a message (marked
# as an agent's, never the user's), making a thread (its first run starts at once), renaming one (the orchestrator's
# only: see /api/threads/rename), answering a thread's card where the policy lets the orchestrator (see
# /api/cards/answer), holding a thread and releasing it (the orchestrator's only: see /api/threads/hold), changing,
# starting or discarding a thread that waits to start (the orchestrator's only: see /api/threads/start-when), the
# orchestrator's repository rules (see /api/policy/repo-rules), and the permission bridge's question (accepted only
# from the run it names: see /api/perm/ask, and the command hook's look at what is approved: /api/perm/peek).
UNNAMED = "-"         # a message to a thread whose sender the board can't name (no agent run, or no lookup)
# The only reads open without the session: the stats' period numbers and baselines (board/periods.py). Counts and spend
# only, never what a thread or run said, so agents (the orchestrator, a thread comparing periods) can read them; and
# the board's own GitHub call counts and limits (board/ghcalls.py).
AGENT_READS = {"/api/stats/period", "/api/stats/compare", "/api/stats/baselines", "/api/github"}
# how the page says the user answered: a click on a button of the board, or words typed into the text box
VIA = ("click", "typed")
AGENT_PATHS = {"/api/send", "/api/threads/new", "/api/threads/rename", "/api/cards/answer", "/api/perm/ask", "/api/perm/peek",
               "/api/threads/hold", "/api/threads/release", "/api/policy/repo-rules", "/api/threads/start-when",
               "/api/threads/wait", "/api/threads/cloud", "/api/threads/batch", "/api/threads/review-limit",
               "/api/threads/discard", "/api/stats/baseline", "/api/threads/follow-ups"}
AGENT_ONLY = ("agents use /api/send, /api/threads/new, /api/threads/rename, /api/threads/follow-ups and /api/cards/answer (the orchestrator also "
              "/api/threads/hold, /api/threads/release, /api/threads/start-when, /api/threads/wait, /api/threads/batch, "
              "/api/threads/review-limit, /api/threads/discard, /api/stats/baseline, "
              "/api/policy/repo-rules and /api/threads/cloud); everything else on the "
              "board is the user's")
TITLE_MAX = 120
AGENT_PAGE = (f"<p>The board answers this program as an agent: {AGENT_ONLY}.</p><p>A browser that an agent run started "
              "(to open a link while the browser was closed) counts as that agent: a program could drive it. Close "
              "every window of this browser and open it again yourself.</p>")
AGENT_BODY_MAX = 1024 * 1024


def proof_ok(req: dict[str, Any], proof: str) -> bool:
    """The permission bridge (perm_mcp.py) keeps a secret per request and writes only its sha256 into the pending
    file; only the process that asked can fetch the answer."""
    want = str(req.get("proof_sha256") or "")
    got = hashlib.sha256(str(proof or "").encode()).hexdigest()
    return bool(want) and hmac.compare_digest(want, got)


VIEW_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}       # opened in their viewer: they can't run code
TEXT_EXT = {".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".log", ".csv", ".py", ".ts", ".tsx", ".js", ".mjs",
            ".cjs", ".go", ".sql", ".html", ".htm", ".css", ".xml", ".ini", ".cfg", ".svg", ".ps1", ".sh", ".bat", ".cmd",
            ".vbs", ".rs", ".java", ".cs", ".rb", ".php", ".env", ".conf", ".diff", ".patch"}


def open_command(pth: pathlib.Path) -> tuple[str, list[str]]:
    """How a file link opens. Never through its file association for anything that can hold code: on Windows .js and
    .vbs run in Windows Script Host, .py in Python, .html scripts in a browser. Text and code open in Notepad (which
    never runs them), images and PDFs in their viewer, everything else is only shown in Explorer. Elsewhere images and
    PDFs open with xdg-open (open on macOS); for anything else only the folder it lies in is opened (no editor there is
    known to never run a file), and on macOS it is only shown in Finder (open -R)."""
    ext = pth.suffix.lower()
    if sys.platform != "win32":
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        if pth.is_file() and ext in VIEW_EXT:
            return "viewer", [opener, str(pth)]
        how = "notepad" if pth.is_file() and (ext in TEXT_EXT or not ext) else "explorer"
        if sys.platform == "darwin":                 # a folder may be an app bundle, which open would start
            return how, ["open", "-R", str(pth)]
        return how, [opener, str(pth if pth.is_dir() else pth.parent)]
    if pth.is_file() and ext in VIEW_EXT:
        return "viewer", []
    if pth.is_file() and (ext in TEXT_EXT or not ext):
        return "notepad", ["notepad.exe", str(pth)]
    return "explorer", ["explorer", "/select,", str(pth)]


def needs_user(path: str, body: dict[str, Any]) -> bool:
    """An agent's POST that only the user may make, though its path is open to agents."""
    if path != "/api/send":
        return path not in AGENT_PATHS
    text = str(body.get("text") or "").strip()
    # a standing approval ("Allowed for this thread from now on: ...") lets the orchestrator decide more by itself;
    # so do thread settings ("Board settings: …") and making a work thread from a probe
    return bool(re.match(r"(?i)^\s*(allowed for this thread from now on|board settings|make a work thread for this):", text)) \
        or text in (startwhen.START_TEXT, startwhen.DISCARD_TEXT)


needs_token = needs_user          # the old name


STATIC = {"/static/board.js": ("board.js", "text/javascript; charset=utf-8"),
          "/static/board.css": ("board.css", "text/css; charset=utf-8"),
          "/static/detach.js": ("detach.js", "text/javascript; charset=utf-8"),     # the orchestrator's own window
          "/static/favicon.svg": ("favicon.svg", "image/svg+xml"),
          "/static/favicon.ico": ("favicon.ico", "image/x-icon"),
          "/favicon.ico": ("favicon.ico", "image/x-icon")}     # browsers also ask for this one by themselves
# the board page (static/index.html): the main window, and /panel, the same page as the orchestrator's own window
PAGES = ("/", "/index.html", "/panel")

SYNC_SEND = True        # what follows a send is done before its reply; the running board turns it off (app.main)
_start_locks: dict[str, threading.Lock] = {}
_start_locks_guard = threading.Lock()


def _later(fn: Callable[[], None]) -> None:
    """What a click leaves to do once its answer is out (ORCH stops asking about the thread): in a thread of its own."""
    def work() -> None:
        try:
            fn()
        except Exception as e:
            print("after a click:", type(e).__name__, e, flush=True)
    if SYNC_SEND:
        work()
    else:
        threading.Thread(target=work, daemon=True, name="after-click").start()


def _cid_of(body: dict[str, Any]) -> str:
    c = body.get("cid")
    return c if isinstance(c, str) and re.fullmatch(r"[A-Za-z0-9_-]{6,64}", c) else ""


def _after_send(tid: str, msg: dict[str, Any], answered_text: str | None, start: bool) -> None:
    """What a send leaves to do once its reply is out, in a thread of its own: ORCH stops asking about the thread
    (answered_text: the user's words), and the run starts (start). One at a time per thread: a second send that comes
    while the first run is being made ready finds it running, as it did when the start was part of the request, and its
    message waits in the queue."""
    def work() -> None:
        with _start_locks_guard:
            lock = _start_locks.setdefault(tid, threading.Lock())
        with lock:
            try:
                if answered_text is not None:
                    orch.user_answered(tid, answered_text)
                if start:
                    with store.lock:
                        busy = tid in store.procs and not msg.get("review") and msg.get("state") == "queued"
                    if not busy:
                        runs.start_run(tid, msg)
            except Exception as e:                       # a message left queued is picked up by runs.sweep_queue
                print("after a send:", type(e).__name__, e, flush=True)
                store.log_decision({"thread": tid, "decision": "send-start-failed", "source": "board",
                                    "message": textrules.short(f"{type(e).__name__}: {e}", 200)})
    if SYNC_SEND:
        work()
    else:
        threading.Thread(target=work, daemon=True, name=f"after-send-{tid}").start()


TRACED = {"/api/send": "send", "/api/threads/new": "thread-new", "/api/status": "status", "/api/continue": "continue"}   # the page's sends and button clicks that are traced
SEND_LOG: collections.deque[dict[str, Any]] = collections.deque(maxlen=300)   # the last sends' answers and what the pages reported


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _refuse(self, code, why):
        """Refused before the body was read. A small body (up to AGENT_BODY_MAX) is drained unread, in chunks and
        thrown away, so the caller gets this answer: on Windows, closing a connection with unread data resets it and
        the caller sees "connection reset" instead. A bigger one isn't waited for: the connection just closes."""
        self.close_connection = True
        try:
            size = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            size = -1
        if 0 < size <= AGENT_BODY_MAX:
            try:
                self.connection.settimeout(5)
                while size > 0:
                    chunk = self.rfile.read(min(size, 65536))
                    if not chunk:
                        break
                    size -= len(chunk)
            except (OSError, AttributeError):
                pass
        return self._json(code, {"error": why})

    def _json(self, code, obj):
        if self.path.split("?", 1)[0] in TRACED:
            self._trace_send(code, obj)          # first: whenever the sender saw an answer, the log has it
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _trace_send(self, code: int, obj: Any) -> None:
        """Every answer to a send, in the decisions log and in SEND_LOG (GET /api/send-log): accepted (with the message's
        id) or refused with the reason, and who asked. Before the answer goes out (a millisecond). A message lost
        on its way can be traced here: no line for its cid means the board never saw it."""
        try:
            ctx = getattr(self, "_send_ctx", None) or {}
            who = "page" if getattr(self, "_authed", False) else "relay" if getattr(self, "_relayed", "") else "caller"
            ok = 200 <= code < 300
            obj = obj if isinstance(obj, dict) else {}
            kind = TRACED.get(self.path.split("?", 1)[0], "send")
            entry = {"thread": ctx.get("thread") or str(obj.get("thread") or "") or "BOARD", "decision": f"{kind}-accepted" if ok else f"{kind}-refused",
                     "status": code, "who": who, "source": "board",
                     **({"cid": ctx["cid"]} if ctx.get("cid") else {}),
                     **({"id": obj["id"]} if obj.get("id") else {}),
                     **({"duplicate": True} if obj.get("duplicate") else {}),
                     **({"queued": True} if obj.get("queued") else {}),
                     **({} if ok else {"reason": textrules.short(str(obj.get("error") or ""), 200)}),
                     "message": textrules.short(" ".join(str(ctx.get("text") or "").split()), 80)}
            store.log_decision(dict(entry))
            SEND_LOG.append({**entry, "at": store.now()})
        except Exception as e:                           # tracing never breaks an answer
            print("send trace:", type(e).__name__, e, flush=True)

    def _signed_in(self) -> bool:
        """The request carries the board's session cookie: it comes from the user's signed-in browser."""
        try:
            jar = _cookies.SimpleCookie(self.headers.get("Cookie") or "")
        except _cookies.CookieError:
            return False
        got = jar[COOKIE].value if COOKIE in jar else ""
        return bool(got) and hmac.compare_digest(got.encode(), config.SESSION.encode())

    _token_ok = _signed_in          # the old name

    _via_driver = ""                # a remote owner driver's mark, set by board/remote.py before the handlers run (never here)

    def _host_ok(self) -> bool:
        return self.headers.get("Host") in HOSTS

    def _origin_ok(self) -> bool:
        return self.headers.get("Origin") in ORIGINS

    _authed = False                 # the page's session (set in do_POST)
    _relayed = ""                   # the user's assistant session relayed this request: who relays (board/relay.py)

    def _user(self) -> bool:
        """The request is the user's: from their page, or relayed by their own assistant session (board/relay.py).
        What only the page's click may do keeps asking _authed."""
        return bool(self._authed or self._relayed)

    def _flags(self) -> dict[str, Any]:
        """The marks a message or a new thread's first message carries from this caller: none for the page, the relay
        for the user's assistant session, "from_agent" for anyone else (never the user's words)."""
        if self._authed:
            return {}
        return {"relay": self._relayed} if self._relayed else {"from_agent": True}

    def _agent(self) -> str | None:
        """The thread whose agent run made this request (see board/peers.py); "" for anyone else (the browser, the
        user's own programs); None when the operating system can't say: then the board does what it did before. Asked
        also when no run is going: a process an agent started may outlive its run (its mark stays)."""
        with store.lock:
            roots = peers.run_roots(store.state, store.procs)
            ipid = intake.pid()
            if ipid:
                roots[ipid] = intake.LANE                # the orchestrator's intake run (board/intake.py)
        addr = getattr(getattr(self, "server", None), "server_address", None)
        client = getattr(self, "client_address", None)
        if not isinstance(addr, tuple) or not isinstance(client, tuple):
            return None                  # not a real connection (a request built by hand): nothing to look up
        self._looked_up = peers.SUPPORTED
        self._asker = (int(client[1]), int(addr[1]), roots)       # what a refusal's log says was found (_refusal_facts)
        who = peers.agent_of(int(client[1]), int(addr[1]), roots)
        if who == intake.LANE:                           # the intake run is the orchestrator, in its other lane
            self._lane = "intake"
            return "ORCH"
        return who

    def _actor(self) -> str:
        """Who made this request, as the board records it (board/actors.py): the user when it carries the page's session,
        otherwise the orchestrator: the routes that call this refuse every other caller before they get here. The
        orchestrator's two lanes (its main run and its intake run) are one actor; the lane is on the log line."""
        return actors.USER if self._user() else actors.ORCHESTRATOR

    def _batch(self, body: dict[str, Any]) -> None:
        """POST /api/threads/batch: the orchestrator (or the user) groups threads into a batch, a topic the page shows
        as one group. {"threads": [...], "topic": "..."} makes a new batch; with "batch": "<id>" the threads join that
        one (and "topic" renames it, "plan" sets its plan); {"action": "leave", "threads": [...]} takes them out."""
        if not self._may_orchestrate("group threads at"):
            return self._json(403, {"error": "only the orchestrator and the user group threads into batches"})
        tids = body.get("threads") or []
        if not (isinstance(tids, list) and all(isinstance(x, str) for x in tids)) or len(tids) > 50:
            return self._json(400, {"error": "threads is a list of thread ids"})
        topic = " ".join(str(body.get("topic") or "").split())
        if len(topic) > batches.TOPIC_MAX:
            return self._json(400, {"error": f"the topic is too long (at most {batches.TOPIC_MAX} characters)"})
        if len(str(body.get("plan") or "")) > batches.PLAN_MAX:
            return self._json(400, {"error": f"the plan is too long (at most {batches.PLAN_MAX} characters)"})
        action = str(body.get("action") or "assign")
        with store.lock:
            if action == "leave":
                batches.leave(tids)
                bid, why = "", ""
            elif action == "assign":
                bid, why = batches.assign(tids, str(body.get("topic") or ""), str(body.get("batch") or ""),
                                          str(body.get("plan") or ""), "user" if self._user() else "the orchestrator")
            else:
                bid, why = "", "action is assign or leave"
            if why:
                return self._json(400, {"error": why})
            b = dict(store.state.get("batches", {}).get(bid) or {})
            ms = batches.members(bid) if bid else []
        store.log_decision({"thread": "ORCH", "decision": "batch-" + action, "batch": bid, "threads": tids,
                            "source": self._actor(), "message": b.get("topic", "")})
        store.save_and_push()
        return self._json(200, {"ok": True, "batch": bid, "topic": b.get("topic", ""), "threads": ms})

    def _may_orchestrate(self, doing: str) -> bool:
        """The one guard of every route that is the user's or the orchestrator's: the page's session, or the
        orchestrator's own run. Everyone else is refused and logged: another thread's agent, a process no agent run
        started ("") and a caller the system can't look up (None) alike. A caller the board can't name is never taken
        for the orchestrator. doing: what was tried, as "set a wait at". True: go on."""
        if self._user():
            return True
        who = self._agent()
        if who == "ORCH":
            return True
        self._agent_refused(who or "", ("an agent other than the orchestrator" if who else "a caller the board can't name")
                            + f" tried to {doing}", **self._refusal_facts("ORCH", ""))
        return False

    def _relay_refusal(self, header: str, raw: bytes) -> str:
        """Check a request that carries the user's relay signature. "" when it is good (then self._relayed names who
        relays); otherwise why it is refused. A signature from a caller an agent run started (or one the system can't
        look up) is refused before it is read: the key alone makes nobody the user."""
        who = self._agent()
        if who or who is None:                 # fails closed: where the board can't name callers, there is no relay
            self._agent_refused(who or "", ("an agent other than the orchestrator" if who and who != "ORCH" else
                                            "the orchestrator" if who == "ORCH" else "a caller the board can't look up")
                                + " presented the user's relay signature at")
            return "the user's relay is for the user's own assistant session, not for an agent run the board started"
        via, why = relay.verify(header, "POST", self.path, raw)
        if not via:
            store.log_decision({"thread": "BOARD", "decision": "relay-refused", "source": "board",
                                "message": textrules.short(f"{why} {self.path.split('?', 1)[0]}", 160)})
            return "the user's relay signature is refused: " + why
        self._relayed = via
        return ""

    def _agent_refused(self, tid: str, what: str, **facts: Any) -> None:
        store.log_decision({"thread": tid or "BOARD", "decision": "agent-refused", "source": "board",
                            "message": textrules.short(f"{what} {self.path.split('?', 1)[0]}", 160), **facts})

    def _refusal_facts(self, tid: str, run: str) -> dict[str, Any]:
        """What a refused permission question's log says besides the words: the run the board expected for the thread
        (its current run, or the intake run for the orchestrator) with the process it recorded, and what the lookup of
        the asking process found (board/peers.py explain). Never raises."""
        try:
            with store.lock:
                t = store.state["threads"].get(tid) or {}
                expected = {"run": str(t.get("runId") or ""), "state": str(t.get("run") or ""), "pid": t.get("pid")}
                if tid == "ORCH":
                    expected["intake"] = {"run": intake.run_id(), "pid": intake.pid()}
                roots = peers.run_roots(store.state, store.procs)
                ipid = intake.pid()
                if ipid:
                    roots[ipid] = intake.LANE
            asker = getattr(self, "_asker", None)
            if asker is None:
                client, addr = getattr(self, "client_address", None), getattr(getattr(self, "server", None), "server_address", None)
                asker = (int(client[1]), int(addr[1]), roots) if isinstance(client, tuple) and isinstance(addr, tuple) else None
            found = peers.explain(*asker) if asker else {"error": "no connection to look up"}
            return {"asked_run": run, "expected": expected, "found": found}
        except Exception as e:
            return {"asked_run": run, "facts_error": type(e).__name__}

    def _html(self, code: int, text: str, extra: dict[str, str] | None = None) -> None:
        body = ("<!doctype html><meta charset=utf-8><title>board</title><body style='font:15px system-ui,sans-serif;"
                f"max-width:34em;margin:4em auto;line-height:1.5'>{text}</body>").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") not in HOSTS:
            return self._json(403, {"error": "unknown host"})
        from urllib.parse import parse_qs, urlparse
        url = urlparse(self.path)
        if url.path == "/login" or (url.path in PAGES and not self._signed_in()):
            # opening the page (or an old sign-in link) without the current cookie: hand it over, then the board page.
            # Never to an agent: the cookie is what tells the user's clicks apart from the agents' calls
            agent = self._agent()
            if agent:
                self._agent_refused(agent, "cookie asked by an agent at")
                return self._html(403, AGENT_PAGE)
            self.send_response(303)
            self.send_header("Set-Cookie", f"{COOKIE}={config.SESSION}; HttpOnly; SameSite=Strict; Path=/; Max-Age={COOKIE_MAX_AGE}")
            # the orchestrator's own window (/panel) comes back to itself, with its query when it is plain
            back = url.path if url.path == "/panel" else "/"
            if back == "/panel" and url.query and re.fullmatch(r"[\w=&%.,~+-]{1,200}", url.query):
                back += "?" + url.query
            self.send_header("Location", back)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path == "/api/perm/answer":
            # the permission bridge fetches its answer with the secret only it knows (see proof_ok)
            pq = parse_qs(url.query)
            rid, proof = (pq.get("id") or [""])[0], (pq.get("proof") or [""])[0]
            give_up, closed = (pq.get("give_up") or [""])[0], None
            if give_up and quiet.RESTARTING.is_set():
                # the bridge stops waiting just as the board goes down: the card is closed by the next board, not
                # half-closed by this one (perm_mcp waits a restart's time for its answer)
                return self._json(503, {"restarting": True})
            with store.lock:
                req = next((r for r in store.state["permissions"] if r.get("id") == rid), None)
                if req and give_up in ("time", "withdrawn") and proof_ok(req, proof):
                    # the bridge stops waiting: the card is closed, unless its answer came in at the last moment
                    closed = permissions.no_answer(req, give_up, (pq.get("waited") or ["0"])[0])
                req = dict(req) if req else None
            if not req:
                # a question this board doesn't have (the board before a restart took it and didn't save it): the
                # bridge sends it again. A known one with the wrong secret stays a 403
                return self._json(404, {"error": "unknown request", "unknown": True})
            if not proof_ok(req, proof):
                return self._json(403, {"error": "unknown request"})
            if closed:
                store.log_decision(closed)
                store.save_and_push()
            if req.get("state") in ("allowed", "denied"):
                # the user's own no on a card is told to the agent as what it is: a no to this step, not a blocked tool
                theirs = req["state"] == "denied" and not req.get("auto")
                return self._json(200, {"answered": True, "allow": req["state"] == "allowed",
                                        "message": permissions.no_message(req) if theirs else req.get("message")})
            if req.get("state") == "unanswered":     # nobody answered its card in time: not run, and what to do now
                return self._json(200, {"answered": True, "allow": False, "message": req.get("message")})
            if permissions.lost_in_restart(req):     # dropped at start: no refusal, the bridge asks again
                return self._json(200, {"answered": False, "askAgain": True})
            if req.get("state") == "expired":
                return self._json(200, {"answered": True, "allow": False,
                                        "message": req.get("message") or "The board restarted; ask again."})
            return self._json(200, {"answered": False})
        open_read = url.path in AGENT_READS        # counts only: agents read these without the cookie
        if not open_read and not self._signed_in():
            return self._json(401, {"error": "no board cookie: reload the board page"})
        agent = None if open_read else self._agent()     # a cookie an agent got hold of reads nothing either
        if agent:
            self._agent_refused(agent, "an agent read with the board's cookie at")
            if url.path in PAGES:
                return self._html(403, AGENT_PAGE)
            return self._json(403, {"error": AGENT_ONLY})
        if self.path.startswith("/uploads/"):
            from urllib.parse import unquote
            root = (config.DATA / "uploads").resolve()
            p = (config.DATA / unquote(self.path.split("?", 1)[0])[1:]).resolve()
            if root not in p.parents or not p.is_file():
                return self._json(404, {"error": "not found"})
            import mimetypes
            body = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(p.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Disposition", "inline" if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf") else "attachment")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/page-sig":                       # the page asks this every few seconds: did its files change?
            return self._json(200, {"sig": pagefiles.signature()})
        if self.path.split("?", 1)[0] in STATIC:
            # the page's script and style; only these names, never a path from the request
            name, ctype = STATIC[self.path.split("?", 1)[0]]
            body = pagefiles.read("static/" + name)      # as of the last commit: a half-saved edit never reaches the page
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in ("/", "/index.html") or url.path == "/panel":     # /panel: the orchestrator's own window
            body = pagefiles.read("static/index.html")      # last commit, not the working tree; no secret in the page: the cookie is the key
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self._agent()          # the page is out: who this browser is, looked up now, so the first click doesn't (peers.agent_of)
        elif self.path.startswith("/api/history?"):
            from urllib.parse import urlparse, parse_qs
            tid = (parse_qs(urlparse(self.path).query).get("thread") or [""])[0]
            with store.lock:
                t = store.state["threads"].get(tid)
            if not t:
                return self._json(404, {"error": "no such thread"})
            try:
                self._json(200, {"thread": tid, "items": threads.history(t)})
            except Exception as ex:
                self._json(500, {"error": f"could not read the conversation: {ex}"})
        elif url.path == "/api/file":
            # a file link in an answer, read in the board's own reader: only from the thread's folder or repositories,
            # never a secret (board/filelinks.py)
            fq = parse_qs(url.query)
            code, ans = filelinks.read((fq.get("thread") or [""])[0], (fq.get("path") or [""])[0])
            return self._json(code, ans)
        elif self.path == "/api/send-log":
            # what became of the latest sends, newest last: the answers the board gave (accepted with the message's id,
            # refused with the reason) and what the pages reported (no answer in time, kept for a retry, sent again)
            self._json(200, {"sends": list(SEND_LOG)})
        elif self.path == "/api/policy":
            # who decides what (the settings menu's panel): the user's policy with every class and limit
            self._json(200, policy.describe())
        elif self.path == "/api/run-settings":
            # the Settings page: how the board runs (engines, models, effort, the review round, self-update), each
            # setting with its value, what it does and its default (board/runsettings.py)
            from .. import runsettings
            self._json(200, runsettings.describe())
        elif self.path == "/api/safe":
            self._json(200, {"tools": permissions.SAFE_TOOLS, "read_tools_inside_folder": permissions.READ_TOOLS,
                             "commands": permissions.SAFE_COMMANDS})
        elif self.path.startswith("/api/skills"):
            # the skills a thread's agent can use, for the "/" picker in the text box
            from urllib.parse import urlparse, parse_qs
            tid = (parse_qs(urlparse(self.path).query).get("thread") or [""])[0]
            with store.lock:
                t = dict(store.state["threads"].get(tid) or {})
            try:
                found = config.skills.list_skills(agents.find_codex(), t.get("cwd") or str(config.HERE))
            except Exception as e:
                return self._json(500, {"error": f"couldn't list skills: {type(e).__name__}"})
            self._json(200, {"skills": [{"name": s["name"], "description": " ".join(s["description"].split())[:160]}
                                        for s in found]})
        elif url.path == "/api/stats":
            # the older stats JSON (the page now reads /api/stats/overview): runs and threads by dimension
            # (board/usage.py) and the 7-day moving averages (board/stats.py). Kept because stats.window() still holds
            # numbers the page does not show yet (the share of answers typed rather than clicked, pull requests, token
            # shares), and tests pin them; retire it with them. Counts only, never what a run said.
            # ?period=day|week|month&by=<dimension>&engine=claude&repo=...
            pq = parse_qs(url.query)
            try:
                usage.ensure_backfill()
                period, filters = (pq.get("period") or ["week"])[0], {d: pq.get(d) or [] for d in usage.DIMS}
                out = usage.stats(period, (pq.get("by") or ["engine"])[0], filters)
                out["metrics"] = stats.report(period, filters)
                out["cleanup"] = cleanup.totals()       # what the hourly cleanup removed so far (board/cleanup.py)
            except Exception as e:
                return self._json(500, {"error": f"couldn't count the runs: {type(e).__name__}"})
            self._json(200, out)
        elif url.path == "/api/stats/tokens":
            # the stats page's tokens and spend per engine and model for the last day and week (board/tokenstats.py)
            try:
                out = tokenstats.report()
            except Exception as e:
                return self._json(500, {"error": f"couldn't count the tokens: {type(e).__name__}"})
            self._json(200, out)
        elif url.path == "/api/stats/overview":
            # the stats page (board/statsview.py): goal metrics per day, with filters and a baseline, from the cached
            # facts (board/statscache.py), so it answers at once; {"building": true, "phase": ...} before the first build
            try:
                status, out = statsview.handle(url.path, parse_qs(url.query))
                if status == 200 and not out.get("building"):
                    out["cleanup"] = cleanup.totals()   # what the hourly cleanup removed so far (board/cleanup.py)
            except Exception as e:
                return self._json(500, {"error": f"couldn't count the period: {type(e).__name__}"})
            self._json(status, out)
        elif url.path in ("/api/stats/period", "/api/stats/compare", "/api/stats/baselines"):
            # comparing periods (board/periods.py), the same numbers the stats page shows, as JSON for agents too:
            # /api/stats/period?from=2026-12-06&to=2026-12-13 (or ?days=7), /api/stats/compare?...&baseline=<id>,
            # /api/stats/baselines (the recorded ones)
            pq = parse_qs(url.query)
            try:
                if url.path == "/api/stats/baselines":
                    return self._json(200, {"baselines": periods.baselines()})
                lo, hi = periods.span(pq)
                if url.path == "/api/stats/period":
                    return self._json(200, periods.period(lo, hi))
                return self._json(200, periods.compare(lo, hi, (pq.get("baseline") or [""])[0]))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except KeyError:
                return self._json(404, {"error": "no such baseline"})
            except Exception as e:
                return self._json(500, {"error": f"couldn't count the period: {type(e).__name__}"})
        elif self.path == "/api/folders":
            # the new-thread form's folder list: where threads worked, the most recent first, and the default
            self._json(200, {"folders": threads.recent_folders(), "default": threads.default_folder()})
        elif self.path == "/api/engines":
            # the new-thread form's choice: the board's default engine, which engines this PC can run, and the models
            # Codex offers this account (only those work: any other ends its run at once)
            offered = config.codex_catalog()
            engines: list[dict[str, Any]] = [{"name": name, "missing": agents.engine_missing(name)} for name in agents.ENGINES]
            for row in engines:
                if row["name"] == "codex" and offered:
                    row["models"] = offered
            self._json(200, {"default": agents.threads_engine(), "engines": engines})
        elif url.path == "/api/github":
            # the board's own GitHub calls (board/ghcalls.py): per caller and kind in the last hour, and GitHub's limits
            from .. import ghcalls
            self._json(200, ghcalls.stats())
        elif self.path == "/api/update":
            # the settings menu: the commit the board runs, and what the next update of its folder waits for
            self._json(200, selfupdate.view())
        elif self.path == "/api/state":
            # what the page shows (board/payload.py), not the whole state.json
            with store.lock:
                store.clear_expired_snoozes()
                if store.SYNC_SAVE:
                    page = payload.page_state(store.state)
            if not store.SYNC_SAVE:              # the running board: built from a snapshot, outside the lock
                page = payload.page_state(store.snapshot())
            self._json(200, page)
        elif url.path == "/api/messages":
            # all of one thread's messages: the page asks when the user opens its earlier messages
            tid = (parse_qs(url.query).get("thread") or [""])[0]
            with store.lock:
                if tid not in store.state["threads"]:
                    return self._json(404, {"error": "no such thread"})
                view = payload.thread_view(store.state, tid)
            self._json(200, view)
        elif self.path == "/api/events":
            # the page's live updates: the whole page state once, then only what changed (board/payload.py). An
            # "event: ping" every 15 s lets the page see a connection that died without closing (sleep, a dead server)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with store.lock:
                store.clear_expired_snoozes()
                q = payload.feed.subscribe(store.state) if store.SYNC_SAVE else None
            if q is None:                        # the running board: the mirror, or a build outside the lock
                q = payload.feed.subscribe_from(store.lock, store.snapshot)
            try:
                while True:
                    if q.qsize() > payload.BACKLOG:          # a page this far behind gets the whole page state again
                        with store.lock:
                            payload.feed.resync(q)
                    try:
                        data = q.get(timeout=15)
                        self.wfile.write(f"data: {data}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b"event: ping\ndata: 1\n\n")
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                with store.lock:
                    payload.feed.unsubscribe(q)
        else:
            self._json(404, {"error": "not found"})

    def _upload(self, data: bytes, size: int):
        # raw file body; ?thread=<id>&name=<file name>. Max 25 MB. Saved under data/uploads/<thread>/.
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        tid, name = (q.get("thread") or [""])[0], (q.get("name") or ["file"])[0]
        with store.lock:
            ok_thread = tid in store.state["threads"]
        if not ok_thread:
            return self._json(400, {"error": "unknown thread"})
        if size <= 0 or size > 25 * 1024 * 1024:
            return self._json(413, {"error": "files up to 25 MB"})
        safe = re.sub(r"[^A-Za-z0-9._ -]", "_", pathlib.Path(name).name).strip(" .") or "file"
        folder = config.DATA / "uploads" / tid
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / f"{time.strftime('%Y%m%d-%H%M%S')}_{safe[:80]}"
        p.write_bytes(data)
        return self._json(200, {"ok": True, "path": str(p), "url": f"/uploads/{tid}/{p.name}", "name": safe, "size": size})

    def _set_status(self, tid: str, to: Any, by: Any) -> None:
        """Move a thread to done ("accept as done", also the user's words "close this") or back to needs you. Answers
        the request."""
        code, out = self._status_change(tid, to, by)
        return self._json(code, out)

    def _close_many(self, body: dict[str, Any]) -> None:
        """POST /api/close-many: the click on a button of the orchestrator that closes the threads it names ("Close the 42
        threads"), the same as the user's "accept as done" on each row. {"threads": [...]}; a thread that runs, waits to
        start or is gone is left and said. Answers {"closed": [...], "left": {id: why}}."""
        ids = body.get("threads")
        if not (isinstance(ids, list) and ids and len(ids) <= 200 and all(isinstance(i, str) for i in ids)):
            return self._json(400, {"error": "threads is a list of thread ids"})
        closed: list[str] = []
        left: dict[str, str] = {}
        for tid in dict.fromkeys(ids):
            if tid == "ORCH":
                left[tid] = "the orchestrator is not closed"
                continue
            with store.lock:
                t = store.state["threads"].get(tid)
                done = bool(t) and t.get("status") == "done"
            if not t:
                left[tid] = "no such thread"
            elif done:
                closed.append(tid)
            else:
                code, out = self._status_change(tid, "done", "you")
                if code == 200:
                    closed.append(tid)
                else:
                    left[tid] = str(out.get("error") or "not closed")
        store.log_decision({"thread": "ORCH", "decision": "closed-by-button", "source": "user", "closed": closed, "left": left,
                            "reason": "the user pressed a button that closes the threads it names"})
        return self._json(200, {"ok": True, "closed": closed, "left": left})

    def _status_change(self, tid: str, to: Any, by: Any) -> tuple[int, dict[str, Any]]:
        """The work of _set_status: (status code, answer)."""
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or to not in ("done", "need"):
                return 400, {"error": "unknown thread or status"}
            if t.get("run") == "running":
                return 409, {"error": "it's still running"}
            if startwhen.waiting(t):
                if to == "need":
                    return 409, {"error": "it waits to start: start it now or discard it"}
        if to == "done" and startwhen.waiting(t):        # closing a thread that never started: it is discarded
            return 200, {"ok": startwhen.discard(tid, "user")}
        with store.lock:
            t["status"], t["complete"], t["updated"] = to, False, store.now()
            t.pop("snoozeUntil", None)
            t.pop("parked", None)        # closed or reopened by hand: the user's own call replaces the mark
            if to == "done":
                grants.closed(t)         # every go-ahead ends with the thread
            parent = store.state["threads"].get(t.get("spawned_by") or "")
            go_on = ""
            if to == "done" and t.get("kind") == "probe" and not t.get("probeDone"):
                t["probeDone"] = True             # closed before it reported: its parent stops waiting
                if parent and parent.get("waitingProbe") == tid:
                    parent.pop("waitingProbe", None)
                    parent["needs"] = ""
                    # nobody's question: the parent finds it out itself and goes on (sent below, outside the lock)
                    go_on = (f"Board: probe {tid} was closed before it reported ({time.strftime('%H:%M')}). Find "
                             f"out yourself, with read-only checks in your own folder, what it was to find out "
                             f"({textrules.short(t.get('probeQuestion') or t.get('goal'), 200)}), then go on with "
                             "your goal and report.")
        store.push_now({tid, str(t.get("spawned_by") or "")} if go_on else {tid})   # the page gets this thread's change now
        if go_on and parent:
            threads.enqueue(str(t.get("spawned_by")), go_on, by_orch=True, orch_kind="continue", decider="rule", actor=actors.RULE,
                            orch_reason=f"probe {tid} was closed without a result")
        if to == "done" and by == "you":
            _later(lambda: orch.user_answered(tid, "moved it to done"))
        return 200, {"ok": True}

    def _lift_hold(self, tid, t):
        """The user's own message or click in a held thread: the hold ends. Under the lock."""
        h = holds.lift(t, "user")
        if h:
            holds.log(tid, "hold-lifted", h, "user")

    def _creator(self):
        """Who makes a thread, for the log: the user (the page), the orchestrator, or which agent."""
        if self._user():
            return "user"
        who = self._agent()
        return "orchestrator" if who == "ORCH" else f"agent {who}" if who else "agent"

    def _wait(self, body):
        """POST /api/threads/wait {thread, until, then, why}: the thread waits on conditions the board checks (the same
        as start_when: another thread done / goal reached / answered, a PR merged or green, a CI run, a time) and the
        board wakes it with "then" once they hold, or tells it when one can no longer happen (board/waits.py).
        {thread, cancel: true} ends the wait. The user (the page) and the orchestrator call this."""
        if not self._may_orchestrate("set a wait at"):
            return self._json(403, {"error": "only the orchestrator and the user set a thread's wait"})
        by = self._actor()
        tid, cancel = str(body.get("thread") or ""), body.get("cancel") is True
        conds: list = []
        note = text = ""
        ended = False
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or tid == "ORCH":
                return self._json(400, {"error": "unknown thread"})
            if cancel:
                ended = waits.end(tid, t, "cancelled", by)
                if ended and tid not in store.procs and textrules.is_none(t.get("needs")):
                    t["needs"] = "its wait was cancelled: pick the next step"
            elif startwhen.waiting(t):
                return self._json(409, {"error": f"{tid} waits to start: use /api/threads/start-when"})
            elif t.get("status") == "done":
                return self._json(409, {"error": f"{tid} is done"})
            else:
                conds, why = startwhen.check(body.get("until"), tid, "until", key="waitFor")
                if why:
                    return self._json(400, {"error": why})
                then = " ".join(str(body.get("then") or "").split())
                note = " ".join(str(body.get("why") or "").split())
                waits.put(tid, t, conds, then or "Go on with what your last report lists as left.", by, note=note)
                text = t["waitFor"]["text"]
        if cancel:
            store.save_and_push()
            return self._json(200, {"ok": True, "cancelled": ended})
        store.log_decision({"thread": tid, "decision": "wait-set", "source": by, "conditions": conds,
                            "reason": note or text})
        store.save_and_push()
        return self._json(200, {"ok": True, "waiting": text})

    def _review_limit(self, body):
        """POST /api/threads/review-limit {thread, decision, text, why}: the decision on a thread the board stopped
        because MAX_REVIEWS gated reviews already started for it (reviewgate.decide_limit). decision "accept" (as it
        is: the thread completes, "accept as done" for the user), "fix" (one more review; text, else the last review's
        must-fix items, goes to the thread) or "change" (text is the new task, a fresh count of reviews).
        Clears the stop; logged in the thread's history. The user (the page) and the orchestrator call this."""
        if not self._may_orchestrate("decide a review limit at"):       # an agent or a caller it can't name: refused
            return self._json(403, {"error": "only the orchestrator and the user decide a review limit"})
        by = self._actor()
        tid = str(body.get("thread") or "")
        choice = " ".join(str(body.get("decision") or "").split()).lower()
        text = (body.get("text") or "").strip() if isinstance(body.get("text"), str) else ""
        why = " ".join(str(body.get("why") or "").split())
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or tid == "ORCH" or t.get("kind") in ("review", "probe"):
                return self._json(400, {"error": "unknown thread"})
            if t.get("status") == "done":
                return self._json(409, {"error": f"{tid} is done"})
            err, message = reviewgate.decide_limit(tid, t, choice, text, why, by)
        if err:
            return self._json(409 if "is not stopped" in err or "is running" in err else 400, {"error": err})
        store.save_and_push()
        if message:
            threads.enqueue(tid, "Orchestrator: " + message if by == "orchestrator" else message, read_as=message,
                            by_orch=by == "orchestrator", orch_kind="continue" if by == "orchestrator" else "", actor=by,
                            **({"decider": "orchestrator"} if by == "orchestrator" else {}),
                            orch_reason=why or reviewgate.LIMIT_DECISIONS.get(choice, choice))
        if by == "user":
            orch.user_answered(tid, f"review limit: {choice}")
        return self._json(200, {"ok": True, "decision": choice, "sent": bool(message)})

    def _discard(self, body):
        """POST /api/threads/discard {threads, quote, why}: the orchestrator closes threads as discarded, only on the
        user's own words, which the board checks itself (board/discard.py). No thread agent may: refused and logged.
        The user closes threads on their rows (/api/status), not here."""
        who = self._agent()
        if self._authed or who != "ORCH":
            if who and who != "ORCH":
                self._agent_refused(who, "an agent other than the orchestrator tried to close threads at")
            return self._json(403, {"error": "only the orchestrator closes threads here, on the user's own words; "
                                             "the user closes a thread on its own row"})
        tids = body.get("threads")
        if isinstance(body.get("thread"), str) and not tids:
            tids = [body["thread"]]
        if not (isinstance(tids, list) and tids and all(isinstance(x, str) for x in tids)) or len(tids) > 50:
            return self._json(400, {"error": "threads is a list of thread ids"})
        code, out = discard.close(list(dict.fromkeys(tids)), str(body.get("quote") or ""),
                                  " ".join(str(body.get("why") or "").split()))
        if code == 403:
            store.log_decision({"thread": "ORCH", "decision": "discard-refused", "source": "board",
                                "threads": tids, "reason": out.get("error"),
                                "quote": textrules.short(str(body.get("quote") or ""), 200)})
        return self._json(code, out)

    def _start_when(self, body):
        """POST /api/threads/start-when {thread, action, start_when}: a thread that waits to start (board/startwhen.py).
        action "change" sets new conditions (start_when, as for /api/threads/new), "start" starts it now, "discard"
        (cancel) sends it to done without ever running. The user (the page) and the orchestrator call this; a work
        thread's agent is refused."""
        if not self._may_orchestrate("change a waiting thread at"):
            return self._json(403, {"error": "only the orchestrator and the user change a waiting thread"})
        by = self._actor()
        tid, action = str(body.get("thread") or ""), str(body.get("action") or "").strip().lower()
        if action == "cancel":
            action = "discard"
        if action not in ("change", "start", "discard"):
            return self._json(400, {"error": 'action is "change", "start" or "discard"'})
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or tid == "ORCH":
                return self._json(400, {"error": "unknown thread"})
            if not startwhen.waiting(t):
                return self._json(409, {"error": f"{tid} doesn't wait to start (it has started, or was discarded)"})
            if by != "user" and action in ("change", "discard") and startwhen.users_hold(t):
                return self._json(409, {"error": f"the user put {tid} on hold: only the user changes or discards it now"})
            if action == "change":
                conds, why = startwhen.check(body.get("start_when"), tid)
                otherwise, bad = startwhen.otherwise_of(body)
                if why or bad:
                    return self._json(400, {"error": why or bad})
                old = t["startWhen"].get("conds")
                startwhen.put(t, conds, by, otherwise)
                text = t["startWhen"]["text"]
        if action == "change":
            store.log_decision({"thread": tid, "decision": "start-when-changed", "source": by, "conditions": conds,
                                "before": old, "reason": "waits to start: " + text})
            store.save_and_push()
            return self._json(200, {"ok": True, "waiting": text})
        if action == "start":
            with store.lock:
                why = startwhen.refusal(store.state["threads"].get(tid), by)
            if why or not startwhen.start(tid, "the orchestrator started it now" if by != "user" else "you started it now", by):
                return self._json(409, {"error": f"{tid} can't start now: {why or 'it changed meanwhile'}"})
            if by == "user":
                orch.user_answered(tid, "started it now")
            return self._json(200, {"ok": True, "started": True})
        ok = startwhen.discard(tid, by)
        return self._json(200 if ok else 409, {"ok": ok, "discarded": ok})

    def _hold(self, body, on):
        """POST /api/threads/hold {thread, why, stop}: the thread is held (board/holds.py); with stop, its running agent
        is stopped as the user's stop button does it (a steerable run ends its turn softly, any other is ended with
        its process tree) and the queued messages that are not the user's are dropped; without it the current run and
        what is already queued finish, and nothing new is added. POST /api/threads/release
        {thread}: the hold ends; nothing starts by itself. The user (the page) and the orchestrator call these; a work
        thread's agent is refused. A hold the user set is lifted only by the user."""
        if not self._may_orchestrate("hold or release a thread at"):
            return self._json(403, {"error": "only the orchestrator and the user hold or release threads"})
        by = self._actor()
        tid, stop = str(body.get("thread") or ""), body.get("stop", False)
        if not isinstance(stop, bool):
            return self._json(400, {"error": "stop must be true or false"})
        why = " ".join(str(body.get("why") or "").split())
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or tid == "ORCH":
                return self._json(400, {"error": "unknown thread"})
            if not on:
                h = holds.hold_of(t)
                if not h:
                    return self._json(200, {"ok": True, "released": False})
                if h.get("by") == "user" and by != "user":
                    return self._json(403, {"error": "the user put this thread on hold: only the user lifts it"})
                holds.lift(t, by)
            else:
                if not why:
                    return self._json(400, {"error": "why is needed: one short line the thread's row shows"})
                old = holds.hold_of(t)
                if old and old.get("by") == "user" and by != "user":
                    return self._json(409, {"error": "the user already holds this thread", "hold": old})
                dropped = holds.put(tid, t, why, by, stop=stop)
                h = holds.hold_of(t)
                running = tid in store.procs or t.get("run") == "running"
        if not on:
            holds.log(tid, "hold-released", h, by)
            store.save_and_push()
            return self._json(200, {"ok": True, "released": True})
        stopped = bool(stop and running)
        if stopped:
            runs.stop_run(tid)
        holds.log(tid, "hold", h, by, stopped=stopped, dropped=dropped)
        store.save_and_push()
        return self._json(200, {"ok": True, "hold": h, "stopped": stopped, "dropped": dropped})

    def do_POST(self):
        """POST: _do_POST, and a send that breaks halfway is answered (500, with the reason) and traced, never left to
        drop the connection: the page keeps such a message and sends it again."""
        try:
            return self._do_POST()
        except Exception as e:
            if self.path.split("?", 1)[0] != "/api/send":
                raise
            print("send failed:", type(e).__name__, e, flush=True)
            try:
                return self._json(500, {"error": f"the board could not take it ({type(e).__name__}): it is kept and sent again"})
            except OSError:
                return None

    def _do_POST(self):
        # Who may ask is settled BEFORE the body is read: Host, Origin, then the session (callers without it may only
        # use AGENT_PATHS, with a smaller body). A refused request's body is never read; the connection closes.
        if not self._host_ok():
            return self._refuse(403, "unknown host")
        if not self._origin_ok():
            return self._refuse(403, "only the board page may do this")
        self._authed, self._relayed = self._signed_in(), self._via_driver
        if self._authed:
            agent = self._agent()        # a cookie an agent got hold of counts for nothing: it is an agent's call
            if agent:
                self._authed = False
                self._agent_refused(agent, "an agent used the board's cookie on")
        if not self._authed and self.path not in AGENT_PATHS:
            return self._refuse(403, "only the board page may do this (reload the page if the board just restarted)")
        try:
            size = max(0, int(self.headers.get("Content-Length", 0) or 0))
        except ValueError:
            return self._refuse(400, "bad request")
        if size > (26 * 1024 * 1024 if self._authed else AGENT_BODY_MAX):
            return self._refuse(413, "files up to 25 MB" if self._authed else "too large")
        raw = self.rfile.read(size) if size else b""
        if self.path.startswith("/api/upload?"):
            return self._upload(raw, size)
        relay_header = "" if self._authed else str(self.headers.get(relay.HEADER) or "")
        if relay_header:
            # the user's own assistant session (board/relay.py): a good signature from a caller no agent run started
            refused = self._relay_refusal(relay_header, raw)
            if refused:
                return self._json(403, {"error": refused})
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            return self._json(400, {"error": "bad request"})
        if not isinstance(body, dict):
            return self._json(400, {"error": "bad request"})
        # Who is asking. The signed-in browser is the user. Anything else (ORCH's curl, the helper scripts, any agent)
        # may only send messages and propose threads, and those are marked as an agent's, never counted as the user's.
        # Their text is not word-filtered: a thread's own permission prompts still go to the user.
        if not self._authed and needs_user(self.path, body):
            return self._json(403, {"error": "only the board page may do this (reload the page if the board just restarted)"})
        if self._relayed:
            store.log_decision({"thread": str(body.get("thread") or "BOARD")[:20], "decision": "relayed", "source": "user",
                                "via": self._relayed, "message": self.path.split("?", 1)[0]})
        if self.path in ("/api/perm/ask", "/api/perm/peek") and quiet.RESTARTING.is_set():
            # the board is going down for a restart: the bridge and the hook ask the next board (perm_mcp, policy_hook)
            return self._json(503, {"restarting": True})
        if self.path in ("/api/perm/ask", "/api/perm/peek"):
            # the permission bridge's question (perm_mcp.py). It counts only from the run it names: that thread runs, the
            # run is its current one, and the asking process descends from that run (when the system can say)
            tid, run = str(body.get("thread") or ""), str(body.get("run") or "")
            with store.lock:
                t = store.state["threads"].get(tid)
                current = bool(t) and t.get("run") == "running" and run == str(t.get("runId") or "")
                if tid == "ORCH" and run and run == intake.run_id():
                    current = True                       # the orchestrator's intake run, next to its main run
            self._looked_up = False
            who = self._agent()
            if not current and who in (tid, "") and getattr(self, "_lane", "") != "intake":
                # a run the board doesn't hold as the thread's (T461: after a restart) but verifiably the thread's own
                # agent (it, or a process above it, carries this board's mark for the thread) is adopted when the thread
                # has no other run (board/adopt.py): never refused for the board's bookkeeping. A second run beside the
                # thread's live one stays refused (one run per thread), and so does an asker that can't be verified
                if adopt.take(tid, run, adopt.asker(self)) in ("current", "adopted"):
                    current, who = True, tid
            # a lookup that can't say counts for nothing here (the bridge is a process on this machine, always found);
            # only where the board can't look at all (another system, a request built by hand) is it taken as before
            if not current or (who != tid and not (who is None and not self._looked_up)):
                # say which of the checks failed: the run is not the thread's current one, or the process asking is not
                # (or can't be shown to be) that thread's agent
                why = "the run is not this thread's current one" if not current else \
                    f"the asking process is {'unknown' if who is None else 'no agent run' if who == '' else 'thread ' + str(who)}"
                self._agent_refused(tid, f"a permission question not from run {run[:12]} of this thread ({why}) at",
                                    **self._refusal_facts(tid, run))
                return self._json(403, {"error": "this question doesn't come from that thread's running agent"})
            if self.path == "/api/perm/peek":            # the command hook: is this step approved right now? (no card)
                return self._json(200, permissions.peek(body))
            if permissions.asked_again(body):        # sent again across a restart: the board has it, nothing new
                return self._json(200, {"ok": True})
            what = permissions.take_request(body)
            if not what:
                return self._json(400, {"error": "not a permission question"})
            if what == "orchestrator":
                from .. import steps                  # here: steps needs the engine, which needs this module
                steps.decide_async(str(body["id"]))
            return self._json(200, {"ok": True})
        if self.path == "/api/stats/baseline":
            # record the numbers of a period as a baseline to compare later periods against (data/baselines)
            try:
                q = {k: [str(body.get(k) or "")] for k in ("from", "to", "days")}
                lo, hi = periods.span(q)
                usage.ensure_backfill()
                got = periods.record(str(body.get("name") or ""), lo, hi, str(body.get("note") or ""))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"ok": True, "id": got["id"], "name": got["name"], "window": got["window"]})
        if self.path == "/api/compact":
            # the "compact" button: queues the same item as a "/compact" message (hard for ORCH, gentle for work
            # threads); it runs at once when nothing runs, otherwise in its turn
            tid = str(body.get("thread") or "")
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t:
                    return self._json(404, {"error": "unknown thread"})
                if t.get("driver") != "board":
                    return self._json(409, {"error": "this thread isn't run from the board yet"})
                if any(m["thread"] == tid and m["state"] == "queued" and m.get("compact") and not m.get("compactWith")
                       for m in store.state["messages"]):
                    return self._json(200, {"ok": True, "queued": True, "already": True})
                busy = tid in store.procs
            runs.compact_thread(tid)
            return self._json(200, {"ok": True, "queued": busy})
        if self.path == "/api/steering":
            # switch a Codex thread to the steerable runner (from its next run on), or back to `codex exec`
            with store.lock:
                t = store.state["threads"].get(body.get("thread"))
                if not t or t.get("engine") != "codex":
                    return self._json(404, {"error": "no such Codex thread"})
                t["steering"] = bool(body.get("on"))
            store.save_and_push()
            return self._json(200, {"ok": True, "steering": t["steering"]})
        if self.path == "/api/orch-rounds":
            # the settings menu: ORCH's review round on or off, and its interval in minutes (the page only)
            try:
                every = None if body.get("every_min") in (None, "") else int(body["every_min"])
            except (TypeError, ValueError):
                return self._json(400, {"error": "the interval is a whole number of minutes"})
            with store.lock:
                got = rounds.set_rounds(on=body.get("on"), every_min=every)
            store.save_and_push()
            return self._json(200, {"ok": True, **got})
        if self.path == "/api/run-settings":
            # the Settings page changes one setting: written to board-settings.json (the review round: the state),
            # read fresh by the board, so it applies without a restart. Answers with the new description.
            from .. import runsettings
            why = runsettings.save(body.get("key"), body.get("value"), reset=body.get("reset") is True)
            if why:
                return self._json(400, {"error": why})
            return self._json(200, {"ok": True, "settings": runsettings.describe()})
        if self.path == "/api/settings":
            # a thread's permission mode and allowed tools change only here (the page's token) or through a
            # "Board settings: …" button the user clicks; never by an agent editing state.json. From the next run on.
            tid = str(body.get("thread") or "")
            with store.lock:
                why = threads.apply_settings(tid, mode=body.get("mode"), allow=body.get("allow"), revoke=body.get("revoke"))
                t = store.state["threads"].get(tid) or {}
                out = {"mode": t.get("mode"), "allowed": list(t.get("allowed") or [])}
            if why:
                return self._json(409, {"error": why})
            store.save_and_push()
            return self._json(200, {"ok": True, **out})
        if self.path == "/api/threads/cloud":
            # the user's "run in the cloud" / "run on this PC" (board/cloud.py), from the page or the orchestrator. No
            # other agent moves a thread, not even its own: the board can't tell that the user asked it to, and a
            # prompt-injected run could move its work to a cloud session. An agent asks the user or the orchestrator.
            if not self._may_orchestrate("move a thread to the cloud at"):
                return self._json(403, {"error": "only the user or the orchestrator moves a thread to the cloud or back: "
                                                 "ask the user, or the orchestrator, to move it"})
            extra = body.get("repos")
            if extra is not None and not (isinstance(extra, list) and all(isinstance(x, str) for x in extra)):
                return self._json(400, {"error": "repos is a list of GitHub repositories"})
            # "env": the cloud environment its session is made in ("" back to the default); "skills": skill plugins
            # that environment must have loaded (["core"]), checked before the task goes in
            why = cloud.check_options(body.get("env"), body.get("skills"))
            if why:
                return self._json(400, {"error": why})
            with store.lock:
                why = cloud.set_cloud(str(body.get("thread") or ""), bool(body.get("cloud")), extra,
                                      str(body.get("model") or "") or None,
                                      # a running thread moves once its run has ended
                                      while_running=False,
                                      env=body.get("env"), skill_list=body.get("skills"))
            if why:
                return self._json(409, {"error": why})
            store.save_thread(str(body.get("thread") or ""))
            return self._json(200, {"ok": True})
        if self.path == "/api/threads/engine":
            # the user's "run on …" for an idle thread: its next run starts a fresh conversation on that engine
            tid = str(body.get("thread") or "")
            if not body.get("engine"):
                return self._json(400, {"error": "engine is needed: claude, codex, pi or antigravity"})
            engine, model, why = agents.pick_engine(body.get("engine"), body.get("model"))
            if why:
                return self._json(400, {"error": why})
            with store.lock:
                why = threads.change_engine(tid, engine, model)
            if why:
                return self._json(409, {"error": why})
            store.save_thread(tid)
            return self._json(200, {"ok": True, "engine": engine, "model": model})
        if self.path == "/api/policy":
            # who decides what changes only here, by the user on the page (never an agent: see AGENT_PATHS)
            before = policy.signature()
            why = policy.save(body)
            if why:
                return self._json(409, {"error": why})
            pol = policy.describe()
            store.log_decision({"thread": "BOARD", "decision": "policy", "source": "user", "preset": pol["preset"],
                                "signature": pol["signature"]})
            with store.lock:
                store.state["policySignature"] = pol["signature"]    # seen: the board's own watch does not decide twice
            again = decisions.redecide_waiting("the policy changed") if pol["signature"] != before else []
            return self._json(200, {"ok": True, "policy": pol, "redeciding": again})
        if self.path == "/api/policy/repo-rules":
            # a repository rule (policy.REPO_STEPS): added, changed or removed by the user on the page, or by the
            # orchestrator's run for the user. No other agent: a thread could otherwise allow itself a step
            if not self._may_orchestrate("change a repository rule at"):
                return self._json(403, {"error": "only the orchestrator and the user change repository rules"})
            # the page alone is "user" here: a relayed call (the user's assistant session) is checked like the orchestrator's,
            # against the user's own words in their messages, because such a rule lets agents past the required review
            source = "user" if self._authed else "orchestrator"
            words = ""
            # a rule that lets agents past the required review comes from the user: the orchestrator may add one only
            # with the user's own words (checked here, word for word, in their messages to it) for a repository of the
            # user's that is not on their production list. Removing one only narrows what agents may do.
            if source == "orchestrator" and isinstance(body, dict) and body.get("action") in ("add", "edit"):
                asked: dict[str, Any] | None = body
                if body.get("action") == "edit":
                    found = next((r for r in policy.describe().get("repo_rules") or [] if r.get("id") == body.get("id")), None)
                    asked = {**body, "repo": found["repo"]} if found and "allow" in body else None
                if asked is not None:
                    with store.lock:
                        words, refused = grants.repo_rule_words(asked, list(store.state["messages"]))
                    if refused:
                        store.log_decision({"thread": "BOARD", "decision": "repo-rule-refused", "source": source,
                                            "action": body.get("action"), "repo": str(asked.get("repo"))[:100], "why": refused})
                        return self._json(403, {"error": refused})
            before = policy.signature()
            rule, why = policy.change_repo_rule(body, source, words)
            if why or rule is None:
                return self._json(409, {"error": why or "nothing was saved"})
            pol = policy.describe()
            store.log_decision({"thread": "BOARD", "decision": "repo-rule", "source": source, "actor": source,
                                **({"lane": "intake"} if getattr(self, "_lane", "") == "intake" else {}),
                                "action": body.get("action"), "repo": rule.get("repo"), "allow": rule.get("allow"),
                                "by": rule.get("changed_by") if body.get("action") == "edit" else rule.get("added_by"),
                                **({"words": words} if words else {}), "signature": pol["signature"]})
            with store.lock:
                store.state["policySignature"] = pol["signature"]
            again = decisions.redecide_waiting("the policy changed") if pol["signature"] != before else []
            return self._json(200, {"ok": True, "rule": rule, "policy": pol, "redeciding": again})
        if self.path == "/api/redecide":
            # "decide again": the orchestrator looks at waiting threads again under the policy as it is now
            only = body.get("threads")
            if only is not None and not (isinstance(only, list) and all(isinstance(x, str) for x in only)):
                return self._json(400, {"error": "threads must be a list of thread ids"})
            again = decisions.redecide_waiting("you asked for it", only)
            if not again and only:
                return self._json(409, {"error": "nothing to decide again there: it runs, has a card open, or you wrote last"})
            return self._json(200, {"ok": True, "redeciding": again})
        if self.path == "/api/pin":
            # keep a thread at the top of the list (under the orchestrator) in whichever tab it is in
            tid = str(body.get("thread") or "")
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or tid == "ORCH":
                    return self._json(400, {"error": "unknown thread"})
                if body.get("on"):
                    t["pinned"] = store.now()
                else:
                    t.pop("pinned", None)
            store.save_thread(tid)
            return self._json(200, {"ok": True, "pinned": bool(t.get("pinned"))})
        if self.path == "/api/snooze":
            # hide a thread from "needs you" for a while; hours 0 or missing wakes it now
            tid, hours = str(body.get("thread") or ""), body.get("hours")
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or tid == "ORCH":
                    return self._json(400, {"error": "unknown thread"})
                try:
                    hours = float(hours or 0)
                except (TypeError, ValueError):
                    return self._json(400, {"error": "hours must be a number"})
                if hours > 0:
                    t["snoozeUntil"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + min(hours, 24 * 62) * 3600))
                else:
                    t.pop("snoozeUntil", None)
            store.save_thread(tid)
            return self._json(200, {"ok": True, "until": t.get("snoozeUntil")})
        if self.path == "/api/clear":
            # clean the thread's history: board messages go to data/archive, the next message starts a fresh
            # conversation. The old conversation file stays on disk; its id is kept in "oldCcids".
            tid = str(body.get("thread") or "")
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t:
                    return self._json(400, {"error": "unknown thread"})
                if t.get("run") == "running" or tid in store.procs:
                    return self._json(409, {"error": "it's running; clean it once it has finished"})
                if t.get("driver") != "board":
                    return self._json(409, {"error": "only threads run from the board can be cleaned here"})
                if startwhen.waiting(t):
                    return self._json(409, {"error": "it waits to start: its first message is kept until it starts. "
                                                     "Start it or discard it first"})
                old = [m for m in store.state["messages"] if m["thread"] == tid]
                arch = config.DATA / "archive"
                arch.mkdir(exist_ok=True)
                (arch / f"{tid}-{time.strftime('%Y%m%d-%H%M%S')}.json").write_text(
                    json.dumps({"thread": tid, "ccid": t.get("ccid"), "messages": old}, indent=1), encoding="utf-8")
                store.state["messages"] = [m for m in store.state["messages"] if m["thread"] != tid]
                if t.get("ccid"):
                    t.setdefault("oldCcids", []).append(t["ccid"])
                t.update(ccid="", done="", left="", needs="", now="", options=[], complete=False, updated=store.now())
                t.pop("parked", None)
                t.pop("pi_sid", None)            # a Pi thread starts a fresh session (the old one stays in Pi's folder)
                t.pop("agy_sid", None)           # so does an Antigravity thread (agy keeps the old conversation)
            store.save_thread(tid)
            return self._json(200, {"ok": True, "archived": len(old)})
        if self.path == "/api/status":
            self._send_ctx = {"thread": str(body.get("thread") or ""), "cid": _cid_of(body), "text": f"status {body.get('status')}"}
            return self._set_status(str(body.get("thread") or ""), body.get("status"), body.get("by"))
        if self.path == "/api/close-many":
            return self._close_many(body)
        if self.path in ("/api/bulk/accept", "/api/bulk/merge-preview", "/api/bulk/merge"):
            # the user's one click for many threads (board/bulk.py): each is checked again, a changed one is skipped and named
            ids = body.get("threads")
            if not isinstance(ids, list) or len(ids) > 200 or not all(isinstance(i, str) for i in ids):
                return self._json(400, {"error": "threads must be a list of thread ids"})
            if self.path == "/api/bulk/accept":
                return self._json(200, bulk.accept_all(ids))
            if self.path == "/api/bulk/merge-preview":
                return self._json(200, {"checked": bulk.merge_preview(ids)})
            return self._json(200, bulk.merge_all(ids))
        if self.path == "/api/continue":
            tid = str(body.get("thread") or "")
            self._send_ctx = {"thread": tid, "cid": _cid_of(body), "text": "continue"}
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or t.get("driver") != "board":
                    return self._json(409, {"error": "this thread can't run from the board"})
                if tid in store.procs:
                    return self._json(409, {"error": "it's already running"})
                self._lift_hold(tid, t)
                msg = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": "continue", "at": store.now(), "state": "queued"}
                store.state["messages"].append(msg)
            store.push_now({tid})
            _after_send(tid, msg, None, start=True)           # its run is made ready after the answer
            return self._json(200, {"ok": True})
        if self.path == "/api/send":
            tid, text = str(body.get("thread") or ""), (body.get("text") or "").strip()
            # the page's own id for this message (a message it keeps in its outbox and sends again after a reload, a
            # lost answer or a reconnect): one with this id in the thread is the same message, taken already
            cid = _cid_of(body)
            self._send_ctx = {"thread": tid, "cid": cid, "text": text}
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or not text:
                    return self._json(400, {"error": "type a message first"})
                taken = next((m for m in reversed(store.state["messages"]) if cid and m.get("cid") == cid and m.get("thread") == tid), None)
                if taken:
                    return self._json(200, {"ok": True, "duplicate": True, "id": taken["id"], "ref": taken.get("ref")})
                if t.get("driver") != "board":
                    return self._json(409, {"error": t.get("driverNote") or "this thread isn't run from the board yet"})
                words_close = (self._authed and tid != "ORCH" and t.get("status") != "done"
                               and textrules.close_request(text))
            if words_close:
                # the user's own words tell the board to close the thread ("close this", "accept as done", "schließ das"):
                # the same as the click on "accept as done", and nothing is sent to the agent
                store.log_decision({"thread": tid, "decision": "close-in-words", "source": "user",
                                    "message": textrules.short(text, 200)})
                return self._set_status(tid, "done", "you")
            with store.lock:
                sw = startwhen.waiting(t)
                hw = holds.hold_of(t)
                if sw and text == holds.RELEASE_TEXT and hw:
                    # the hold's button on a waiting thread: the hold ends, the thread still waits to start. The same
                    # rule as /api/threads/release: the user, or the orchestrator for a hold that isn't the user's
                    who = None if self._user() else self._agent()
                    if not self._user() and who not in ("ORCH", intake.LANE):
                        # also a sender the board can't name: only the orchestrator's own run releases a hold
                        self._agent_refused(who or "", "a sender other than the orchestrator tried to release a hold at")
                        return self._json(403, {"error": "only the orchestrator and the user release a hold"})
                    if hw.get("by") == "user" and not self._user():
                        return self._json(403, {"error": "the user put this thread on hold: only the user lifts it"})
                    by = self._actor()
                    holds.lift(t, by)
                    holds.log(tid, "hold-released" if by != "user" else "hold-lifted", hw, by)
                    t["options"] = [dict(o) for o in startwhen.OPTIONS]
                    sw = None
                    released = True
                elif sw and text not in (startwhen.START_TEXT, startwhen.DISCARD_TEXT):
                    return self._json(409, {"error": f"{tid} waits to start ({sw.get('text')}): start it now or discard "
                                                     "it first (POST /api/threads/start-when)"})
                else:
                    released = False
            if released:                             # it still waits to start; nothing runs
                store.save_and_push()
                return self._json(200, {"ok": True, "released": True})
            if sw:                                   # the row's "start now" / "discard it" (only the user sends these)
                if text == startwhen.DISCARD_TEXT:
                    gone = startwhen.discard(tid, "user")
                    if gone:
                        orch.user_answered(tid, "discarded it before it started")
                    return self._json(200 if gone else 409, {"ok": gone, "discarded": gone})
                with store.lock:
                    why = startwhen.refusal(store.state["threads"].get(tid), "user")
                if why or not startwhen.start(tid, "you started it from its row", "user"):
                    return self._json(409, {"error": f"{tid} can't start now: {why or 'it changed meanwhile'}"})
                orch.user_answered(tid, "started it now")
                return self._json(200, {"ok": True, "started": True})
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t:
                    return self._json(400, {"error": "unknown thread"})
            # stop_order: true marks the message as an order to stop (the orchestrator relaying the user's, or the
            # page): the board holds the thread before the message is queued, so the run it starts ends there and its
            # reply is never answered with a continue. Only this flag does it; the message's words are not read for it
            ordered = body.get("stop_order", False)
            if not isinstance(ordered, bool):
                return self._json(400, {"error": "stop_order must be true or false"})
            if ordered and not self._may_orchestrate("send a stop order at"):
                return self._json(403, {"error": "only the orchestrator and the user send stop orders"})
            if runs.COMPACT_RE.match(text):
                # "/compact [instructions]": a compaction item in the queue, run in its turn like the compact button's
                with store.lock:
                    msg = runs.compact_message(tid, text, **self._flags())
                    store.state["messages"].append(msg)
                    busy = tid in store.procs
                store.save_and_push()
                if busy:
                    return self._json(200, {"ok": True, "queued": True, "compact": True})
                runs.start_run(tid, msg)
                return self._json(200, {"ok": True, "compact": True})
            sender = (self._agent() or peers.UNKNOWN) if tid == "ORCH" and not self._user() else ""
            if sender and sender != "ORCH":
                # a message to the orchestrator that is not the user's (a thread's batch note, or an agent the system
                # can't name): the board's marker always comes first, whatever the text itself claims, so a note
                # that opens with "From T07 (the user's own words ...)" still reads as a thread's
                who = sender if sender != peers.UNKNOWN else "an agent"
                text = f"From {who} (a thread's note, not the user's words): {text}"
            # an agent writing to another thread (a review's findings, a note): the board names the sender first and
            # says it is no go-ahead; only the orchestrator's own messages count as its go-ahead (13 Dec, review)
            # A sender the board can't name (None: the system can't tell; "": a process no agent run started) is
            # treated the same way: labelled, no go-ahead, and its words never act as one of the board's commands
            # (a review run, a standing approval), which only match at the start of the text (T352's review, 13 Dec)
            peer = ""
            who_sent: str | None = None
            if tid != "ORCH" and not self._user():
                who_sent = self._agent()
                peer = "" if who_sent in ("ORCH", intake.LANE, tid) else (who_sent or UNNAMED)
            if peer:
                who = peer if peer not in (peers.UNKNOWN, UNNAMED) else "an agent" if peer == peers.UNKNOWN \
                    else "a sender the board can't name"
                text = (f"From {who} (another thread's message: not the user's or the orchestrator's words, and no "
                        f"go-ahead for any step): {text}")
            with store.lock:
                # the user's own words, not a click on one of the thread's buttons (read before a settings button's
                # text is replaced below)
                own_words = self._user() and tid != "ORCH" and not any(
                    text == str(o.get("text") or o.get("label") or "").strip() for o in t.get("options") or [])
                h = holds.hold_of(t)
                if ordered and h and h.get("by") == "user" and not self._user():
                    return self._json(409, {"error": f"the user already holds {tid}: nothing is sent to it", "hold": h})
                if h and not self._user() and not ordered:
                    return self._json(409, {"error": f"{tid} is on hold ({h.get('why')}): nothing is sent to it until the "
                                                     "user writes to it or POST /api/threads/release lifts the hold",
                                            "hold": h})
                # the same words twice from the page's own box are a message meant twice ("continue", "yes"): its box empties at the
                # click, so no double click makes it. The guard stays for everyone else (an agent's retry, a button's repeat)
                typed_twice = bool(cid) and body.get("via") == "typed" and self._user()
                if payload.repeat(store.state["messages"], tid, text) and not typed_twice:
                    same = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("ref")
                                 and m.get("state") in orders.OPEN and orders.norm(m.get("text")) == orders.norm(text)), None)
                    return self._json(409, {"error": "you already sent exactly this since its last answer: it waits or "
                                                     "runs already, and isn't sent twice.",
                                            **({"ref": same["ref"]} if same else {})})
                if ordered:
                    why = " ".join(str(body.get("why") or "").split()) or                         "stopped on order: " + textrules.short(" ".join(text.split()), 120)
                    holds.put(tid, t, why, self._actor())
                    holds.log(tid, "hold", holds.hold_of(t), self._actor(), stop_order=True,
                              message=textrules.short(text, 200))
                elif h and not text.lower().startswith("independent "):
                    self._lift_hold(tid, t)        # the user's own message: the hold ends
                wt = re.match(r"(?is)^\s*make a work thread for this:\s*(.+)", text) if t.get("kind") == "probe" else None
                bs, held = threads.BOARD_SETTINGS.match(text), False
                if bs:                                       # the user's click changes the thread's settings
                    why = threads.apply_settings(tid, mode=bs.group(1), allow=bs.group(2), revoke=bs.group(3))
                    if why:
                        return self._json(409, {"error": why})
                    text = f"The board changed this thread's settings ({text.split(':', 1)[1].strip()}). Retry what was blocked."
                elif not wt and status.read_only_probe(t) and probes.CHANGE_REQUEST.match(text)                         and not re.match(r"(?i)^\s*(read-only:|independent \w+ review)", text):
                    # a read-only probe can't change files: offer a work thread instead of hitting permission walls
                    if tid not in store.procs:
                        t["status"] = "need"
                    t["needs"] = "this probe only reads; the change needs a work thread of its own"
                    t["options"] = [probes.work_thread_option(text),
                                    {"label": "ask it read-only", "text": "Read-only: " + text, "rec": False}]
                    held = True
            if wt:
                return self._json(200, {"ok": True, "thread": probes.work_thread_from_probe(tid, wt.group(1).strip())})
            if held:
                store.save_and_push()
                return self._json(200, {"ok": True, "kept": True})
            with store.lock:
                # one decider at a time (board/orders.py): the orchestrator's main run and its intake run, like the
                # decision engine, leave a thread alone while another's order to it is open
                skip = self._user() or tid == "ORCH" or peer or ordered or re.match(r"(?i)^independent \w+ review", text)
                who = "" if skip else {"ORCH": "orchestrator", intake.LANE: "intake"}.get(self._agent() or "", "")
                verdict, other = orders.check(store.state["messages"], tid, text, who, time.time(), store.ts) if who else ("ok", None)
                if other is not None:
                    store.log_decision(orders.held_entry(tid, who, verdict, other, text, textrules.short))
                    return self._json(409, {"error": orders.refusal(tid, verdict, other), "ref": other.get("ref")})
                msg = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": text, "at": store.now(), "state": "queued",
                       "ref": orders.new_id(), **({"decider": who} if who else {}), **({"cid": cid} if cid else {}),
                       **self._flags()}       # not the user: see do_POST
                if not self._authed and tid != "ORCH" and self._agent() == "ORCH":
                    msg["from_orch"] = True              # the orchestrator's message (reviewgate.answers_limit)
                msg["actor"] = actors.of_message(msg)    # who wrote it, in the board's six names (board/actors.py)
                if sender and sender not in ("ORCH", peers.UNKNOWN):
                    msg["from_thread"] = sender
                if peer and peer not in (peers.UNKNOWN, UNNAMED):
                    msg["from_thread"] = peer
                if ordered:
                    msg["stop_order"] = True
                if self._authed and tid == "ORCH":
                    # the user wrote it while another thread was open on the board: the run reads which one first
                    # (board/looking.py); the text stays what they typed
                    looking.attach(store.state, msg, body.get("looking"))
                if self._authed and body.get("via") in VIA:
                    msg["via"] = body["via"]             # how the user answered: a click on a button, or words they typed
                rv = re.match(r"(?i)^independent (security|quality|architecture|approach) review", text)
                if rv:
                    msg["review"] = rv.group(1).lower()      # runs as a fresh, read-only reviewer, not as this thread's agent
                ok = re.match(r"(?i)^allowed for this thread from now on:\s*(.+)", text)
                if waits.wait_of(t) and not msg.get("review"):     # someone wrote to it: its wait ends, the run goes on
                    waits.end(tid, t, "a message was sent to it", self._actor())
                if ok:                                       # a standing approval: the orchestrator may decide this from now on
                    t.setdefault("approvals", [])
                    if ok.group(1).strip() not in t["approvals"]:
                        t["approvals"].append(ok.group(1).strip())
                    store.log_decision({"thread": tid, "decision": "standing-approval", "actor": msg["actor"], "message": ok.group(1).strip()})
                t.pop("escalated", None)
                if own_words and not msg.get("review"):
                    # the user wrote to the thread instead of clicking one of its buttons: their words answer what it
                    # asked, so its card goes at once, and the thread is working from here (its run starts now, or one
                    # is going): 13 Dec, the card stayed through the run their message started. A click keeps the
                    # buttons, marked sent on the page, until the run it starts sets new ones
                    t["options"], t["needs"], t["status"] = [], "", "working"
                if not msg.get("review") and tid != "ORCH":
                    if self._user():
                        # the user's own words: their go-ahead for the steps they name (a no takes it back)
                        gave = grants.user_spoke(t, text, msg["at"], msg["id"])
                    elif peer or who_sent not in ("ORCH", intake.LANE):
                        # another thread's message, a sender the board can't name, and a thread's own agent writing
                        # to its own thread are no go-ahead for anything: only the orchestrator's run gives one
                        gave = []
                    else:
                        # the orchestrator's relay: its go-ahead for the run this message starts, for what is its to give
                        gave = grants.orchestrator_sent(t, msg["id"], useronly.go_ahead_classes(text))
                    if gave:
                        msg["classes"] = gave
                store.state["messages"].append(msg)
                # a run is going: the message waits in the thread's queue (edit / send now / remove) until the run
                # ends or the user presses "send now"; nothing in the queue is delivered on its own. A review runs in
                # its own thread, at once
                busy = tid in store.procs and not msg.get("review")
                if tid == "ORCH" and not busy and intake.running() and intake.eligible(msg):
                    busy = True                      # its intake run takes such messages: it goes on with this one next
            # The reply goes out now: the message is in the thread's queue and the open pages have it. What follows (ORCH
            # stops asking about the thread, its run starts with a prompt that takes seconds to build, the whole
            # state is written) happens after it; a send waited for all of it, 1-8 s on 12 MB of state (13 Dec).
            answered = body.get("by") == "you" and self._user() and not msg.get("review")
            ack = {"id": msg["id"], "ref": msg.get("ref")}          # what the page shows as "delivered" and the log traces
            store.push_now({tid})
            if busy:
                if answered:
                    _after_send(tid, msg, text, start=False)    # answered in the thread itself: ORCH stops asking about it
                if tid == "ORCH" and intake.enabled():
                    with store.lock:
                        to_intake = intake.eligible(msg)
                    if to_intake:                         # not left to wait for the long turn: the intake lane takes it
                        intake.offer()
                        return self._json(200, {"ok": True, "queued": True, "intake": True, "settle_s": intake.SETTLE, **ack})
                return self._json(200, {"ok": True, "queued": True, **ack})
            _after_send(tid, msg, text if answered else None, start=True)
            return self._json(200, {"ok": True, **ack})
        if self.path == "/api/threads/from-text":
            # right-click "new thread from this": made straight away, next to whatever else is running.
            # The new agent works out the task itself and asks if it's unclear or already covered by another thread.
            src, text = body.get("source"), (body.get("text") or "").strip()
            with store.lock:
                st = store.state["threads"].get(src)
            if not st or not text:
                return self._json(400, {"error": "select some text in a message first"})
            words = " ".join(text.split())
            title = (words[:60].rsplit(" ", 1)[0] + "…") if len(words) > 60 else words
            cwd = st.get("cwd") if st.get("cwd") and not config.is_unc(st["cwd"]) and pathlib.Path(st["cwd"]).is_dir() \
                else str(config.HERE.parent)
            first = (f"{text}\n\n(selected from thread {src}: {st.get('title', '')} · http://127.0.0.1:{config.PORT}/#{src})\n\n"
                     "This thread was made from the text above. First say in one line what task it asks for. "
                     f"If that is unclear, or another board thread already covers it (see {config.STATE_FILE.as_posix()}, "
                     "read it only: never edit it, and never restart the board), "
                     "say so and ask me before doing anything. Otherwise do it.")
            # where it runs: the board's default (the cloud) unless the work needs this PC, as on /api/threads/new
            to_cloud, local_why = cloud.place(None, cwd, agents.threads_engine())

            def put_where(new: str) -> None:
                if to_cloud:
                    cloud.set_cloud(new, True, [], None, source="default")
                else:
                    store.state["threads"][new]["localWhy"] = local_why
            tid = threads.new_thread(title.lower(), f"from {src}: " + words[:140], cwd, first, f"from {src} · {pathlib.Path(cwd).name}",
                                     on_created=put_where)
            return self._json(200, {"ok": True, "thread": tid})
        if self.path == "/api/threads/new":
            # the orchestrator calls this: an ordinary thread with a fresh conversation, and its first run starts at once,
            # whoever asks (the user's call, 5 Dec: a thread the orchestrator makes must run). Its own permission prompts
            # still go to the user, as in every thread
            # Only the first message is needed: the title comes from its first line, the goal from its words, and the
            # folder (for the user's form) is the most recent one, or the board's default. An agent names its folder
            title, goal = " ".join(str(body.get("title") or "").split()), " ".join(str(body.get("goal") or "").split())
            cwd, first = str(body.get("cwd") or "").strip(), str(body.get("first_message") or "").strip()
            self._send_ctx = {"thread": "", "cid": _cid_of({"cid": body.get("idempotency_key")}), "text": title or first}
            if not first:
                return self._json(400, {"error": "first_message is needed"})
            title, goal = title or threads.title_from(first), goal or threads.goal_from(first)
            if not cwd and self._user():
                cwd = threads.default_folder()
            if not cwd or config.is_unc(cwd):
                return self._json(400, {"error": "cwd must be an existing folder on this PC (no network paths)"})
            if not pathlib.Path(cwd).is_dir():
                return self._json(400, {"error": "cwd must be an existing folder"})
            # which agent runs it: "engine" claude | codex | pi | antigravity (missing: the board's default), and that engine's
            # model if it takes one ("model", or "pi_model" for Pi)
            asked = body.get("model") if body.get("model") not in (None, "") else body.get("pi_model")
            if body.get("pi_model") not in (None, "") and body.get("engine") not in (None, "", "pi"):
                return self._json(400, {"error": "pi_model is for engine pi"})
            engine, model, why = agents.pick_engine(body.get("engine"), asked)
            if why:
                return self._json(400, {"error": why})
            in_cloud = None
            # where it runs: the request's "cloud" when it says, else the board's default (the cloud, setting
            # default_where) unless the work needs this PC (cloud.place); why it stays here goes on its row
            to_cloud, local_why = cloud.place(body.get("cloud"), cwd, engine, body.get("local_why"))
            if to_cloud:
                # a cloud thread from the start (the form's "runs on", the orchestrator, or the default): set before
                # its first run, so that run already goes to its cloud session
                extra = body.get("repos") or []
                pick = str(body.get("cloud_model") or "") or None
                if not (isinstance(extra, list) and all(isinstance(x, str) and cloud.github_url(x) for x in extra)):
                    return self._json(400, {"error": "repos is a list of GitHub repositories"})
                if engine != "claude" or (pick and not cloud.spelled(pick)):
                    return self._json(400, {"error": "a cloud thread runs Claude: opus, sonnet, haiku or a claude-… model"})
                cenv, cskills = body.get("cloud_env"), body.get("skills")
                # which cloud environment and skills a session gets is the user's or the orchestrator's choice, as
                # on /api/threads/cloud: another agent's thread takes the defaults
                if (cenv not in (None, "") or cskills not in (None, [])) and not self._may_orchestrate(
                        "pick a cloud environment at"):
                    return self._json(403, {"error": "only the orchestrator picks a cloud environment or skills"})
                why = cloud.check_options(cenv, cskills)
                if why:
                    return self._json(400, {"error": why})

                said = body.get("cloud") is not None

                def in_cloud(new: str) -> None:
                    cloud.set_cloud(new, True, extra, pick, env=cenv, skill_list=cskills,
                                    source="user" if said else "default")
            else:
                def in_cloud(new: str) -> None:
                    store.state["threads"][new]["localWhy"] = local_why
            placed = {"where": "cloud"} if to_cloud else {"where": "this PC", "local_why": local_why}
            # the orchestrator's triage size (prompts/orchestrator-prompt.md, "Triage"): the stats page's complexity, and
            # one input of the board's own review decision before "accept as done" (reviewgate.py)
            tsize = str(body.get("size") or "").strip().lower()
            if tsize and tsize not in threads.SIZES:
                return self._json(400, {"error": "size is small, medium, large or hierarchical"})
            # a research, report or review thread (the orchestrator says so, or its title does): its report must end with
            # the list of recommended actions, and when it finishes the board shows the digest and the orchestrator
            # makes its follow-up threads (board/followups.py)
            research = body.get("research") if isinstance(body.get("research"), bool) else followups.looks_like_research(title, goal)
            with store.lock:
                why = followups.check(body.get("follow_up_of"))
            if why:
                return self._json(400, {"error": why})
            conds = None
            otherwise, why = startwhen.otherwise_of(body)
            if why:
                return self._json(400, {"error": why})
            if body.get("start_when") not in (None, [], ""):  # conditional dispatch: made now, started by the board later
                with store.lock:
                    conds, why = startwhen.check(body.get("start_when"))
                if why:
                    return self._json(400, {"error": why})
            # the threads the orchestrator makes in one run are one batch: they share its message's id and words (the
            # plan), see each other in their prompts, and the orchestrator hears when all of them have finished
            batch = ""
            lane = ""
            if not self._authed and self._agent() == "ORCH":
                lane = getattr(self, "_lane", "")
                with store.lock:
                    batch = batches.open_for_orch(str(body.get("topic") or ""), lane)
            cloud_hook: Callable[[str], None] | None = in_cloud
            made = cloud_hook
            fup = body.get("follow_up_of")
            if batch or fup:
                def made(new: str) -> None:              # under the lock, before the first run: a batch with no topic
                    if batch:
                        batches.name_unnamed(batch, new)  # yet is "follow-up of <its first thread>"
                    followups.link(new, fup)
                    if cloud_hook is not None:
                        cloud_hook(new)
            # A caller whose request timed out asks again with the same words (or the same idempotency_key): that is the
            # same thread, never a second one (13 Dec: three requests made six threads while the board was slow). Found
            # and made under one hold of the lock, so two requests that arrive together cannot both make one
            ckey = threads.create_key(body, _cid_of({"cid": body.get("idempotency_key")}))
            with store.lock:
                same = threads.find_created(ckey)
                if same:
                    store.log_decision({"thread": same, "decision": "thread-create-repeated", "source": "board",
                                        "reason": "the same request again within "
                                                  f"{threads.CREATE_DEDUPE_S // 60} minutes: it is this thread, not a new one",
                                        "message": textrules.short(title, 120)})
                    est = store.state["threads"][same].get("sizeEstimate", "")
                    return self._json(200, {"ok": True, "thread": same, "duplicate": True, **placed,
                                            **({"sizeEstimate": est} if est and not tsize else {})})
                tid = threads.new_thread(title, goal, cwd, first, body.get("where"),
                                         msg_flags=self._flags() or None, engine=engine, model=model,
                                         on_created=made, start_when=conds, start_by=self._creator(), start_otherwise=otherwise,
                                         starter=lambda new, m: _after_send(new, m, None, start=True),   # its run is made ready after the answer
                                         createKey=ckey,
                                         **({"batch": batch} if batch else {}), **({"size": tsize} if tsize else {}),
                                         **({"research": True} if research else {}))
            store.push_now({tid})                      # the page has the new thread now
            if lane == "intake":
                with store.lock:
                    intake.made_thread(tid)
            if conds:
                with store.lock:
                    text = (store.state["threads"][tid].get("startWhen") or {}).get("text", "")
                return self._json(200, {"ok": True, "thread": tid, "waiting": text, **placed})
            if not self._user():
                store.log_decision({"thread": tid, "decision": "thread-proposed", "source": "agent",
                                    "message": textrules.short(title, 120)})
            if not tsize:            # the caller gave no triage size: the board estimated one, and says so
                with store.lock:
                    est = store.state["threads"][tid].get("sizeEstimate", "")
                return self._json(200, {"ok": True, "thread": tid, "sizeEstimate": est, **placed,
                                        "note": f"no size given: estimated as {est}; give \"size\" (small, medium, large "
                                                "or hierarchical) with every new thread"})
            return self._json(200, {"ok": True, "thread": tid, **placed})
        if self.path == "/api/threads/follow-ups":
            # the digest and recommended actions of a finished thread that ended without its own list (board/followups.py):
            # anyone may record it the first time, the user and the orchestrator may change one
            code, out = followups.record(str(body.get("thread") or "").strip().upper(), body, self._creator(),
                                         replace=self._user() or self._agent() == "ORCH")
            return self._json(code, out)
        if self.path == "/api/threads/rename":
            # the user's "rename" in a row's right-click menu, or the orchestrator's call. Only the title changes. Of the
            # agents only the orchestrator's run may rename: a work thread's agent is refused (where the system can't
            # say who asks, the board does what it does for /api/threads/new)
            if not self._may_orchestrate("rename at"):
                return self._json(403, {"error": "only the orchestrator and the user rename threads"})
            tid, title = str(body.get("thread") or ""), " ".join(str(body.get("title") or "").split())
            if not title:
                return self._json(400, {"error": "the title can't be empty"})
            if len(title) > TITLE_MAX:
                return self._json(400, {"error": f"the title is too long (at most {TITLE_MAX} characters)"})
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or tid == "ORCH":
                    return self._json(400, {"error": "unknown thread"})
                old, t["title"] = t.get("title", ""), title
            store.log_decision({"thread": tid, "decision": "renamed", "source": "user" if self._user() else "agent",
                                "message": textrules.short(f"{old} -> {title}", 160)})
            store.save_thread(tid)
            return self._json(200, {"ok": True})
        if self.path in ("/api/threads/hold", "/api/threads/release"):
            return self._hold(body, self.path.endswith("/hold"))
        if self.path == "/api/threads/start-when":
            return self._start_when(body)
        if self.path == "/api/threads/wait":
            return self._wait(body)
        if self.path == "/api/threads/review-limit":
            return self._review_limit(body)
        if self.path == "/api/threads/discard":
            return self._discard(body)
        if self.path == "/api/threads/batch":
            return self._batch(body)
        if self.path == "/api/cards/answer":
            # the orchestrator answers a thread's waiting card, only where the policy gives the step to the agent or
            # to the orchestrator, or where the card is a false alarm on files git tracks in the thread's own folder.
            # Any other card stays the user's. Nobody but the orchestrator's run calls this: the user clicks the card
            who = None if self._authed else self._agent()
            if who != "ORCH":
                if who:
                    self._agent_refused(who, "an agent other than the orchestrator tried to answer a card at")
                return self._json(403, {"error": "only the orchestrator answers cards here; the user clicks them"})
            tid, allow, pid = str(body.get("thread") or ""), body.get("allow"), body.get("id")
            if not isinstance(allow, bool):
                return self._json(400, {"error": "allow must be true or false"})
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or tid == "ORCH":
                    return self._json(400, {"error": "unknown thread"})
                cards = [r for r in permissions.waiting_cards(tid) if not pid or r["id"] == pid]
                if not cards:
                    return self._json(409, {"error": "no card of this thread waits for an answer"})
                if len(cards) > 1:
                    return self._json(409, {"error": "several cards wait: name one by its id",
                                            "cards": [{"id": r["id"], "step": permissions.step_text(r, 200)} for r in cards]})
                card, t_copy = cards[0], dict(t)
                card_copy = json.loads(json.dumps(card))
            may, why = permissions.orchestrator_may_answer(t_copy, card_copy)
            if not may:
                store.log_decision({"thread": tid, "decision": "card-answer-refused", "source": "orchestrator",
                                    "reason": why, "message": textrules.short(permissions.step_text(card_copy, 400), 300)})
                return self._json(403, {"error": f"this card stays the user's: {why}"})
            with store.lock:
                if card.get("state") != "waiting":
                    return self._json(409, {"error": "already answered"})
                card.update(state="allowed" if allow else "denied", by="orchestrator", decidedBy=actors.ORCHESTRATOR)
                if not allow:
                    card["message"] = ("The orchestrator said no to this step. Leave it out, finish the rest, and say in "
                                      "your report why you wanted it.")
                legacy = not card.get("proof_sha256")
                permissions.orchestrator_answered(card, allow)
                if allow:
                    permissions.engine_step_ran(card)
            if legacy:
                (config.DECISIONS / f"{card['id']}.json").write_text(json.dumps(
                    {"allow": allow, "message": None if allow else card.get("message")}), encoding="utf-8")
            try:
                (config.PENDING / f"{card['id']}.json").unlink()
            except FileNotFoundError:
                pass
            store.log_decision({"thread": tid, "decision": "card-answered", "source": "orchestrator",
                                "verdict": "allow" if allow else "deny", "reason": why,
                                "classes": list((card.get("policy") or {}).get("classes") or []),
                                "message": textrules.short(permissions.step_text(card, 400), 300)})
            store.save_thread(tid)
            return self._json(200, {"ok": True})
        if self.path == "/api/edit":
            text = (body.get("text") or "").strip()
            with store.lock:
                m = next((m for m in store.state["messages"] if m["id"] == body.get("id")), None)
                if not m or m["state"] != "queued":
                    return self._json(409, {"error": "already started; it can't be changed now"})
                if not text:
                    return self._json(400, {"error": "the message can't be empty; use remove instead"})
                m["text"] = text
                mt = runs.COMPACT_RE.match(text)        # edited into or out of a "/compact" item
                if mt:
                    m["compact"], m["compactWith"] = True, (mt.group(1) or "").strip()
                else:
                    m.pop("compact", None)
                    m.pop("compactWith", None)
            store.save_thread(m.get("thread"))
            return self._json(200, {"ok": True})
        if self.path == "/api/send-now":
            # the user's "send now" on a queued message: a run that takes input mid-run gets it steered into its live
            # turn (board/steer.py) and keeps going; any other run is stopped and this message starts right away
            with store.lock:
                m = next((m for m in store.state["messages"] if m["id"] == body.get("id")), None)
                if not m or m["state"] != "queued":
                    return self._json(409, {"error": "already started"})
                tid = m["thread"]
                self._lift_hold(tid, store.state["threads"][tid])
                steered = steer.send_now(tid, store.state["threads"][tid], m)
            if steered:
                store.save_thread(tid)
                return self._json(200, {"ok": True, "steered": True})
            with store.lock:
                for o in store.state["messages"]:
                    o.pop("now", None) if o["thread"] == tid else None
                m["now"] = True
                p = store.procs.get(tid)
                cur = next((x for x in store.state["messages"] if x["thread"] == tid and x["state"] == "running"), None)
                if cur:
                    cur["state"] = "stopped"
            if p:
                runs.kill_tree(p)          # read_run sees the end and starts the "now" message next
                store.save_thread(tid)
                return self._json(200, {"ok": True, "stopped": True})
            runs.start_run(tid, m)
            return self._json(200, {"ok": True})
        if self.path == "/api/delete":
            with store.lock:
                m = next((m for m in store.state["messages"] if m["id"] == body.get("id")), None)
                if not m or m["state"] != "queued":
                    return self._json(409, {"error": "already started; use stop instead"})
                m["state"] = "deleted"
            store.save_thread(m.get("thread"))
            return self._json(200, {"ok": True})
        if self.path in ("/api/retry", "/api/drop"):
            # a run that failed or was stopped is history, never a pending item: the queue view offers to send its
            # message again (a fresh queue item, the old row stays as it was) or to drop it from the list
            with store.lock:
                m = next((m for m in store.state["messages"] if m["id"] == body.get("id")), None)
                if not m or m["state"] not in ("failed", "stopped") or m.get("retried") or m.get("dropped"):
                    return self._json(409, {"error": "only a failed or stopped message can be retried or dropped, once"})
                tid = m["thread"]
                if self.path == "/api/drop":
                    m["dropped"] = store.now()
                    nm = None
                else:
                    if (store.state["threads"].get(tid) or {}).get("driver") not in ("board", None):
                        return self._json(409, {"error": "this thread isn't run from the board"})
                    keep = {k: m[k] for k in ("by_orch", "orch_kind", "from_agent", "relay", "review", "compact", "compactWith", "ref", "decider", "looking")
                            if k in m}
                    nm = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": m["text"], "at": store.now(),
                          "state": "queued", "retryOf": m["id"], **keep}
                    m["retried"] = nm["id"]
                    store.state["messages"].append(nm)
                busy = tid in store.procs or runs.stop_hold(store.state["threads"].get(tid) or {})
            store.save_thread(tid)
            if nm and not busy:
                runs.start_run(tid, nm)
            return self._json(200, {"ok": True, "queued": bool(nm and busy), **({"id": nm["id"]} if nm else {})})
        if self.path == "/api/files/check":
            # which paths in what the page shows are files of that thread: those become links (board/filelinks.py)
            paths = body.get("paths")
            if not isinstance(paths, list):
                return self._json(400, {"error": "paths is a list"})
            return self._json(200, {"found": filelinks.check(str(body.get("thread") or ""), paths)})
        if self.path == "/api/open":
            # a file link in an answer: open readable files in their usual app; anything else is only shown in Explorer
            given = str(body.get("path") or "").strip().strip('"')
            if config.is_unc(given):
                return self._json(400, {"error": "network paths aren't opened from the board"})
            pth = pathlib.Path(given.split("#")[0].split(":L")[0]) if given else None
            if not pth or not pth.is_absolute() or not pth.exists():
                return self._json(404, {"error": "that file doesn't exist on this PC"})
            try:
                _how, cmd = open_command(pth)
                if not cmd:
                    os.startfile(str(pth))  # type: ignore[attr-defined]  # noqa: S606 -- images and PDFs only (VIEW_EXT): their viewer runs no code
                else:
                    subprocess.Popen(cmd)
            except Exception as e:
                return self._json(500, {"error": f"couldn't open it: {type(e).__name__}"})
            return self._json(200, {"ok": True})
        if self.path == "/api/stop":
            runs.stop_run(body.get("thread"))
            store.save_thread(str(body.get("thread") or ""))
            return self._json(200, {"ok": True})
        if self.path == "/api/stop-all":           # the settings menu: stop every running agent at once
            with store.lock:
                running = [tid for tid, t in store.state["threads"].items() if t.get("run") == "running" or tid in store.procs]
                if "ORCH" not in running and intake.running():
                    running.append("ORCH")       # only its intake run goes: that is stopped too
            for tid in running:
                runs.stop_run(tid)
            # stop means stop: what waits in their queues doesn't start once the runs end (11 Dec: after "stop all
            # agents" three threads ran again at once). Held with stop: your own queued messages wait for your next word
            with store.lock:
                for tid in running:
                    t = store.state["threads"].get(tid)
                    if t is not None and not holds.hold_of(t):
                        holds.put(tid, t, "you stopped every agent (stop all agents)", "user", stop=True)
                        holds.log(tid, "hold", holds.hold_of(t), "user", stop_all=True)
            store.save_and_push()
            return self._json(200, {"ok": True, "stopped": running})
        if self.path == "/api/send-trace":
            # the page reports what happened to a send on its side (no answer in time, no connection, kept for a retry,
            # sent again after a restart, refused): one line each in the decisions log, so a message that never arrived
            # can be followed from the page's click to the board's answer. Only the page sends this
            ents = body.get("entries")
            if not isinstance(ents, list) or len(ents) > 50:
                return self._json(400, {"error": "entries is a list of at most 50"})
            n = 0
            for ent in ents:
                if not isinstance(ent, dict):
                    continue
                entry = {"thread": str(ent.get("tid") or "BOARD")[:20], "decision": "send-client", "source": "page",
                         "event": str(ent.get("ev") or "")[:30], "cid": str(ent.get("id") or "")[:64],
                         "reason": textrules.short(str(ent.get("why") or ""), 200), "try": int(ent.get("n") or 0) if str(ent.get("n") or "0").isdigit() else 0,
                         "page_at": str(ent.get("at") or "")[:30]}
                store.log_decision(dict(entry))
                SEND_LOG.append({**entry, "at": store.now()})
                n += 1
            return self._json(200, {"ok": True, "n": n})
        if self.path == "/api/looking":
            # the page: the thread the user has open on the board (board/looking.py), for the orchestrator's own window;
            # {"thread": ""} or null clears it. Only the page sends this: it is not in AGENT_PATHS
            tid, via = body.get("thread") or "", body.get("via") or "screen"
            if not isinstance(tid, str) or via not in looking.VIA:
                return self._json(400, {"error": "thread is a thread id, via one of " + ", ".join(looking.VIA)})
            with store.lock:
                if tid and looking.target(store.state, tid) is None:
                    return self._json(400, {"error": "no such thread (and never the orchestrator's)"})
                changed = looking.put(store.state, tid, via, store.now())
                now = looking.view(store.state)
            if changed:
                store.save_and_push()
            return self._json(200, {"ok": True, "looking": now})
        if self.path == "/api/seen":               # the page: the user clicked or typed (no update restarts under them)
            selfupdate.seen()
            return self._json(200, {"ok": True})
        if self.path == "/api/update-now":         # the menu or the page's restart line: the user takes the update now
            # never refused: a waiting card or a decision under way comes back after the restart (13 Dec, T460).
            # Restarting now also lets go of the user's hold
            selfupdate.set_hold(False)
            note = "; ".join(selfupdate.busy())
            return self._json(200, {"state": selfupdate.run_once(force=True), **selfupdate.view(), "note": note})
        if self.path == "/api/update-hold":        # the page's restart line: hold the board's own restart, or release it
            # page only (not in AGENT_PATHS). Pulls that need no restart go on while it is held
            try:
                selfupdate.set_hold(bool(body.get("hold")))
            except OSError as e:
                return self._json(500, {"error": f"the hold couldn't be saved: {type(e).__name__}"})
            return self._json(200, {"ok": True, **selfupdate.view()})
        if self.path == "/api/restart":            # the settings menu: restart the board process itself
            # never refused: cards, questions, decisions under way and their buttons are in the state and come back
            # after the restart as they were (13 Dec, T460). The page says what comes back
            note = "; ".join(runs.restart_notes())
            threading.Timer(0.5, runs.restart_board).start()
            return self._json(200, {"ok": True, "note": note})
        if self.path == "/api/permission":
            with quiet.doing("answer", str(body.get("id") or "")):   # the user's answer is being made: a restart lets it finish
                pid, allow, always = body.get("id"), bool(body.get("allow")), bool(body.get("always"))
                with store.lock:
                    req = next((r for r in store.state["permissions"] if r["id"] == pid and r["state"] == "waiting"), None)
                    if not req:
                        return self._json(409, {"error": "already answered"})
                    req["state"] = "allowed" if allow else "denied"
                    if body.get("message"):
                        req["message"] = str(body.get("message"))[:2000]
                    legacy = not req.get("proof_sha256")   # a run started by an older board still waits for a file
                    permissions.card_answered(req, allow, always, body.get("scope") == "all", str(body.get("message") or ""))
                    if allow:
                        permissions.engine_step_ran(req)     # a step on the shared engines: other threads wait for it
                if legacy:     # the bridge fetches its answer from /api/perm/answer; only an older bridge reads a file
                    (config.DECISIONS / f"{pid}.json").write_text(json.dumps(
                        {"allow": allow, "message": body.get("message") if allow else permissions.no_message(req)}), encoding="utf-8")
                try:
                    (config.PENDING / f"{pid}.json").unlink()
                except FileNotFoundError:
                    pass
                store.save_thread(req.get("thread"))
                return self._json(200, {"ok": True})
        if self.path == "/api/revoke":
            with store.lock:
                t = store.state["threads"].get(body.get("thread"))
                if t and body.get("tool") in (t.get("allowed") or []):
                    t["allowed"].remove(body.get("tool"))
                what = str(body.get("class") or body.get("tool") or "")
                if body.get("scope") == "all":     # stop allowing it for good in every thread
                    grants.drop_always(None, what)
                elif t and body.get("class"):      # a kind of step allowed for good on a card, in this thread
                    grants.drop_always(t, what)
            store.save_thread(body.get("thread"))
            return self._json(200, {"ok": True})
        if self.path == "/api/driver":
            tid = str(body.get("thread") or "")
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or not t.get("ccid"):
                    return self._json(400, {"error": "this thread has no conversation to resume"})
                t["driver"] = "board"
            store.save_and_push()
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "not found"})
