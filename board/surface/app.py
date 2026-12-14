"""Starting the board: the clean-ups at start, the background loops, re-attaching running agents, then serving."""
import os
import pathlib
import re
import socket
import sys
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer
from typing import IO, Any
from .. import drivers
from . import remote
from .. import agents, buttons, ciwatch, cleanup, intake, config, continuity, decisions, grants, limits, orch, permissions, quiet

from . import relay

from .. import rounds, runs, selfupdate, startwhen, statscache, status, steps, store, summaries, textrules, threads, waits

from . import web


class Server(ThreadingHTTPServer):
    """The board's HTTP server. On Windows SO_REUSEADDR lets a second program bind a port a board already listens on and
    take its connections, so there the port is taken exclusively: a second board on the same port fails to start."""
    allow_reuse_address = sys.platform != "win32"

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
                return Server(("127.0.0.1", port), web.H), lock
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


def continue_cut_off() -> list[str]:
    """At start: a run whose process ended while no board was there (the PC restarted, the board was stopped) goes on
    by itself, once, with "continue where you stopped". A run the user stopped, one that failed, a probe, a thread that
    is done, waits for the usage limit or runs elsewhere keeps its buttons instead. Returns the threads it continued."""
    todo = []
    with store.lock:
        for tid, t in store.state["threads"].items():
            cut = t.pop("cutOff", None)
            if not cut or t.get("status") == "done" or t.get("kind") == "probe" or t.get("limit") \
                    or t.get("driver") not in ("board", None) or tid in store.procs:
                continue
            last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m["state"] != "deleted"), None)
            if not last or last.get("id") != cut:
                continue                             # something newer is there (a queued message goes on by itself)
            todo.append(tid)
    for tid in todo:
        store.log_decision({"thread": tid, "decision": "continue-after-restart", "source": "rule",
                            "reason": "its run ended while the board was down: it goes on where it stopped"})
        threads.enqueue(tid, CONTINUE, auto=True, resumed=True)
    return todo


SEEN_RESTART = ("The board restarted at {at}, so the restart you were waiting for is done. Check that your change is live "
                "and report what is left.")


def check_after_restart() -> list[str]:
    """At start: a thread that waits for nothing but a restart of the board (its NEEDS YOU is only that, and it shows
    the button "Board restarted" or "I restarted it, check") is told, once, that the board did restart, and goes on to
    check its change. The board sees its own start, so the user is not asked to say it. Returns the threads told."""
    todo = []
    with store.lock:
        for tid, t in store.state["threads"].items():
            opts = [o for o in (t.get("options") or []) if isinstance(o, dict)]
            if (tid == "ORCH" or t.get("status") == "done" or t.get("kind") in ("probe", "review") or t.get("run") == "running"
                    or tid in store.procs or t.get("driver") not in ("board", None) or t.get("hold") or t.get("held")
                    or not textrules.restart_only(str(t.get("needs") or ""))):
                continue
            kept = buttons.drop_seen_restart(opts)
            if len(kept) == len(opts):
                continue                             # no restart button: it asks nothing the board could answer
            t["options"], t["needs"] = kept, ""
            todo.append(tid)
    for tid in todo:
        store.log_decision({"thread": tid, "decision": "restart-seen", "source": "rule",
                            "reason": "the board restarted by itself: the restart the thread waited for is seen, not asked"})
        threads.enqueue(tid, SEEN_RESTART.format(at=time.strftime("%H:%M")), auto=True, resumed=True)
    return todo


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


def stopped_buttons() -> list[str]:
    """At start: a thread whose last run was stopped or failed (and that the board doesn't continue by itself: not cut
    off) gets "continue" and "where did you stop?" in front of its buttons. A run the restart stopped before it had a
    process id (runs.settle_pidless) waits for the user this way. Returns the threads that got them."""
    got = []
    for tid, t in store.state["threads"].items():
        lm = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m["state"] not in ("deleted", "queued")), None)
        if lm and lm["state"] in ("stopped", "failed") and t.get("run") != "running" and not t.get("cutOff") \
                and not any(o.get("label") == "continue" for o in (t.get("options") or [])):
            st = time.strftime("%H:%M")
            t["options"] = ([{"label": "continue", "text": f"Continue where you stopped ({st}).", "rec": True},
                             {"label": "where did you stop?", "text": f"Don't continue yet ({st}). In 3 short lines: what you were doing when the run ended, what's finished, and what's left."}]
                            + [dict(o, rec=False) for o in (t.get("options") or [])])[:4]
            got.append(tid)
    return got


