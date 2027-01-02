"""Starting the board: the clean-ups at start, the background loops, re-attaching running agents, then serving."""
import signal
import os
import pathlib
from functools import partial
import re
import socket
import sys
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer
from typing import IO, Any
from . import retries
from . import agents, ciwatch, cleanup, cloudturns, holds, intake, config, continuity, decisions, grants, limits, multi_orch, orch, pagefiles, payload, permissions, plugins, quiet, relay, rounds, runs, selfupdate, startwhen, status, steps, store, summaries, super_agent, textrules, threads, trunk_webhooks, waits, web


class Server(ThreadingHTTPServer):
    """The board's HTTP server. On Windows SO_REUSEADDR lets a second program bind a port a board already listens on and
    take its connections, so there the port is taken exclusively: a second board on the same port fails to start."""
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, server_address: tuple[str, int], handler: type[web.H], bind_and_activate: bool = True):
        self._pending: set[socket.socket] = set()
        self._drained = threading.Condition()
        self._stopping = False
        super().__init__(server_address, handler, bind_and_activate)

    def track_request(self, request: socket.socket) -> bool:
        with self._drained:
            if self._stopping:
                return False
            self._pending.add(request)
            return True

    def shutdown_request(self, request: Any) -> None:
        try:
            super().shutdown_request(request)
        finally:
            self.release_request(request)

    def release_request(self, request: socket.socket) -> None:
        with self._drained:
            self._pending.discard(request)
            if not self._pending:
                self._drained.notify_all()

    def drain(self, timeout: float) -> None:
        self.server_close()
        with self._drained:
            self._stopping = True
            self._drained.wait_for(lambda: not self._pending, timeout)

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address) -> None:  # type: ignore[no-untyped-def]
        """A browser that hangs up mid-answer (a reload, a closed tab: WinError 10053/10054, a broken pipe) is no fault
        of the board's: say nothing. Every other error still prints its traceback."""
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def lock_data(folder: pathlib.Path) -> IO[str] | None:
    """One board per data folder: a lock the operating system holds for this process (and drops when it ends, also
    after a crash). None when another board holds it."""
    f = open(folder / "board.lock", "a+", encoding="utf-8")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def claim(port: int, folder: pathlib.Path, waits: int) -> tuple[Server, IO[str]]:
    """The port and the data folder, before anything at start changes state. After a restart from the menu the old
    process may hold both a moment (waits: tries, half a second apart); a fresh start that finds them taken stops."""
    for _try in range(waits):
        lock = lock_data(folder)
        if lock:
            try:
                return Server((config.BIND_HOST, port), web.H), lock
            except OSError:
                lock.close()
                if _try == waits - 1:
                    raise SystemExit(f"port {port} is taken: a board (or another program) already listens there. "
                                     "Set BOARD_PORT for a second board.") from None
        elif _try == waits - 1:
            raise SystemExit(f"another board already uses the data folder {folder}. Set BOARD_DATA for a second board.")
        time.sleep(0.5)
    raise SystemExit("could not start")


CONTINUE = "The board was down while you were working, and your run ended there. Continue where you stopped."


def _resume_ready(tid, t, cut, *, check_cloud=True):
    """Called under the admission lock, including after any competing user action."""
    if store.state["threads"].get(tid) is not t or t.get("cutOff") != cut:
        return False
    # The observer needs the marker to distinguish a dead watcher from a
    # user stop, even if a newer instruction has queued behind the guard.
    if check_cloud and cloudturns.restart_reason(tid, t, cut):
        return False
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m["state"] != "deleted"), None)
    if (not last or last.get("id") != cut or last.get("state") != "stopped" or last.get("answer") != store.CUT_OFF_ANSWER
            or last.get("stoppedBy") or t.get("cloudCancel")
            or t.get("status") == "done" or t.get("kind") == "probe" or t.get("driver") not in ("board", None)):
        t.pop("cutOff", None)
        return False
    return not (tid in store.procs or t.get("run") == "running" or t.get("limit")
                or holds.hold_of(t) or t.get("waitFor") or t.get("deciding") or status.asks_user(tid)
                or store.ts(t.get("snoozeUntil")) > time.time())


