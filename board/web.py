"""The HTTP side: the board page, the API routes (class H) and server-sent events. Only on 127.0.0.1."""
import copy
import logging
import gzip
import hashlib
import hmac
import json
import os
import pathlib
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from http import cookies as _cookies
from http.server import BaseHTTPRequestHandler
from typing import Any
from collections.abc import Callable
from . import actor, db, filelinks, resources, thread_ids
from . import adopt, mobile_auth, pagefiles, quiet
from . import capabilities, local_worktree, session_attach
from . import cloudend
from . import federation_guard
from . import provisioner
from . import cycle, measurements, scorecard, statscache, threadcontrol
from . import agents, batches, brief, cleanup, cloud, config, conv_links, decision_models, decisions, discard, events, followups, grants, holds, intake, multi_orch, openwork, orch, orders, payload, peers, periods, relay, result_cards, runsettings, permissions, policy, probes, reviewgate, rounds, runs, scratch, selfupdate, startwhen, status, steer, stats, store, super_agent, tags, tailnet, taint, textrules, threads, trunk_webhooks, usage, waits
from .engines.caps import ANTIGRAVITY, CLAUDE, CODEX, FIXTURE, PI

SENDER_LIMIT = 64
GLOBAL_LIMIT = 512
ORIGINS = {f"http://127.0.0.1:{config.PORT}", f"http://localhost:{config.PORT}"}
HOSTS = {f"127.0.0.1:{config.PORT}", f"localhost:{config.PORT}"}   # any other Host header is a DNS-rebinding page: refused, also for reads
# No sign-in (4 Dec, the user's call): opening the board page hands the browser the session cookie. The cookie
# marks requests from the board page apart from agents' curl calls (which carry none), so agents' messages stay marked
# as theirs. An agent can't get it or use it: the operating system says which process asks (board/peers.py), and a
# process that descends from a running agent run gets no cookie, and a cookie it shows counts for nothing. Websites
# stay out: the Host check (DNS rebinding), the Origin check on every POST, and
# SameSite=Strict, so another site's request never carries the cookie.
# The user's own assistant session (a Claude desktop session, a terminal they started) has no cookie and is no board run:
# scripts/relay.py signs each request with a driver credential. Relay messages always identify a supervisor.
# For typed messages, a cookie also requires an OS-verified browser peer. See docs/relay.md.
# The cookie carries the port in its name: browsers keep cookies per host, not per port, so two boards on this PC (a
# test board beside the real one) would otherwise overwrite each other's and sign each other's page out.
COOKIE = f"board_session_{config.PORT}"
# The session lives on the server: the board's one session secret (config.SESSION) is good for SESSION_LIFETIME from
# when it was made, across restarts (its start time is kept beside it in runtime/cookie-lifetime.json, under a digest of
# the secret, never the secret itself). After that, or after POST /logout, the board makes a new secret: every copy of
# the old cookie counts for nothing, and the page reloads and gets the new one (there is no sign-in to repeat).
SESSION_LIFETIME = max(1, int(os.environ.get("BOARD_SESSION_LIFETIME_S") or 7 * 86400))
_session_lock = threading.Lock()
_session_issued: dict[str, Any] = {}


def _session_file() -> pathlib.Path:
    return config.DATA / "runtime" / "cookie-lifetime.json"