def main() -> None:
    if os.environ.get("BOARD_SYNC") != "1":      # BOARD_SYNC=1: as before, for comparing
        store.SYNC_SAVE = False                  # state.json is written by its own thread; a change never waits for it
        web.SYNC_SEND = False                    # a send is answered before its run is made ready
    srv, _lock = claim(config.PORT, config.DATA, 40 if config.RESTARTED else 1)
    agents.runtime()                              # the hook and the bridge as they are now: runs start them from this copy
    relay.key()                                   # the user's relay key (board/relay.py): made now, so scripts/relay.py finds it
    for name in config.copy_examples():           # first start: the user's own copies of the example files
        print(f"made {name} from its example: edit it freely, it stays out of git", flush=True)
    if threads.ensure_orch():                     # a fresh board: the orchestrator's row, where the first task goes
        print("made the orchestrator's row", flush=True)
    with store.lock:                              # the orchestrator's intake run from before: its messages wait again
        intake.recover_at_start()
    stopped_buttons()                            # threads whose last run was stopped: "continue" / "where did you stop?"
    for _tid in list(store.state["threads"]):
        _last = next((m for m in reversed(store.state["messages"]) if m["thread"] == _tid and m.get("answer") and m.get("state") == "answered"), None)
        if _last and not _last.get("subtitle"):
            threading.Thread(target=summaries.summarize, args=(_last,), daemon=True).start()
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
            _t["options"] = _s["options"][:3]
        if not _t["options"] and not _t.get("complete"):
            _t["options"] = [{"label": "continue", "rec": True, "text": "Do the next item from your LEFT line now, check it works, and report."}]
    for _t in store.state["threads"].values():   # moved to done by the board, not by the user (the user's close clears complete):
        if _t.get("status") == "done" and _t.get("complete") and _t.get("run") != "running" \
                and _t.get("kind") not in ("review", "probe"):   # back to needs you (reviews and probes close themselves)
            _t["status"] = "need"
    summaries.recheck_complete_at_start()
    with store.lock:                             # there is no "waiting" state: a parked thread shows what is open
        for _tid in status.parked_to_needs():
            store.log_decision({"thread": _tid, "decision": "park-to-needs", "source": "rule",
                                "reason": "no waiting state any more: a thread the board can't take further is in needs you"})
    with store.lock:                             # a thread an older board proposed and held: nothing makes them any more
        for _tid in threads.drop_held():
            store.log_decision({"thread": _tid, "decision": "held-dropped", "source": "rule",
                                "reason": "an agent-proposed thread an older board held: never started, closed as discarded"})
    with store.lock:                             # a yes that stands on words the engine quoted is read again by today's rule
        _back = {_tid: grants.recheck_said(_t, store.state["messages"]) for _tid, _t in store.state["threads"].items()}
    for _tid, _gone in _back.items():
        if _gone:
            store.log_decision({"thread": _tid, "decision": "go-ahead-taken-back", "source": "rule", "classes": _gone,
                                "reason": "the words of yours it stood on are no yes to this step: they put it off, rule "
                                          "it out or ask about it"})
    store.save_and_push()                        # the startup clean-ups (expired snoozes, probe titles) reach state.json now
    for _tid, _m, _pid, _log in store.REATTACH:  # runs an older board started: their bridge still writes request files
        _t = store.state["threads"].get(_tid) or {}
        if _t.get("bridge") != "http" and _t.get("runId"):
            permissions.FILE_BRIDGE_RUNS.add(str(_t["runId"]))
    threading.Thread(target=permissions.watch_permissions, daemon=True).start()
    steps.resume()                               # steps the orchestrator was deciding when the board stopped
    orch.WATCHES.append(decisions.policy_changed)   # policy.json edited by hand: waiting threads are decided again
    orch.WATCHES.append(runs.auto_continue_due)     # the continue a broken-off run was promised, kept in the state: a restart keeps it
    orch.WATCHES.append(limits.resume_due)          # threads that wait for the usage limit or rest go on after it
    orch.WATCHES.append(limits.flush_rest_events)   # rests and hand-overs noted under the lock reach ORCH's row
    orch.WATCHES.append(continuity.return_due)      # a thread moved off an engine that ran out goes back after its reset
    orch.WATCHES.append(decisions.stale_deciding)   # a row that says "deciding" while nothing decides it is decided again
    orch.WATCHES.append(decisions.undecided_answers)   # a finished answer with no decision carried out on it is decided again
    orch.WATCHES.append(runs.sweep_queue)           # a queued message never waits on nothing (runs.stranded)
    orch.WATCHES.append(startwhen.due)              # threads that wait to start: started once their conditions hold
    orch.WATCHES.append(waits.due)                  # threads that wait on a check: woken once it holds or can't happen
    orch.WATCHES.append(rounds.tick)                # ORCH's review round over the threads that need attention
    orch.WATCHES.append(ciwatch.tick)               # red main and red pull requests of board threads reach ORCH
    statscache.start()                           # the stats' facts are built now, so the first view of them is instant
    selfupdate.mark_start()                      # the commit this code came from (the menu shows it)
    threading.Thread(target=selfupdate.loop, daemon=True).start()       # merged to main: fast-forward and restart, quietly
    threading.Thread(target=orch.events_loop, daemon=True).start()      # batched engine events to ORCH (pending ones survive a restart)
    start_cleanup()
    for tid, m, pid, log in store.REATTACH:      # each goes on where its reading stopped (runs.resume_point), not at byte 0
        store.procs[tid] = type("P", (), {"pid": pid})()
        threading.Thread(target=runs.read_run, args=(tid, m, pid, pathlib.Path(log), True), daemon=True).start()
    continue_cut_off()
    redecide_cut_off()
    check_after_restart()
    print(f"the board: http://127.0.0.1:{config.PORT}", flush=True)
    start_remote()
    sign_in()
    quiet.STARTED.set()
    srv.serve_forever()