# A restart cuts off every running thread at once. They go on a few at a time, not in one round: 19 Dec 21:04, ~40
# cloud threads went on together and the cloud refused them ("Too many tasks at once"); 18:50, the same herd
RELAUNCH_PER_ROUND = int(os.environ.get("BOARD_RELAUNCH_PER_ROUND") or 2)
RELAUNCH_GAP = float(os.environ.get("BOARD_RELAUNCH_GAP_S") or 20)    # seconds at least between two such rounds
_relaunched_at = 0.0


def _admit_restart(t, cut):
    t.pop("cutOff", None)
    if t.get("cloud"):
        retries.record(t, "run", "cloud-restart", retries.run_count(t, cut) + 1, store.now())


def continue_cut_off() -> list[str]:
    """Retry temporary refusals each round. Consume the marker with the queued continuation. At most
    RELAUNCH_PER_ROUND threads go on per round, RELAUNCH_GAP seconds apart; the rest keep their marker for later."""
    global _relaunched_at
    if time.time() - _relaunched_at < RELAUNCH_GAP:
        return []
    with store.lock:
        candidates = [(tid, t, t["cutOff"], dict(t)) for tid, t in store.state["threads"].items()
                      if t.get("cutOff")]
    # Check cloudturns guard/receipts outside store.lock before _resume_ready may drop cutOff.
    unblocked = [(tid, t, cut) for tid, t, cut, t_snap in candidates if not cloudturns.restart_reason(tid, t_snap, cut)]
    with store.lock:
        todo = [(tid, t, cut) for tid, t, cut in unblocked if _resume_ready(tid, t, cut, check_cloud=False)]
    continued: list[str] = []
    todo.sort(key=lambda x: x[0] != "ORCH")              # the orchestrator first, then in the board's order
    for tid, t, cut in todo:
        if len(continued) >= RELAUNCH_PER_ROUND:
            break
        # a cloud thread's session ran on while the board was down: its runner looks at the session first and only
        # watches it when it still works or finished meanwhile (cloud_runner attach_since); the message goes in only
        # when the session stands still
        cut_msg = next((m for m in store.state["messages"] if m.get("id") == cut), None) or {}
        with store.lock:
            retry = t.get("retry") or {}
            if retry.get("scope") == "relay" and store.ts(retry.get("nextTry")) > time.time():
                continue
            if not _resume_ready(tid, t, cut, check_cloud=False):
                continue
            n = retries.run_count(t, cut_msg)
            if t.get("cloud") and tid != "ORCH" and n >= len(limits.RETRY_SECS_RUN):
                t.pop("cutOff", None)
                retries.exhaust(tid, t, cut_msg, "run", "cloud-restart", n + 1,
                                "The cloud runner keeps stopping. Check its session before continuing.",
                                "cloud restart retries exhausted")
                exhausted = True
            else:
                exhausted = False
        if exhausted:
            store.save_and_push()
            limits.flush_rest_events()
            continue
        # the time of the first run of this task: a second restart in a row must not move it to the start of the run that
        # only looked at the session, or an answer that came in between lies before it and is missed
        began = cut_msg.get("attachSince") or cut_msg.get("startedAt") or cut_msg.get("at")
        attach = {"attachSince": began} if t.get("cloud") and began else {}
        msg = threads.enqueue(tid, CONTINUE, auto=True, resumed=True, **attach,
                              eligible=partial(_resume_ready, tid, t, cut, check_cloud=False),
                              on_admit=partial(_admit_restart, t, cut_msg))
        if msg is not None:
            continued.append(tid)
            store.log_decision({"thread": tid, "decision": "continue-after-restart", "source": "rule",
                                "reason": "its run ended while the board was down: it goes on where it stopped"})
    if continued:
        _relaunched_at = time.time()
    return continued


RESTART_NOTE = "the board restarted while the engine was deciding: pick the next step"