def session_issued() -> float:
    """When the current session secret was made (epoch seconds): kept for the secret a restart handed on, else now."""
    digest = hashlib.sha256(config.SESSION.encode()).hexdigest()
    with _session_lock:
        if _session_issued.get("digest") == digest:
            return float(_session_issued["at"])
        at = None
        try:
            saved = json.loads(_session_file().read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("digest") == digest:
                at = float(saved["issued"])
        except (OSError, ValueError, TypeError, KeyError):
            pass
        if at is None:
            at = time.time()
            try:
                _session_file().parent.mkdir(parents=True, exist_ok=True)
                _session_file().write_text(json.dumps({"digest": digest, "issued": at}), encoding="utf-8")
            except OSError:
                pass
        _session_issued.update(digest=digest, at=at)
        return at


def session_left() -> int:
    """Seconds the current session has left (0 once it ran out)."""
    return max(0, int(session_issued() + SESSION_LIFETIME - time.time()))


def end_session(why: str) -> None:
    """Invalidate the session on the server: a new secret, so the cookie every browser holds counts for nothing."""
    with _session_lock:
        config.SESSION = secrets.token_urlsafe(32)
        _session_issued.clear()
    session_issued()
    store.log_decision({"thread": "BOARD", "decision": "session-ended", "reason": why})
_STATS_CACHE: dict[Any, tuple[float, dict[str, Any]]] = {}
_STATS_LOCK = threading.Lock()
_STATS_TTL = 60.0


def _stats_payload(period: str, by: str, filters: dict[str, list[str]], facts=None) -> dict[str, Any]:
    with _STATS_LOCK:
        if facts is None and not store.CANARY:
            usage.ensure_backfill()
        # Run and decision logs are appended independently of state saves.
        versions: list[tuple[int, int] | None] = []
        for path in (usage.LEDGER, store.DECISIONS_LOG):
            try:
                st = path.stat()
                versions.append((st.st_mtime_ns, st.st_size))
            except OSError:
                versions.append(None)
        cache_key = (period, by, tuple((d, tuple(filters[d])) for d in usage.DIMS),
                     payload.feed.stats_version, *versions, facts["version"] if facts else None)
        hit = _STATS_CACHE.get(cache_key)
        if hit and time.monotonic() - hit[0] < _STATS_TTL:
            return hit[1]
        if facts is None:
            out = usage.stats(period, by, filters)
            out.update(metrics=stats.report(period, filters), usage=usage.summary_with_compaction(), cleanup=cleanup.totals())
        else:
            data = facts["stats"]
            if facts["inSig"][0] != payload.feed.stats_version:
                # A permission changed since the build: the builder picks it up in the background (woken here), the
                # request answers from the last build at once instead of gathering the metrics again on this thread.
                statscache.viewed()
            out = usage.stats(period, by, filters, facts["runs"], facts["at"])
            out.update(metrics=stats.report(period, filters, data, facts["at"], facts["legacy"]),
                       usage=facts["usage"], cleanup=facts["cleanup"])
        if len(_STATS_CACHE) > 24:
            _STATS_CACHE.clear()
        _STATS_CACHE[cache_key] = (time.monotonic(), out)
    return out


STATS_WARM_DELAY_S = 90.0   # after a start: the page reconnects and reloads first, the stats warm-up waits


def warm_stats(delay: float | None = None) -> None:
    """Pre-warm backfill and the default stats view in the background so the first click on stats is instant. Waits
    STATS_WARM_DELAY_S first: the warm-up parses the whole decisions log and the state for seconds of pure Python, and
    right after a start (every self-update restarts the board) it made the page's own requests wait for the GIL; the
    cookie handoff took 2-3 s on a 1,200-thread board. Opening the stats before then starts the builder at once."""
    wait = STATS_WARM_DELAY_S if delay is None else delay
    if wait > 0:
        time.sleep(wait)
    try:
        usage.summary()
        statscache.start()
        # The builder precomputes the default scorecards without a competing ledger scan.
    except Exception as error:
        logging.getLogger(__name__).warning("warm_stats failed (%s)", type(error).__name__)


# The only POST endpoints a caller without the session may use (ORCH's curl, helper scripts): sending a message (marked
# as an agent's, never the user's), making a thread (its first run starts at once), renaming one (the orchestrator's
# only: see /api/threads/rename), answering a thread's card where the policy lets the orchestrator (see
# /api/cards/answer), holding a thread and releasing it (the orchestrator's only: see /api/threads/hold), changing,
# starting or discarding a thread that waits to start (the orchestrator's only: see /api/threads/start-when), the
# orchestrator's repository rules (see /api/policy/repo-rules), and the permission bridge's question (accepted only
# from the run it names: see /api/perm/ask, and the command hook's look at what is approved: /api/perm/peek).
UNNAMED = "-"         # a message to a thread whose sender the board can't name (no agent run, or no lookup)
# The only reads open without the session: the stats' period numbers and baselines (board/periods.py). Counts and spend
# only, never what a thread or run said, so agents (the orchestrator, a thread comparing periods) can read them;
# the board's own GitHub call counts and limits (board/ghcalls.py); non-sensitive server health (/api/health); and the
# housekeeping's jobs, their last runs and actions (board/housekeeping.py: names, counts and reasons, no thread text).
AGENT_READS = {"/api/stats/period", "/api/stats/compare", "/api/stats/baselines", "/api/github", "/api/health",
               "/api/housekeeping", "/api/metrics/feedback/boundaries", "/api/metrics/feedback/report",
               "/api/metrics/feedback/federated"}
# Read-only context the page and the board's own agent runs may read (never a caller the board can't name): the private
# context index, read on demand (board/context_layer.py), and the capability profile catalog (board/capabilities.py).
CONTEXT_READS = {"/api/context/index", "/api/capabilities"}
# how the page says the user answered: a click on a button of the board, or words typed into the text box
VIA = ("button", "typed")
# read-only: one orchestrator conversation a thread links to (board/conv_links.py). The page, a signed relay and the board's
# own agents may read it; no other page route is open to agents by this.
CONTEXT_READ = "/api/context/conversation"
AGENT_PATHS = {"/api/orch/view", "/api/send", "/api/threads/new", "/api/threads/rename", "/api/cards/answer", "/api/perm/ask", "/api/perm/peek",
               "/api/threads/hold", "/api/threads/release", "/api/policy/repo-rules", "/api/threads/start-when",
               "/api/threads/wait", "/api/threads/cloud", "/api/threads/engine", "/api/threads/batch", "/api/threads/review-limit",
               "/api/threads/discard", "/api/stats/baseline", "/api/threads/follow-ups", "/api/threads/covered", "/api/control",
               "/api/orchestrators/spawn", "/api/threads/profile", "/api/threads/tags", "/api/super/inbox",
               "/api/metrics/feedback/evaluate"}
_THREAD_CARDS_RE = re.compile(r"^/api/threads/([^/]+)/cards$")
_THREAD_TAGS_RE = re.compile(r"^/api/threads/([^/]+)/tags$")
_ROUTE_RE = re.compile(r"^/api/routes/([a-z0-9][a-z0-9-]{0,39})(?:/(run|ack|report|runs))?$")
_CARD_SETTLE_RE = re.compile(r"^/api/cards/([^/]+)/settle$")
_ORCH_RETIRE_RE = re.compile(r"^/api/orchestrators/([^/]+)/retire$")
AGENT_ONLY = ("agents use /api/send, /api/threads/new, /api/threads/rename, /api/threads/follow-ups and /api/cards/answer (the orchestrator also "
              "/api/threads/hold, /api/threads/release, /api/threads/start-when, /api/threads/wait, /api/threads/batch, "
              "/api/threads/review-limit, /api/threads/discard, /api/threads/covered, /api/stats/baseline, /api/control, "
              "/api/policy/repo-rules, /api/threads/cloud, /api/threads/engine and /api/threads/profile; agents read "
              "/api/context/index and /api/capabilities); everything else on the "
              "board is the user's")
TITLE_MAX = 120
# The few page controls an assistant session that signs with its own relay credential (board/relay.py) may use, in its
# own name: recorded as by supervisor:<via>, never as the user. Everything else of the
# page (merges and their go-aheads, permission cards and grants, policy and settings, the user's go-ahead buttons)
# stays the page's. (Switching a thread's engine is already open to it: /api/threads/engine is in AGENT_PATHS.)
RELAY_ACTIONS = frozenset({
    "/api/status",                                     # close or reopen one thread
    "/api/stop",                                       # stop one thread's run (a cloud one in its session too)
    "/api/continue",                                   # continue an idle thread
    "/api/threads/cloud-request/abandon",              # retire a stuck native cloud request
    "/api/engines/back",                               # an engine is back before its reset
    "/api/control",                                    # thread control: start, stop, hold, re-dispatch, report
    "/api/orchestrators/spawn",                        # spawn a scoped batch orchestrator
    "/api/threads/tags",                               # set, add or remove a thread's project tags
    "/api/super/tick",                                 # run a Super supervisor cycle
    "/api/super/mode",                                 # switch Super supervisor mode (shadow/active)
    "/api/super/inbox",                                # report to Super as an orchestrator (or the board)
    "/api/super/chat",                                 # write to Super in the primary channel
    "/api/super/chat/fork",                            # fork the Super conversation into an isolated branch
    "/api/super/orchestrators/spawn",                  # have Super spawn 1..N local or cloud orchestrators
    "/api/supervisor/handover/check",                  # evaluate supervisor handover readiness
    "/api/supervisor/handover/trigger",                # trigger supervisor handover and acquire lock
    "/api/threads/profile",                            # an idle thread's capability profile
    "/api/morning-report/generate",                    # make a fresh morning PR report
    "/api/morning-report/action",                      # a morning report quick action: merge, retry, close, snooze
    "/api/metrics/feedback/evaluate",                  # run the post-release metrics evaluation
})


def _is_agent_path(path: str) -> bool:
    clean = path.split("?", 1)[0]
    return clean in AGENT_PATHS or bool(_ORCH_RETIRE_RE.match(clean)) or bool(_THREAD_TAGS_RE.match(clean))


def _is_relay_path(path: str) -> bool:
    clean = path.split("?", 1)[0]
    return (clean in RELAY_ACTIONS or bool(_CARD_SETTLE_RE.match(clean)) or bool(_ORCH_RETIRE_RE.match(clean))
            or bool(_THREAD_TAGS_RE.match(clean)))


def relay_may(path: str, body: dict[str, Any]) -> bool:
    """Whether a verified relay may make this page-only request (RELAY_ACTIONS)."""
    return _is_relay_path(path) and (path != "/api/status" or body.get("status") in ("done", "need"))


AGENT_PAGE = (f"<p>The board answers this program as an agent: {AGENT_ONLY}.</p><p>A browser that an agent run started "
              "(to open a link while the browser was closed) counts as that agent: a program could drive it. Close "
              "every window of this browser and open it again yourself.</p>")
AGENT_BODY_MAX = 1024 * 1024
# a thread held by an older board (new threads are no longer held) starts or goes away only by these two buttons
HELD_START, HELD_DISCARD = (o["text"] for o in threads.HELD_OPTIONS)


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
        return not _is_agent_path(path)
    text = str(body.get("text") or "").strip()
    # a standing approval ("Allowed for this thread from now on: ...") lets the orchestrator decide more by itself;
    # so do thread settings ("Board settings: …"), making a work thread from a probe, and starting a held thread
    return bool(re.match(r"(?i)^\s*(allowed for this thread from now on|board settings|make a work thread for this):", text)) \
        or text in (HELD_START, HELD_DISCARD, startwhen.START_TEXT, startwhen.DISCARD_TEXT)


needs_token = needs_user          # the old name


STATIC = {**{f"/static/fonts/{name}.ttf": (f"fonts/{name}.ttf", "font/ttf")
             for name in ("dm-sans", "jetbrains-mono", "newsreader")},
          "/static/board.js": ("board.js", "text/javascript; charset=utf-8"),
          "/static/board.css": ("board.css", "text/css; charset=utf-8"),
          "/static/favicon.svg": ("favicon.svg", "image/svg+xml"),
          "/static/favicon.ico": ("favicon.ico", "image/x-icon"),
          "/favicon.ico": ("favicon.ico", "image/x-icon")}     # browsers also ask for this one by themselves

UPLOAD_MAX = 25 * 1024 * 1024


def _aliases() -> dict[str, str]:
    with store.lock:
        return {t["uuid"]: code for code, t in store.state["threads"].items() if t.get("uuid")}


def _code(value: str) -> str:
    return _aliases().get(value.lower(), value) if len(value) == 36 else value


def _str_field(body: dict[str, Any], key: str) -> str:
    value = body.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _local_path(path: str) -> bool:
    return "\0" not in path and not config.is_unc(path) and not config.is_unc(os.path.realpath(path))


_send_locks: dict[str, threading.Lock] = {}


def _orch_fast_route(tid: str, msg: dict[str, Any] | None) -> dict[str, Any] | None:
    """Immediate, non-blocking routing for a busy ORCH: parallel intake or live auto-steer for real user messages.
    Internal machine events (Events, Review round) and agent messages stay queued for the main lane."""
    if tid != "ORCH" or msg is None:
        return None
    stopping_promoted = False
    with store.lock:
        if msg.get("state") != "queued":
            return None
        t = store.state["threads"].get(tid)
        if not t or not (tid in store.procs or t.get("run") == "running" or intake.running()):
            return None
        if t.get("stopping"):
            # Main run is already stopping: never steer into a dying runner or defer behind a 12 s intake timer.
            # Promote real user messages so they start immediately the instant the stopping run finishes.
            if steer.is_user_message(msg):
                msg["now"] = True
                stopping_promoted = True
            else:
                return None
        else:
            try_intake = intake.enabled() and intake.eligible(msg)
            snap = dict(t)
    if stopping_promoted:
        store.save_and_push()
        return None
    # Check engine availability and warm skill refs outside store.lock (never hold store.lock across subprocess I/O).
    use_intake = try_intake and intake.can_intake(snap)
    if not use_intake and steer.is_user_message(msg):
        agents.skill_refs(snap, str(msg.get("text") or ""))
    steered = False
    with store.lock:
        if msg.get("state") != "queued":
            return None
        t = store.state["threads"].get(tid)
        if not t or t.get("stopping") or not (tid in store.procs or t.get("run") == "running" or intake.running()):
            return None
        if use_intake:
            msg.pop("notifyOrch", None)
            immediate = steer.is_user_message(msg) and intake.USER_SETTLE <= 0
            if immediate:
                # Intake-only flag: skip the settle window without jumping the main lane's queue order (a queued
                # /compact or an earlier message must still go first if intake cannot take this one).
                msg["intakeNow"] = True
            intake.offer(immediate=immediate)
            return {"intake": True, "settle_s": 0 if immediate else intake.SETTLE}
        if steer.auto_steer_orch(t, msg):
            msg.pop("notifyOrch", None)
            steered = True
    if steered:
        store.save_and_push()
        return {"steered": True}
    return None


def _after_send(tid, msg):
    fast = _orch_fast_route(tid, msg)
    if fast is not None:
        return fast
    with store.lock:
        guard = _send_locks.setdefault(tid, threading.Lock())

    def work():
        with guard:
            try:
                from . import delivery
                with store.lock:
                    answers = [(m, m["text"]) for m in store.state["messages"]
                               if m.get("principal") == "user" and m.get("notifyOrch") and m["thread"] == tid]
                for answer, text in answers:
                    orch.user_answered(tid, text, queued=answer)
                fast_later = _orch_fast_route(tid, msg)
                if fast_later is not None:
                    return fast_later
                with store.lock:
                    if msg is None or msg["state"] != "queued":
                        return
                    t = store.state["threads"].get(tid)
                    if not t:
                        return
                    if not msg.get("review") and (tid in store.procs or runs.stop_held(t) or (
                            tid == "ORCH" and (t.get("run") == "running" or (intake.running() and intake.eligible(msg))))):
                        return
                    if msg.get("review"):
                        start_msg = msg
                    elif t.get("cloudPaused") and delivery.answers_question(t, msg):
                        # its cloud task waits for its question: the user's own written answer, just sent, goes on
                        # (runs.start_run), past what the board, the orchestrator or a click queued before it, which
                        # waits there; any other send leaves the queue's order as it was
                        start_msg = msg
                    else:
                        nxt = runs._next_queued(tid)
                        if (tid == "ORCH" and steer.is_user_message(msg) and nxt is not None
                                and nxt is not msg and not steer.is_user_message(nxt)):
                            msg["now"] = True
                            start_msg = msg
                        else:
                            start_msg = nxt or msg
                runs.start_run(tid, start_msg)
            except Exception as exc:
                store.log_decision({"thread": tid, "decision": "send-start-failed", "source": "board",
                                    "message": textrules.short(f"{type(exc).__name__}: {exc}", 200)})

    if store.background:
        threading.Thread(target=work, daemon=True, name=f"after-send-{tid}").start()
        return {}
    return work() or {}


def resume_answers():
    with store.lock:
        pending = {m["thread"] for m in store.state["messages"] if m.get("notifyOrch")}
    for tid in pending:
        _after_send(tid, None)


# the tabs as the page names them: the reasons a bulk action gives for a row it left alone
_TAB_WORDS = {"need": "needs you", "working": "working", "paused": "paused", "waiting": "waiting", "done": "done"}


AGENT_HEADER = "X-Board-Agent-Token"
_AGENT_READS: dict[bytes, tuple[str, str, float]] = {}


def issue_agent_read_token(tid: str) -> str:
    """Trusted run setup only. Grants expire after five minutes or on restart."""
    token = secrets.token_urlsafe(32)
    with store.lock:
        thread = store.state["threads"][tid]
        profile = capabilities.profile_of(thread)
        if "read:own_thread" not in capabilities.BUILTIN_PROFILES.get(profile, {}).get("agent_reads", ()):
            raise PermissionError("thread read disabled")
        now = time.monotonic()
        for key, grant in list(_AGENT_READS.items()):
            if grant[2] <= now:
                del _AGENT_READS[key]
        _AGENT_READS[hashlib.sha256(token.encode()).digest()] = (tid, profile, now + 300)
    return token


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def handle_one_request(self):
        self._cpu0 = time.thread_time()
        super().handle_one_request()

    def parse_request(self):
        # The request line has arrived. Idle connections must not consume the stop grace period.
        if hasattr(self.server, "track_request") and not self.server.track_request(self.connection):
            # Headers are not parsed yet. Reply without blocking on a partial header or body.
            self.close_connection = True
            self.wfile.write(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            return False
        return super().parse_request()

    def end_headers(self):
        # the request's own work so far: CPU time of the thread that answers it (no wait for a lock, a process or a
        # busy machine), as a standard Server-Timing entry for probes and the request-path benchmark
        if (cpu0 := getattr(self, "_cpu0", None)) is not None:
            self.send_header("Server-Timing", f"cpu;dur={(time.thread_time() - cpu0) * 1e3:.1f}")
        super().end_headers()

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

    def _plugin_webhook(self, path_only):
        """POST /api/plugins/webhook/<id>: an outside delivery, authenticated by the plugin's own signature check
        (Plugin Host v2 webhook_hmac), never by the board's cookie. Credentials in the query string are refused."""
        from urllib.parse import parse_qs
        from . import cogit_plugins, plugins
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        if {k.lower() for k in parse_qs(query, keep_blank_values=True)} & {"token", "secret", "api_key", "apikey"}:
            return self._refuse(400, "credentials in the query string are refused: sign the body instead")
        try:
            size = max(0, int(self.headers.get("Content-Length", 0) or 0))
        except ValueError:
            return self._refuse(400, "bad request")
        if size > cogit_plugins.MAX_WEBHOOK_BODY_BYTES:
            return self._refuse(413, "too large")
        raw = self.rfile.read(size) if size else b""
        pid = path_only[len("/api/plugins/webhook/"):]
        try:
            res = plugins.dispatch_webhook(pid, dict(self.headers.items()), raw)
        except KeyError:
            return self._json(404, {"error": "unknown plugin"})
        except NotImplementedError as e:          # a RuntimeError subclass: caught first
            return self._json(400, {"error": str(e)})
        except RuntimeError as e:
            return self._json(409, {"error": str(e)})
        except PermissionError:
            return self._json(401, {"error": "webhook signature refused"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"plugin webhook failed: {type(e).__name__}"})
        return self._json(200, res)

    def _json(self, code, obj):
        body = json.dumps(obj, separators=(",", ":")).encode()
        use_gzip = len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        if use_gzip:
            body = gzip.compress(body, compresslevel=4)
        if phase := getattr(self, "_sample_stats", None):
            self._sample_stats = None
            measurements.emit("statsLatencyMs", phase=phase, fixture="live", cacheAge=self._cache_age,
                              value=(time.perf_counter()-self._received)*1000)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if code in (429, 503) and isinstance(obj, dict) and obj.get("error") in ("backend_overloaded", "capacity_unavailable"):
            self.send_header("Retry-After", "1")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _attach_target(self, thread_id: str, session: str, engine: str, cwd: str) -> dict[str, Any]:
        """The descriptor (board/session_attach.py) of a Board thread's session, or of a session by engine and id.
        Raises KeyError (no such thread or session) or ValueError (a bad id or engine)."""
        t: dict[str, Any] = {}
        if thread_id:
            with store.lock:
                found = store.state["threads"].get(thread_id)
                t = dict(found) if isinstance(found, dict) else {}
            if not t:
                raise KeyError(thread_id)
            session = session or str(t.get("ccid") or "")
            engine = engine or str(t.get("engine") or CLAUDE)
            cwd = cwd or str(t.get("cwd") or "")
            if not session:
                raise KeyError("this thread has no session yet")
        if not session:
            raise ValueError("name a thread or a session")
        engine = engine or CLAUDE
        if not thread_id:
            with store.lock:
                for tid, found in store.state["threads"].items():
                    if isinstance(found, dict) and str(found.get("ccid") or "").lower() == session.lower() and (found.get("engine") or CLAUDE) == engine:
                        t, thread_id = dict(found), tid
                        break
        desc = session_attach.attach_descriptor(engine, session, cwd, thread=t, runs_dir=config.DATA / "runs")
        desc["thread"] = thread_id
        return desc

    def _session_attach_get(self, url: Any) -> None:
        from urllib.parse import parse_qs
        pq = parse_qs(url.query)

        def one(name: str) -> str:
            return (pq.get(name) or [""])[0].strip()
        thread_id, session = one("thread"), one("session")
        if not thread_id and not session:
            with store.lock:
                rows = [{"thread": tid, "engine": str(t.get("engine") or CLAUDE), "session": str(t.get("ccid") or ""),
                         "run": t.get("run") or "", "live": bool(t.get("pid") and t.get("run") == "running")}
                        for tid, t in store.state["threads"].items() if isinstance(t, dict) and t.get("ccid")]
            return self._json(200, {"sessions": rows})
        try:
            desc = self._attach_target(thread_id, session, one("engine"), one("cwd"))
            lines = max(1, min(500, int(one("lines") or 50)))
            start = int(one("start")) if one("start") else None
        except KeyError as e:
            return self._json(404, {"error": f"unknown thread or session: {e.args[0] if e.args else ''}"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        follow, nxt = desc.get("follow") or "", 0
        evs: list[dict[str, Any]] = []
        if follow:
            try:
                size = pathlib.Path(follow).stat().st_size
                begin = max(0, size - 256 * 1024) if start is None else max(0, start)
                evs, nxt = session_attach.tail_session_events(follow, begin)
            except OSError:
                evs, nxt = [], 0
        # the file paths stay on this PC: the page needs what to do, not where the files are
        public = {k: v for k, v in desc.items() if k not in ("follow", "steer_dir", "stop_file")}
        return self._json(200, {**public, "following": bool(follow), "events": evs[-lines:], "next": nxt})

    def _session_attach_steer(self, body: dict[str, Any]) -> None:
        text = body.get("text")
        thread_id, session = body.get("thread"), body.get("session")
        if not isinstance(text, str) or not text.strip():
            return self._json(400, {"error": "text must be a non-empty string"})
        if not all(isinstance(v, (str, type(None))) for v in (thread_id, session, body.get("engine"), body.get("cwd"))):
            return self._json(400, {"error": "thread, session, engine and cwd must be strings"})
        try:
            desc = self._attach_target(str(thread_id or "").strip(), str(session or "").strip(),
                                       str(body.get("engine") or "").strip(), str(body.get("cwd") or "").strip())
        except KeyError as e:
            return self._json(404, {"error": f"unknown thread or session: {e.args[0] if e.args else ''}"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        if desc.get("send") != "steer":
            return self._json(409, {"error": f"this session cannot take a live message (send: {desc.get('send')})",
                                    "send": desc.get("send"), "live": desc.get("live"), "resume": desc.get("resume")})
        try:
            mid = session_attach.hand_to_runner(desc["steer_dir"], text)
        except (OSError, ValueError) as e:
            return self._json(409, {"error": f"the run no longer takes messages: {type(e).__name__}"})
        return self._json(200, {"ok": True, "id": mid, "send": "steer", "thread": desc.get("thread", "")})

    def _signed_in(self) -> bool:
        """The request carries the board's session cookie: it comes from the user's signed-in browser."""
        try:
            jar = _cookies.SimpleCookie(self.headers.get("Cookie") or "")
        except _cookies.CookieError:
            return False
        got = jar[COOKIE].value if COOKIE in jar else ""
        matches = bool(got) and hmac.compare_digest(got.encode(), config.SESSION.encode())
        if not matches:
            return False
        if session_left() <= 0:
            end_session("the session's lifetime ran out")
            return False
        return True

    _token_ok = _signed_in          # the old name

    _authed = False                 # verified browser session or opt-in native credentials
    _relayed = ""                   # the user's assistant session relayed this request: who relays (board/relay.py)

    def _page_or_supervisor(self) -> bool:
        """Delegated route access is separate from authorship and consent.
        What only the page's click may do keeps asking _authed."""
        return bool(self._authed or self._relayed)

    def _browser(self) -> bool:
        """Check the socket owner as well as same-origin browser metadata. Through Tailscale Serve the socket owner is
        the proxy: there the owner's tailnet device stands for it (board/tailnet.py)."""
        address = self.server.server_address
        return (isinstance(address, tuple) and self.headers.get("Sec-Fetch-Site") == "same-origin"
                and (bool(self._tailnet()) or peers.browser_peer(self.client_address[1], int(address[1]))))

    def _tailnet(self) -> str:
        """"tailnet:<login>" when this request comes from the owner's own device through Tailscale Serve (see
        board/tailnet.py), else "". Worked out once per request."""
        headers = getattr(self, "headers", None)
        if headers is None:
            return ""
        cached = getattr(self, "_tailnet_seen", None)
        if cached is not None and cached[0] is headers:
            return cached[1]
        addr = getattr(getattr(self, "server", None), "server_address", None)
        who = tailnet.device(headers, getattr(self, "client_address", None), int(addr[1])) if isinstance(addr, tuple) else ""
        self._tailnet_seen = (headers, who)
        return who

    def _local_peer(self) -> bool:
        """True when a process on this machine holds the other end of the connection (so it may be an agent's)."""
        addr = getattr(getattr(self, "server", None), "server_address", None)
        client = getattr(self, "client_address", None)
        if not isinstance(addr, tuple) or not isinstance(client, tuple):
            return True
        return peers.owner(int(client[1]), int(addr[1])) is not None

    def _host_ok(self) -> bool:
        return self.headers.get("Host") in HOSTS or bool(self._tailnet())

    def _origin_ok(self) -> bool:
        return self.headers.get("Origin") in ORIGINS or bool(self._tailnet() and self.headers.get("Origin") == tailnet.origin())

    def _message_flags(self, body: dict[str, Any], who: str | None, tid: str = "") -> dict[str, Any]:
        if self._relayed:
            return {"principal": "supervisor:" + self._relayed, "relay": self._relayed}
        if self._authed:
            return {"principal": "user" if body.get("via") == "typed" else "board"}
        principal = "unknown"
        if who == "ORCH":
            principal = "orchestrator"
        elif who and who != peers.UNKNOWN:
            if who == tid:
                with store.lock:
                    engine = usage.engine_of(store.state["threads"][tid])
                principal = "agent:" + str(engine or "unknown")
            else:
                principal = "thread:" + who
        return {"principal": principal, "from_agent": True}

    def _conversation_context(self, url: Any, native: bool) -> None:
        """GET /api/context/conversation/<id> (or ?id=<id>), &turn=, &limit=, &before=: see board/conv_links.py."""
        from urllib.parse import parse_qs, unquote
        if not native and not self._signed_in():
            header = str(self.headers.get(relay.HEADER) or "")
            if header:
                refused = self._relay_refusal(header, b"", "GET")
                if refused:
                    return self._json(403, {"error": refused})
            else:
                who = self._agent()
                if not who or who == peers.UNKNOWN:
                    return self._json(401, {"error": "no board cookie: reload the board page"})
        query = parse_qs(url.query)
        conv = unquote(url.path[len(CONTEXT_READ) + 1:]) if url.path.startswith(CONTEXT_READ + "/") else ""
        conv = conv or (query.get("id") or [""])[0]
        try:
            self._json(200, conv_links.fetch_conversation(
                conv, turn_id=(query.get("turn") or [""])[0], limit=int((query.get("limit") or [conv_links.LIMIT_DEFAULT])[0]),
                before=(query.get("before") or [""])[0]))
        except LookupError as ex:
            self._json(404, {"error": str(ex)})
        except ValueError as ex:
            self._json(400, {"error": str(ex)})

    def _agent(self) -> str | None:
        """The thread whose agent run made this request (see board/peers.py); "" for anyone else (the browser, the
        user's own programs); None when the operating system can't say: then the board does what it did before. Asked
        also when no run is going: a process an agent started may outlive its run (its mark stays)."""
        with store.lock:
            roots = peers.run_roots(store.state, store.procs)
            ipid = intake.pid()
            if ipid:
                roots[ipid] = intake.LANE                # the orchestrator's intake run (board/intake.py)
        self._lane = ""                  # set below for the intake run only; a kept-alive connection starts each request fresh
        addr = getattr(getattr(self, "server", None), "server_address", None)
        client = getattr(self, "client_address", None)
        if not isinstance(addr, tuple) or not isinstance(client, tuple):
            return None                  # not a real connection (a request built by hand): nothing to look up
        if self._tailnet():
            return ""                    # the owner's own device, through Tailscale Serve (board/tailnet.py)
        self._looked_up = peers.SUPPORTED
        who = peers.agent_of(int(client[1]), int(addr[1]), roots)
        if who == intake.LANE:                           # the intake run is the orchestrator, in its other lane
            self._lane = "intake"
            return "ORCH"
        return who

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
                                          str(body.get("plan") or ""), self._creator() if self._page_or_supervisor() else "the orchestrator")
            else:
                bid, why = "", "action is assign or leave"
            if why:
                return self._json(400, {"error": why})
            b = dict(store.state.get("batches", {}).get(bid) or {})
            ms = batches.members(bid) if bid else []
        store.log_decision({"thread": "ORCH", "decision": "batch-" + action, "batch": bid, "threads": tids,
                            "source": self._creator(), "message": b.get("topic", "")})
        store.save_and_push()
        return self._json(200, {"ok": True, "batch": bid, "topic": b.get("topic", ""), "threads": ms})

    def _metrics_feedback_get(self, path: str, pq: dict[str, list[str]]) -> None:
        """The metrics feedback loop's reads (board/metrics_feedback.py): release boundaries, the latest (or a fresh,
        read-only) release evaluation, and the federated fleet metrics. Counts, thread ids and titles, never what a
        thread said."""
        from . import metrics_feedback
        first = lambda k: (pq.get(k) or [""])[0].strip()
        try:
            if path == "/api/metrics/feedback/boundaries":
                rows = metrics_feedback.sync_release_boundaries_from_history(config.DATA, repo_dir=config.HERE, write=False) \
                    if first("history") in ("1", "true") else metrics_feedback.load_release_boundaries(config.DATA)
                return self._json(200, {"boundaries": rows, "points": metrics_feedback.release_points(rows)})
            if path == "/api/metrics/feedback/report":
                if first("fresh") not in ("1", "true"):
                    got = metrics_feedback.latest_report(config.DATA)
                    if got is not None:
                        return self._json(200, got)
                window = [first(k) for k in ("from", "mid", "to")]
                if all(window):
                    lo, mid, hi = (periods.parse_time(v, 0) for v in window)
                    report = metrics_feedback.analyze_release_period(
                        config.DATA, repo_dir=config.HERE, prior_lo=lo, prior_hi=mid, cur_lo=mid, cur_hi=hi)
                else:
                    index = int(first("boundary_index")) if first("boundary_index") else None
                    report = metrics_feedback.analyze_release_period(config.DATA, repo_dir=config.HERE, boundary_index=index)
                return self._json(200, report)
            lo, hi = periods.span({k: v for k, v in pq.items() if k in ("from", "to", "days")})
            return self._json(200, metrics_feedback.aggregate_federated_metrics(None, lo, hi))
        except ValueError as e:
            return self._json(400, {"error": str(e)[:200]})
        except Exception as e:
            return self._json(500, {"error": f"metrics feedback failed: {type(e).__name__}"})

    def _metrics_feedback_evaluate(self, body: dict[str, Any]) -> None:
        from . import metrics_feedback
        mode = str(body.get("mode") or "deterministic")
        try:
            window = None
            if all(body.get(k) not in (None, "") for k in ("from", "mid", "to")):
                lo, mid, hi = (periods.parse_time(str(body[k]), 0) for k in ("from", "mid", "to"))
                window = (lo, mid, mid, hi)
            index = int(body["boundary_index"]) if body.get("boundary_index") not in (None, "") else None
            report = metrics_feedback.trigger_post_release_eval(
                config.DATA, repo_dir=config.HERE, mode=mode, persist=body.get("persist", True) is not False,
                boundary_index=index, window=window)
        except (ValueError, TypeError) as e:
            return self._json(400, {"error": str(e)[:200]})
        return self._json(200, {"ok": True, "id": report["id"], "path": report.get("path", ""),
                                "super_new": report.get("super_new"), "eval_thread": report.get("eval_thread", ""),
                                "root_causes": report["root_causes"], "recommendations": report["recommendations"],
                                "kpis": report["kpis"]})

    def _may_orchestrate(self, doing: str) -> bool:
        """The one guard of every route that is the user's or the orchestrator's: the page's session, or the
        orchestrator's own run. Everyone else is refused and logged: another thread's agent, a process no agent run
        started ("") and a caller the system can't look up (None) alike. A caller the board can't name is never taken
        for the orchestrator. doing: what was tried, as "set a wait at". True: go on."""
        if self._page_or_supervisor():
            return True
        who = self._agent()
        if who == "ORCH":
            return True
        self._agent_refused(who or "", ("an agent other than the orchestrator" if who else "a caller the board can't name")
                            + f" tried to {doing}")
        return False

    def _relay_refusal(self, header: str, raw: bytes, method: str = "POST") -> str:
        """Check a request that carries the user's relay signature. "" when it is good (then self._relayed names who
        relays); otherwise why it is refused. A signature from a caller an agent run started (or one the system can't
        look up) is refused before it is read: the key alone makes nobody the user."""
        who = self._agent()
        if who or who is None:                 # fails closed: where the board can't name callers, there is no relay
            self._agent_refused(who or "", ("an agent other than the orchestrator" if who and who != "ORCH" else
                                            "the orchestrator" if who == "ORCH" else "a caller the board can't look up")
                                + " presented the user's relay signature at")
            return "the user's relay is for the user's own assistant session, not for an agent run the board started"
        via, why = relay.verify(header, method, self.path, raw)
        if not via:
            store.log_decision({"thread": "BOARD", "decision": "relay-refused", "source": "board",
                                "message": textrules.short(f"{why} {self.path.split('?', 1)[0]}", 160)})
            return "the user's relay signature is refused: " + why
        self._relayed = via
        return ""

    def _super_inbox(self, body: dict[str, Any]) -> None:
        """POST /api/super/inbox {"sender", "message", "kind", "severity", "refs"}: an orchestrator reports to Super.
        The page and a signed relay name the sender; ORCH's own run may report as ORCH or for a scoped orchestrator
        (which has no loop of its own yet); a scoped orchestrator's run only as itself. A worker thread gets 403."""
        named = str(body.get("sender") or body.get("sender_id") or "").strip()
        if self._page_or_supervisor():
            sender = named or "BOARD"
        else:
            who = self._agent()
            if who == "ORCH":
                sender = named or "ORCH"
            elif who and super_agent.orchestrator_sender(who) == who and who not in ("ORCH", "BOARD"):
                sender = who
                if named and named != who:
                    return self._json(403, {"error": super_agent.INBOX_REFUSAL})
            else:
                self._agent_refused(who or "", ("a worker thread" if who else "a caller the board can't name")
                                    + " tried to report to Super at")
                return self._json(403, {"error": super_agent.INBOX_REFUSAL})
        try:
            res = super_agent.ingest_orchestrator_message(
                sender, str(body.get("message") or ""), kind=str(body.get("kind") or "report"),
                severity=str(body.get("severity") or "info"), refs=body.get("refs"))
        except PermissionError as exc:
            return self._json(403, {"error": str(exc)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        return self._json(200, {"ok": True, **res})

    def _agent_refused(self, tid: str, what: str) -> None:
        msg = textrules.short(f"{what} {self.path.split('?', 1)[0]}", 160)
        # the same caller refused for the same thing again is one entry an hour (a stale process asked 219 times)
        store.log_decision_once({"thread": tid or "BOARD", "decision": "agent-refused", "source": "board", "message": msg},
                                msg, quiet_s=3600.0)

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

    def _mobile_request(self, method: str, *, remote: bool = False) -> bool:
        """Credential presence or a non-loopback peer selects a fail-closed native path; never falls back to cookies/relay."""
        self._authed, self._relayed = False, ""
        if remote and not mobile_auth.presented(self.headers):
            self._refuse(401, "mobile authentication required")
            return False
        # Even a valid credential cannot turn an agent subprocess into the user.
        try:
            caller = self._agent()
        except Exception:
            caller = None
        if caller is None and remote and not self._local_peer():
            caller = ""      # a peer on another host (a container's published port): no local process to be an agent run
        if caller != "":
            self._refuse(403, "mobile authority requires a caller outside board agent runs")
            return False
        try:
            size = mobile_auth.body_size(self.headers, method)
        except ValueError:
            # Keep the existing bounded drain for Windows clients with unread refused bodies.
            self._refuse(401, "invalid mobile authentication")
            return False
        try:
            self.connection.settimeout(5)
            raw = self.rfile.read(size) if size else b""
            if len(raw) != size:
                raise ValueError("incomplete body")
        except (ValueError, OSError):
            self.close_connection = True
            self._json(401, {"error": "invalid mobile authentication"})
            return False
        target = self.requestline.split()[1]
        identity = mobile_auth.verify(self.headers, method, target, raw)
        if not identity:
            self.close_connection = True
            self._json(401, {"error": "invalid mobile authentication"})
            return False
        self._authed, self._mobile_body = True, raw
        store.log_decision({"thread": "BOARD", "decision": "mobile-authenticated", "source": "user",
                            "via": "mobile:" + identity, "message": method})
        return True

    def _routes(self, body: dict[str, Any] | None = None):
        import sqlite3
        from . import routes
        try:
            return self._json(200, routes.view(body))
        except KeyError:
            return self._json(404, {"error": "Route not found"})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except sqlite3.Error:
            return self._json(503, {"error": "Routes unavailable. Try again."})

    def _agent_context(self):
        tokens = self.headers.get_all(AGENT_HEADER, [])
        if len(tokens) != 1 or not self._host_ok() or mobile_auth.presented(self.headers):
            return self._json(401, {"error": "invalid agent credentials"})
        from urllib.parse import parse_qs, urlsplit
        url = urlsplit(self.path)
        query = parse_qs(url.query, keep_blank_values=True)
        result: dict[str, Any]
        code, result = 401, {"error": "invalid agent credentials"}
        with store.lock:
            grant = _AGENT_READS.get(hashlib.sha256(tokens[0].encode()).digest())
            if grant and grant[2] > time.monotonic():
                tid, profile, _ = grant
                thread = store.state["threads"].get(tid)
                code, result = 403, {"error": "outside agent scope"}
                if (thread and capabilities.profile_of(thread) == profile
                        and "read:own_thread" in capabilities.BUILTIN_PROFILES.get(profile, {}).get("agent_reads", ())
                        and url.path == "/api/agent/context" and query in ({}, {"thread": [tid]})):
                    messages = [m for m in store.state["messages"] if m.get("thread") == tid]
                    code = 200
                    result = {"thread": tid, "profile": profile, "status": thread.get("status", ""),
                              "route": {k: thread[k] for k in ("engine", "model") if k in thread},
                              "messages": [{k: m[k] for k in ("id", "text", "answer", "at", "state") if k in m}
                                           for m in messages[-100:]],
                              "artifacts": []}
        if code == 200:
            cards = result_cards.list_cards(thread_id=tid)
            result["artifacts"] = [{"card": card["card_id"], "kind": artifact["kind"],
                                    "label": artifact["label"]}
                                   for card in cards if card["thread_id"] == tid
                                   for artifact in card["artifacts"]]
        store.log_decision({"thread": grant[0] if grant else "BOARD", "decision": "agent-context",
                            "message": str(code)})
        return self._json(code, result)

    def do_GET(self):
        self._received = time.perf_counter()
        if quiet.RESTARTING.is_set():
            return self._json(503, {"error": "restarting"})
        if store.CANARY and self.path.split("?", 1)[0] not in {"/", "/api/state", "/api/stats", "/api/events", "/api/health", *STATIC}:
            return self._json(403, {"error": "read-only canary"})
        if AGENT_HEADER in self.headers or self.path.split("?", 1)[0] == "/api/agent/context":
            return self._agent_context()
        if self.path.split("?", 1)[0] == "/healthz":     # liveness for container probes: no state, no credentials
            return self._json(200, {"ok": True})
        remote = not mobile_auth.is_loopback(getattr(self, "client_address", None))
        native = remote or mobile_auth.presented(self.headers)
        if native and not self._mobile_request("GET", remote=remote):
            return
        if not native and not self._host_ok():
            return self._json(403, {"error": "unknown host"})
        from urllib.parse import parse_qs, urlparse
        url = urlparse(self.path)
        if not native and (url.path == "/login" or (url.path in ("/", "/index.html") and not self._signed_in())):
            # opening the page (or an old sign-in link) without the current cookie: hand it over, then the board page.
            # Never to an agent: the cookie is what tells the user's clicks apart from the agents' calls
            try:
                agent = self._agent()
            except Exception:
                agent = None
            if agent != "":
                self._agent_refused(agent or peers.UNKNOWN, "cookie asked by an agent at")
                return self._html(403, AGENT_PAGE)
            if session_left() <= 0:                                  # never hand over a session that ran out
                end_session("the session's lifetime ran out")
            self.send_response(303)
            secure = "; Secure" if self._tailnet() else ""          # over https from the owner's tailnet device
            self.send_header("Set-Cookie", f"{COOKIE}={config.SESSION}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max(1, session_left())}{secure}")
            # Keep only a validated theme override across the first-visit cookie handoff.
            theme = (parse_qs(url.query).get("theme") or [""])[0]
            self.send_header("Location", f"/?theme={theme}" if theme in {"dark", "light"} else "/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path == "/api/perm/answer":
            # the permission bridge fetches its answer with the secret only it knows (see proof_ok)
            pq = parse_qs(url.query)
            rid, proof = (pq.get("id") or [""])[0], (pq.get("proof") or [""])[0]
            give_up, closed = (pq.get("give_up") or [""])[0], None
            with quiet.doing("answer", rid):
                if quiet.RESTARTING.is_set():
                    return self._json(503, {"error": "restarting"})
                with store.lock:
                    req = next((r for r in store.state["permissions"] if r.get("id") == rid), None)
                    if req and give_up in ("time", "withdrawn") and proof_ok(req, proof):
                        # the bridge stops waiting: the card is closed, unless its answer came in at the last moment
                        closed = permissions.no_answer(req, give_up, (pq.get("waited") or ["0"])[0])
                    req = dict(req) if req else None
                if not req or not proof_ok(req, proof):
                    return self._json(403, {"error": "unknown request"})
                if closed:
                    store.log_decision(closed)
                    store.save_and_push()
            if closed and closed.get("held"):
                # never dropped quietly: the orchestrator hears of the held step at once (it may approve it in its own
                # name when no kind of it stays the user's alone); the user's "needs you" question follows the run
                h = closed["held"]
                events.record_event(closed["thread"], "ask-user",
                                    f"a card got no answer in time, held for "
                                    f"{'the user' if h.get('userAlone') else 'an approval'}: "
                                    f"{textrules.short(closed.get('message'), 120)} (rule: {textrules.short(h.get('rule'), 80)})",
                                    events.event_level("ask-user", ""))
            if req.get("state") in ("allowed", "denied"):
                # the user's own no on a card is told to the agent as what it is: a no to this step, not a blocked tool
                theirs = req["state"] == "denied" and not req.get("auto")
                return self._json(200, {"answered": True, "allow": req["state"] == "allowed",
                                        "message": permissions.no_message(req) if theirs else req.get("message")})
            if req.get("state") == "unanswered":     # nobody answered its card in time: not run, and what to do now
                return self._json(200, {"answered": True, "allow": False, "message": req.get("message")})
            if req.get("state") == "expired":
                return self._json(200, {"answered": True, "allow": False,
                                        "message": req.get("message") or "The board restarted; ask again."})
            return self._json(200, {"answered": False})
        if url.path == CONTEXT_READ or url.path.startswith(CONTEXT_READ + "/"):
            return self._conversation_context(url, native)
        open_read = url.path in AGENT_READS        # counts only: agents read these without the cookie
        context_read = url.path in CONTEXT_READS    # the page's, and the board's own agent runs' (named callers only)
        if not native and context_read and not self._signed_in():
            if not self._agent():
                return self._json(403, {"error": "the context index is read by the board page and the board's own agents"})
            open_read = True
        if not native and not open_read and not self._signed_in():
            return self._json(401, {"error": "no board cookie: reload the board page"})
        agent = None if native or open_read or context_read else self._agent()     # a cookie an agent got hold of reads nothing either
        if agent:
            self._agent_refused(agent, "an agent read with the board's cookie at")
            if url.path in ("/", "/index.html"):
                return self._html(403, AGENT_PAGE)
            return self._json(403, {"error": AGENT_ONLY})
        if self.path.startswith("/uploads/"):
            from urllib.parse import unquote
            root = (config.DATA / "uploads").resolve()
            name = unquote(self.path.split("?", 1)[0])[1:]
            if "\0" in name:
                return self._json(400, {"error": "invalid upload path"})
            try:
                p = (config.DATA / name).resolve()
            except (OSError, RuntimeError, ValueError):
                return self._json(400, {"error": "invalid upload path"})
            if root not in p.parents or not p.is_file():
                return self._json(404, {"error": "not found"})
            import mimetypes
            try:
                with p.open("rb") as upload:
                    if os.fstat(upload.fileno()).st_size > UPLOAD_MAX:
                        return self._json(413, {"error": "files up to 25 MB"})
                    body = upload.read(UPLOAD_MAX + 1)
            except OSError:
                return self._json(404, {"error": "not found"})
            if len(body) > UPLOAD_MAX:
                return self._json(413, {"error": "files up to 25 MB"})
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(p.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Disposition", "inline" if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp") else "attachment")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/page-sig":                       # the page asks this every few seconds: did its files change?
            return self._json(200, {"sig": pagefiles.signature()})
        if self.path.split("?", 1)[0] in STATIC:
            # the page's script and style; only these names, never a path from the request
            name, ctype = STATIC[self.path.split("?", 1)[0]]
            body = pagefiles.read("static/" + name)      # as of the last commit: a half-saved edit never reaches the page
            use_gzip = len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            if use_gzip:
                body = gzip.compress(body, compresslevel=4)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path in ("/", "/index.html"):
            body = pagefiles.read("static/index.html")      # last commit, not the working tree; no secret in the page: the cookie is the key
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/history?"):
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            tid = _code((query.get("thread") or [""])[0])
            with store.lock:
                t = store.state["threads"].get(tid)
            if not t:
                return self._json(404, {"error": "no such thread"})
            try:
                self._json(200, threads.history_page({**t, "id": tid}, (query.get("before") or [""])[0],
                                                     int((query.get("limit") or ["40"])[0])))
            except ValueError as ex:
                self._json(400, {"error": str(ex)})
            except Exception as ex:
                self._json(500, {"error": f"could not read the conversation: {ex}"})
        elif url.path == "/api/context/index":
            # the private context index, read on demand (?section=<heading or slug>, ?max_chars=N): read-only
            from . import context_layer
            cq = parse_qs(url.query)
            try:
                limit = int((cq.get("max_chars") or [str(context_layer.MAX_CHARS)])[0])
            except ValueError:
                return self._json(400, {"error": "max_chars is a number"})
            return self._json(200, context_layer.read_index(section=(cq.get("section") or [""])[0][:200], max_chars=limit))
        elif url.path == "/api/capabilities":
            return self._json(200, capabilities.catalog_view())
        elif self.path in ("/api/run-settings", "/api/settings"):
            self._json(200, runsettings.describe())
        elif self.path == "/api/federation/health":
            from . import cloudhelper, federation
            self._json(200, {"cloud_claude": cloudhelper.health(), "fleet": federation.fleet_view()})
        elif match := re.fullmatch(r"/api/federation/peers/([^/]+)/threads", url.path):
            from . import federation
            view = federation.fleet_view()
            peer = match[1]
            if not any(n["board"] == peer and not n["self"] for n in view["nodes"]):
                return self._json(404, {"error": "unknown peer"})
            return self._json(200, {"board": peer, "threads": [r for r in view["threads"] if r["board"] == peer]})
        elif self.path == "/api/fleet/threads":
            # a master's nodes and their threads, read-only, from its own mirror (board/federation.py)
            from . import federation
            self._json(200, federation.fleet_view())
        elif self.path == "/api/usage":
            self._json(200, usage.summary_with_compaction())
        elif url.path == "/api/file":
            # a file link in an answer, read in the board's own reader: only from the thread's folder or repositories,
            # never a secret (board/filelinks.py)
            fq = parse_qs(url.query)
            code, ans = filelinks.read(_code((fq.get("thread") or [""])[0]), (fq.get("path") or [""])[0])
            return self._json(code, ans)
        elif self.path == "/api/policy":
            # who decides what (the settings menu's panel): the user's policy with every class and limit
            self._json(200, policy.describe())
        elif url.path == "/api/resources":
            rq = parse_qs(url.query)
            rid = (rq.get("id") or [""])[0].strip()
            repo_store = store.board_store()
            if not isinstance(repo_store, db.SqliteBoardStore):
                return self._json(503, {"error": "SQLite store unavailable"})
            if rid:
                resource_item = resources.get_resource(repo_store, rid)
                if resource_item is None:
                    return self._json(404, {"error": "no such resource"})
                return self._json(200, {"resource": resource_item})
            items = resources.list_resources(
                repo_store,
                kind=(rq.get("kind") or [""])[0].strip(),
                environment_class=(rq.get("environment_class") or [""])[0].strip(),
                owner_scope=(rq.get("owner_scope") or [""])[0].strip(),
                status=(rq.get("status") or [""])[0].strip(),
            )
            return self._json(200, {"resources": items})
        elif url.path == "/api/policy-rules":
            pq = parse_qs(url.query)
            rid = (pq.get("id") or [""])[0].strip()
            repo_store = store.board_store()
            if not isinstance(repo_store, db.SqliteBoardStore):
                return self._json(503, {"error": "SQLite store unavailable"})
            if rid:
                policy_rule = resources.get_policy_rule(repo_store, rid)
                if policy_rule is None:
                    return self._json(404, {"error": "no such policy rule"})
                return self._json(200, {"policy_rule": policy_rule})
            policy_rules = resources.list_policy_rules(
                repo_store,
                scope_type=(pq.get("scope_type") or [""])[0].strip(),
                resource_id=(pq.get("resource_id") or [""])[0].strip(),
                action=(pq.get("action") or [""])[0].strip(),
                enabled_only=(pq.get("enabled_only") or [""])[0].strip().lower() in ("1", "true", "yes"),
            )
            return self._json(200, {"policy_rules": policy_rules})
        elif self.path == "/api/safe":
            self._json(200, {"tools": permissions.SAFE_TOOLS, "read_tools_inside_folder": permissions.READ_TOOLS,
                             "commands": permissions.SAFE_COMMANDS})
        elif self.path.startswith("/api/skills"):
            # the skills a thread's agent can use, for the "/" picker in the text box
            from urllib.parse import urlparse, parse_qs
            tid = _code((parse_qs(urlparse(self.path).query).get("thread") or [""])[0])
            with store.lock:
                t = dict(store.state["threads"].get(tid) or {})
            try:
                found = config.skills.list_skills(agents.find_codex(), t.get("cwd") or str(config.HERE))
            except Exception as e:
                return self._json(500, {"error": f"couldn't list skills: {type(e).__name__}"})
            self._json(200, {"skills": [{"name": s["name"], "description": " ".join(s["description"].split())[:160]}
                                        for s in found]})
        elif url.path in ("/api/stats/cycle-times", "/api/stats/cycles"):
            try:
                report = measurements.cycle_times(config.DATA, parse_qs(url.query, keep_blank_values=True))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            except OSError:
                return self._json(503, {"error": "cycle time snapshot unavailable"})
            return self._json(200, report)
        elif url.path == "/api/stats/tokens":
            from . import tokenstats
            try:
                pq = parse_qs(url.query)
                return self._json(200, tokenstats.report(filters={d: pq[d] for d in usage.DIMS if d in pq}))
            except Exception as e:
                return self._json(500, {"error": f"couldn't count the tokens: {type(e).__name__}"})
        elif url.path == "/api/stats/performance":
            # the stats page's performance and latency tabs (board/perfstats.py): counts and seconds only
            from . import perfstats
            try:
                period = (parse_qs(url.query).get("period") or ["week"])[0]
                facts = statscache.ensure(wait=1.5)
                if not facts:
                    return self._json(200, {"building": True, "progress": statscache.progress()})
                return self._json(200, perfstats.report(facts["runs"], facts["splitLines"], period, facts["at"]))
            except Exception as e:
                return self._json(500, {"error": f"couldn't measure the performance: {type(e).__name__}"})
        elif url.path in ("/api/stats", "/api/stats/quality"):
            # the stats page: runs and threads by dimension (board/usage.py) and the 7-day metrics (board/stats.py),
            # counts only, never what a run said. ?period=day|week|month&by=<dimension>&engine=claude&repo=...
            pq = parse_qs(url.query)
            try:
                period, by = (pq.get("period") or ["week"])[0], (pq.get("by") or ["engine"])[0]
                filters = {d: pq.get(d) or [] for d in usage.DIMS}
                warm = statscache.current() is not None
                facts = statscache.ensure(wait=1.5)
                progress = statscache.progress()
                if not facts:
                    return self._json(200, {"building": True, "progress": progress})
                card = scorecard.report(facts, 1 if period == "day" else 7, filters, (pq.get("baseline") or [""])[0])
                if url.path.endswith("/quality"):
                    return self._json(200, {**facts["legacy"], "scorecard": card})
                out = _stats_payload(period, by, filters, facts)
                self._sample_stats = "warm" if warm else "building"
                self._cache_age = time.time()-facts["at"]
                # a snapshot is stale only when what it is built from changed since (a rebuild is then under way and
                # the page asks again), never for its age alone
                changed = statscache.stale()
                out = dict(out, scorecard=card, progress=progress, stale=changed or bool(progress.get("error")),
                           refreshing=changed and not progress.get("error"))
            except Exception as e:
                return self._json(500, {"error": f"couldn't count the runs: {type(e).__name__}"})
            self._json(200, out)
        elif url.path.startswith("/api/metrics/feedback/") and url.path in AGENT_READS:
            return self._metrics_feedback_get(url.path, parse_qs(url.query))
        elif url.path in ("/api/stats/period", "/api/stats/compare", "/api/stats/baselines"):
            # comparing periods (board/periods.py), the same numbers the stats page shows, as JSON for agents too:
            # /api/stats/period?from=2026-12-06&to=2026-12-13 (or ?days=7), /api/stats/compare?...&baseline=<id>,
            # /api/stats/baselines (the recorded ones)
            pq = parse_qs(url.query)
            try:
                if url.path == "/api/stats/baselines":
                    return self._json(200, {"baselines": periods.baselines()})
                lo, hi = periods.span(pq)
                usage.ensure_backfill()
                if url.path == "/api/stats/period":
                    return self._json(200, periods.period(lo, hi))
                return self._json(200, periods.compare(lo, hi, (pq.get("baseline") or [""])[0]))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except KeyError:
                return self._json(404, {"error": "no such baseline"})
            except Exception as e:
                return self._json(500, {"error": f"couldn't count the period: {type(e).__name__}"})
        elif url.path == "/api/folders":
            # the new-thread form's folder list: recent + configured host work roots, plus optional scoped ?browse=<path>
            pq = parse_qs(url.query, keep_blank_values=True)
            browse = pq["browse"][0] if "browse" in pq else None
            try:
                self._json(200, threads.folders_payload(browse=browse))
            except PermissionError as exc:
                self._json(403, {"error": str(exc)})
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
        elif self.path == "/api/engines":
            # the new-thread form's choice: the board's default engine, which engines this PC can run, and the models
            # Codex offers this account (only those work: any other ends its run at once)
            offered = config.codex_catalog()
            listed = list(agents.ENGINES)
            if agents.fixture_enabled():
                listed.append(FIXTURE)
            engine_rows: list[dict[str, Any]] = [{"name": name, "missing": agents.engine_missing(name)} for name in listed]
            for row in engine_rows:
                if row["name"] == CODEX and offered:
                    row["models"] = offered
            from . import cloudhelper
            self._json(200, {"default": agents.threads_engine(), "engines": engine_rows,
                             "cloud_claude": cloudhelper.health()})
        elif url.path == "/api/quota":
            # each subscription's usage windows and its level (green, yellow, red, out): board/quota.py
            from . import agy_vm_limit, quota
            qview = quota.view()
            # Antigravity's daily cloud VM allowance, apart from the gemini-5h / gemini-weekly token windows
            try:
                qview["agyCloudVm"] = agy_vm_limit.view(accounts=qview.get("accounts"))
            except (OSError, TimeoutError, ValueError) as e:
                qview["agyCloudVm"] = {"error": str(e)[:200]}
            self._json(200, qview)
        elif url.path == "/api/github":
            # the board's own GitHub calls (board/ghcalls.py): per caller and kind in the last hour, and GitHub's limits
            from . import ghcalls
            self._json(200, ghcalls.stats())
        elif self.path == "/api/update":
            # the settings menu: the commit the board runs, and what the next update of its folder waits for
            from . import stray_servers
            self._json(200, {**selfupdate.view(), "strayServers": stray_servers.listed()})
        elif url.path == "/api/health":
            self._json(200, selfupdate.health_info(max_age=5.0))
        elif url.path == "/api/housekeeping":
            # the housekeeping's registry: every job, what it may touch, its schedule, last run and recent actions (read only)
            from . import housekeeping
            try:
                return self._json(200, housekeeping.view())
            except Exception as e:
                return self._json(500, {"error": f"couldn't read the housekeeping: {type(e).__name__}"})
        elif url.path == "/api/storage":
            from . import storage
            pq = parse_qs(url.query)
            raw_cats: list[str] = []
            for key in ("category", "categories"):
                for item in pq.get(key) or []:
                    raw_cats.extend(part.strip() for part in item.split(",") if part.strip())
            invalid = [c for c in raw_cats if c not in storage.CATEGORIES]
            if invalid:
                return self._json(400, {"error": "unknown storage category: " + ", ".join(invalid)})
            pressure_q = (pq.get("pressure") or [""])[0].strip().lower() or None
            if pressure_q is not None and pressure_q not in ("ok", "warn", "critical"):
                return self._json(400, {"error": "pressure must be ok, warn, or critical"})
            try:
                report = storage.inventory(categories=raw_cats or None, pressure_override=pressure_q)
            except Exception as e:
                return self._json(500, {"error": f"couldn't inspect storage: {type(e).__name__}"})
            self._json(200, report)
        elif url.path == "/api/session-attach":
            # Attach to a session that runs (or ran) without a window: the page's and mobile's only (never AGENT_READS)
            return self._session_attach_get(url)
        elif url.path == "/api/plugins/routes":
            return self._routes()
        elif url.path == "/api/plugins":
            from . import plugins
            pq = parse_qs(url.query)
            pid = (pq.get("id") or [""])[0].strip() or None
            try:
                return self._json(200, plugins.view(plugin_id=pid))
            except KeyError:
                return self._json(404, {"error": f"unknown plugin: {pid}"})
            except Exception as e:
                return self._json(500, {"error": f"couldn't inspect plugins: {type(e).__name__}"})
        elif url.path == "/api/plugins/events":
            from . import plugins
            pq = parse_qs(url.query)
            pid = (pq.get("id") or [""])[0].strip() or None
            try:
                limit = int((pq.get("limit") or ["50"])[0])
            except ValueError:
                return self._json(400, {"error": "limit must be an integer"})
            try:
                return self._json(200, {"events": plugins.recent_ingress_events(plugin_id=pid, limit=limit)})
            except KeyError:
                return self._json(404, {"error": f"unknown plugin: {pid}"})
            except Exception as e:
                return self._json(500, {"error": f"couldn't read plugin events: {type(e).__name__}"})
        elif url.path == "/api/routes" or _ROUTE_RE.match(url.path):
            return self._scheduled_routes_get(url.path)
        elif url.path == "/api/state":
            # what the page shows (board/payload.py), not the whole state.json (?lazy=1 omits done and stubs waiting)
            lazy = (parse_qs(url.query).get("lazy") or [""])[0] == "1"
            from .daemons.watchdog import split_daemons_enabled
            if split_daemons_enabled():               # BOARD_SPLIT_DAEMONS=1: board-watchdog's run rows, fresh
                from . import app
                app.sync_watchdog_runs()
            with store.lock:
                store.clear_expired_snoozes()
                page = payload.page_state(store.state, lazy=lazy)
            self._json(200, page)
        elif url.path == "/api/threads":
            pq = parse_qs(url.query)
            tid = _code((pq.get("thread") or [""])[0])
            tab = (pq.get("tab") or [""])[0]
            if tid:
                with store.lock:
                    if tid not in store.state["threads"]:
                        return self._json(404, {"error": "no such thread"})
                    store.clear_expired_snoozes()
                    out = payload.page_state(store.state, only_tid=tid)
                return self._json(200, out)
            if tab not in ("need", "working", "waiting", "paused", "done", "all"):
                return self._json(400, {"error": "tab must be need, working, waiting, paused, done, or all"})
            with store.lock:
                store.clear_expired_snoozes()
                out = payload.page_state(store.state, tabs={tab})
            tag, repo_q = (pq.get("tag") or [""])[0].strip().lower(), (pq.get("repo") or [""])[0].strip()
            if (tag or repo_q) and isinstance(out.get("threads"), dict):
                out["threads"] = {k: t for k, t in out["threads"].items()
                                  if (not tag or tags.matches_tag(t, tag)) and (not repo_q or t.get("whereShort") == repo_q)}
            return self._json(200, out)
        elif url.path == "/api/morning-report":
            from . import morning_report
            pq = parse_qs(url.query)
            tag = (pq.get("tag") or [""])[0].strip().lower()
            refresh = (pq.get("refresh") or [""])[0] in ("1", "true", "yes")
            raw_window = (pq.get("window_hours") or [""])[0].strip()
            try:
                window = float(raw_window) if raw_window else None
            except ValueError:
                return self._json(400, {"error": "window_hours must be a number"})
            if window is not None and not 1 <= window <= 24 * 31:
                return self._json(400, {"error": "window_hours must be between 1 and 744"})
            try:
                return self._json(200, morning_report.latest(tag=tag, refresh=refresh, window_hours=window))
            except Exception as e:
                return self._json(500, {"error": f"couldn't make the morning report: {type(e).__name__}"})
        elif url.path == "/api/tags":
            with store.lock:
                tag_counts = tags.list_tags(store.state["threads"])
            return self._json(200, {"tags": tag_counts})
        elif url.path == "/api/threads/cloud-request":
            from . import cloudturns
            tid = _code((parse_qs(url.query).get("thread") or [""])[0])
            with store.lock:
                result = cloudturns.request_info(tid)
            self._json(200, result)
        elif url.path == "/api/threads/win-verify":
            from . import winverify
            tid = _code((parse_qs(url.query).get("thread") or [""])[0])
            with store.lock:
                result = winverify.status_view(tid)
            self._json(404 if result.get("error") else 200, result)
        elif url.path == "/api/messages":
            # all of one thread's messages: the page asks when the user opens its earlier messages
            tid = _code((parse_qs(url.query).get("thread") or [""])[0])
            with store.lock:
                if tid not in store.state["threads"]:
                    return self._json(404, {"error": "no such thread"})
                view = payload.thread_view(store.state, tid)
            self._json(200, view)
        elif url.path == "/api/orchestrators":
            pq = parse_qs(url.query)
            include_retired = (pq.get("include_retired") or ["1"])[0].lower() not in ("0", "false", "no")
            items = multi_orch.list_orchestrators(include_retired=include_retired)
            active_count = sum(1 for o in items if o.get("status") in ("active", "draining"))
            self._json(200, {"base_id": multi_orch.BASE_ID, "active_count": active_count, "orchestrators": items})
        elif url.path == "/api/super/feed":
            pq = parse_qs(url.query)
            try:
                limit = int((pq.get("limit") or ["20"])[0])
            except ValueError:
                return self._json(400, {"error": "limit must be an integer"})
            raw_tier = (pq.get("tier") or [""])[0].strip()
            tier_val: int | None = None
            if raw_tier:
                try:
                    tier_val = int(raw_tier)
                except ValueError:
                    return self._json(400, {"error": "tier must be 0, 1, or 2"})
                if tier_val not in (0, 1, 2):
                    return self._json(400, {"error": "tier must be 0, 1, or 2"})
            inc_cf = (pq.get("include_counterfactuals") or ["1"])[0].lower() not in ("0", "false", "no")
            critical_only = (pq.get("critical_only") or ["0"])[0].lower() in ("1", "true", "yes")
            self._json(200, super_agent.get_feed(limit=limit, tier=tier_val, include_counterfactuals=inc_cf,
                                                 critical_only=critical_only))
        elif url.path == "/api/super/chat":
            pq = parse_qs(url.query)
            try:
                limit = int((pq.get("limit") or ["50"])[0])
            except ValueError:
                return self._json(400, {"error": "limit must be an integer"})
            try:
                self._json(200, super_agent.get_chat(limit=limit, fork=(pq.get("fork") or [""])[0]))
            except KeyError:
                return self._json(404, {"error": "no such fork"})
        elif url.path == "/api/supervisor/handover":
            pq = parse_qs(url.query)
            engine = (pq.get("engine") or [""])[0].strip()
            self._json(200, orch.supervisor_handover_status(engine=engine))
        elif (cards_match := _THREAD_CARDS_RE.match(url.path)) is not None:
            from urllib.parse import unquote
            tid = _code(unquote(cards_match.group(1)))
            pq = parse_qs(url.query)
            status_q = (pq.get("status") or [""])[0].strip().lower() or None
            try:
                limit = int((pq.get("limit") or ["100"])[0])
            except ValueError:
                return self._json(400, {"error": "limit must be an integer"})
            with store.lock:
                exists = tid in store.state["threads"]
            if not exists:
                return self._json(404, {"error": "no such thread"})
            try:
                cards = result_cards.list_cards(thread_id=tid, status=status_q, limit=limit)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            self._json(200, {"thread_id": tid, "cards": cards})
        elif self.path == "/api/events":
            self.request.settimeout(30)
            # Long-lived subscriptions must not hold up a service stop.
            if hasattr(self.server, "release_request"):
                self.server.release_request(self.connection)
            # the page's live updates: the whole page state once, then only what changed (board/payload.py). An
            # "event: ping" every 15 s lets the page see a connection that died without closing (sleep, a dead server).
            # The first frame is made before the headers go, so their Server-Timing counts the work of the first paint.
            with store.lock:
                store.clear_expired_snoozes()
                q = payload.feed.subscribe(store.state)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                while True:
                    if not payload.feed.has(q):
                        self.close_connection = True
                        break
                    try:
                        data = q.get(timeout=15)
                        frame = f"data: {data}\n\n".encode()
                        self.wfile.write(frame)
                        measurements.emit("ssePayloadKB", value=len(frame)/1000, fixture="live", eventType="state")
                    except queue.Empty:
                        self.wfile.write(b"event: ping\ndata: 1\n\n")
                    self.wfile.flush()
            except (ConnectionError, TimeoutError) as error:
                logging.getLogger(__name__).debug("SSE client disconnected (%s)", type(error).__name__)
            except Exception as error:
                logging.getLogger(__name__).warning("SSE stream failed (%s)", type(error).__name__)
            finally:
                with store.lock:
                    payload.feed.unsubscribe(q)
        else:
            self._json(404, {"error": "not found"})

    def _upload(self, data: bytes, size: int):
        # raw file body; ?thread=<id>&name=<file name>. Max 25 MB. Saved under data/uploads/<thread>/.
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        tid, name = _code((q.get("thread") or [""])[0]), (q.get("name") or ["file"])[0]
        with store.lock:
            ok_thread = tid in store.state["threads"]
        if not ok_thread:
            return self._json(400, {"error": "unknown thread"})
        if size <= 0 or size > UPLOAD_MAX:
            return self._json(413, {"error": "files up to 25 MB"})
        safe = re.sub(r"[^A-Za-z0-9._ -]", "_", pathlib.Path(name).name).strip(" .") or "file"
        folder = config.DATA / "uploads" / tid
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / f"{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:16]}_{safe[:80]}"
        p.write_bytes(data)
        return self._json(200, {"ok": True, "path": str(p), "url": f"/uploads/{tid}/{p.name}", "name": safe, "size": size})

    def _accept_done(self, selected):
        """Close only the completed versions the signed-in page showed when the user clicked."""
        if not isinstance(selected, dict):
            return self._json(400, {"error": "threads must map ids to update times"})
        closed = []
        with store.lock:
            open_cards = {str(p.get("thread")) for p in store.state["permissions"] if p.get("state") in ("waiting", "deciding")}
            own: dict[str, list[dict[str, Any]]] = {}
            for m in store.state["messages"]:
                if isinstance(m.get("thread"), str) and m["thread"] in selected:
                    own.setdefault(m["thread"], []).append(m)
            for tid, updated in selected.items():
                t = store.state["threads"].get(tid)
                if not t or not updated or t.get("updated") != updated:
                    continue
                # the rule the page counts by (acceptable): the number on the button is what this closes
                ms = own.get(tid, [])
                if not status.bulk_acceptable(tid, t, ms, open_cards, status.board_tab(t, ms, store.state["permissions"])):
                    continue
                cycle.close(tid, t, "bulk", True)
                store.invalidate_decision(t)
                t.update(status="done", complete=False, updated=store.now())
                t.pop("snoozeUntil", None)
                t.pop("parked", None)
                grants.closed(t)
                closed.append(tid)
        if closed:
            store.save_and_push(tids=closed)
            for tid in closed:
                cloudend.end(tid)
                orch.user_answered(tid, "moved it to done")
        return self._json(200, {"ok": True, "closed": closed})

    def _set_status(self, tid: str, to: Any, by: Any, *, acceptance: str = "") -> None:
        return self._json(*H._status_result(tid, to, by, acceptance=acceptance))

    @staticmethod
    def _status_result(tid, to, by, *, acceptance="", actor=""):
        """Move a thread to done ("accept as done", also the user's words "close this") or back to needs you. Answers
        the request. A verified supervisor acts in its own name. Only a closed card may be reopened this way.
        A supervisor cannot close a running thread or dismiss a pending user message."""
        if actor:
            by, acceptance = None, ""
        manual_done = to == "done" and (by == "you" or bool(acceptance))
        stop_active, loose = False, ""
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or to not in ("done", "need"):
                return (400, {"error": "unknown thread or status"})
            if t.get("run") == "running" or tid in store.procs:
                if not manual_done or tid == "ORCH":
                    return (409, {"error": "it's still running"})
                stop_active = True
            if startwhen.waiting(t):
                if to == "need":
                    return (409, {"error": "it waits to start: start it now or discard it"})
                if actor:                        # closing it would discard it: the user's or the orchestrator's call
                    return (409, {"error": "it waits to start: only the user or the orchestrator discards it"})
        if stop_active:
            runs.stop_run(tid)
        if to == "done" and startwhen.waiting(t):        # closing a thread that never started: it is discarded
            return (200, {"ok": startwhen.discard(tid, "user")})
        dismiss_guard = None
        with store.lock:
            if actor and to == "need":
                # Check the transition under the same lock as the edit. A second request must
                # never reset a live card or start another episode after the first reopen.
                if tid == "ORCH" or store.state["threads"].get(tid) is not t or t.get("status") != "done":
                    return (409, {"error": "only a closed work thread can be reopened"})
                if t.get("run") == "running" or tid in store.procs or startwhen.waiting(t):
                    return (409, {"error": "the thread is running or waiting to start"})
            if to == "done":
                from . import delivery
                if not stop_active:      # read before closing replaces its row
                    loose = cloudend.loose(tid, t)
                if manual_done:
                    dismiss_guard = delivery.dismiss(tid, release_guard=False)
                elif delivery.pending(tid):
                    return (409, {"error": "user message pending"})
                cycle.close(tid, t, acceptance or ("relay" if actor else "manual"), bool(acceptance), actor=actor)
            elif t.get("status") == "done":
                t["episodeId"] = uuid.uuid4().hex
                status.reopen_lifecycle(t)
                t["reopenedAt"] = store.now()
                scratch.restore(t)
                measurements.emit("created", thread=tid, episodeId=t["episodeId"])
            store.invalidate_decision(t)
            t["status"], t["complete"], t["updated"] = to, False, store.now()
            if to == "done":
                t.pop("reopenedAt", None)
            t.pop("snoozeUntil", None)
            t.pop("parked", None)        # an explicit status change replaces the mark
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
                    go_on = (f"Orchestrator: probe {tid} was closed before it reported ({time.strftime('%H:%M')}). Find "
                             f"out yourself, with read-only checks in your own folder, what it was to find out "
                             f"({textrules.short(t.get('probeQuestion') or t.get('goal'), 200)}), then go on with "
                             "your goal and report.")
        if dismiss_guard is not None:
            from . import delivery
            delivery.release_dismissed_guard(*dismiss_guard, require_done=True)
        store.save_and_push(tids=(tid, str(t.get("spawned_by") or "")) if parent else (tid,))
        if go_on and parent:
            threads.enqueue(str(t.get("spawned_by")), go_on, by_orch=True, orch_kind="continue",
                            orch_reason=f"probe {tid} was closed without a result")
        if to == "done":
            if loose:                    # a cloud session that went on after the thread's last run gets the stop too
                cloudend.start_send(tid, loose, actor or ("user" if by == "you" else str(by or "user")))
            local_worktree.cleanup(tid)
            scratch.cleanup(tid)
        if to == "done" and by == "you":
            orch.user_answered(tid, "moved it to done")
        if actor:
            store.log_decision({"thread": tid, "decision": "status-done" if to == "done" else "status-reopen",
                                "source": actor, "by": actor,
                                "via": actor.removeprefix("supervisor:")})
        return (200, {"ok": True})

    def _morning_report(self, body):
        """The morning PR report's two page routes (board/morning_report.py): the page's, or a signed relay's in its own name."""
        from . import morning_report
        if not self._authed and not self._relayed:
            return self._json(403, {"error": "only the board page or a signed supervisor may do this"})
        actor = ("supervisor:" + self._relayed) if self._relayed else "user"
        if self.path == "/api/morning-report/generate":
            repos, window, include = body.get("repos"), body.get("window_hours"), body.get("include_github")
            if repos is not None and (not isinstance(repos, list) or not all(isinstance(r, str) for r in repos)):
                return self._json(400, {"error": "repos must be a list of owner/name strings"})
            if window is not None and (isinstance(window, bool) or not isinstance(window, (int, float))
                                       or not 1 <= float(window) <= 24 * 31):
                return self._json(400, {"error": "window_hours must be a number of hours between 1 and 744"})
            if include is not None and not isinstance(include, bool):
                return self._json(400, {"error": "include_github must be a boolean"})
            try:
                rep = morning_report.generate(repos=repos, window_hours=window, include_github=include)
            except Exception as e:
                return self._json(500, {"error": f"couldn't make the morning report: {type(e).__name__}"})
            return self._json(200, morning_report.view(rep, tag=str(body.get("tag") or "")))
        item_id, action = body.get("item_id"), body.get("action")
        if not isinstance(item_id, str) or not item_id.strip() or not isinstance(action, str) or not action.strip():
            return self._json(400, {"error": "item_id and action are required"})
        params = {k: body[k] for k in ("hours", "dry_run") if k in body}
        try:
            result = morning_report.execute_action(item_id.strip(), action.strip(), actor=actor, params=params)
        except KeyError:
            return self._json(404, {"error": f"no such report item: {item_id.strip()[:80]}"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"the action failed: {type(e).__name__}"})
        return self._json(200 if result.get("ok") else 502, result)

    def _lift_hold(self, tid, t, by="user"):
        """The user's own message or click in a held thread (or a relay's continue, by its supervisor): the hold ends.
        Under the lock."""
        h = holds.lift(t, by)
        if h:
            holds.log(tid, "hold-lifted", h, by)

    def _creator(self):
        """Who makes a thread, for the log: the user (the page), the orchestrator, or which agent."""
        if self._relayed:
            return "supervisor:" + self._relayed
        if self._authed:
            return "user"
        who = self._agent()
        return "orchestrator" if who == "ORCH" else f"agent {who}" if who else "agent"

    def _thread_request(self, *, scheduled=False, actor=None):
        actor = actor or self._creator()
        request = {"requestedAt": self._requested_at, "requestedBy": actor, "entryChannel": "agent"}
        if self._relayed:
            request["entryChannel"] = "supervisor-relay"
        elif self._authed:
            # The page marks typed text; anything else from it is a button or card click.
            request["entryChannel"] = "page-button" if actor == "board" else "page-typed"
        elif actor == "orchestrator":
            request["entryChannel"] = "orch-intake" if getattr(self, "_lane", "") == "intake" else "orchestrator"
            if request["entryChannel"] == "orch-intake":
                with store.lock:
                    ids = (intake.running() or {}).get("msgs") or []
                    if ids:
                        request["sourceMessageIds"] = list(ids)
                    batch = {m.get("id"): m for m in store.state["messages"] if m.get("id") in ids}
                    # Board notes ride along in an intake batch; only the requests themselves count.
                    originals = [batch[i] for i in ids if i in batch and batch[i].get("orch_kind") not in intake.BOARD_KINDS]
                    original = originals[0] if len(originals) == 1 else None
                    if original and (original_at := status.lifecycle_timestamp(original.get("requestedAt") or original.get("at"))):
                        request.update(requestedAt=original_at, requestedBy=original.get("requestedBy") or original.get("principal") or "unreported",
                                       requestMessageId=original["id"], dispatchedBy=actor)
                    elif len(originals) > 1:
                        # Several requests in one batch: which one this thread serves is not recorded.
                        request.update(requestedAt=None, requestedBy="unreported", dispatchedBy=actor)
        if scheduled:
            request.update(scheduledVia=request["entryChannel"], entryChannel="scheduled")
        return request

    def _dispatch_refused(self, tid: str, reason: str, by: str) -> dict[str, str]:
        store.log_decision({"thread": tid, "decision": "thread-dispatch-refused", "source": by,
                            "message": reason})
        return {"error": reason}

    def _wait(self, body):
        """POST /api/threads/wait {thread, until, then, why}: the thread waits on conditions the board checks (the same
        as start_when: another thread done / goal reached / answered, a PR merged or green, a CI run, a time) and the
        board wakes it with "then" once they hold, or tells it when one can no longer happen (board/waits.py).
        {thread, cancel: true} ends the wait. The user (the page) and the orchestrator call this."""
        if not self._may_orchestrate("set a wait at"):
            return self._json(403, {"error": "only the orchestrator and the user set a thread's wait"})
        by = self._creator()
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
        by = self._creator()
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
                            by_orch=by == "orchestrator", orch_kind="continue" if by == "orchestrator" else "",
                            orch_reason=why or reviewgate.LIMIT_DECISIONS.get(choice, choice),
                            **({"principal": by, "relay": self._relayed} if self._relayed else {}))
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
        by = self._creator()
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
            change_refused = (action == "change" and not self._page_or_supervisor()
                              and followups.needs_start_approval(t.get("followUpOf")))
            if action == "change" and not change_refused:
                conds, why = startwhen.check(body.get("start_when"), tid)
                otherwise, bad = startwhen.otherwise_of(body)
                if why or bad:
                    return self._json(400, {"error": why or bad})
                old = t["startWhen"].get("conds")
                startwhen.put(t, conds, by, otherwise)
                text = t["startWhen"]["text"]
        if change_refused:
            return self._json(409, self._dispatch_refused(tid, followups.START_APPROVAL, by))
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

    def _stop_thread(self, tid: str, why: str, by: str, *, force: bool = False) -> dict[str, Any]:
        """The one way a stop ends a thread's run (board/threadcontrol.py stop_one). Sends no turn."""
        if force:
            return threadcontrol.stop_one(tid, why, by, force=True)
        return threadcontrol.stop_one(tid, why, by)

    def _control(self, body):
        """POST /api/control {op, threads | batch | repo | thread, ...}: the thread control service
        (docs/thread-control.md). The user (the page), the orchestrator and a verified relay call it; other agents are
        refused."""
        if not self._may_orchestrate("use thread control at"):
            return self._json(403, {"error": "only the orchestrator, a supervisor and the user control threads"})
        op = str(body.get("op") or "")
        if op not in threadcontrol.OPS:
            return self._json(400, {"error": f"op must be one of: {', '.join(threadcontrol.OPS)}"})
        by = self._creator()
        why = " ".join(str(body.get("why") or "").split())[:200]
        if op == "redispatch":
            tid, brief = str(body.get("thread") or ""), str(body.get("brief") or "").strip()
            if not brief:
                return self._json(400, {"error": "brief is needed: the corrected task, as the thread should get it"})
            got = threadcontrol.redispatch(tid, brief, by, self._message_flags(body, self._agent(), tid),
                                           str(body.get("key") or ""))
            if got == "unknown":
                return self._json(400, {"error": "unknown thread"})
            return self._json(200, {"ok": True, "threads": {tid: got}, "report": threadcontrol.report([tid])})
        with store.lock:
            err, ids = threadcontrol.select(body, every=op == "report")
        if err:
            return self._json(400, {"error": err})
        if op == "report":
            named = body.get("threads") is not None or body.get("batch") or body.get("repo")
            return self._json(200, {"ok": True, "report": threadcontrol.report(ids if named else None)})
        if op in ("stop", "hold") and not why:
            return self._json(400, {"error": "why is needed: one short line the thread's row shows"})
        if op == "stop":
            outcomes = threadcontrol.stop(ids, why, by, force=bool(body.get("force")))
        elif op == "hold":
            outcomes = threadcontrol.hold(ids, why, by)
        elif op == "release":
            outcomes = threadcontrol.release(ids, by)
        else:
            outcomes = threadcontrol.start(ids, str(body.get("text") or "").strip(), by, self._message_flags(body, self._agent()))
        store.save_and_push()
        return self._json(200, {"ok": True, "threads": outcomes, "report": threadcontrol.report(ids)})

    def _group_members(self, body: dict[str, Any]) -> tuple[str, list[str]]:
        """The threads of a batch ({"batch": id}) or of a repository ({"repo": "owner/name"}: the origin of the thread's
        folder), the ones not done and not ORCH: (error, ids). Nothing else selects a group, so a wrong id stops nothing."""
        bid, repo = str(body.get("batch") or ""), str(body.get("repo") or "").strip().lower()
        if bool(bid) == bool(repo):
            return ("name one group: batch or repo", [])
        with store.lock:
            ids = batches.members(bid) if bid else [
                k for k, t in store.state["threads"].items() if t.get("cwd") and usage.repo_of(str(t["cwd"])).lower() == repo]
            return ("", [k for k in ids if k != "ORCH" and store.state["threads"][k].get("status") != "done"])

    def _federation_run(self, body):
        """POST /api/threads/federation-run {thread}: the owner's click that lets the messages another board sent to
        this thread run on this machine (board/federation_guard.py). The page's only: no agent calls it."""
        tid = str(body.get("thread") or "")
        held = federation_guard.release(tid)
        if not held:
            return self._json(409, {"error": "no message from another board waits in this thread"})
        store.save_and_push()
        first = held[0]

        def _launch() -> None:
            try:
                runs.start_run(tid, first)
            except Exception as exc:
                store.log_decision({"thread": tid, "decision": "federation-run-start-failed", "source": "board",
                                    "message": textrules.short(f"{type(exc).__name__}: {exc}", 200)})

        threading.Thread(target=_launch, daemon=True, name=f"federation-run-{tid}").start()
        return self._json(200, {"ok": True, "released": len(held)})

    def _federation_command(self, path: str, body: dict[str, Any]) -> None:
        from . import federation
        match = re.fullmatch(r"/api/federation/peers/([^/]+)/threads(?:/([^/]+)/(steer|cancel|force-stop))?", path)
        if not match and path != "/api/federation/dispatch":
            return self._json(404, {"error": "unknown federation route"})
        try:
            node = match[1] if match else _str_field(body, "peer") or _str_field(body, "board")
            tid = match[2] if match else ""
            action = match[3] if match else ""
            op = "thread.dispatch" if not action else "thread.steer" if action == "steer" else "thread.cancel"
            data = {}
            if op != "thread.cancel":
                text = _str_field(body, "text") or _str_field(body, "first_message")
                if not text.strip():
                    raise ValueError("message required")
                data["text"] = text
                if op == "thread.dispatch":
                    data["title"] = (_str_field(body, "title") or threads.title_from(text))[:200]
                    engine = _str_field(body, "engine")
                    if engine:
                        if engine not in (CLAUDE, CODEX, ANTIGRAVITY):
                            raise ValueError("unknown cloud engine")
                        data["engine"] = engine
            result = federation.queue_remote(op, _str_field(body, "request_id"), node, tid, data)
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except federation.PlacementError as exc:
            return self._json(409, {"error": str(exc)})
        return self._json(202, result)

    def _place(self, body):
        """POST /api/threads/place {board, first_message, title?, engine?}: the new-thread form's "runs on" choice of
        one of this master's nodes (board/federation.py). The thread is made on that board, runs in its cloud, and is
        listed here read-only. The page's only: no agent and no relay calls it."""
        from . import federation
        first = str(body.get("first_message") or "").strip()
        title = (" ".join(str(body.get("title") or "").split()) or threads.title_from(first)) if first else ""
        engine = str(body.get("engine") or "").strip().lower()
        if engine and engine not in (CLAUDE, CODEX, ANTIGRAVITY):
            return self._json(400, {"error": "engine is claude, codex or antigravity: a placed thread runs in the cloud"})
        try:
            placed = federation.place_on_node(str(body.get("board") or ""), title, first, engine=engine)
        except federation.PlacementError as exc:
            return self._json(409, {"error": str(exc)})
        store.log_decision({"thread": "BOARD", "decision": "federation-placed", "source": self._creator(),
                            "message": textrules.short(f"{placed['thread']} on {placed['board']}: {title}", 160),
                            "outcomes": placed["outcomes"]})
        return self._json(200, {"ok": True, **placed})

    def _hold(self, body, on):
        """POST /api/threads/hold {thread, why, stop}: the thread is held (board/holds.py); with stop, its running agent
        is stopped as the user's stop button does it (a steerable run ends its turn softly, any other is ended with
        its process tree) and the queued messages that are not the user's are dropped; without it the current run and
        what is already queued finish, and nothing new is added. POST /api/threads/release
        {thread}: the hold ends; nothing starts by itself. The user (the page) and the orchestrator call these; a work
        thread's agent is refused. A hold the user set is lifted only by the user."""
        if not self._may_orchestrate("hold or release a thread at"):
            return self._json(403, {"error": "only the orchestrator and the user hold or release threads"})
        by = self._creator()
        tid, stop = str(body.get("thread") or ""), body.get("stop", False)
        if not isinstance(stop, bool):
            return self._json(400, {"error": "stop must be true or false"})
        why = " ".join(str(body.get("why") or "").split())
        if not tid and (body.get("batch") or body.get("repo")):
            return self._hold_group(body, on, stop, why, by)
        if on and tid != "ORCH" and holds.says_finished(why):
            # finished work is closed, not held: when nothing is open the thread goes to "accept as done" (or is
            # accepted by the existing guarded rules) and no hold is set; with open work the hold stands
            with store.lock:
                already = holds.hold_of(store.state["threads"].get(tid))
            if not already:
                from . import decisions
                got = decisions.mark_complete_if_ready(tid, reason=f"finished: {why}"[:200], source=by, finished=True)
                if got.get("complete") or got.get("auto_accepted"):
                    store.log_decision({"thread": tid, "decision": "hold-finished", "source": by, "reason": why,
                                        "message": "not held: nothing is open", "auto_accepted": got.get("auto_accepted", False)})
                    return self._json(200, {"ok": True, "hold": None, "closed_instead": True,
                                            "auto_accepted": bool(got.get("auto_accepted"))})
        with store.lock:
            t = store.state["threads"].get(tid)
            if not t or (on and tid == "ORCH"):
                return self._json(400, {"error": "unknown thread"})
            queued_to_wake = None
            if not on:
                h = holds.hold_of(t)
                if not h:
                    return self._json(200, {"ok": True, "released": False})
                if tid != "ORCH" and h.get("by") == "user" and by != "user":
                    return self._json(403, {"error": "the user put this thread on hold: only the user lifts it"})
                holds.lift(t, by)
                if tid == "ORCH":
                    if str(t.get("needs") or "").startswith(("the run was stopped:", "the run broke off:", "the run went silent")):
                        t["needs"] = ""
                    queued_to_wake = runs._next_queued("ORCH")
            else:
                if not why:
                    return self._json(400, {"error": "why is needed: one short line the thread's row shows"})
                old = holds.hold_of(t)
                if old and old.get("by") == "user" and by != "user":
                    return self._json(409, {"error": "the user already holds this thread", "hold": old})
                loose = cloudend.loose(tid, t) if stop else ""     # read before the hold replaces its row
                dropped = holds.put(tid, t, why, by, stop=stop)
                h = holds.hold_of(t)
                running = tid in store.procs or t.get("run") == "running"
        if not on:
            holds.log(tid, "hold-released", h, by)
            store.save_and_push(tids=(tid,))
            if tid == "ORCH" and queued_to_wake is not None:
                _after_send("ORCH", queued_to_wake)
            return self._json(200, {"ok": True, "released": True})
        stopped = bool(stop and running)
        if stopped:
            runs.stop_run(tid)
        elif loose:                      # no run going: a cloud session that outlived the last one gets the stop
            cloudend.start_send(tid, loose, by)
        holds.log(tid, "hold", h, by, stopped=stopped, dropped=dropped)
        store.save_and_push(tids=(tid,))
        return self._json(200, {"ok": True, "hold": h, "stopped": stopped, "dropped": dropped})

    def _hold_group(self, body, on, stop, why, by):
        """/api/threads/hold or /api/threads/release with {batch} or {repo} instead of {thread}: one call for every
        thread of the group, each handled once. Held with stop, each thread's run ends as the stop button ends it and
        no turn is sent; a release lifts the holds the caller may lift (never the user's own)."""
        err, tids = self._group_members(body)
        if err:
            return self._json(400, {"error": err})
        if on and not why:
            return self._json(400, {"error": "why is needed: one short line the thread's row shows"})
        done: list[str] = []
        stopped: list[str] = []
        if on and stop:
            for k in tids:
                got = self._stop_thread(k, why, by)
                done.append(k)
                if got["stopped"]:
                    stopped.append(k)
        else:
            with store.lock:
                for k in tids:
                    t = store.state["threads"][k]
                    h = holds.hold_of(t)
                    if on and not (h and h.get("by") == "user" and by != "user"):
                        holds.put(k, t, why, by)
                        holds.log(k, "hold", holds.hold_of(t), by)
                        done.append(k)
                    elif not on and h and not (h.get("by") == "user" and by != "user"):
                        holds.lift(t, by)
                        holds.log(k, "hold-released", h, by)
                        done.append(k)
        store.save_and_push()
        return self._json(200, {"ok": True, "threads": done, "stopped": stopped})

    def _prepare_waiting_held_resume(self, tid: str, t: dict[str, Any]) -> tuple[str, Any]:
        """Release a held thread on the Waiting tab and prepare how it resumes. Under store.lock."""
        self._lift_hold(tid, t)
        t.pop("snoozeUntil", None)
        queued_msg = next((m for m in store.state["messages"]
                           if m.get("thread") == tid and m.get("state") == "queued"), None)
        if queued_msg is not None:
            t["updated"] = store.now()
            return ("after_send", queued_msg)
        return ("enqueue", holds.RELEASE_TEXT)

    def _waiting_release_hold(self, body: dict[str, Any]) -> None:
        """POST /api/waiting/release-hold: immediately release and resume all held threads on the Waiting tab
        without touching startWhen or dependency-waiting (waitFor) threads."""
        only_raw = body.get("threads")
        only: set[str] | None = None
        if only_raw is not None:
            if not (isinstance(only_raw, list) and all(isinstance(x, str) for x in only_raw)):
                return self._json(400, {"error": "threads must be a list of thread ids"})
            only = set(only_raw)
        actions: list[tuple[str, str, Any]] = []
        with store.lock:
            now_s = time.time()
            messages = store.state["messages"]
            permissions = store.state["permissions"]
            for tid, t in list(store.state["threads"].items()):
                if only is not None and tid not in only:
                    continue
                if not status.waiting_held(t, messages, permissions, now_s):
                    continue
                kind, item = self._prepare_waiting_held_resume(tid, t)
                actions.append((tid, kind, item))
        if actions:
            store.save_and_push()
        released: list[str] = []
        errors: list[str] = []
        for tid, kind, item in actions:
            if kind == "start_msg":
                released.append(tid)
                runs.start_run(tid, item)
            elif kind == "after_send":
                released.append(tid)
                _after_send(tid, item)
            else:
                msg = threads.enqueue(tid, item, principal="user", via="button")
                if msg is not None:
                    released.append(tid)
                else:
                    errors.append(tid)
        return self._json(200, {"ok": True, "released": released, "errors": errors})

    def _waiting_run_all(self, body: dict[str, Any]) -> None:
        """POST /api/waiting/run-all {confirm: true}: release held Waiting threads and force-start runnable
        Waiting threads including those waiting on startWhen / waitFor dependencies."""
        if body.get("confirm") is not True:
            return self._json(400, {"error": "explicit confirmation required (confirm: true) to force-start waiting threads"})
        only_raw = body.get("threads")
        only: set[str] | None = None
        if only_raw is not None:
            if not (isinstance(only_raw, list) and all(isinstance(x, str) for x in only_raw)):
                return self._json(400, {"error": "threads must be a list of thread ids"})
            only = set(only_raw)
        from . import quota
        actions: list[tuple[str, str, Any, str]] = []
        mutated_under_lock = False
        with store.lock:
            now_s = time.time()
            messages = store.state["messages"]
            permissions = store.state["permissions"]
            for tid, t in list(store.state["threads"].items()):
                if only is not None and tid not in only:
                    continue
                if not status.waiting_runnable(t, messages, permissions, now_s):
                    continue
                if startwhen.waiting(t):
                    if startwhen.refusal(t, "user"):
                        continue
                    if t.pop("snoozeUntil", None) is not None:
                        mutated_under_lock = True
                    actions.append((tid, "start_when", None, "force"))
                    continue
                w = waits.wait_of(t)
                if w is not None:
                    then_text = str(w.get("then") or "").strip() or "Go on with what your last report lists as left."
                    waits.end(tid, t, "you force-started all waiting threads", "user")
                    self._lift_hold(tid, t)
                    t.pop("snoozeUntil", None)
                    t.pop("limit", None)
                    t.pop("parked", None)
                    t.pop("handoff", None)
                    t["updated"] = store.now()
                    mutated_under_lock = True
                    queued_msg = next((m for m in messages if m.get("thread") == tid and m.get("state") == "queued"), None)
                    if queued_msg is not None:
                        actions.append((tid, "after_send", queued_msg, "force"))
                    else:
                        actions.append((tid, "enqueue", then_text, "force"))
                    continue
                if holds.hold_of(t):
                    kind, item = self._prepare_waiting_held_resume(tid, t)
                    mutated_under_lock = True
                    actions.append((tid, kind, item, "held"))
                    continue
                queued_msg = next((m for m in messages if m.get("thread") == tid and m.get("state") == "queued"), None)
                if queued_msg is not None:
                    quota.lift_park(tid, t, queued_msg, "Run all")    # (it starts past a spent pool, parked or not)
                t.pop("snoozeUntil", None)
                t.pop("limit", None)
                t.pop("handoff", None)
                t.pop("parked", None)
                t["updated"] = store.now()
                mutated_under_lock = True
                if queued_msg is not None:
                    actions.append((tid, "after_send", queued_msg, "other"))
                else:
                    actions.append((tid, "enqueue", "Board: continue from waiting.", "other"))
        if mutated_under_lock:
            store.save_and_push()
        started: list[str] = []
        released: list[str] = []
        force_started: list[str] = []
        errors: list[str] = []
        for tid, kind, item, bucket in actions:
            if kind == "start_when":
                if startwhen.start(tid, "you force-started all waiting threads", "user"):
                    orch.user_answered(tid, "started it now")
                    started.append(tid)
                    force_started.append(tid)
                else:
                    errors.append(tid)
                continue
            if kind == "start_msg":
                runs.start_run(tid, item)
                ok = True
            elif kind == "after_send":
                _after_send(tid, item)
                ok = True
            else:
                ok = threads.enqueue(tid, item, principal="user", via="button") is not None
            if ok:
                started.append(tid)
                if bucket == "held":
                    released.append(tid)
                elif bucket == "force":
                    force_started.append(tid)
                    orch.user_answered(tid, "started it now")
            else:
                errors.append(tid)
        return self._json(200, {"ok": True, "started": started, "released": released,
                                "force_started": force_started, "errors": errors})

    def do_POST(self):
        self._requested_at = time.time()
        if store.CANARY:
            return self._refuse(403, "read-only canary")
        with quiet.doing("request", self.path):
            if quiet.RESTARTING.is_set():
                return self._refuse(503, "restarting")
            return self._post()

    def do_PATCH(self):
        """Only PATCH /api/routes/<key>: the same checks as a POST (host, origin, the page's session)."""
        self._requested_at = time.time()
        if store.CANARY:
            return self._refuse(403, "read-only canary")
        with quiet.doing("request", self.path):
            if quiet.RESTARTING.is_set():
                return self._refuse(503, "restarting")
            m = _ROUTE_RE.match(self.path.split("?", 1)[0])
            if not m or m.group(2):
                return self._refuse(405, "PATCH is only for /api/routes/<key>")
            return self._post()

    def _scheduled_routes_get(self, path: str):
        """GET /api/routes (every route), /api/routes/<id> (one, with its latest snapshot) and
        /api/routes/<id>/report (the latest snapshot alone) and /api/routes/<id>/runs (every run kept, each with
        its stations, and the route's adaptations and KPIs)."""
        from . import routes
        try:
            return self._scheduled_routes_read(path)
        except routes.RoutesFileError as e:
            return self._json(503, {"error": str(e)})

    def _scheduled_routes_read(self, path: str):
        from . import routes
        if path == "/api/routes":
            return self._json(200, {"routes": routes.list_routes()})
        m = _ROUTE_RE.match(path)
        if m is None:
            return self._json(404, {"error": "unknown route"})
        pid, sub = m.group(1), m.group(2)
        if sub in ("run", "ack"):
            return self._json(405, {"error": f"POST /api/routes/{pid}/{sub}"})
        try:
            one = routes.get_route(pid)
        except KeyError:
            return self._json(404, {"error": f"unknown route: {pid}"})
        if sub == "runs":
            return self._json(200, routes.history(pid))
        snap = routes.snapshot(pid)
        if sub == "report":
            return self._json(200, {"route": pid, "title": one["title"], "snapshot": snap})
        return self._json(200, {"route": one, "snapshot": snap})

    def _scheduled_routes_write(self, path: str, body: dict[str, Any]):
        """POST /api/routes (create), POST /api/routes/<id>/run (run now), POST /api/routes/<id>/ack (the
        report was opened: settle the thread), PATCH /api/routes/<id> (title, enabled, schedule, deep_link)."""
        from . import routes
        if not self._authed:
            return self._json(403, {"error": "only the board page may do this"})
        m = _ROUTE_RE.match(path)
        try:
            if path == "/api/routes":
                if getattr(self, "command", "POST") != "POST":
                    return self._json(405, {"error": "POST /api/routes"})
                return self._json(201, {"ok": True, "route": routes.create_route(body)})
            if m is None:
                return self._json(404, {"error": "unknown route"})
            pid, sub = m.group(1), m.group(2)
            if getattr(self, "command", "POST") == "PATCH":
                return self._json(200, {"ok": True, "route": routes.update_route(pid, body)})
            if sub == "run":
                return self._json(200, {"ok": True, "run": routes.run_route(pid, "manual"), "route": routes.get_route(pid)})
            if sub == "ack":
                return self._json(200, routes.ack_route(pid))
            return self._json(405, {"error": f"PATCH /api/routes/{pid}, or POST /api/routes/{pid}/run"})
        except KeyError:
            return self._json(404, {"error": "unknown route"})
        except FileExistsError as e:
            return self._json(409, {"error": f"a route {e} already exists"})
        except routes.RoutesFileError as e:
            return self._json(503, {"error": str(e)})
        except routes.RouteError as e:
            return self._json(400, {"error": str(e)})

    def _post(self):
        path_only = self.path.split("?", 1)[0]
        if path_only in ("/webhooks/trunk", "/webhooks/github"):
            # Svix HMAC-SHA256 authenticated webhook endpoint (fail closed when secret is missing or invalid).
            # Does not rely on browser cookies or Origin headers so tunnels/reverse proxies and Trunk can deliver directly.
            try:
                size = max(0, int(self.headers.get("Content-Length", 0) or 0))
            except ValueError:
                return self._refuse(400, "bad request")
            if size > AGENT_BODY_MAX:
                return self._refuse(413, "too large")
            raw = self.rfile.read(size) if size else b""
            if path_only == "/webhooks/github":
                from . import pr_recovery
                return self._json(*pr_recovery.webhook(raw, self.headers))
            code, resp = trunk_webhooks.handle_http(raw, self.headers)
            return self._json(code, resp)
        if path_only.startswith("/api/plugins/webhook/"):
            return self._plugin_webhook(path_only)
        # Who may ask is settled BEFORE the body is read: Host, Origin, then the session (callers without it may only
        # use AGENT_PATHS, with a smaller body). A refused request's body is never read; the connection closes.
        remote = not mobile_auth.is_loopback(getattr(self, "client_address", None))
        if AGENT_HEADER in self.headers:
            return self._refuse(403, "read only")
        if remote or mobile_auth.presented(self.headers):
            if self.headers.get(relay.HEADER):
                return self._refuse(403, "send a single credential")
            if not self._mobile_request("POST", remote=remote):
                return
            raw = self._mobile_body
            size = len(raw)
        else:
            if not self._host_ok():
                return self._refuse(403, "unknown host")
            if not self._origin_ok():
                return self._refuse(403, "only the board page may do this")
            self._authed, self._relayed = self._signed_in() and not self.headers.get(relay.HEADER), ""
            if self._authed:
                agent = self._agent()        # a cookie an agent got hold of counts for nothing: it is an agent's call
                if agent:
                    self._authed = False
                    self._agent_refused(agent, "an agent used the board's cookie on")
            if self._authed and self.path in ("/api/send", "/api/threads/new", "/api/edit", "/api/threads/place"):
                # The actual socket owner must be a browser outside Board run trees.
                self._authed = agent == "" and self._browser()
            if not self._authed and not _is_agent_path(self.path) and not (
                    self.headers.get(relay.HEADER) and _is_relay_path(self.path)):     # the signature is checked below
                return self._refuse(403, "only the board page may do this (reload the page if the board just restarted)")
            try:
                size = max(0, int(self.headers.get("Content-Length", 0) or 0))
            except ValueError:
                return self._refuse(400, "bad request")
            if size > (26 * 1024 * 1024 if self._authed else AGENT_BODY_MAX):
                return self._refuse(413, "files up to 25 MB" if self._authed else "too large")
            raw = self.rfile.read(size) if size else b""
        if path_only == "/logout":
            # only the signed-in board page on this PC ends its session (an agent's call never got this far)
            if remote or not self._authed:
                return self._json(403, {"error": "only the board page may do this"})
            end_session("signed out from the board page")
            body_out = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Set-Cookie", f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body_out)))
            self.end_headers()
            self.wfile.write(body_out)
            return None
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
        if path_only.startswith("/api/federation/"):
            if remote or not self._authed or not self._browser():
                return self._json(403, {"error": "only the board page may dispatch"})
            if path_only == "/api/federation/role":
                role = body.get("role")
                if role not in ("master", "peer", "node"):
                    return self._json(400, {"error": "expected master, peer or node"})
                mode = "node" if role == "peer" else role
                why = runsettings.save("federation.mode", mode)
                return self._json(400 if why else 200, {"error": why} if why else {"role": mode})
            return self._federation_command(path_only, body)
        try:
            body = thread_ids.links(body, _aliases())
            thread_id = _str_field(body, "thread")
            message_text = _str_field(body, "text")
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        # Who is asking. The signed-in browser is the user. Anything else (ORCH's curl, the helper scripts, any agent)
        # may only send messages and propose threads, and those are marked as an agent's, never counted as the user's.
        # Their text is not word-filtered: a thread's own permission prompts still go to the user.
        if not self._authed and needs_user(self.path, body) and not (self._relayed and relay_may(self.path, body)):
            return self._json(403, {"error": "only the board page may do this (reload the page if the board just restarted)"})
        if self._relayed:
            store.log_decision({"thread": str(body.get("thread") or "BOARD")[:20], "decision": "relayed", "source": "supervisor:" + self._relayed,
                                "via": self._relayed, "message": self.path.split("?", 1)[0]})
        if self.path == "/api/stray-servers/stop":
            from . import stray_servers
            if remote or not self._authed or not self._browser():
                return self._json(403, {"error": "only the local board page may stop servers"})
            try:
                remaining = stray_servers.stop()
            except (OSError, ValueError, subprocess.SubprocessError):
                return self._json(503, {"error": "Could not check running servers"})
            return self._json(200, {"strayServers": remaining})
        if self.path == "/api/engines/back":
            # the user's (or a verified relay's) word that an engine marked out by a usage limit works again before the
            # reset its notice named: only a successful run clears the mark, and none starts while it is set (19 Dec:
            # Codex reset early and stayed blocked for days)
            from . import continuity
            if not self._authed and not self._relayed:
                return self._json(403, {"error": "only the board page or a signed supervisor may do this"})
            engine = str(body.get("engine") or "").strip().lower()
            with store.lock:
                was = (store.state.get("accounts") or {}).get(continuity.account(engine))
                cleared = continuity.clear(engine, confirmed=True) if engine else False
            if not cleared:
                return self._json(404, {"error": f"{engine or 'no engine'} is not marked out"})
            said_by = ("supervisor:" + self._relayed) if self._relayed else "user"
            store.log_decision({"thread": "BOARD", "decision": "engine-back", "engine": engine, "by": said_by,
                                "was": was if isinstance(was, dict) else {}})
            store.save_and_push()
            return self._json(200, {"ok": True, "engine": engine, "by": said_by})
        if self.path in ("/api/perm/ask", "/api/perm/peek"):
            # the permission bridge's question (perm_mcp.py). It counts only from the run it names: that thread runs, the
            # run is its current one, and the asking process descends from that run (when the system can say)
            tid, run = str(body.get("thread") or ""), str(body.get("run") or "")
            with store.lock:
                t = store.state["threads"].get(tid)
                current = bool(t) and t.get("run") == "running" and run == str(t.get("runId") or "")
                if tid == "ORCH" and run and run == intake.run_id():
                    current = True                       # the orchestrator's intake run, next to its main run
            if not current:
                current = adopt.take(tid, run, adopt.asker(self)) in ("current", "adopted")
            self._looked_up = False
            who = self._agent() if current else ""
            # a lookup that can't say counts for nothing here (the bridge is a process on this machine, always found);
            # only where the board can't look at all (another system, a request built by hand) is it taken as before
            if not current or (who != tid and not (who is None and not self._looked_up)):
                # say which of the checks failed: the run is not the thread's current one, or the process asking is not
                # (or can't be shown to be) that thread's agent
                why = "the run is not this thread's current one" if not current else \
                    f"the asking process is {'unknown' if who is None else 'no agent run' if who == '' else 'thread ' + str(who)}"
                self._agent_refused(tid, f"a permission question not from run {run[:12]} of this thread ({why}) at")
                return self._json(403, {"error": "this question doesn't come from that thread's running agent"})
            if self.path == "/api/perm/peek":            # the command hook: is this step approved right now? (no card)
                return self._json(200, permissions.peek(body))
            if error := permissions.request_limit_error(body):
                code = 413 if isinstance(body.get("tool"), str) and isinstance(body.get("input"), dict) else 400
                return self._json(code, {"error": error})
            what = permissions.take_request(body)
            if not what:
                return self._json(400, {"error": "not a permission question"})
            if what == "orchestrator":
                from . import steps                  # here: steps needs the engine, which needs this module
                steps.decide_async(str(body["id"]))
            return self._json(200, {"ok": True})
        if self.path == "/api/metrics/feedback/evaluate":
            if not self._may_orchestrate("run the metrics evaluation at"):
                return self._json(403, {"error": "only the orchestrator and the user run the metrics evaluation"})
            return self._metrics_feedback_evaluate(body)
        if self.path == "/api/stats/baseline":
            if not self._may_orchestrate("record a baseline at"):
                return self._json(403, {"error": "only the orchestrator and the user record baselines"})
            # record the numbers of a period as a baseline to compare later periods against (data/baselines)
            try:
                q = {k: [str(body[k])] for k in ("from", "to", "days") if body.get(k) not in (None, "")}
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
                if not t or t.get("engine") != CODEX:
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
        board_setting = self.path == "/api/settings" and "key" in body
        if board_setting and any(field in body for field in ("thread", "mode", "allow", "revoke")):
            return self._json(400, {"error": "change board settings and thread permissions separately"})
        if self.path == "/api/run-settings" or board_setting:
            why = runsettings.save(body.get("key"), body.get("value"), body.get("reset") is True)
            return self._json(400 if why else 200, {"error": why} if why else runsettings.describe())
        if self.path == "/api/storage/cleanup":
            from . import storage
            raw_dry = body.get("dry_run", True)
            if not isinstance(raw_dry, bool):
                return self._json(400, {"error": "dry_run must be a boolean"})
            raw_cats = body.get("categories")
            cats: list[str] | None = None
            if raw_cats is not None:
                if not isinstance(raw_cats, list) or not all(isinstance(c, str) for c in raw_cats):
                    return self._json(400, {"error": "categories must be a list of category names"})
                cats = [c.strip() for c in raw_cats if c.strip()]
                invalid = [c for c in cats if c not in storage.CATEGORIES]
                if invalid:
                    return self._json(400, {"error": "unknown storage category: " + ", ".join(invalid)})
            raw_pressure = body.get("pressure")
            pressure_arg: str | None = None
            if raw_pressure is not None and raw_pressure != "":
                if not isinstance(raw_pressure, str) or raw_pressure.strip().lower() not in ("ok", "warn", "critical"):
                    return self._json(400, {"error": "pressure must be ok, warn, or critical"})
                pressure_arg = raw_pressure.strip().lower()
            try:
                report = storage.prune(dry_run=raw_dry, categories=cats, pressure_override=pressure_arg)
            except Exception as e:
                return self._json(500, {"error": f"storage cleanup failed: {type(e).__name__}"})
            return self._json(200, report)
        if path_only == "/api/routes" or _ROUTE_RE.match(path_only):
            return self._scheduled_routes_write(path_only, body)
        if getattr(self, "command", "POST") == "PATCH":
            return self._json(405, {"error": "PATCH is only for /api/routes/<key>"})
        if self.path == "/api/plugins/routes":
            return self._routes(body)
        if self.path == "/api/plugins/configure":
            from . import plugins
            if not self._authed:
                return self._json(403, {"error": "only the board page may do this"})
            pid = body.get("id")
            if not isinstance(pid, str):
                return self._json(400, {"error": "Expected a plugin id"})
            try:
                values = plugins.REGISTRY.configure(pid, body.get("changes"))
            except KeyError:
                return self._json(404, {"error": "Unknown plugin"})
            except (TypeError, ValueError, OverflowError):
                return self._json(400, {"error": "Check the plugin settings"})
            except RuntimeError:
                return self._json(409, {"error": "Could not save plugin settings"})
            return self._json(200, {"ok": True, "values": values})
        if self.path == "/api/plugins/toggle":
            from . import plugins
            pid = body.get("id")
            enabled = body.get("enabled")
            if not isinstance(pid, str) or not pid.strip():
                return self._json(400, {"error": "id must be a non-empty plugin id"})
            if not isinstance(enabled, bool):
                return self._json(400, {"error": "enabled must be a boolean"})
            try:
                info = plugins.set_enabled(pid.strip(), enabled)
            except KeyError:
                return self._json(404, {"error": f"unknown plugin: {pid.strip()}"})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": f"plugin toggle failed: {type(e).__name__}"})
            return self._json(200, {"ok": True, "plugin": info})
        if self.path == "/api/plugins/reload":
            from . import plugins
            if not self._authed:
                return self._json(403, {"error": "only the board page may do this"})
            try:
                return self._json(200, {"ok": True, **plugins.reload()})
            except Exception as e:
                return self._json(500, {"error": f"plugin reload failed: {type(e).__name__}"})
        if self.path == "/api/plugins/install":
            from . import plugins
            if not self._authed:
                return self._json(403, {"error": "only the board page may do this"})
            source = body.get("source") if body.get("source") is not None else body.get("path")
            force = body.get("force", False)
            if not isinstance(source, str) or not source.strip() or "\0" in source:
                return self._json(400, {"error": "source must be a non-empty local directory or .zip path"})
            if not isinstance(force, bool):
                return self._json(400, {"error": "force must be a boolean"})
            try:
                res = plugins.install_plugin(source.strip(), force=force)
            except FileExistsError as e:
                return self._json(409, {"error": str(e)})
            except (FileNotFoundError, ValueError) as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": f"plugin install failed: {type(e).__name__}"})
            return self._json(200, {
                "ok": True,
                "id": res["id"],
                "manifest": res["manifest"],
                "plugin": res["plugin"],
                "card": res["plugin"].get("card"),
            })
        if self.path == "/api/session-attach/steer":
            if not self._authed:
                return self._json(403, {"error": "only the board page may do this"})
            return self._session_attach_steer(body)
        if self.path == "/api/plugins/action":
            from . import plugins
            pid = body.get("id")
            action = body.get("action")
            params = body.get("params")
            if not isinstance(pid, str) or not pid.strip():
                return self._json(400, {"error": "id must be a non-empty plugin id"})
            if not isinstance(action, str) or not action.strip():
                return self._json(400, {"error": "action must be a non-empty string"})
            if params is not None and not isinstance(params, dict):
                return self._json(400, {"error": "params must be a JSON object"})
            try:
                result = plugins.run_action(pid.strip(), action.strip(), params or {})
            except KeyError:
                return self._json(404, {"error": f"unknown plugin: {pid.strip()}"})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except RuntimeError as e:
                return self._json(409, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": f"plugin action failed: {type(e).__name__}"})
            return self._json(200, {"ok": True, "pluginId": pid.strip(), "action": action.strip(), "result": result})
        if self.path in ("/api/morning-report/generate", "/api/morning-report/action"):
            return self._morning_report(body)
        if self.path == "/api/decision-preset":
            before = policy.signature()
            why = runsettings.apply_decision_preset(body.get("preset"))
            if why:
                return self._json(409, {"error": why})
            pol = policy.describe()
            cfg = runsettings.describe()
            store.log_decision({"thread": "BOARD", "decision": "policy", "source": "user",
                                "preset": pol["preset"], "decision_preset": cfg.get("decision_preset"),
                                "signature": pol["signature"]})
            with store.lock:
                store.state["policySignature"] = pol["signature"]
            again = decisions.redecide_waiting("the decision preset changed") if pol["signature"] != before else []
            return self._json(200, {"ok": True, "settings": cfg, "policy": pol, "redeciding": again})
        if self.path == "/api/never-touch-test":
            listed = body.get("rules")
            if not isinstance(listed, list) or len(listed) > 50 or len(str(body.get("path") or "")) > 4096:
                return self._json(400, {"error": "Use at most 50 rules and a path up to 4096 characters"})
            rules, problems = policy.never_parse(listed)
            path = str(body.get("path") or "")
            matches = [r["glob"] for r in rules if any(policy._nt_covers(r, f) for f in policy.never_forms(path))]
            return self._json(200, {"matches": matches, "problems": problems})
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
        if self.path == "/api/threads/cloud-request/abandon":
            # The page's, or a verified relay in its own name (RELAY_ACTIONS). Neither agent text nor a source=user
            # field is authority.
            if not self._authed and not self._relayed:
                return self._json(403, {"error": "only the board page may abandon a cloud request"})
            if body.get("acknowledge_remote_unknown") is not True:
                return self._json(400, {"error": "acknowledge that remote execution may still be running"})
            from . import cloudturns
            with store.lock:
                why = cloudturns.abandon(thread_id, str(body.get("run") or ""), str(body.get("reason") or ""),
                                         str(body.get("version") or ""), by=self._creator() if self._relayed else "user")
            if why:
                return self._json(409, {"error": why})
            store.save_and_push()
            # Admission may be released only after the user hold and stopped messages reach disk.
            store.flush()
            with store.lock:
                why = cloudturns.finish_abandon(thread_id, str(body.get("run") or ""))
            if why:
                return self._json(409, {"error": why})
            return self._json(200, {"ok": True, "remote_status": "unknown", "held": True, "submitted": False})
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
            target = store.state["threads"].get(str(body.get("thread") or "")) or {}
            engine = str(target.get("engine") or CLAUDE)
            if body.get("cloud") and engine == CODEX:
                from .engines import codex_cloud
                why = codex_cloud.missing()         # probe outside the board lock; set_cloud then uses its cache
                if why:
                    return self._json(409, {"error": why})
            if body.get("cloud") and engine == ANTIGRAVITY:
                from .engines import antigravity_cloud
                why = antigravity_cloud.missing()
                if why:
                    return self._json(409, {"error": why})
            why = cloud.check_options(body.get("env"), body.get("skills"), engine)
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
            store.save_and_push(tids=(str(body.get("thread") or ""),))
            return self._json(200, {"ok": True})
        if self.path == "/api/threads/win-verify":
            if not self._may_orchestrate("run Windows staging verification at"):
                return self._json(403, {"error": "only the user or the orchestrator triggers Windows staging verification"})
            from . import winverify
            raw_tests = body.get("tests")
            if raw_tests is not None and not (isinstance(raw_tests, list) and all(isinstance(x, str) for x in raw_tests)):
                return self._json(400, {"error": "tests must be a list of relative test paths under tests/"})
            code, payload_out = winverify.trigger_api(
                str(body.get("thread") or ""),
                str(body.get("repo") or ""),
                str(body.get("branch") or ""),
                str(body.get("sha") or ""),
                tests=raw_tests,
                mode=str(body.get("mode") or "targeted"),
                notify=body.get("notify", True) is not False,
            )
            return self._json(code, payload_out)
        if self.path == "/api/threads/profile":
            # an idle thread's capability profile (board/capabilities.py): the page, a relay or the orchestrator
            if not self._may_orchestrate("change a thread's capability profile at"):
                return self._json(403, {"error": "only the user or the orchestrator changes a thread's capability profile"})
            tid = str(body.get("thread") or "")
            try:
                profile = capabilities.normalize_profile(body.get("capability_profile") or None)
            except ValueError as ex:
                return self._json(400, {"error": str(ex)})
            if not body.get("capability_profile"):
                return self._json(400, {"error": "capability_profile is needed: " + ", ".join(capabilities.PROFILE_NAMES)})
            source = self._creator()
            with store.lock:
                before = capabilities.profile_of(store.state["threads"].get(tid) or {})
                why = threads.change_profile(tid, profile, source=source)
            if why:
                return self._json(404 if why == "unknown thread" else 409, {"error": why})
            if before != profile:
                store.log_decision({"thread": tid, "decision": "capability-profile", "source": source,
                                    "message": f"capability profile {before} -> {profile}"})
            store.save_and_push(tids=(tid,))
            return self._json(200, {"ok": True, "thread": tid, "capability_profile": profile})
        if self.path == "/api/threads/engine":
            # "run on …" for an idle thread: from the page (or supervisor relay) or verified ORCH.
            # Arbitrary work threads and unnamed callers are refused (403).
            if not self._may_orchestrate("change a thread's engine at"):
                return self._json(403, {"error": "only the user or the orchestrator changes a thread's engine: "
                                                 "ask the user, or the orchestrator, to switch it"})
            tid = str(body.get("thread") or "")
            if not body.get("engine"):
                return self._json(400, {"error": "engine is needed: claude, codex, pi or antigravity"})
            engine, model, why = agents.pick_engine(body.get("engine"), body.get("model"))
            if why:
                return self._json(400, {"error": why})
            with store.lock:
                cloud_thread = bool((store.state["threads"].get(tid) or {}).get("cloud"))
            if cloud_thread and engine == CODEX:
                from .engines import codex_cloud
                codex_cloud.missing()               # warm the capability cache before a cloud provider change
            if cloud_thread and engine == ANTIGRAVITY:
                from .engines import antigravity_cloud
                antigravity_cloud.missing()         # (three CLI runs, slow on a cold start: only a cloud thread needs them)
            source = self._creator()
            with store.lock:
                why = threads.change_engine(tid, engine, model, source=source)
            if why:
                return self._json(409, {"error": why})
            store.save_and_push(tids=(tid,))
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
        if path_only == "/api/resources":
            if not isinstance(body, dict):
                return self._json(400, {"error": "resource payload must be a JSON object"})
            repo_store = store.board_store()
            if not isinstance(repo_store, db.SqliteBoardStore):
                return self._json(503, {"error": "SQLite store unavailable"})
            action = str(body.get("action") or "upsert").strip().lower()
            try:
                if action == "upsert":
                    saved = resources.upsert_resource(repo_store, body)
                    store.log_decision({"thread": "BOARD", "decision": "resource-upsert", "source": "user",
                                        "resource_id": saved["resource_id"], "kind": saved["kind"]})
                    return self._json(200, {"ok": True, "resource": saved})
                if action == "delete":
                    rid = str(body.get("resource_id") or "").strip()
                    if not rid or not resources.delete_resource(repo_store, rid):
                        return self._json(404, {"error": "no such resource"})
                    store.log_decision({"thread": "BOARD", "decision": "resource-delete", "source": "user",
                                        "resource_id": rid})
                    return self._json(200, {"ok": True, "deleted": rid})
                if action == "grant":
                    grant, lease_token = resources.issue_grant(
                        repo_store,
                        principal_id=str(body.get("principal_id") or ""),
                        resource_id=str(body.get("resource_id") or ""),
                        capability=str(body.get("capability") or "keyhole:proxy"),
                        grant_id=str(body.get("grant_id") or ""),
                        allowed_hosts=body.get("allowed_hosts"),
                        allowed_methods=body.get("allowed_methods"),
                        allowed_paths=body.get("allowed_paths"),
                        budget_cap_eur=body.get("budget_cap_eur"),
                        expires_at=body.get("expires_at"),
                        ttl_seconds=body.get("ttl_seconds"),
                        meta=body.get("meta") if isinstance(body.get("meta"), dict) else None,
                    )
                    store.log_decision({"thread": "BOARD", "decision": "resource-grant", "source": "user",
                                        "grant_id": grant["grant_id"], "resource_id": grant["resource_id"],
                                        "principal_id": grant["principal_id"]})
                    return self._json(200, {"ok": True, "grant": grant, "lease_token": lease_token})
                if action == "revoke_grant":
                    gid = str(body.get("grant_id") or "").strip()
                    if not gid or not resources.revoke_grant(repo_store, gid):
                        return self._json(404, {"error": "no such grant"})
                    store.log_decision({"thread": "BOARD", "decision": "resource-grant-revoked", "source": "user",
                                        "grant_id": gid})
                    return self._json(200, {"ok": True, "revoked": gid})
                if action == "list_grants":
                    grants_list = resources.list_grants(
                        repo_store,
                        principal_id=str(body.get("principal_id") or "").strip(),
                        resource_id=str(body.get("resource_id") or "").strip(),
                        active_only=bool(body.get("active_only")),
                    )
                    return self._json(200, {"grants": grants_list})
            except (resources.ResourceValidationError, ValueError) as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(400, {"error": f"unknown resources action: {action!r}"})
        if path_only == "/api/policy-rules":
            if not isinstance(body, dict):
                return self._json(400, {"error": "policy-rules payload must be a JSON object"})
            repo_store = store.board_store()
            if not isinstance(repo_store, db.SqliteBoardStore):
                return self._json(503, {"error": "SQLite store unavailable"})
            action = str(body.get("action_op") or body.get("op") or "upsert").strip().lower()
            if action == "upsert" and body.get("action") in ("delete", "evaluate"):
                action = str(body["action"]).strip().lower()
            try:
                if action == "upsert":
                    saved_rule = resources.upsert_policy_rule(repo_store, body)
                    store.log_decision({"thread": "BOARD", "decision": "policy-rule-upsert", "source": "user",
                                        "rule_id": saved_rule["rule_id"], "effect": saved_rule["effect"]})
                    return self._json(200, {"ok": True, "policy_rule": saved_rule})
                if action == "delete":
                    rid = str(body.get("rule_id") or "").strip()
                    if not rid or not resources.delete_policy_rule(repo_store, rid):
                        return self._json(404, {"error": "no such policy rule"})
                    store.log_decision({"thread": "BOARD", "decision": "policy-rule-delete", "source": "user",
                                        "rule_id": rid})
                    return self._json(200, {"ok": True, "deleted": rid})
                if action == "evaluate":
                    rid = str(body.get("resource_id") or "").strip()
                    res_obj = repo_store.get_resource(rid) if rid else None
                    dec = resources.evaluate_policy(
                        repo_store,
                        action=str(body.get("policy_action") or body.get("target_action") or "*"),
                        resource=res_obj,
                        principal_id=str(body.get("principal_id") or ""),
                        environment_class=str(body.get("environment_class") or ""),
                        owner_scope=str(body.get("owner_scope") or ""),
                        repo=str(body.get("repo") or ""),
                        batch=str(body.get("batch") or ""),
                        host=str(body.get("host") or ""),
                        method=str(body.get("method") or ""),
                        path=str(body.get("path") or ""),
                        proposed_spend_eur=float(body.get("proposed_spend_eur") or 0.0),
                    )
                    return self._json(200, {"ok": True, "decision": dec.as_dict()})
            except (resources.ResourceValidationError, ValueError) as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(400, {"error": f"unknown policy-rules operation: {action!r}"})
        if self.path == "/api/orch/view":
            if not self._may_orchestrate("read the board view at"):
                return self._json(403, {"error": "only the orchestrator and the user may read the board view"})
            return self._json(200, {"view": orch.board_view()})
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
            store.log_decision({"thread": "BOARD", "decision": "repo-rule", "source": source,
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
            store.save_and_push(tids=(tid,))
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
            store.save_and_push(tids=(tid,))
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
                t.pop("codex_sid", None)
                t.pop("pi_sid", None)            # a Pi thread starts a fresh session (the old one stays in Pi's folder)
                t.pop("agy_sid", None)           # so does an Antigravity thread (agy keeps the old conversation)
                taint.clear_taint(t)
            store.save_and_push()
            return self._json(200, {"ok": True, "archived": len(old)})
        if self.path == "/api/accept-done":
            return self._accept_done(body.get("threads"))
        if self.path in ("/api/status", "/api/continue", "/api/send", "/api/threads/from-text", "/api/threads/new"):
            return self._receive(body, thread_id, message_text)
        return self._other_post(body, thread_id)

    def _receive(self, body, thread_id, message_text):
        request_id = body.get("request_id") or body.get("requestId") or self.headers.get("Idempotency-Key", "")
        if any(not isinstance(body[k], str) for k in ("request_id", "requestId") if k in body):
            return self._json(400, {"error": "invalid request id"})
        if not isinstance(request_id, str) or len(request_id) > 256:
            return self._json(400, {"error": "invalid request id"})
        principal = actor.resolve(browser=self._authed, relay=self._relayed, peer="" if self._page_or_supervisor() else self._agent())
        envelope = {k: v for k, v in body.items() if k not in ("request_id", "requestId")}
        try:
            repository = store.board_store()
            scope = "BOARD" if self.path.startswith("/api/threads/") else thread_id
            admission = repository.reserve(scope, principal.id, self.path.removeprefix("/api/"), request_id or uuid.uuid4().hex,
                                           envelope, SENDER_LIMIT, GLOBAL_LIMIT)
        except OSError:
            return self._json(503, {"error": "capacity_unavailable"})
        except db.IdempotencyConflict as exc:
            return self._json(exc.status, {"error": exc.code})
        except db.CapacityError as exc:
            return self._json(exc.status, {"error": exc.code})
        except (ValueError, RecursionError):
            return self._json(400, {"error": "invalid envelope"})
        if isinstance(admission, dict):
            return self._json(409 if admission.get("error") else 200, admission)
        try:
            try:
                code, result = self._command_result(body, thread_id, message_text, request_id, repository, admission)
            except threads.Draining as exc:      # the fleet tool drained this board: no new thread (docs/fleet.md)
                code, result = 409, {"error": str(exc)}
            except BaseException:
                # An unhandled error must still release the reservation, or the sender's SENDER_LIMIT slot stays
                # held for good and every later request from it is refused with 429 backend_overloaded.
                try:
                    repository.finish(admission, None)
                except OSError:
                    pass
                raise
            repository.finish(admission, result if code == 200 else None)
        except OSError:
            return self._json(503, {"error": "capacity_unavailable"})
        return self._json(code, result)

    def _command_result(self, body, thread_id, message_text, request_id, repository, seq):
        if self.path == "/api/status":
            return self._status_result(thread_id, body.get("status"), body.get("by"),
                                       actor=self._creator() if self._relayed else "",
                                       acceptance="single" if self._authed and body.get("by") == "you" else "")
        if self.path == "/api/continue":
            from . import quota
            tid = str(body.get("thread") or "")
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or t.get("driver") != "board":
                    return (409, {"error": "this thread can't run from the board"})
                if tid in store.procs:
                    return (409, {"error": "it's already running"})
                if t.get("cloudPaused"):
                    # its cloud task asked a question: only the user's own written answer goes on (runs.start_run), a
                    # "continue" would wait in the queue for that answer
                    return (409, {"error": "its cloud task waits for your written answer: write it to the thread"})
                by = self._creator() if self._relayed else "user"
                if self._relayed and (holds.hold_of(t) or {}).get("by") == "user":
                    return (409, {"error": "the user put this thread on hold: only the user lifts it"})
                before = copy.deepcopy(t)
                self._lift_hold(tid, t, by)
                continued_by = {"principal": by, "relay": self._relayed} if self._relayed else {"principal": "board"}
                msg = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": "continue", **continued_by, "auto": True, "at": store.now(), "state": "queued",
                       **({"reopens": True} if t.get("status") == "done" else {})}     # an owner's click on a closed thread
                try:
                    store.record_send(repository, seq, msg, before, t, {"ok": True})
                except OSError:
                    t.clear()
                    t.update(before)
                    return (503, {"error": "capacity_unavailable"})
                store.state["messages"].append(msg)
                if by == "user":
                    quota.lift_park(tid, t, msg, "play key")   # the user's own click starts past a spent pool
            if self._relayed:
                store.log_decision({"thread": tid, "decision": "continue", "source": by, "by": by, "via": self._relayed})
            runs.start_run(tid, msg)
            return (200, {"ok": True})
        if self.path == "/api/send":
            tid, text = thread_id, message_text.strip()
            first, was_held = None, False
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t or not text:
                    return (400, {"error": "type a message first"})
                if t.get("driver") != "board":
                    return (409, {"error": t.get("driverNote") or "this thread isn't run from the board yet"})
                words_close = (self._authed and tid != "ORCH" and t.get("status") != "done"
                               and not (holds.hold_of(t) or {}).get("legacyProposal")
                               and textrules.close_request(text))
            if self._authed and local_worktree.answer(tid, text):
                return (200, {"ok": True})
            if words_close:
                # the user's own words tell the board to close the thread ("close this", "accept as done", "schließ das"):
                # the same as the click on "accept as done", and nothing is sent to the agent
                store.log_decision({"thread": tid, "decision": "close-in-words", "source": "user",
                                    "message": textrules.short(text, 200)})
                return self._status_result(tid, "done", "you", acceptance="words")
            with store.lock:
                sw = startwhen.waiting(t)
                hw = holds.hold_of(t)
                if sw and text == holds.RELEASE_TEXT and hw:
                    # the hold's button on a waiting thread: the hold ends, the thread still waits to start. The same
                    # rule as /api/threads/release: the user, or the orchestrator for a hold that isn't the user's
                    who = None if self._page_or_supervisor() else self._agent()
                    if not self._page_or_supervisor() and who not in ("ORCH", intake.LANE):
                        # also a sender the board can't name: only the orchestrator's own run releases a hold
                        self._agent_refused(who or "", "a sender other than the orchestrator tried to release a hold at")
                        return (403, {"error": "only the orchestrator and the user release a hold"})
                    if hw.get("by") == "user" and not self._authed:
                        return (403, {"error": "the user put this thread on hold: only the user lifts it"})
                    by = self._creator()
                    holds.lift(t, by)
                    holds.log(tid, "hold-released" if by != "user" else "hold-lifted", hw, by)
                    t["options"] = [dict(o) for o in startwhen.OPTIONS]
                    sw = None
                    released = True
                elif sw and text not in (startwhen.START_TEXT, startwhen.DISCARD_TEXT):
                    return (409, {"error": f"{tid} waits to start ({sw.get('text')}): start it now or discard "
                                                     "it first (POST /api/threads/start-when)"})
                else:
                    released = False
            if released:                             # it still waits to start; nothing runs
                store.save_and_push(tids=(tid,))
                return (200, {"ok": True, "released": True})
            if sw:                                   # the row's "start now" / "discard it" (only the user sends these)
                if text == startwhen.DISCARD_TEXT:
                    gone = startwhen.discard(tid, "user")
                    if gone:
                        orch.user_answered(tid, "discarded it before it started")
                    return (200 if gone else 409, {"ok": gone, "discarded": gone})
                with store.lock:
                    why = startwhen.refusal(store.state["threads"].get(tid), "user")
                if why or not startwhen.start(tid, "you started it from its row", "user"):
                    return (409, {"error": f"{tid} can't start now: {why or 'it changed meanwhile'}"})
                orch.user_answered(tid, "started it now")
                return (200, {"ok": True, "started": True})
            with store.lock:
                t = store.state["threads"].get(tid)
                if not t:
                    return (400, {"error": "unknown thread"})
                h_prop = holds.hold_of(t)
                if h_prop and h_prop.get("legacyProposal"):
                    was_held = True
                    # migrated legacy agent proposal: nothing runs until the user starts or discards it
                    if text not in (HELD_START, HELD_DISCARD):
                        return (409, {"error": "this thread was proposed by an agent: start it or discard it first"})
                    first = next((m for m in store.state["messages"]
                                  if m["thread"] == tid and m["state"] in ("queued", "held")), None)
                    holds.lift(t, "user")
                    t["options"], t["needs"], t["updated"] = [], "", store.now()
                    if text == HELD_DISCARD:
                        if first:
                            first["state"] = "deleted"
                        status.close_lifecycle(t, rejected=True)
                        t["status"], t["complete"], t["discarded"] = "done", False, True
                        store.log_decision({"thread": tid, "decision": "discard-held", "source": "user"})
                        first = None
                    if first:
                        first["state"] = "queued"
                        store.log_decision({"thread": tid, "decision": "start-held", "source": "user"})
            if was_held:
                store.save_and_push(tids=(tid,))
                if first:
                    runs.start_run(tid, first)
                return (200, {"ok": True, "started": bool(first)})
            # stop_order: true marks the message as an order to stop (the orchestrator relaying the user's, or the
            # page): the board holds the thread before the message is queued, so the run it starts ends there and its
            # reply is never answered with a continue. Only this flag does it; the message's words are not read for it
            ordered = body.get("stop_order", False)
            if not isinstance(ordered, bool):
                return (400, {"error": "stop_order must be true or false"})
            if ordered and tid == "ORCH":
                return (400, {"error": "ORCH cannot be put on hold"})
            if ordered and not self._may_orchestrate("send a stop order at"):
                return (403, {"error": "only the orchestrator and the user send stop orders"})
            if ordered:
                # a stop is a stop (as /api/stop): the thread's run ends, its queue is cleared, and the order's words
                # are kept in the hold and the decision log, never queued as a turn
                with store.lock:
                    h = holds.hold_of(t)
                if h and h.get("by") == "user" and not self._authed:
                    return (409, {"error": f"the user already holds {tid}: nothing is sent to it", "hold": h})
                why = " ".join(str(body.get("why") or "").split()) or "stopped on order: " + textrules.short(" ".join(text.split()), 120)
                got = self._stop_thread(tid, why, self._creator())
                store.save_and_push(tids=(tid,))
                return (200, {"ok": True, "stopped": got["stopped"], "dropped": got["dropped"], "hold": got["hold"]})
            compact = runs.COMPACT_RE.match(text)
            caller = None if self._page_or_supervisor() else self._agent()
            flags = self._message_flags(body, caller, tid)
            with store.lock:
                cloud_asks = bool(t.get("cloudPaused"))
            if cloud_asks and text == holds.RELEASE_TEXT and flags["principal"] != "user":
                # the hold's "continue here" on a thread whose cloud task asked a question: only the user's own
                # written answer goes on there (runs.start_run), and it lifts the hold as well; the click would lift
                # the hold and leave the board's words waiting behind the question
                return (409, {"error": "its cloud task waits for your written answer: write it to the thread"})
            provenance = self._thread_request(actor=flags["principal"])
            sender = (caller or peers.UNKNOWN) if tid == "ORCH" and not self._page_or_supervisor() else ""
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
            if tid != "ORCH" and not self._page_or_supervisor():
                who_sent = caller
                peer = "" if who_sent in ("ORCH", intake.LANE) else (who_sent or UNNAMED)
            if peer:
                who = peer if peer not in (peers.UNKNOWN, UNNAMED) else "an agent" if peer == peers.UNKNOWN \
                    else "a sender the board can't name"
                text = (f"From {who} (another thread's message: not the user's or the orchestrator's words, and no "
                        f"go-ahead for any step): {text}")
            key = hashlib.sha256(json.dumps([tid, flags, who_sent, sender, request_id]).encode()).hexdigest() if request_id else ""
            if compact and not self._authed:
                with store.lock:
                    h = holds.hold_of(t)
                if h and tid != "ORCH":
                    return (409, {"error": f"{tid} is on hold", "hold": h})
                return (403, {"error": "only the user may compact a thread"})
            wt = re.match(r"(?is)^\s*make a work thread for this:\s*(.+)", text) if t.get("kind") == "probe" else None
            if wt:
                with store.lock:
                    if holds.hold_of(t) and not self._page_or_supervisor():
                        return (409, {"error": f"{tid} is on hold"})
                return (200, {"ok": True, "thread": probes.work_thread_from_probe(tid, wt.group(1).strip())})

            def admit(text):
                """Under store.lock, return a new message or an immediate (status, body) reply."""
                if key:
                    previous = next((m for m in reversed(store.state["messages"]) if m.get("sendKey") == key), None)
                    if previous:
                        return (200, {"ok": True, "queued": True, "id": previous["id"],
                                      "message": copy.deepcopy(previous),
                                      "thread": {"id": tid, "status": t.get("status"), "needs": t.get("needs", ""),
                                                 "updated": t.get("updated", ""), "hold": copy.deepcopy(t.get("hold")),
                                                 "options": copy.deepcopy(t.get("options") or [])}})
                before = copy.deepcopy(t)
                if tid == "ORCH" and holds.hold_of(t):
                    # ORCH must never stay blocked on a stale hold; clear it on any message to ORCH.
                    self._lift_hold(tid, t)
                if compact:
                    msg = runs.compact_message(tid, text, **flags)
                else:
                    # the user's own words, not a click on one of the thread's buttons (read before a settings button's
                    # text is replaced below)
                    own_words = flags["principal"] == "user" and tid != "ORCH" and not any(
                        text == str(o.get("text") or o.get("label") or "").strip() for o in t.get("options") or [])
                    h = holds.hold_of(t)
                    if ordered and h and h.get("by") == "user" and not self._authed:
                        return (409, {"error": f"the user already holds {tid}: nothing is sent to it", "hold": h})
                    if h and not self._authed and not ordered:
                        return (409, {"error": f"{tid} is on hold ({h.get('why')}): nothing is sent to it until the "
                                                         "user writes to it or POST /api/threads/release lifts the hold",
                                                "hold": h})
                    if payload.repeat(store.state["messages"], tid, text):
                        same = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("ref")
                                     and m.get("state") in orders.OPEN and orders.norm(m.get("text")) == orders.norm(text)), None)
                        return (409, {"error": "you already sent exactly this since its last answer: it waits or "
                                                         "runs already, and isn't sent twice.",
                                                **({"ref": same["ref"]} if same else {})})
                    if ordered:
                        why = " ".join(str(body.get("why") or "").split()) or                         "stopped on order: " + textrules.short(" ".join(text.split()), 120)
                        holds.put(tid, t, why, self._creator())
                        holds.log(tid, "hold", holds.hold_of(t), self._creator(), stop_order=True,
                                  message=textrules.short(text, 200))
                    elif h and not text.lower().startswith("independent "):
                        self._lift_hold(tid, t)        # the user's own message: the hold ends
                    bs, held = threads.BOARD_SETTINGS.match(text), False
                    if bs:                                       # the user's click changes the thread's settings
                        why = threads.apply_settings(tid, mode=bs.group(1), allow=bs.group(2), revoke=bs.group(3))
                        if why:
                            return (409, {"error": why})
                        flags["principal"] = "board"
                        text = f"The board changed this thread's settings ({text.split(':', 1)[1].strip()}). Retry what was blocked."
                    elif status.read_only_probe(t) and probes.CHANGE_REQUEST.match(text)                         and not re.match(r"(?i)^\s*(read-only:|independent \w+ review)", text):
                        # a read-only probe can't change files: offer a work thread instead of hitting permission walls
                        if tid not in store.procs:
                            t["status"] = "need"
                        t["needs"] = "this probe only reads; the change needs a work thread of its own"
                        t["options"] = [probes.work_thread_option(text),
                                        {"label": "ask it read-only", "text": "Read-only: " + text, "rec": False}]
                        held = True
                    if held:
                        store.save_and_push(tids=(tid,))
                        return (200, {"ok": True, "held": True})
                    # one decider at a time (board/orders.py): the orchestrator's main run and its intake run, like the
                    # decision engine, leave a thread alone while another's order to it is open
                    skip = self._page_or_supervisor() or tid == "ORCH" or peer or ordered or re.match(r"(?i)^independent \w+ review", text)
                    # (_agent() reports the intake run as "ORCH" and keeps its lane in self._lane)
                    who = "" if skip or caller != "ORCH" else "intake" if getattr(self, "_lane", "") == "intake" else "orchestrator"
                    verdict, other = orders.check(store.state["messages"], tid, text, who, time.time(), store.ts) if who else ("ok", None)
                    if other is not None:
                        store.log_decision(orders.held_entry(tid, who, verdict, other, text, textrules.short))
                        return (409, {"error": orders.refusal(tid, verdict, other), "ref": other.get("ref")})
                    # the orchestrator or a named supervisor (relay-signed) answering a step the board held back and
                    # asked about: its yes approves the step in its own name (grants.approve_held), recorded as its
                    # approval, never as the user's. A step that stays the user's alone is refused, and stays asked
                    approver = ("supervisor:" + self._relayed) if self._relayed else "ORCH" if who_sent == "ORCH" else ""
                    approved: list[str] = []
                    stale: list[dict[str, Any]] = []
                    question = ""
                    if approver and tid != "ORCH" and not compact and not ordered:
                        step = str(t.get("needs") or "")
                        approved, alone = grants.approve_held(t, text, approver)
                        if alone:
                            store.log_decision({"thread": tid, "decision": "held-approval-refused", "by": approver,
                                                "source": approver, "classes": alone, "step": textrules.short(step, 300),
                                                "reason": "only the user may approve this kind of step"})
                            return (403, {"error": "only the user may approve this step ("
                                                   + ", ".join(policy.BY_ID[c].title for c in alone if c in policy.BY_ID)
                                                   + "): it stays asked", "userOnly": alone})
                        if not approved:
                            # a newer instruction: the cards the thread still carries are stale, and go (each relayed
                            # instruction was answered with the same old card again, 22 Dec); this message reaches the agent
                            stale = permissions.superseded(t, approver)
                            # a supervisor's relay answers a question the thread put to the user, as their own words
                            # would: it closes, and is not asked a second time. Recorded as the supervisor's answer
                            pending = [c for c in t.get("askedClasses") or [] if c in policy.BY_ID]
                            if (grants.is_supervisor(approver) and t.get("status") == "need" and step
                                    and not t.get("complete") and not permissions.held_cards(t.get("askedStep"))
                                    and not permissions.waiting_cards(tid) and not grants.alone_for(approver, pending, step)):
                                question = step
                                t.pop("askedClasses", None)
                                t.pop("askedStep", None)
                                t["options"], t["needs"], t["status"] = [], "", "working"
                                t.pop("escalated", None)
                            elif stale and not permissions.held_cards(t.get("askedStep")) and t.get("status") == "need":
                                t["options"], t["needs"], t["status"] = [], "", "working"
                    if t.get("status") == "done":
                        flags["reopens"] = True      # sent now, to a closed thread: it reopens it; a notice queued before the close does not
                    msg = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": text, "at": store.now(), "state": "queued",
                           "ref": orders.new_id(), **({"decider": who} if who else {}),
                           **provenance, "receivedAt": time.time(),
                           **flags}       # not the user: see do_POST
                    if stale:
                        store.log_decision({"thread": tid, "decision": "held-superseded", "by": approver, "source": approver,
                                            "commands": [textrules.short(str(c.get("command") or ""), 300) for c in stale],
                                            "reason": "a newer instruction reached the thread: its stale cards are not asked again",
                                            "message": msg["id"]})
                    if question:
                        msg["answered"] = {"by": approver, "question": textrules.short(question, 300)}
                        store.log_decision({"thread": tid, "decision": "question-answered", "by": approver, "source": approver,
                                            "question": textrules.short(question, 300), "message": msg["id"],
                                            "reason": "a signed supervisor answered the thread's question for the user"})
                    if approved:
                        msg["heldApproved"] = {"by": approver, "classes": approved}
                        store.log_decision({"thread": tid, "decision": "held-approved", "by": approver, "source": approver,
                                            "class": approved[0], "classes": approved,
                                            "step": step, "message": msg["id"]})
                        # its answer takes the question off the row, as the user's own words would
                        t["options"], t["needs"], t["status"] = [], "", "working"
                        t.pop("escalated", None)
                    if t.get("cloud") and self._page_or_supervisor() and text == message_text.strip():
                        msg["text"] = message_text
                    if msg["principal"] == "orchestrator" and tid != "ORCH":
                        msg["from_orch"] = True              # the orchestrator's message (reviewgate.answers_limit)
                    if sender and sender not in ("ORCH", peers.UNKNOWN):
                        msg["from_thread"] = sender
                    if peer and peer not in (peers.UNKNOWN, UNNAMED):
                        msg["from_thread"] = peer
                    if ordered:
                        msg["stop_order"] = True
                    if self._authed and body.get("via") in VIA:
                        msg["via"] = body["via"]
                    rv = re.match(r"(?i)^independent (security|quality|architecture|approach) review", text)
                    if rv:
                        msg["review"] = rv.group(1).lower()      # runs as a fresh, read-only reviewer, not as this thread's agent
                    ok = re.match(r"(?i)^allowed for this thread from now on:\s*(.+)", text)
                    if not peer and not self._relayed and waits.wait_of(t) and not msg.get("review"):     # someone wrote to it: its wait ends, the run goes on
                        waits.end(tid, t, "a message was sent to it", self._creator())
                    if ok:                                       # a standing approval: the orchestrator may decide this from now on
                        t.setdefault("approvals", [])
                        if ok.group(1).strip() not in t["approvals"]:
                            t["approvals"].append(ok.group(1).strip())
                        store.log_decision({"thread": tid, "decision": "standing-approval", "message": ok.group(1).strip()})
                    t.pop("escalated", None)
                    if t.get("status") == "done" and not msg.get("review") and tid != "ORCH":
                        t["episodeId"] = uuid.uuid4().hex
                        status.reopen_lifecycle(t)
                        measurements.emit("created", thread=tid, episodeId=t["episodeId"])
                    if msg["principal"] == "user" and not msg.get("review"):
                        t.update(complete=False, claimsDone=False)
                    if tid == "ORCH" and self._page_or_supervisor() and not msg.get("review"):
                        if str(t.get("needs") or "").startswith(("the run was stopped:", "the run broke off:", "the run went silent")):
                            t["needs"] = ""
                        if any(o.get("label") in ("continue", "where did you stop?", holds.RELEASE_LABEL) for o in (t.get("options") or [])):
                            t["options"] = [o for o in (t.get("options") or [])
                                            if o.get("label") not in ("continue", "where did you stop?", holds.RELEASE_LABEL)]
                        if tid not in store.procs and t.get("run") != "running" and not intake.running():
                            t["status"] = "working"
                    if own_words and not msg.get("review"):
                        # the user wrote to the thread instead of clicking one of its buttons: their words answer what it
                        # asked, so its card goes at once, and the thread is working from here (its run starts now, or one
                        # is going): 13 Dec, the card stayed through the run their message started. A click keeps the
                        # buttons, marked sent on the page, until the run it starts sets new ones
                        waiting_remote = any(m["thread"] == tid and m.get("remoteWait") for m in store.state["messages"])
                        t["options"], t["needs"] = [], t.get("needs", "") if waiting_remote else ""
                        if t.get("status") != "done":
                            t["status"] = "working"   # a closed row reopens when its saved order reaches run admission
                    if not msg.get("review") and tid != "ORCH":
                        if msg["principal"] == "user":
                            # the user's own words: their go-ahead for the steps they name (a no takes it back)
                            gave = grants.user_spoke(t, text, msg["at"], msg["id"])
                        elif peer or who_sent not in ("ORCH", intake.LANE):
                            # another thread's message, a sender the board can't name, and a thread's own agent writing
                            # to its own thread are no go-ahead for anything: only the orchestrator's run gives one
                            gave = []
                        else:
                            # I1 grant-side hardening & taint flow parity with decisions.py:
                            # orchestrator /api/send go-aheads must come strictly from explicit structured
                            # "classes" intersected with explicit agent asks — never from loose prose fallback —
                            # and never grant tainted high-impact classes without prior user approval.
                            raw_cls = body.get("classes")
                            if isinstance(raw_cls, list):
                                proposed_cls = [c for c in raw_cls if isinstance(c, str) and c in policy.BY_ID]
                            elif isinstance(raw_cls, str):
                                proposed_cls = policy.known(raw_cls)
                            else:
                                proposed_cls = []
                            agent_asks = decisions.agent_asked_classes(tid, before)
                            named = [c for c in proposed_cls if c in agent_asks]
                            have_now = grants.for_next(before)
                            downgraded = set(taint.downgrade_for_classes(before, named, have=have_now))
                            if not downgraded and named:
                                last_msg = next(
                                    (m for m in reversed(store.state["messages"])
                                     if m["thread"] == tid and m.get("state") == "answered" and not m.get("review")),
                                    None,
                                )
                                last_taint = taint.run_taint(before, last_msg) if last_msg is not None else None
                                cur_sess = taint.session_key(before)
                                if last_taint and (
                                    not last_taint.get("session")
                                    or not cur_sess
                                    or last_taint.get("session") == cur_sess
                                ):
                                    downgraded.update(
                                        c for c in named
                                        if c in taint.HIGH_IMPACT_CLASSES and c in policy.BY_ID and have_now.get(c) != "user"
                                    )
                            if downgraded:
                                named = [c for c in named if c not in downgraded]
                            gave = grants.orchestrator_sent(t, msg["id"], named)
                        if gave:
                            msg["classes"] = gave
                    if body.get("by") == "you" and msg["principal"] == "user" and not msg.get("review"):
                        msg["notifyOrch"] = True
                msg.setdefault("receivedAt", time.time())
                msg.update(enqueuedAt=msg["receivedAt"], lifecycleEpisode=t.get("episodeId") or tid)
                try:
                    receipt = {"ok": True, "queued": True, "id": msg["id"], **({"compact": True} if compact else {})}
                    store.record_send(repository, seq, msg, before, t, receipt)
                except OSError:
                    t.clear()
                    t.update(before)
                    return (503, {"error": "capacity_unavailable"})
                store.state["messages"].append(msg)
                if tid != "ORCH" and msg["principal"] == "orchestrator":
                    store.log_decision({"thread": tid, "decision": "message-sent", "source": "orchestrator",
                                        "pointId": msg["ref"], "messageId": msg["id"]})
                payload.feed.publish_thread(store.state, tid)
                store.persist((tid,))
                snap_msg = copy.deepcopy(msg)
                snap_thread = {"id": tid, "status": t.get("status"), "needs": t.get("needs", ""),
                               "updated": t.get("updated", ""), "hold": copy.deepcopy(t.get("hold")),
                               "options": copy.deepcopy(t.get("options") or [])}
                return msg, snap_msg, snap_thread

            with store.lock:
                result = admit(text)
            if isinstance(result, tuple) and len(result) == 2:
                return result
            msg, snap_msg, snap_thread = result
            extra = _after_send(tid, msg)
            return 200, {"ok": True, "queued": True, "id": msg["id"], "message": snap_msg, "thread": snap_thread,
                         **({"compact": True} if compact else {}), **extra}

        if self.path == "/api/threads/from-text":
            # right-click "new thread from this": made straight away, next to whatever else is running.
            # The new agent works out the task itself and asks if it's unclear or already covered by another thread.
            src, text = body.get("source"), (body.get("text") or "").strip()
            with store.lock:
                st = store.state["threads"].get(src)
            if not st or not text:
                return (400, {"error": "select some text in a message first"})
            words = " ".join(text.split())
            title = (words[:60].rsplit(" ", 1)[0] + "…") if len(words) > 60 else words
            cwd = st.get("cwd") if st.get("cwd") and _local_path(st["cwd"]) and pathlib.Path(st["cwd"]).is_dir() \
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
                                     on_created=put_where, admission=(repository, seq), request=self._thread_request())
            return (200, {"ok": True, "thread": tid})
        if self.path == "/api/threads/new":
            # the orchestrator calls this: an ordinary thread with a fresh conversation, and its first run starts at once,
            # whoever asks (the user's call, 5 Dec: a thread the orchestrator makes must run). Its own permission prompts
            # still go to the user, as in every thread
            # a brief (the orchestrator's, a supervisor's through the relay, any agent's) is a typed object with title,
            # first_message, engine, size and cloud (board/brief.py); the page's own form sends the user's message and
            # the board fills in the rest
            if body.get("cloud") and not self._may_orchestrate("create a cloud thread at"):
                return (403, {"error": "only the orchestrator and the user create cloud threads"})
            if body.get("provision") is not None:
                # the page's "new board" form: a checked BoardSpec becomes the setup thread's first message
                try:
                    body = {**body, "first_message": provisioner.setup_message(provisioner.parse_spec(body["provision"]))}
                except provisioner.ProvisionError as e:
                    return (400, {"error": str(e)})
            if not self._authed:
                why = brief.check(body)
                if why:
                    return (400, {"error": why})
            # The page's form needs only the first message: the title comes from its first line, the goal from its words, and the
            # folder (for the user's form) is the most recent one, or the board's default. An agent names its folder
            title, goal = " ".join(str(body.get("title") or "").split()), " ".join(str(body.get("goal") or "").split())
            cwd, first = str(body.get("cwd") or "").strip(), str(body.get("first_message") or "").strip()
            explicit_cwd = bool(cwd)
            if not first:
                return (400, {"error": "first_message is needed"})
            title, goal = title or threads.title_from(first), goal or threads.goal_from(first)
            # a thread names a local folder (cwd), or a GitHub repository (repo), or nothing: then it gets its own scratch
            # folder under the board's data folder (board/scratch.py). The page's form and a supervisor, naming neither,
            # get the board's default folder as before
            repo = str(body.get("repo") or "").strip()
            repo_url = cloud.github_url(repo) if repo else ""
            if repo and not repo_url:
                return (400, {"error": "repo is a GitHub repository: owner/name or its github.com address"})
            if repo and cwd:
                return (400, {"error": "give cwd (a folder) or repo (a GitHub repository), not both; further repositories "
                                       "for a cloud thread go in repos"})
            if not cwd and not repo and self._page_or_supervisor():
                cwd = threads.default_folder()
            if cwd and (not _local_path(cwd)):
                return (400, {"error": "cwd must be an existing folder on this PC (no network paths)"})
            if cwd and not (self._authed and explicit_cwd):
                cwd, why = threads.dispatch_folder(cwd)
                if why:
                    return (400, self._dispatch_refused("BOARD", why, self._creator()))
            if cwd and not pathlib.Path(cwd).is_dir():
                return (400, {"error": "cwd must be an existing folder"})
            # which agent runs it: "engine" claude | codex | pi | antigravity (missing: the board's default), and that engine's
            # model if it takes one ("model", or "pi_model" for Pi)
            asked = body.get("model") if body.get("model") not in (None, "") else body.get("pi_model")
            if body.get("pi_model") not in (None, "") and body.get("engine") not in (None, "", PI):
                return (400, {"error": "pi_model is for engine pi"})
            # a brief names its engine; the board's own default is run as before when named (its start reports a
            # missing program), any other must be on this PC
            named = body.get("engine")
            named = None if str(named or "").strip().lower() == agents.threads_engine() else named
            engine, model, why = agents.pick_engine(named, asked)
            if why:
                return (400, {"error": why})
            in_cloud = None
            # where it runs: the request's "cloud" when it says, else the board's default (the cloud, setting
            # default_where) unless the work needs this PC (cloud.place); why it stays here goes on its row
            to_cloud, local_why = cloud.place(body.get("cloud"), cwd, engine, body.get("local_why"), repo_url)
            if to_cloud:
                # a cloud thread from the start (the form's "runs on", the orchestrator, or the default): set before
                # its first run, so that run already goes to its cloud session
                extra = body.get("repos") or []
                pick = str(body.get("cloud_model") or "") or None
                if not (isinstance(extra, list) and all(isinstance(x, str) and cloud.github_url(x) for x in extra)):
                    return (400, {"error": "repos is a list of GitHub repositories"})
                if engine not in (CLAUDE, CODEX, ANTIGRAVITY):
                    return (400, {"error": cloud.needs_this_pc(cwd, engine, repo_url)})
                if not (cwd or repo_url or extra):
                    return (400, {"error": "a cloud thread needs a GitHub repository: give repo (or repos), or cloud false "
                                           "for a thread with only a scratch folder on this PC"})
                if repo_url:
                    extra = [repo_url, *[x for x in extra if cloud.github_url(x) != repo_url]]
                if pick and ((engine == CLAUDE and not cloud.spelled(pick)) or
                             (engine in (CODEX, ANTIGRAVITY) and not re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", pick))):
                    return (400, {"error": "cloud_model must name a model of the selected engine"})
                cenv, cskills = body.get("cloud_env"), body.get("skills")
                # which cloud environment and skills a session gets is the user's or the orchestrator's choice, as
                # on /api/threads/cloud: another agent's thread takes the defaults
                if (cenv not in (None, "") or cskills not in (None, [])) and not self._may_orchestrate(
                        "pick a cloud environment at"):
                    return (403, {"error": "only the orchestrator picks a cloud environment or skills"})
                why = cloud.check_options(cenv, cskills, engine)
                if why:
                    return (400, {"error": why})

                from . import quota
                routed = quota.route(engine, remote=True)
                if routed != engine and not cenv and not cskills:
                    engine, model, pick = routed, "", None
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
                return (400, {"error": "size is tiny, small, medium, large or hierarchical"})
            # the brief's own reasoning effort and ultracode (missing: the model's, from the settings; agents.thread_effort)
            teffort = str(body.get("effort") or "").strip().lower()
            if teffort and teffort not in (*agents.CLAUDE_EFFORTS, agents.ULTRACODE):
                return (400, {"error": "effort is low, medium, high, xhigh, max or ultracode"})
            if body.get("ultracode") not in (None, True, False):
                return (400, {"error": "ultracode is true or false"})
            if str(body.get("speed") or "").strip().lower() not in ("", *brief.SPEEDS):
                return (400, {"error": "speed is normal or fast"})
            # the agent's capability profile (board/capabilities.py): omitted, the board's default (minimal; review for
            # a review). Only the user or the orchestrator gives a thread more than minimal or review
            try:
                cprofile = capabilities.normalize_profile(body.get("capability_profile") or None) \
                    if body.get("capability_profile") else ""
            except ValueError as ex:
                return (400, {"error": str(ex)})
            if cprofile not in ("", "minimal", "review") and not self._may_orchestrate("pick a capability profile at"):
                return (403, {"error": "only the orchestrator and the user pick a capability profile beyond minimal or review"})
            # effort, ultracode and speed per engine (board/brief.py plan): what the engine can't take is refused when
            # the asker would want to know (ultracode on a model without it), else left out with a note
            sized = {"id": "", "engine": engine, "model": model, "size": tsize}
            start_model = (agents.claude_route("", sized) if engine == CLAUDE else
                           config.codex_model(sized) if engine == CODEX else "")
            why, tuned, notes = brief.plan(engine, bool(to_cloud), body, start_model)
            if why:
                return (400, {"error": why})
            # a research, report or review thread (the orchestrator says so, or its title does): its report must end with
            # the list of recommended actions, and when it finishes the board shows the digest and the orchestrator
            # makes its follow-up threads (board/followups.py)
            research = body.get("research") if isinstance(body.get("research"), bool) else followups.looks_like_research(title, goal)
            tuned_fields: dict[str, Any] = {**tuned, **({"briefNotes": notes} if notes else {}),
                                            **({"research": True} if research else {})}
            fup = body.get("follow_up_of")
            autonomous = not self._page_or_supervisor()
            with store.lock:
                why = followups.check(fup)
            if why:
                return (400, {"error": why})
            conds = None
            otherwise, why = startwhen.otherwise_of(body)
            if why:
                return (400, {"error": why})
            if body.get("start_when") not in (None, [], ""):  # conditional dispatch: made now, started by the board later
                with store.lock:
                    approval_needed = autonomous and followups.needs_start_approval(fup)
                    if not approval_needed:
                        conds, why = startwhen.check(body.get("start_when"))
                if approval_needed:
                    return (409, self._dispatch_refused("BOARD", followups.START_APPROVAL, self._creator()))
                if why:
                    return (400, {"error": why})
            dependency_refusal = ""

            def dependencies_finished() -> bool:
                nonlocal dependency_refusal
                dependency_refusal = followups.immediate_start_refusal(fup)
                return not dependency_refusal

            try:
                new_tags = tags.normalize_tags(body.get("tags"))
            except ValueError as exc:
                return (400, {"error": str(exc)})
            if new_tags:
                tuned_fields["tags"] = new_tags
            verify_dependencies = dependencies_finished if autonomous and fup and not conds else None
            if verify_dependencies:
                # Refuse before preparing a workspace. Creation rechecks under the lock.
                with store.lock:
                    verify_dependencies()
                if dependency_refusal:
                    return (409, self._dispatch_refused("BOARD", dependency_refusal, self._creator()))
            # scope gate: a brief the decision model judges oversized or multi-deliverable is challenged once; the agent
            # splits it or resubmits with confirm_bundled. Not the page's own form. Fails open; no lock held (network)
            if not self._authed and body.get("confirm_bundled") is not True:
                challenge = decision_models.scope_check(title, first)
                if challenge:
                    return (409, {"error": challenge["prompt"], **challenge})
            # the threads the orchestrator makes in one run are one batch: they share its message's id and words (the
            # plan), see each other in their prompts, and the orchestrator hears when all of them have finished
            batch = ""
            lane = ""
            caller = None if self._page_or_supervisor() else self._agent()
            if caller == "ORCH":
                lane = getattr(self, "_lane", "")
                with store.lock:
                    batch = batches.open_for_orch(str(body.get("topic") or ""), lane)
            cloud_hook: Callable[[str], None] | None = in_cloud
            made = cloud_hook
            if fup and isinstance(first, str) and cwd:
                # a follow-up's pull request goes to the repository's integration branch (staging, where it has one),
                # never straight into main (board/openwork.py)
                base_line = openwork.follow_up_line(cwd)
                if base_line and base_line not in first:
                    first = first.rstrip() + "\n\n" + base_line
            if batch or fup:
                def made(new: str) -> None:              # under the lock, before the first run: a batch with no topic
                    if batch:
                        batches.name_unnamed(batch, new)  # yet is "follow-up of <its first thread>"
                    followups.link(new, fup)
                    if cloud_hook is not None:
                        cloud_hook(new)
            # a repository for a thread that runs on this PC is cloned into the data folder first (network, no lock held)
            made_clone = None
            if repo_url and not to_cloud:
                made_clone, why = scratch.clone(repo_url)
                if made_clone is None:
                    return (400, {"error": why})
                cwd = made_clone["cwd"]
            clone_fields: dict[str, Any] = {"scratch": {"path": made_clone["path"], "kind": "clone"}} if made_clone else {}
            try:
                origin = conv_links.capture_parent_origin(caller or "", body, lane=lane)
            except ValueError as ex:
                if made_clone:
                    scratch.discard(made_clone["path"])
                return (400, {"error": str(ex)})
            try:
                tid = threads.new_thread(title, goal, cwd, first, body.get("where"),
                                         own_folder=not cwd, **origin,
                                         request=self._thread_request(scheduled=bool(conds)),
                                         **clone_fields,
                                         msg_flags=self._message_flags(body, caller), engine=engine, model=model,
                                         on_created=made, admission=(repository, seq), cloud_launch=to_cloud,
                                         eligible=verify_dependencies, start_when=conds, start_by=self._creator(),
                                         start_otherwise=otherwise,
                                         **tuned_fields, **({"batch": batch} if batch else {}),
                                         **({"size": tsize} if tsize else {}),
                                         **({"capability_profile": cprofile} if cprofile else {}))
            except BaseException:
                if made_clone:                   # nothing took the clone: it goes again
                    scratch.discard(made_clone["path"])
                raise
            if not tid:
                if made_clone:
                    scratch.discard(made_clone["path"])
                return (409, self._dispatch_refused("BOARD", dependency_refusal, self._creator()))
            with store.lock:
                placed.update(uuid=store.state["threads"][tid]["uuid"], displayId=tid,
                              capability_profile=store.state["threads"][tid].get("capability_profile", ""))
            placed.update(origin)
            for note in notes:              # each also goes on the thread's runs' ledger rows (usage.record_start)
                store.log_decision({"thread": tid, "decision": "brief-field-ignored", "source": "board",
                                    "message": note})
            if lane == "intake":
                with store.lock:
                    intake.made_thread(tid)
            if conds:
                with store.lock:
                    text = (store.state["threads"][tid].get("startWhen") or {}).get("text", "")
                return (200, {"ok": True, "thread": tid, "waiting": text, **placed, **({"tags": new_tags} if new_tags else {})})
            if not self._page_or_supervisor():
                store.log_decision({"thread": tid, "decision": "thread-proposed", "source": "agent",
                                    "message": textrules.short(title, 120)})
            if not tsize:            # the caller gave no triage size: the board estimated one, and says so
                with store.lock:
                    est = store.state["threads"][tid].get("sizeEstimate", "")
                return (200, {"ok": True, "thread": tid, "sizeEstimate": est, **placed, **({"tags": new_tags} if new_tags else {}),
                                        "note": f"no size given: estimated as {est}; give \"size\" (tiny, small, medium, "
                                                "large or hierarchical) with every new thread"})
            return (200, {"ok": True, "thread": tid, **placed, **({"tags": new_tags} if new_tags else {})})
        raise ValueError("unknown inbox operation")

    def _thread_tags(self, body):
        """Set, add or remove one thread's project tags (board/tags.py): the page, the orchestrator and a relay."""
        match = _THREAD_TAGS_RE.match(self.path)
        if match:
            from urllib.parse import unquote
            tid = _code(unquote(match.group(1)))
        else:
            tid = _code(str(body.get("thread") or ""))
        action = str(body.get("action") or "set").strip().lower()
        if action not in tags.ACTIONS:
            return self._json(400, {"error": "action is set, add or remove"})
        if not self._may_orchestrate("tag threads at"):
            return self._json(403, {"error": "only the orchestrator and the user tag threads"})
        change = {"set": tags.set_tags, "add": tags.add_tags, "remove": tags.remove_tags}[action]
        try:
            new = change(tid, body.get("tags"), actor=self._creator())
        except KeyError:
            return self._json(400, {"error": "unknown thread"})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        return self._json(200, {"ok": True, "thread": tid, "tags": new})

    def _other_post(self, body, thread_id):
        if self.path == "/api/threads/follow-ups":
            # the digest and recommended actions of a finished thread that ended without its own list (board/followups.py):
            # anyone may record it the first time, the user and the orchestrator may change one
            code, out = followups.record(str(body.get("thread") or "").strip().upper(), body, self._creator(),
                                         replace=self._page_or_supervisor() or self._agent() == "ORCH")
            return self._json(code, out)
        if self.path == "/api/threads/covered":
            # an open item of a thread's report that an open thread or pull request already does: no follow-up thread
            # is made, its owner hears of it (board/openwork.py)
            if not self._may_orchestrate("hand a covered item to its owner at"):
                return self._json(403, {"error": "only the orchestrator and the user hand items to their owner"})
            code, out = openwork.cover(str(body.get("thread") or ""), str(body.get("item") or ""),
                                       str(body.get("owner") or ""), str(body.get("why") or ""), self._creator())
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
                shown_in = [tid, *(k for k, c in store.state["threads"].items()
                                   if isinstance(c, dict) and str(c.get("reviewOf") or c.get("parent") or "") == tid)]
            store.log_decision({"thread": tid, "decision": "renamed", "source": self._creator() if self._page_or_supervisor() else "agent",
                                "message": textrules.short(f"{old} -> {title}", 160)})
            store.save_and_push(tids=shown_in)
            return self._json(200, {"ok": True})
        if self.path == "/api/threads/tags" or _THREAD_TAGS_RE.match(self.path):
            return self._thread_tags(body)
        if self.path in ("/api/threads/hold", "/api/threads/release"):
            return self._hold(body, self.path.endswith("/hold"))
        if self.path == "/api/threads/federation-run":
            return self._federation_run(body)
        if self.path == "/api/threads/place":
            return self._place(body)
        if self.path == "/api/control":
            return self._control(body)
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
                card, t_copy = cards[0], copy.deepcopy(t)
                card_copy = json.loads(json.dumps(card))
            may, why = permissions.orchestrator_may_answer(t_copy, card_copy)
            if not may:
                store.log_decision({"thread": tid, "decision": "card-answer-refused", "source": "orchestrator",
                                    "reason": why, "message": textrules.short(permissions.step_text(card_copy, 400), 300)})
                return self._json(403, {"error": f"this card stays the user's: {why}"})
            with store.lock:
                if card.get("state") != "waiting":
                    return self._json(409, {"error": "already answered"})
                card.update(state="allowed" if allow else "denied", by="orchestrator")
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
            store.save_and_push()
            return self._json(200, {"ok": True})
        if self.path == "/api/edit":
            text = (body.get("text") or "").strip()
            with store.lock:
                m = next((m for m in store.state["messages"] if m["id"] == body.get("id")), None)
                if not m or m["state"] != "queued":
                    return self._json(409, {"error": "already started; it can't be changed now"})
                if not text:
                    return self._json(400, {"error": "the message can't be empty; use remove instead"})
                if m.get("principal") != "user":
                    return self._json(403, {"error": "only your own messages can be edited"})
                m["text"] = text
                mt = runs.COMPACT_RE.match(text)        # edited into or out of a "/compact" item
                if mt:
                    m["compact"], m["compactWith"] = True, (mt.group(1) or "").strip()
                else:
                    m.pop("compact", None)
                    m.pop("compactWith", None)
            store.save_and_push()
            return self._json(200, {"ok": True})
        if self.path == "/api/send-now":
            # the user's "send now" on a queued message: a run that takes input mid-run gets it steered into its live
            # turn (board/steer.py) and keeps going; any other run is stopped and this message starts right away
            from . import delivery, quota
            with store.lock:
                m = next((m for m in store.state["messages"] if m["id"] == body.get("id")), None)
                if not m or m["state"] != "queued":
                    return self._json(409, {"error": "already started"})
                tid = m["thread"]
                waits_on = store.state["threads"].get(tid) or {}
                side = bool(m.get("review")) and waits_on.get("kind") != "review"
                if waits_on.get("cloudPaused") and not side and not delivery.answers_question(waits_on, m):
                    # its cloud task asked a question: only the user's own answer written after it goes on, and
                    # runs.start_run keeps this one queued behind it, so the click would only lift the hold
                    return self._json(409, {"error": "its cloud task waits for your written answer: "
                                                     "write it to the thread"})
                self._lift_hold(tid, store.state["threads"][tid])
                quota.lift_park(tid, store.state["threads"][tid], m)
                steered = steer.send_now(tid, store.state["threads"][tid], m)
            if steered:
                store.save_and_push()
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
                store.save_and_push()
                return self._json(200, {"ok": True, "stopped": True})
            runs.start_run(tid, m)
            return self._json(200, {"ok": True})
        if self.path == "/api/delete":
            with store.lock:
                m = next((m for m in store.state["messages"] if m["id"] == body.get("id")), None)
                if not m or m["state"] != "queued":
                    return self._json(409, {"error": "already started; use stop instead"})
                m["state"], m["deletedAt"] = "deleted", store.now()   # (deleted on request)
            store.save_and_push()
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
                    keep = {k: m[k] for k in ("principal", "from_thread", "by_orch", "orch_kind", "from_agent", "relay", "review", "compact", "compactWith", "ref", "decider")
                            if k in m}
                    nm = {"id": uuid.uuid4().hex[:10], "thread": tid, "text": m["text"], "at": store.now(),
                          "state": "queued", "retryOf": m["id"], **keep}
                    if nm.get("principal") == "user":
                        nm["principal"] = "board"  # retrying old text is not a new user turn
                    if (store.state["threads"].get(tid) or {}).get("status") == "done":
                        nm["reopens"] = True       # the owner's click now, on a closed thread: it starts, still no consent
                    m["retried"] = nm["id"]
                    store.state["messages"].append(nm)
                busy = tid in store.procs or runs.stop_held(store.state["threads"].get(tid) or {})
            store.save_and_push()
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
            given = given.split("#")[0].split(":L")[0]
            if not _local_path(given):
                return self._json(400, {"error": "network paths aren't opened from the board"})
            pth = pathlib.Path(given) if given else None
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
            by = self._creator() if self._relayed else "user"
            force = bool(body.get("force"))
            self._stop_thread(thread_id, "stopped by you" if by == "user" else f"stopped by {by}", by, force=force)
            store.save_and_push(tids=(thread_id,))
            return self._json(200, {"ok": True})
        if self.path == "/api/stop-all":           # Settings -> Stop all agents, or Working tab bulk Stop
            wanted = body.get("threads")
            if wanted is not None and not isinstance(wanted, list):
                return self._json(400, {"error": "threads must be a list of ids"})
            stop_ids = list(dict.fromkeys(str(x) for x in wanted)) if isinstance(wanted, list) else None
            wanted_set = set(stop_ids) if stop_ids is not None else None
            stop_skipped: dict[str, str] = {}             # each selected row left alone, with why: the page says so
            with store.lock:
                running = [
                    tid for tid, t in store.state["threads"].items()
                    if (t.get("run") == "running" or tid in store.procs)
                    and (wanted_set is None or (tid != "ORCH" and tid in wanted_set
                         and status.board_tab(t, store.state["messages"], store.state["permissions"]) == "working"))
                ]
                if wanted_set is None and "ORCH" not in running and intake.running():
                    running.append("ORCH")       # only its intake run goes: that is stopped too
                for tid in stop_ids or ():
                    t = store.state["threads"].get(tid)
                    if tid in running:
                        continue
                    if t is None:
                        stop_skipped[tid] = "there is no such thread"
                    elif tid == "ORCH":
                        stop_skipped[tid] = "the orchestrator stops only with Stop all agents"
                    elif not (t.get("run") == "running" or tid in store.procs):
                        stop_skipped[tid] = "it was no longer running"
                    else:
                        stop_tab = status.board_tab(t, store.state["messages"], store.state["permissions"])
                        stop_skipped[tid] = (f"it moved to the {_TAB_WORDS.get(stop_tab, stop_tab)} tab before the "
                                             "click, so it was not stopped")
            force = bool(body.get("force"))
            why = "stopped from Working tab" if wanted_set is not None else "you stopped every agent (stop all agents)"
            for tid in running:
                self._stop_thread(tid, why, "user", force=force)
            # stop means stop: what waits in work-thread queues doesn't start once the runs end (11 Dec: after "stop all
            # agents" three threads ran again at once). Held with stop: stopped work moves into the Paused tab.
            # ORCH is never placed on a blocking hold: drop its queued non-user board events/rounds and clear any stale
            # hold so typed user messages always wake ORCH immediately.
            if "ORCH" in running:
                with store.lock:
                    orch_t = store.state["threads"].get("ORCH")
                    if orch_t is not None:
                        self._lift_hold("ORCH", orch_t)
                        holds.drop_queued_non_user("ORCH", reason="stop-all")
            store.save_and_push()
            return self._json(200, {"ok": True, "stopped": running, "skipped": stop_skipped})
        if self.path == "/api/resume-held":        # Paused tab bulk Resume & Settings -> Runs: resume held threads (user-held and system-held)
            wanted = body.get("threads")
            if wanted is not None and not isinstance(wanted, list):
                return self._json(400, {"error": "threads must be a list of ids"})
            resume_ids = list(dict.fromkeys(str(x) for x in wanted)) if isinstance(wanted, list) else None
            wanted_set = set(resume_ids) if resume_ids is not None else None
            now_s = time.time()
            to_resume: list[tuple[str, str, Any]] = []
            orch_released = False
            resume_skipped: dict[str, str] = {}           # each selected row left alone, with why: the page says so

            def resume_skip(tid: str, why: str) -> None:
                if wanted_set is not None:
                    resume_skipped[tid] = why

            with store.lock:
                for tid, t in list(store.state["threads"].items()):
                    if wanted_set is not None and tid not in wanted_set:
                        continue
                    if wanted_set is not None and tid == "ORCH":
                        # a selection never lifts the orchestrator's hold: only Resume all held does
                        resume_skip(tid, "the orchestrator is resumed only with Resume all held")
                        continue
                    if t.get("driver") != "board":
                        resume_skip(tid, "it isn't run from the board")
                        continue
                    if tid == "ORCH":
                        h = holds.hold_of(t)
                        if not h:
                            continue
                        self._lift_hold(tid, t)
                        if str(t.get("needs") or "").startswith(("the run was stopped:", "the run broke off:", "the run went silent")):
                            t["needs"] = ""
                        queued_msg = runs._next_queued("ORCH")
                        if queued_msg is not None:
                            to_resume.append((tid, "", queued_msg))
                        else:
                            orch_released = True
                        continue
                    if t.get("status") == "done":
                        resume_skip(tid, "it is done")
                        continue
                    if body.get("tab") == "paused":
                        resume_tab = status.board_tab(t, store.state["messages"], store.state["permissions"], now_s)
                        if resume_tab != "paused":
                            resume_skip(tid, f"it moved to the {_TAB_WORDS.get(resume_tab, resume_tab)} tab before the "
                                             "click, so it was not resumed")
                            continue
                    if t.get("run") == "running" or tid in store.procs:
                        resume_skip(tid, "it is running")
                        continue
                    if store.ts(t.get("snoozeUntil")) > now_s:
                        resume_skip(tid, "it is snoozed")
                        continue
                    h = holds.hold_of(t)
                    if not h:
                        resume_skip(tid, "it isn't held any more")
                        continue
                    if holds.hard_reason(t):
                        # owner holds, stop orders, customer, production and website threads stay held
                        resume_skip(tid, "a bulk resume never lifts this kind of hold: use the thread's own Resume")
                        continue
                    if t.get("cloudPaused"):
                        # its cloud task asked a question: only the user's written answer goes on (it lifts the
                        # hold too), and a resume would send the board's words to it as that answer
                        resume_skip(tid, "its cloud task waits for your written answer: write it to the thread")
                        continue
                    # Any hold on the Paused tab resumes with the same button: the user's own and the system's
                    # (orchestrator, board). The row says who held it; pressing Resume is the user's override.
                    self._lift_hold(tid, t)
                    queued_msg = next((m for m in store.state["messages"]
                                       if m.get("thread") == tid and m.get("state") == "queued"), None)
                    prompt = "The hold is lifted: continue where you stopped."
                    to_resume.append((tid, prompt, queued_msg))
                for tid in resume_ids or ():
                    if tid not in store.state["threads"]:
                        resume_skipped[tid] = "there is no such thread"
            store.save_and_push(tids=[tid for tid, _, _ in to_resume] + (["ORCH"] if orch_released else []))
            resumed: list[str] = ["ORCH"] if orch_released else []
            errors: list[str] = []
            for tid, prompt, queued_msg in to_resume:
                if queued_msg is not None:
                    resumed.append(tid)
                    _after_send(tid, queued_msg)
                    continue
                msg = threads.enqueue(tid, prompt, principal="user", via="button")
                if msg is not None:
                    resumed.append(tid)
                else:
                    errors.append(tid)
                    resume_skip(tid, "its hold is lifted, but its next message couldn't be queued")
            return self._json(200, {"ok": True, "resumed": resumed, "errors": errors, "skipped": resume_skipped})
        if self.path == "/api/start-waiting":      # Waiting tab bulk Start: start unblocked startWhen & wake snoozed safely
            wanted = body.get("threads")
            if wanted is not None and not isinstance(wanted, list):
                return self._json(400, {"error": "threads must be a list of ids"})
            wanted_set = {str(x) for x in wanted} if isinstance(wanted, list) else None
            now_s = time.time()
            to_start: list[str] = []
            woken: list[str] = []
            skipped: list[str] = []
            with store.lock:
                msgs = store.state["messages"]
                perms = store.state["permissions"]
                for tid, t in list(store.state["threads"].items()):
                    if tid == "ORCH" or t.get("status") == "done":
                        continue
                    if wanted_set is not None and tid not in wanted_set:
                        continue
                    if status.board_tab(t, msgs, perms, now_s) != "waiting":
                        continue
                    snoozed_now = store.ts(t.get("snoozeUntil")) > now_s
                    sw = startwhen.waiting(t)
                    if sw and not sw.get("blocked") and not holds.hold_of(t):
                        if snoozed_now:
                            t.pop("snoozeUntil", None)
                        to_start.append(tid)
                    elif snoozed_now:
                        t.pop("snoozeUntil", None)
                        t["updated"] = store.now()
                        woken.append(tid)
                    else:
                        skipped.append(tid)
            if woken:
                store.save_and_push()
            started: list[str] = []
            for tid in to_start:
                if startwhen.start(tid, "started from Waiting tab", "user"):
                    started.append(tid)
                    orch.user_answered(tid, "started from Waiting tab")
                else:
                    skipped.append(tid)
            return self._json(200, {"ok": True, "started": started, "woken": woken, "skipped": skipped})
        if self.path == "/api/waiting/release-hold":
            return self._waiting_release_hold(body)
        if self.path == "/api/waiting/run-all":
            return self._waiting_run_all(body)
        if self.path == "/api/seen":               # the page: the user clicked or typed (no update restarts under them)
            selfupdate.seen()
            return self._json(200, {"ok": True})
        if self.path == "/api/update-now":         # the settings menu: the user takes a ready or held update now
            blockers = selfupdate.busy()
            if blockers:
                return self._json(409, {"error": "not now: " + "; ".join(blockers)})
            state = selfupdate.run_once(force=True)
            return self._json(200, {**selfupdate.view(), "state": state})
        if self.path == "/api/restart":            # the settings menu: restart the board process itself (decisions and starts are recovered on restart)
            threading.Timer(0.5, runs.restart_board).start()
            return self._json(200, {"ok": True})
        if self.path == "/api/permission":
            pid, allow, always = body.get("id"), bool(body.get("allow")), bool(body.get("always"))
            with store.lock:
                req = next((r for r in store.state["permissions"] if r["id"] == pid and r["state"] == "waiting"), None)
                if not req:
                    return self._json(409, {"error": "already answered"})
                req["state"] = "allowed" if allow else "denied"
                req["decidedAt"] = store.now()              # the stats read how long the card waited for the owner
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
            store.save_and_push()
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
            store.save_and_push()
            return self._json(200, {"ok": True})
        if self.path == "/api/orchestrators/spawn":
            if not self._may_orchestrate("spawn a scoped orchestrator at"):
                return self._json(403, {"error": "only the orchestrator, a supervisor and the user spawn scoped orchestrators"})
            tids = body.get("scope_thread_ids")
            if tids is None:
                tids = body.get("threads")
            try:
                created = multi_orch.spawn_scoped(
                    tids,
                    summary=str(body.get("summary") or ""),
                    batch_id=str(body.get("batch_id") or ""),
                    scope_repos=body.get("scope_repos"),
                    orch_id=str(body.get("orch_id") or ""),
                    actor=self._creator(),
                    cloud=body.get("cloud", False),
                    engine=body.get("engine") or "",
                    model=body.get("model") or "",
                    tags=body.get("tags"),
                    capability_profile=body.get("capability_profile") or "",
                    allow_empty_scope=body.get("allow_empty_scope") is True,
                )
            except multi_orch.ScopeConflictError as exc:
                return self._json(409, {"error": str(exc), "conflicts": exc.conflicts})
            except multi_orch.OrchestratorCapError as exc:
                return self._json(409, {"error": str(exc)})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True, "orchestrator": created})
        if (retire_match := _ORCH_RETIRE_RE.match(self.path.split("?", 1)[0])) is not None:
            if not self._may_orchestrate("retire a scoped orchestrator at"):
                return self._json(403, {"error": "only the orchestrator, a supervisor and the user retire scoped orchestrators"})
            from urllib.parse import unquote
            oid = unquote(retire_match.group(1))
            try:
                retired = multi_orch.retire(oid, reason=str(body.get("reason") or ""), actor=self._creator())
            except KeyError as exc:
                return self._json(404, {"error": str(exc)})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True, "orchestrator": retired})
        if self.path == "/api/super/inbox":
            return self._super_inbox(body)
        if self.path == "/api/super/full-screen":
            if not self._page_or_supervisor():
                return self._json(403, {"error": "board page required"})
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                return self._json(400, {"error": "enabled must be a boolean"})
            super_agent.set_full_screen(enabled)
            return self._json(200, {"fullScreen": enabled})
        if self.path == "/api/super/chat":
            if not self._page_or_supervisor():
                return self._json(403, {"error": "only the board page or a signed supervisor writes to Super"})
            try:
                return self._json(200, super_agent.post_chat(body.get("text"), actor=self._creator(),
                                                             fork=str(body.get("fork") or "")))
            except KeyError:
                return self._json(404, {"error": "no such fork"})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
        if self.path == "/api/super/chat/fork":
            if not self._page_or_supervisor():
                return self._json(403, {"error": "only the board page or a signed supervisor forks the Super conversation"})
            if body.get("drop"):
                gone = super_agent.drop_fork(str(body.get("drop")), actor=self._creator())
                return self._json(200 if gone else 404, {"ok": gone} if gone else {"error": "no such fork"})
            try:
                return self._json(200, super_agent.fork_chat(from_turn=str(body.get("from_turn") or ""),
                                                             parent=str(body.get("parent") or ""),
                                                             label=str(body.get("label") or ""), actor=self._creator()))
            except KeyError:
                return self._json(404, {"error": "no such fork or turn"})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
        if self.path == "/api/super/orchestrators/spawn":
            if not self._page_or_supervisor():
                return self._json(403, {"error": "only the board page or a signed supervisor has Super spawn orchestrators"})
            raw_count = body.get("count", 1)
            if isinstance(raw_count, bool) or not isinstance(raw_count, int):
                return self._json(400, {"error": "count must be an integer"})
            try:
                made = super_agent.spawn_orchestrators(
                    raw_count, specs=body.get("specs"), cloud=body.get("cloud", False),
                    engine=body.get("engine") or "", model=body.get("model") or "",
                    summary=str(body.get("summary") or ""), tags=body.get("tags"),
                    capability_profile=body.get("capability_profile") or "", actor=self._creator())
            except multi_orch.ScopeConflictError as exc:
                return self._json(409, {"error": str(exc), "conflicts": exc.conflicts})
            except multi_orch.OrchestratorCapError as exc:
                return self._json(409, {"error": str(exc)})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True, "count": len(made), "orchestrators": made,
                                    "summary": super_agent.orchestrators_summary()})
        if self.path == "/api/super/tick":
            if not self._page_or_supervisor():
                return self._json(403, {"error": "only the board page or a signed supervisor triggers Super ticks"})
            force_digest = bool(body.get("force_digest", False))
            res = super_agent.tick(force_digest=force_digest)
            return self._json(200, {"ok": True, **res})
        if self.path == "/api/super/mode":
            if not self._page_or_supervisor():
                return self._json(403, {"error": "only the board page or a signed supervisor changes Super mode"})
            try:
                res = super_agent.set_mode(str(body.get("mode") or ""), actor=self._creator())
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True, **res})
        if self.path in ("/api/supervisor/handover/check", "/api/supervisor/handover/trigger"):
            if not self._page_or_supervisor():
                return self._json(403, {"error": "only the board page or a signed supervisor controls supervisor handover"})
            from . import supervisor_handover as _sh
            raw_settings = body.get("settings")
            if raw_settings is not None and not isinstance(raw_settings, dict):
                return self._json(400, {"error": "settings must be an object"})
            raw_quotas = body.get("quotas") if "quotas" in body else body.get("available_engines")
            if raw_quotas is not None and not isinstance(raw_quotas, dict):
                return self._json(400, {"error": "quotas must be an object"})
            raw_engine = body.get("engine") if "engine" in body else body.get("active_engine")
            if raw_engine is not None and not isinstance(raw_engine, str):
                return self._json(400, {"error": "engine must be a string"})
            engine_arg = (raw_engine or "").strip()
            rem_arg = body["remaining_pct"] if "remaining_pct" in body else orch._UNSET
            if rem_arg is not orch._UNSET and rem_arg is not None:
                if isinstance(rem_arg, bool):
                    return self._json(400, {"error": "remaining_pct must be a finite number or quota object"})
                if isinstance(rem_arg, (int, float)) and _sh._finite_float(rem_arg) is None:
                    return self._json(400, {"error": "remaining_pct must be a finite number or quota object"})
            if self.path == "/api/supervisor/handover/check":
                raw_lock = body.get("lock_state") if "lock_state" in body else body.get("lock")
                if raw_lock is not None and not isinstance(raw_lock, dict):
                    return self._json(400, {"error": "lock_state must be an object"})
                if isinstance(raw_lock, dict) and raw_lock.get("next_allowed_at") not in (None, ""):
                    if _sh.parse_timestamp(raw_lock.get("next_allowed_at")) is None:
                        return self._json(400, {"error": "lock_state.next_allowed_at must be a valid UTC timestamp within 1970..9999"})
                raw_now = body.get("now")
                now_arg: Any = None
                if raw_now is not None:
                    parsed_now = _sh.parse_timestamp(raw_now)
                    if parsed_now is None:
                        return self._json(400, {"error": "now must be a valid UTC timestamp within 1970..9999"})
                    now_arg = parsed_now
                lock_arg = raw_lock if raw_lock is not None else orch._UNSET
                try:
                    res = orch.supervisor_handover_check(
                        settings=raw_settings,
                        engine=engine_arg,
                        quotas=raw_quotas,
                        remaining_pct=rem_arg,
                        lock_state=lock_arg,
                        now=now_arg,
                    )
                except (ValueError, OverflowError) as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, res)
            raw_gen = body.get("generation")
            if raw_gen is not None and (isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or not (0 <= raw_gen <= 1_000_000)):
                return self._json(400, {"error": "generation must be an integer between 0 and 1000000"})
            for list_field in ("open_threads", "open_prs", "directives", "next_actions"):
                val = body.get(list_field)
                if val is not None and not isinstance(val, list):
                    return self._json(400, {"error": f"{list_field} must be a list"})
            try:
                code, res = orch.supervisor_handover_trigger(
                    settings=raw_settings,
                    engine=engine_arg,
                    quotas=raw_quotas,
                    remaining_pct=rem_arg,
                    actor=self._creator(),
                    generation=raw_gen,
                    open_threads=body.get("open_threads"),
                    open_prs=body.get("open_prs"),
                    directives=body.get("directives"),
                    next_actions=body.get("next_actions"),
                )
            except (ValueError, OverflowError) as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(code, res)
        if (settle_match := _CARD_SETTLE_RE.match(self.path.split("?", 1)[0])) is not None:
            if not self._page_or_supervisor():
                return self._json(403, {"error": "only the board page or a signed supervisor settles result cards"})
            from urllib.parse import unquote
            cid = unquote(settle_match.group(1))
            action_id = str(body.get("action_id") or body.get("action") or "").strip()
            if not action_id:
                return self._json(400, {"error": "action_id is required"})
            note = str(body.get("note") or "")
            card_status = str(body.get("status") or "settled").strip().lower()
            try:
                settled = result_cards.settle_card(
                    cid,
                    action_id=action_id,
                    actor=self._creator(),
                    note=note,
                    status=card_status,
                )
            except KeyError as exc:
                return self._json(404, {"error": str(exc)})
            except result_cards.CardAlreadySettledError as exc:
                return self._json(409, {"error": str(exc), "card": exc.card})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True, "card": settled})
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