def start_remote() -> Server | None:
    """The remote listener (board/remote.py): only when BOARD_REMOTE_PORT is set; /remote/v1/* with a driver signature,
    nothing else. Binds 127.0.0.1 unless BOARD_REMOTE_BIND names an interface. A port that can't be taken is said, and the
    board runs without it."""
    rport = remote.port()
    if not rport:
        return None
    try:
        rsrv = Server((remote.bind(), rport), remote.RH)
    except OSError as e:
        print(f"the remote listener could not start on port {rport}: {e}", flush=True)
        return None
    threading.Thread(target=rsrv.serve_forever, daemon=True, name="remote-listener").start()
    print(f"the remote listener: {remote.bind()}:{rport} (/remote/v1/*, signed requests only; board name "
          f"{drivers.board_name()})", flush=True)
    return rsrv


def start_cleanup() -> bool:
    """A test board (data in the temp folder) says whose it is; the live board starts its hourly cleanup (old test
    folders, test boards of done threads: board/cleanup.py). BOARD_CLEANUP=0 turns that off. True when it started."""
    cleanup.mark_test_board()
    if cleanup.is_test_data() or os.environ.get("BOARD_CLEANUP") == "0":
        return False
    threading.Thread(target=cleanup.loop, daemon=True, name="cleanup").start()
    return True


def sign_in() -> None:
    """At a fresh start: open the board page in the browser (BOARD_NO_BROWSER=1 skips that). There is no sign-in:
    the page hands the browser its cookie (see web.py). After a restart from the board's menu the page is open already."""
    if config.RESTARTED:
        return
    url = f"http://127.0.0.1:{config.PORT}/"
    if os.environ.get("BOARD_NO_BROWSER") != "1":
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