def redecide_cut_off() -> list[str]:
    """At start: a thread whose next step the engine was deciding when the board stopped is decided again, never put
    to the user. redecide_waiting takes the ones waiting on an answered run. A review's result (its verdict, in the
    thread's own review message) is decided straight from that message, as when it came in. Any other is moved on
    by what it already has (a queued message, a card, a hold, a wait), so the restart's note goes: nothing is asked.
    Returns the threads decided again."""
    with store.lock:
        marked = [tid for tid, t in store.state["threads"].items() if t.pop("redecideAtStart", None)]
    picked = decisions.redecide_waiting("the board restarted while the engine was deciding", only=marked) if marked else []
    again: list[tuple[str, Any]] = []
    with store.lock:
        for tid in marked:
            t = store.state["threads"].get(tid)
            if not t or tid in picked:
                continue
            mine = [m for m in store.state["messages"] if m["thread"] == tid and m.get("state") != "deleted"]
            last = mine[-1] if mine else None
            if (last and last.get("state") == "answered" and last.get("reviewThread") and last.get("answer")
                    and not status.asks_user(tid, t) and tid not in store.procs and not t.get("hold") and t.get("status") != "done"):
                t["asked"] = "" if textrules.is_none(t.get("needs")) or t.get("needs") == RESTART_NOTE else t.get("needs", "")
                t["deciding"], t["status"], t["needs"] = True, "working", status.DECIDING_NOTE
                again.append((tid, last))
            elif t.get("needs") == RESTART_NOTE:
                t["needs"] = ""
            if tid not in [a for a, _ in again]:
                store.log_decision({"thread": tid, "decision": "restart-note-dropped", "source": "rule",
                                    "reason": "the board restarted mid-decision; nothing to decide again, nothing asked"})
    for tid, last in again:
        threading.Thread(target=decisions.decide_next, args=(tid, last, textrules.parse_summary(last.get("answer") or "")),
                         daemon=True).start()
    if again:
        store.save_and_push()
    return [*picked, *[tid for tid, _ in again]]


def reconcile_startup_state(state: dict[str, Any], reattached: set[str]) -> None:
    """Finish messages stranded by a crash unless their run is still live, marking un-reattached interrupted runs
    across all engines for safe auto-resume unless held/done/probe or blocked by an active remote turn."""
    from .daemons import watchdog as split
    if split.split_daemons_enabled():          # runs board-watchdog owns go on without this board: never cut off
        synced = split.sync_run_leases_into_state(store.board_store(), state, store.CUT_OFF_ANSWER)
        reattached = (set(reattached) | active_watchdog_ids(store.board_store())
                      | synced.managed_running(state))
    threads_map = state.get("threads") or {}
    orch_thread = threads_map.get("ORCH")
    if isinstance(orch_thread, dict) and holds.hold_of(orch_thread):
        holds.lift(orch_thread, "board")
    messages = state.get("messages") or []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("state") not in ("running", "intake"):
            continue
        tid = str(msg.get("thread") or "")
        thread = threads_map.get(tid)
        dead_running = isinstance(thread, dict) and thread.get("run") == "running" and tid not in reattached and store.gone(thread)
        not_running = (not isinstance(thread, dict) or thread.get("run") != "running") and tid not in reattached
        if not (not_running or dead_running):
            continue
        phase = msg.get("state")
        if dead_running and isinstance(thread, dict):
            thread["run"] = "idle"
            if thread.get("status") == "working":
                thread["status"] = "need"
        msg.pop("live", None)
        if msg.get("answer"):
            # the answer came in before the crash: stamp it, or start_when "answers" waits (answeredAt >= set) and
            # the chain behind this thread would never start after the restart
            msg["state"] = "answered"
            msg["answeredAt"] = msg.get("answeredAt") or store.now()
            continue
        msg["state"] = "stopped"
        if phase == "running" and msg.get("id") and isinstance(thread, dict) and thread.get("cwd"):
            latest = next((m for m in reversed(messages)
                           if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted"), None)
            if latest is msg:
                msg["answer"] = store.CUT_OFF_ANSWER
                msg["answeredAt"] = msg.get("answeredAt") or store.now()
                if (thread.get("status") != "done" and thread.get("kind") != "probe"
                        and thread.get("driver") in ("board", None)
                        and not holds.hold_of(thread) and not msg.get("stoppedBy") and not thread.get("cloudCancel")):
                    thread["cutOff"] = msg["id"]
    for tid, thread in threads_map.items():
        if (isinstance(thread, dict) and tid not in reattached and thread.get("run") != "running"
                and thread.get("cloud") and thread.get("cutOff") and not thread.get("hold")
                and thread.get("status") != "done" and cloudturns.reason(tid, thread) == cloudturns.NO_SESSION):
            thread["needs"] = cloudturns.NO_SESSION
        if isinstance(thread, dict) and thread.pop("waitingWinVerify", None):
            if thread.get("status") == "working" and tid not in reattached and thread.get("run") != "running":
                thread["status"] = "need"
                if str(thread.get("needs") or "").startswith(("running Windows staging verification", "checking Windows staging verification")):
                    thread["needs"] = "the board restarted during Windows staging verification; request again"
        if (not isinstance(thread, dict) or tid in reattached or thread.get("run") == "running"
                or thread.get("cutOff") or thread.get("handoff") or not thread.get("cwd") or thread.get("status") == "done"
                or thread.get("kind") == "probe" or thread.get("driver") not in ("board", None)
                or holds.hold_of(thread) or thread.get("cloudCancel")):
            continue
        latest = next((m for m in reversed(messages)
                       if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted"), None)
        if (latest and latest.get("id") and latest.get("state") == "stopped"
                and latest.get("answer") == store.CUT_OFF_ANSWER and not latest.get("stoppedBy")):
            thread["cutOff"] = latest["id"]


def active_watchdog_ids(repo: Any) -> set[str]:
    from .daemons.watchdog import active_watchdog_thread_ids
    return active_watchdog_thread_ids(repo)


def sync_watchdog_runs() -> bool:
    """BOARD_SPLIT_DAEMONS=1: board-watchdog's run rows into store.state and the open pages. True when it changed."""
    from .daemons import watchdog as split
    if not split.split_daemons_enabled():
        return False
    view = split.read_run_lease_view(store.board_store())     # database and process reads outside store.lock
    with store.lock:
        changed = split.apply_run_lease_view(view, store.state, store.CUT_OFF_ANSWER).changed
    if changed:
        store.save_and_push()
    return changed


_active_claim: list[tuple[Server, IO[str]]] = []


def _stop_drain_seconds() -> float:
    # Reserve time for plugins and the exit flush even with the default ten-second stop window.
    try:
        seconds = float(os.environ.get("BOARD_STOP_DRAIN_S", "7"))
    except ValueError:
        return 7.0
    return seconds if 0 <= seconds <= threading.TIMEOUT_MAX else 7.0


def _terminate(_signum, _frame) -> None:
    """SIGTERM (update-board.sh, a service stop, kill): leave through the normal exit, so the state is written once more
    (store._shutdown_flush runs at exit) instead of the process vanishing mid-write."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if _active_claim:
        _active_claim[0][0].drain(_stop_drain_seconds())
    try:
        plugins.stop_all()
    except Exception as ex:      # a plugin that fails to stop must not keep the board from leaving
        print(f"plugins did not stop cleanly: {ex}", file=sys.stderr)
    sys.exit(0)


def release_for_restart() -> None:
    """Close the HTTP listening socket and data-folder lock immediately before process replacement."""
    from . import federation, keyhole
    plugins.stop_all()
    federation.stop_active()
    keyhole.stop_active()
    while _active_claim:
        srv, lock = _active_claim.pop()
        try:
            srv.server_close()
        except OSError:
            pass
        try:
            lock.close()
        except OSError:
            pass


def _run_startup_deferred() -> None:
    """Run post-bind startup recovery asynchronously so HTTP serving accepts connections immediately."""
    from . import cloudobserve, watchdog
    from .engines import codex_cloud
    for fn in (continue_cut_off, runs.free_slots, redecide_cut_off, trunk_webhooks.reconcile_startup,
               cloudobserve.tick, watchdog.startup, codex_cloud.auto_provision):
        try:
            fn()
        except Exception as exc:
            print(f"startup deferred {fn.__name__}: {type(exc).__name__}: {exc}", flush=True)


def warm_request_paths() -> None:
    """Started while the rest of the startup runs: the git processes GET /api/health and the page's first load would
    otherwise start inside those requests (0.5-1 s each on a busy Windows PC) are run now, in the background."""
    selfupdate.warm_health()

    def _page() -> None:
        for rel in pagefiles.FILES:
            try:
                pagefiles.read(rel)
            except OSError as exc:
                print(f"page warm-up {rel}: {exc}", flush=True)

    threading.Thread(target=_page, daemon=True, name="page-warm").start()


SWITCH_INTERVAL_S = 0.001   # how long a busy Python thread keeps the GIL while another waits for it (Python: 5 ms)


def main() -> None:
    # A quick request (GET /api/health, a click, the cookie handoff) hands the GIL over at each socket read and write;
    # behind ~100 ms of pure-Python page-state building each hand-over waited a full interval.
    sys.setswitchinterval(SWITCH_INTERVAL_S)
    selfupdate.mark_start()
    wrong_folder = "" if os.environ.get("BOARD_CANARY") == "1" else selfupdate.folder_mismatch()
    if wrong_folder:
        raise SystemExit(wrong_folder)             # before the port, the data folder or any thread is touched
    if os.environ.get("BOARD_CANARY") == "1":
        store.state = store.load()
        with Server((config.BIND_HOST, config.PORT), web.H) as canary:
            canary.serve_forever()
        return
    srv, _lock = claim(config.PORT, config.DATA, 40 if config.RESTARTED else 1)
    _active_claim[:] = [(srv, _lock)]
    warm_request_paths()
    store.board_store().recover_reservations()
    agents.runtime()                              # the hook and the bridge as they are now: runs start them from this copy
    from .engines import codex_cloud
    codex_cloud.check_login()
    relay.key()                                   # the user's relay key (board/relay.py): made now, so scripts/relay.py finds it
    for name in config.copy_examples():           # first start: the user's own copies of the example files
        print(f"made {name} from its example: edit it freely, it stays out of git", flush=True)
    try:                                          # the private context index's folder (board/context_layer.py)
        from . import context_layer
        if context_layer.index_path() == context_layer.default_path():
            context_layer.ensure_template()
    except OSError as ex:
        print(f"could not prepare the context index folder: {ex}", flush=True)
    if threads.ensure_orch():                     # a fresh board: the orchestrator's row, where the first task goes
        print("made the orchestrator's row", flush=True)
    multi_orch.ensure_base()                      # base orchestrator registry entry (1..N ORCHs)
    with store.lock:                              # the orchestrator's intake run from before: its messages wait again
        intake.recover_at_start()
        reconcile_startup_state(store.state, {str(r[0]) for r in store.REATTACH})
    from . import delivery
    cloudturns.resume_abandons()                  # abandonments saved before a failed save or a restart finish now
    delivery.backfill()                           # reads guard/request.json outside store.lock
    with store.lock:
        cloud_checks = [(_tid, dict(_t)) for _tid, _t in store.state["threads"].items()
                        if _t.get("run") != "running" and not _t.get("cutOff")
                        and not any(o.get("label") == "continue" for o in (_t.get("options") or []))]
    cloud_blocked = {_tid for _tid, _t_snap in cloud_checks if cloudturns.reason(_tid, _t_snap)}
    with store.lock:
        pending_summaries = []
        for _tid, _t in store.state["threads"].items():   # threads whose last run was stopped get "continue" / "where did you stop?"
            # not a thread whose cloud task asked a question (cloudPaused): only the user's written answer goes on there,
            # and a click on either button would only queue the board's words behind that question
            _lm = next((m for m in reversed(store.state["messages"]) if m["thread"] == _tid and m["state"] not in ("deleted", "queued")), None)
            if _lm and _lm["state"] in ("stopped", "failed") and _t.get("run") != "running" and not _t.get("cutOff") \
                    and _tid not in cloud_blocked and not _t.get("cloudPaused") \
                    and not any(o.get("label") == "continue" for o in (_t.get("options") or [])):
                _st = time.strftime("%H:%M")
                _t["options"] = ([{"label": "continue", "text": f"Continue where you stopped ({_st}).", "rec": True},
                                  {"label": "where did you stop?", "text": f"Don't continue yet ({_st}). In 3 short lines: what you were doing when the run ended, what's finished, and what's left."}]
                                 + [dict(o, rec=False) for o in (_t.get("options") or [])])[:textrules.MAX_BUTTONS]
        for _tid, _t in store.state["threads"].items():
            _last = next((m for m in reversed(store.state["messages"]) if m["thread"] == _tid and m.get("answer") and m.get("state") == "answered"), None)
            pending = _t.get("cloudObservedPending")
            if _last and not _last.get("subtitle") and (not pending or _last.get("id") != pending):
                pending_summaries.append(_last)
        # a restart never takes buttons away. a waiting thread without any gets them back from its last answer:
        # after a review "fix the findings", otherwise the agent's own next steps, and at least "continue".
        for _tid, _t in store.state["threads"].items():
            if _t.get("run") == "running" or _t.get("options") or _t.get("status") == "done" or _tid == "ORCH":
                continue
            _last = next((m for m in reversed(store.state["messages"]) if m["thread"] == _tid and m.get("answer")), None)
            if not _last or _last.get("state") in ("stopped", "failed"):
                continue
            _s = textrules.parse_summary(_last["answer"])
            _must = (_s.get("must_fix") or "").strip()
            if _last.get("review") and _must and not re.match(r"(?i)^(nothing|none|-)\b", _must):
                _t["options"] = [{"label": "fix the findings", "rec": True,
                                  "text": f"An independent {_last['review']} review found these must-fix items: {_must} Fix them, re-check, and report."}]
            else:
                _t["options"] = _s["options"][:textrules.MAX_BUTTONS]
            if not _t["options"] and not _t.get("complete"):
                _t["options"] = [{"label": "continue", "rec": True, "text": "Do the next item from your LEFT line now, check it works, and report."}]
        for _t in store.state["threads"].values():   # moved to done by the board, not by the user (the user's close clears complete):
            if _t.get("status") == "done" and _t.get("complete") and _t.get("run") != "running" \
                    and _t.get("kind") not in ("review", "probe"):   # back to needs you (reviews and probes close themselves)
                _t["status"] = "need"
    summaries.recheck_complete_at_start()
    decisions.reconcile_complete_threads()
    with store.lock:                             # there is no "waiting" state: a parked thread shows what is open
        for _tid in status.parked_to_needs():
            store.log_decision({"thread": _tid, "decision": "park-to-needs", "source": "rule",
                                "reason": "no waiting state any more: a thread the board can't take further is in needs you"})
        rounds.reconcile_handoffs(time.time())  # no cloud probe here: it would hold up startup (watchdog has one)
        status.surface_stagnant_at_start()
        from .delivery import mark_before_questions_at_start    # questions asked before the board marked queues
        mark_before_questions_at_start()
    with store.lock:                             # a yes that stands on words the engine quoted is read again by today's rule
        _back = {_tid: grants.recheck_said(_t, store.state["messages"]) for _tid, _t in store.state["threads"].items()}
    for _tid, _gone in _back.items():
        if _gone:
            store.log_decision({"thread": _tid, "decision": "go-ahead-taken-back", "source": "rule", "classes": _gone,
                                "reason": "the words of yours it stood on are no yes to this step: they put it off, rule "
                                          "it out or ask about it"})
    from . import comeback, parked
    comeback.begin()                             # an engine marked out before this start keeps its threads until it is probed
    parked.recover(probe=False, start=False)     # before the watches: the parked threads' old endings, today's handling
    store.save_and_push()                        # the startup clean-ups (expired snoozes, probe titles) reach state.json now
    for _tid, _m, _pid, _log in store.REATTACH:  # runs an older board started: their bridge still writes request files
        _t = store.state["threads"].get(_tid) or {}
        if _t.get("bridge") != "http" and _t.get("runId"):
            permissions.FILE_BRIDGE_RUNS.add(str(_t["runId"]))
    for answer in pending_summaries:
        threading.Thread(target=summaries.summarize, args=(answer,), daemon=True).start()
    threading.Thread(target=permissions.watch_permissions, daemon=True).start()
    steps.resume()                               # steps the orchestrator was deciding when the board stopped
    orch.WATCHES.append(decisions.policy_changed)   # policy.json edited by hand: waiting threads are decided again
    orch.WATCHES.append(runs.auto_continue_due)     # the continue a broken-off run was promised, kept in the state: a restart keeps it
    orch.WATCHES.append(runs.auto_compact_due)      # opt-in pre-idle and settled boundary auto-compaction (default off)
    orch.WATCHES.append(limits.resume_due)          # threads that wait for the usage limit or rest go on after it
    orch.WATCHES.append(limits.flush_rest_events)   # rests and hand-overs noted under the lock reach ORCH's row
    orch.WATCHES.append(continuity.return_due)      # a thread moved off an engine that ran out goes back after its reset
    orch.WATCHES.append(continuity.rehome_due)      # a thread stuck on an engine that is out moves to one that is in (or back sooner)
    from . import quota
    orch.WATCHES.append(quota.tick)
    orch.WATCHES.append(comeback.tick)              # an engine marked out is probed (at start, then every 45 min): back by itself
    orch.WATCHES.append(quota.wake_parked_work)     # work parked while every build subscription was spent: woken on a reset
    orch.WATCHES.append(decisions.stale_deciding)   # a row that says "deciding" while nothing decides it is decided again
    orch.WATCHES.append(decisions.undecided_answers)   # a finished answer with no decision carried out on it is decided again
    orch.WATCHES.append(decisions.auto_accept_due)  # guarded auto-accept for verified complete threads after configured minutes
    orch.WATCHES.append(runs.sweep_queue)           # a queued message never waits on nothing (runs.stranded)
    from . import threadcontrol
    orch.WATCHES.append(threadcontrol.tick)         # a re-dispatched brief goes in once its old run has ended
    from . import settle
    orch.WATCHES.append(settle.sweep)               # routine needs-you endings are settled by the decision engine or ORCH
    orch.WATCHES.append(startwhen.due)              # threads that wait to start: started once their conditions hold
    orch.WATCHES.append(continue_cut_off)
    orch.WATCHES.append(waits.due)                  # threads that wait on a check: woken once it holds or can't happen
    from . import routes
    orch.WATCHES.append(routes.tick)                # scheduled routes (the morning report): each due slot runs once
    orch.WATCHES.append(status.resurface_expired_snoozes)  # snoozed threads return to needs you promptly when snooze expires
    if fleet_mode():
        print("fleet mode: GitHub pollers, self-update, cleanup and housekeeping are off", flush=True)
    else:
        orch.WATCHES.append(rounds.tick)                # ORCH's review round over the threads that need attention
        orch.WATCHES.append(ciwatch.tick)               # red main and red pull requests of board threads reach ORCH
        orch.WATCHES.append(trunk_webhooks.reconcile_tick)  # offline safety net for tracked open Trunk-queued PRs
        from . import claims, cloudhelper, cloudobserve, hotfixsweep, pr_recovery, watchdog
        orch.WATCHES.append(claims.tick)
        orch.WATCHES.append(pr_recovery.tick)
        orch.WATCHES.append(hotfixsweep.tick)           # merges older than 24h get their revert/hotfix check (cost per clean PR)
        orch.WATCHES.append(cloudobserve.tick)
        orch.WATCHES.append(cloudhelper.tick)           # Claude cloud runs still going after a restart get their helper back
        orch.WATCHES.append(watchdog.tick)
        orch.WATCHES.append(cleanup.disk_pressure_tick)
        orch.WATCHES.append(plugins.tick)
        orch.WATCHES.append(super_agent.retire_watch)  # auto-retire completed scoped batch orchestrators (not in shadow mode)
        orch.WATCHES.append(super_agent.periodic_tick) # calm executive supervisor tick (shadow by default)
    from .daemons.watchdog import split_daemons_enabled
    if split_daemons_enabled():
        orch.WATCHES.append(sync_watchdog_runs)     # BOARD_SPLIT_DAEMONS=1: board-watchdog's runs reach the page
    if orch.supervisor_handover_watch not in orch.WATCHES:
        orch.WATCHES.append(orch.supervisor_handover_watch)  # opt-in supervisor handover watch (default off)
    # threads an older board left in needs-you after an outage get today's handling, once (cloud ones: later, their probe is slow)
    threading.Thread(target=parked.recover, daemon=True, name="parked-recover").start()
    if not fleet_mode():
        threading.Thread(target=selfupdate.loop, daemon=True).start()       # merged to main: fast-forward and restart, quietly
    threading.Thread(target=orch.events_loop, daemon=True).start()      # batched engine events to ORCH (pending ones survive a restart)
    if not fleet_mode():
        start_cleanup()
        start_housekeeping()
        plugins.start_enabled()
    for tid, m, pid, log in store.REATTACH:
        store.procs[tid] = type("P", (), {"pid": pid})()
        threading.Thread(target=runs.read_run, args=(tid, m, pid, pathlib.Path(log), True), daemon=True).start()
    with store.lock:
        runs.refresh_local_running()
        payload.feed.update(store.state)
    threading.Thread(target=web.warm_stats, daemon=True, name="warm-stats").start()
    print(f"the board: http://{config.BIND_HOST}:{config.PORT}", flush=True)
    if not store.CANARY:
        store.start_writer()
        web.resume_answers()
        from . import federation
        federation.start_if_enabled()
        from . import keyhole
        keyhole.start_if_enabled()                          # only with "keyhole": {"enabled": true}
        from . import fleet_autoscale
        fleet_autoscale.start_if_enabled(config.DATA)       # only with "fleet": {"autoscale": true}
        if not fleet_mode():
            threading.Thread(target=record_startup_release, daemon=True, name="release-boundary").start()
    quiet.STARTED.set()
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _terminate)
    threading.Thread(target=_run_startup_deferred, daemon=True, name="startup-deferred").start()
    sign_in()
    srv.serve_forever()


def record_startup_release(data_dir: pathlib.Path | None = None) -> dict[str, Any] | None:
    """A start on main at a commit newer than the last recorded release boundary is one ("startup-new-release"): the
    metrics history (board/metrics_feedback.py) then has every release the board ran, also one pulled by hand. The
    opt-in post-release evaluation follows. Off the main branch, or on a commit already recorded, nothing happens."""
    from . import metrics_feedback
    try:
        folder = data_dir or config.DATA
        rc, branch = selfupdate._git_safe("symbolic-ref", "--short", "-q", "HEAD")
        commit = selfupdate.START or selfupdate._rev("HEAD")
        if rc != 0 or branch != metrics_feedback.RELEASE_BRANCH or not commit:
            return None
        known = metrics_feedback.load_release_boundaries(folder)
        if any(b.get("new_commit") == commit for b in known):
            return None
        last = str(known[-1]["new_commit"]) if known else ""
        if last and selfupdate._git_safe("merge-base", "--is-ancestor", last, commit)[0] != 0:
            return None                                     # an older commit (a rollback): no new release
        _, subject = selfupdate._git_safe("log", "-1", "--format=%s", commit)
        row = metrics_feedback.record_release_boundary(
            folder, branch=branch, old_commit=last, new_commit=commit, event="startup-new-release",
            subject=subject, pr_number=metrics_feedback.pr_number_of(subject))
        if row is not None:
            metrics_feedback.maybe_trigger_on_release(folder, boundary=row, repo_dir=selfupdate.REPO)
        return row
    except Exception as exc:
        print(f"release boundary at startup: {type(exc).__name__}: {exc}", flush=True)
        return None


def fleet_mode() -> bool:
    """True when BOARD_FLEET_MODE=1 silences GitHub pollers, self-update, cleanup and housekeeping."""
    return os.environ.get("BOARD_FLEET_MODE", "").strip().lower() in ("1", "true", "yes", "on")


def start_cleanup() -> bool:
    """A test board (data in the temp folder) says whose it is; the live board starts its hourly cleanup (old test
    folders, test boards of done threads: board/cleanup.py). BOARD_CLEANUP=0 turns that off. True when it started."""
    cleanup.mark_test_board()
    if cleanup.is_test_data() or os.environ.get("BOARD_CLEANUP") == "0":
        return False
    threading.Thread(target=cleanup.loop, daemon=True, name="cleanup").start()
    return True


def start_housekeeping() -> bool:
    """The memory housekeeping's schedule (board/housekeeping.py): its jobs run only once board-settings.json switches
    them on, and never on a test board. True when it started."""
    if cleanup.is_test_data() or os.environ.get("BOARD_HOUSEKEEPING") == "0":
        return False
    from . import housekeeping
    threading.Thread(target=housekeeping.loop, daemon=True, name="housekeeping").start()
    return True


def sign_in() -> None:
    """At a fresh start: open the board page in the browser (BOARD_NO_BROWSER=1 skips that). There is no sign-in:
    the page hands the browser its cookie (see web.py). After a restart from the board's menu the page is open already."""
    if config.RESTARTED:
        return
    url = f"http://127.0.0.1:{config.PORT}/"
    if os.environ.get("BOARD_NO_BROWSER") != "1":
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
