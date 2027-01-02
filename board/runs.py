"""Agent runs: starting them, following their logs (read_run), stopping and compacting them, restarting the board."""
import calendar
from collections.abc import Iterator
import json
import logging
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from functools import wraps
from typing import Any
from . import retries
from . import (agents, agy_vm_limit, batches, brakes, buttons, cloud, cloudmerge, compaction, config, continuity, decisions, engines, grants, holds, intake, limits, orch, orders, ownbranches, peers, permissions, probes, prompts, reviewgate, reviews,
               status, steer, store, summaries, taint, textrules, usage)
from . import cloudend, cloudoverflow, local_worktree, quiet, quota, senders, skills_check, winverify
from . import federation_guard, federation_model
from . import hostmem
from . import classifier        # (apart: the line above is edited by every change)
from .engines import events
from .engines.base import RunContext, board_host


def _helper_cap():
    try:
        return max(1, int(config.setting("helper_runs_max", 8)))
    except (ValueError, TypeError):
        return 8


HELPER_RUNS_MAX = _helper_cap()
_helper_slots = threading.BoundedSemaphore(HELPER_RUNS_MAX)


def _bounded_helper(ask):
    @wraps(ask)
    def bounded(*args, **kwargs):
        with _helper_slots:
            return ask(*args, **kwargs)
    return bounded


# Summaries and the decision engine both call the singleton drivers directly.
for _engine in (engines.CLAUDE, engines.CODEX, engines.PI, engines.ANTIGRAVITY):
    # Standalone driver imports may themselves import runs before defining ENGINE.
    _module = sys.modules.get(f"{engines.__name__}.{_engine}")
    if _module is not None and not hasattr(_module, "ENGINE"):
        continue
    _driver = engines.get(_engine)
    _driver.ask = _bounded_helper(_driver.ask)


BELOW_NORMAL = 0x00004000                   # BELOW_NORMAL_PRIORITY_CLASS


def spawn(args, cwd, log_path, env, prompt=None, *, codex_config=None):
    """Start an agent writing into its log file (not a pipe owned by this server, so a board restart never breaks it).
    The prompt goes on stdin, never into the arguments. A .cmd/.bat program is refused (config.refused_exe). The log's
    first line is the engine, model and effort the agent's command line asks for (launch_facts, usage.header)."""
    why = config.refused_exe(args[0])
    if why:
        raise RuntimeError(why)
    # the run is marked as an agent's (board/peers.py): on Windows it starts suspended, goes into a job of its own and
    # is then let go; elsewhere its environment carries the mark
    tid = pathlib.Path(log_path).stem.split("-")[0]
    if codex_config:
        from .runners.codex_runner import trusted_hooks_option
        with _helper_slots:
            codex_config["hook_trust"] = trusted_hooks_option(codex_config, peers.mark_env(env, tid))
        pathlib.Path(args[-1]).write_text(json.dumps(codex_config), encoding="utf-8")
    # below normal priority (0x4000), which its children inherit: an agent's test run never takes the desktop from the
    # owner (19 Dec: a 16-worker pytest froze the PC)
    flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | config.NO_WINDOW | 0x4 | BELOW_NORMAL) if os.name == "nt" else 0
    head = usage._safe(lambda: usage.header(launch_facts(args)))     # never stops a run
    with open(log_path, "w", encoding="utf-8", errors="backslashreplace") as out:
        if head:
            out.write(json.dumps(head, ensure_ascii=False) + "\n")
            out.flush()                          # the agent's own lines follow it in the same file
        p = subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, creationflags=flags, start_new_session=os.name != "nt", env=peers.mark_env(env, tid))
    peers.contain(p, tid)                                     # 0x4 above: CREATE_SUSPENDED; contain resumes it
    pin = getattr(p, "stdin", None)
    if prompt is not None and pin is not None:

        def feed():
            try:
                pin.write(prompt.encode("utf-8", "replace"))
                pin.close()
            except OSError:
                pass
        threading.Thread(target=feed, daemon=True).start()
    return p


def agent_env(**extra):
    env = config.agent_defaults(config.clean_env(strip_session=True, **extra))
    env.pop("NOTIFY_SOCKET", None)
    env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)    # only the board's own compaction setting (plan env) sets it: mode off means unset          # systemd's line to the service manager is the board's, not its agents'
    return env


def fail_start(tid, msg, why):
    """The run couldn't start: the message fails with the reason, the thread waits for the user."""
    ready = cloud.available_providers() if msg.get("review") and store.state["threads"][tid].get("cloud") else None
    moved = False
    with store.lock:
        t = store.state["threads"][tid]
        if _closed_to(t, msg) or store.message_finished(msg) or retry_exhausted(msg):
            return
        msg.update(state="failed", answer=f"the run couldn't start: {why}", answeredAt=store.now())
        from .delivery import question_waits_again
        question_waits_again(t, msg)             # an answer to its cloud task's question that never went
        # (that question then waits for the user's written answer: no retry of the board's below)
        if tid == "ORCH":
            intake.settle_merged(msg)
        t["run"], t["status"], t["needs"], t["updated"] = "idle", "need", f"the run couldn't start: {why}"[:300], store.now()
        if msg.get("review") and t.get("kind") == "review":
            eng = cloud.provider(t) if t.get("cloud") else t.get("engine", "")
            moved = reviews.engine_fallback(tid, t, msg, continuity.classify(eng, why), eng, available_cloud=ready)
        elif not t.get("cloudPaused") and \
                not any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"]) and \
                limits.retry_run(tid, t, msg, f"the run couldn't start: {textrules.short(why, 140)}"):
            t["needs"] = ""                  # the board tries again by itself: not a question for the user
    store.save_and_push()
    limits.flush_rest_events()
    if moved:
        start_run(tid, msg)


def fail_start_vm_limit(tid, msg, err):
    """A new Antigravity cloud VM must not launch (agy_vm_limit): the thread moves on by its order when the decision says
    so, else it waits for the reset or cooldown with the whole refusal. Never the blind retry of fail_start."""
    ready = cloud.available_providers() if continuity.enabled() else None
    with store.lock:
        t = store.state["threads"][tid]
        if _closed_to(t, msg) or store.message_finished(msg) or retry_exhausted(msg):
            return
        moved = continuity.vm_refused(tid, t, msg, err, available_cloud=ready)
    store.save_and_push()
    limits.flush_rest_events()
    if moved:
        start_run(tid, msg)


def _stopped_while_starting(p):
    """The message was stopped while its process started (stop_run): the process ends unregistered, nothing runs."""
    kill_tree(p)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def launch(tid, msg, args, cwd, prompt=None):
    run_id = uuid.uuid4().hex[:8]
    with store.lock:
        t = store.state["threads"][tid]
        if msg.get("state") == "stopped" or store.message_finished(msg) or retry_exhausted(msg) or _closed_to(t, msg):
            return
    if federation_model.required(t, msg):
        return _refuse_federated(t, msg, "federated work cannot use an alternate launcher")
    log_path = config.LOGS / f"{tid}-{run_id}.jsonl"
    try:
        env = agent_env()
        if len(args) > 1 and args[1] == "exec" and args[0] == agents.find_codex():
            # a Codex run of its own (a review): the board's command check, as for the thread's runs
            gate = agents.codex_gate(tid, run_id)
            args = [*args[:2], *gate["args"], *args[2:]]
            env.update(gate["env"])
        facts = launch_facts(args)
        p = spawn(args, cwd, log_path, env, prompt)
        started = time.time()
    except (OSError, RuntimeError) as e:
        return fail_start(tid, msg, str(e)[:300])
    with store.lock:
        late = msg.get("state") == "stopped" or store.message_finished(msg) or retry_exhausted(msg)
        if not late:
            store.procs[tid] = p
            refresh_local_running()
            t["run"], t["runId"], t["status"], t["pid"], t["log"] = "running", run_id, "working", p.pid, str(log_path)
            t["pidStarted"] = peers.started(p.pid)        # so a number given to another process later isn't taken for it
            t["bridge"] = "http"                 # its permission bridge asks over HTTP, never through a file (permissions.FILE_BRIDGE_RUNS)
            if not quota.keeps_park(t, msg):
                t.pop("parked", None)            # it runs again: no longer waiting (a woken thread's push turn
                                                 # keeps it: its parked message waits for that push)
            msg.pop("providerAt", None)
            for key in ("answer", "answeredAt"):
                msg.pop(key, None)               # a failed or retried try's text is no answer of this run (store's restart check)
            msg.update(state="running", startedAt=store.now(), live="",
                       answerPrincipal="orchestrator" if tid == "ORCH" else "agent:" + usage.engine_of(t))
            if not msg.get("review"):
                t.setdefault("firstStartedAt", started)
            _start_cloud = cloud.provider(t) if t.get("cloud") else ""
            _start_eng = "cloud" if _start_cloud == engines.CLAUDE else (_start_cloud or str(t.get("engine") or engines.CLAUDE))
            _run_account_gen[run_id] = continuity.account_generation(_start_eng)
    if late:
        return _stopped_while_starting(p)
    usage.record_start(tid, run_id, t, msg, started_at=started, **facts)     # the run ledger (board/usage.py)
    store.save_and_push()
    threading.Thread(target=read_run, args=(tid, msg, p.pid, log_path), daemon=True).start()


RUNNERS = ("steer_runner.py", "codex_runner.py", "cloud_runner.py", "codex_cloud_runner.py", "antigravity_cloud_runner.py")


def launch_facts(args, cfg=None):
    """A run's engine, model and effort, as the agent's own command line says (a review may run on another engine than
    its thread). A runner (steer_runner.py, codex_runner.py, cloud_runner.py) has the agent's command line, or its
    model and effort, in its run.json (cfg; read from the runner's arguments when not given). A cloud session runs on
    the model and requested effort its run.json names."""
    args = [str(a) for a in (args or [])]
    if len(args) == 6 and args[1] == "-I" and pathlib.Path(args[2]).name == "federation_model.py":
        return {"engine": "llama.cpp", "model": federation_model.MODEL, "effort": ""}
    runner = next((r for r in RUNNERS if len(args) >= 2 and pathlib.Path(args[-2]).name == r), "")
    if runner and cfg is None:
        try:
            cfg = json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
    if runner == "codex_cloud_runner.py":
        return {"engine": engines.CODEX, "model": str((cfg or {}).get("model") or ""), "effort": usage.CLOUD_EFFORT}
    if runner == "cloud_runner.py":
        return {"engine": engines.CLAUDE,
                "model": str((cfg or {}).get("model") or ""), "effort": str((cfg or {}).get("effort") or usage.CLOUD_EFFORT)}
    if runner == "antigravity_cloud_runner.py":
        return {"engine": engines.ANTIGRAVITY, "model": str((cfg or {}).get("model") or ""),
                "effort": str((cfg or {}).get("effort") or "")}
    return usage.facts_of(args, cfg)


def opening(tid, msg):
    """The message a run starts with, as the agent reads it. The user's own words in a thread come framed as theirs,
    to be answered first (board/steer.py); the orchestrator's and other agents' messages, reviews and the
    orchestrator's own row are passed on as they are."""
    if msg.get("review") and store.state["threads"][tid].get("kind") == "review":
        return reviews.review_prompt(tid, msg, msg["review"])      # a Pi reviewer: told what to review (start_run)
    own = msg.get("principal") == "user" and not (msg.get("by_orch") or msg.get("from_agent") or msg.get("review") or msg.get("auto")) and tid != "ORCH"
    # after a move to another engine (continuity.failover) or back: why, and where the work stands, once
    with store.lock:
        note = continuity.take_note(store.state["threads"][tid])
    if own:
        text = steer.steered_text(msg["text"], while_working=False)
    elif tid == "ORCH" or msg.get("relay"):
        text = intake.run_text(msg)
    else:
        text = msg["text"]
    if store.state["threads"][tid].get("localWorktree"):
        text += "\nBoard prepared this thread’s isolated Git worktree. Work in the current folder and branch; preserve it for subsequent runs. Do not remove it.\n"
    if msg.get("startFacts"):          # a thread that waited to start: the results of the work it waited for
        text = f"{msg['startFacts']}\n\n{text}"
    if tid != "ORCH" and not msg.get("compact"):
        text += orders.footer(msg)             # its kind and id: the agent starts its reply with them (board/orders.py)
    return f"{note}\n\n{text}" if note else text


def rules_in_message(tid, t):
    """The board's rules and the thread's own prompt, for an engine without a system prompt of the board's (Codex,
    Antigravity): they go with every message, the closing lines kept for the final answer."""
    extra = prompts.prompt_for(tid, t)
    return prompts.rules().replace("End EVERY reply with exactly these lines:",
                                   "Progress updates while you work are plain sentences only. Put these lines ONLY at the very end of your final message for this request, never in progress updates:") \
        + ("\n\n" + extra if extra else "")


def local_cap() -> int:
    """How many agent runs may go at once on this PC (board-settings.json "local_runs_max", config.LOCAL_RUNS_MAX;
    0 or less: use default). 13 Dec: about 37 local runs at once held the laptop at 100% CPU and starved the board itself."""
    v = config.setting("local_runs_max", config.LOCAL_RUNS_MAX)
    try:
        return int(v) if int(v) > 0 else config.LOCAL_RUNS_MAX
    except (TypeError, ValueError):
        return config.LOCAL_RUNS_MAX


def counts_locally(tid, t) -> bool:
    """A run of this thread takes a local slot: not the orchestrator's (nor its intake fork, which is no thread's
    process), not a cloud thread's (its runner only reads a session on claude.ai)."""
    return tid != "ORCH" and not (t or {}).get("cloud")


_local_running_count = 0
_run_account_gen: dict[str, int] = {}


def local_running(but="") -> int:
    """The local agent runs going now (call with the lock)."""
    ths = store.state["threads"]
    return sum(1 for x in store.procs.keys() | _reserved if x != but and counts_locally(x, ths.get(x)))


def refresh_local_running() -> int:
    """Update the lock-free active local run count (call with store.lock)."""
    global _local_running_count
    _local_running_count = local_running()
    return _local_running_count


def local_running_fast() -> int:
    """Return active local run count without blocking on store.lock."""
    if store.lock.acquire(blocking=False):
        try:
            return refresh_local_running()
        finally:
            store.lock.release()
    return _local_running_count


def slot_text(n) -> str:
    return f"waits for a free local slot ({n} running)" + (f"; free memory under {memory_floor_mb()} MB" if memory_short() else "")


def memory_floor_mb() -> int:
    """Free memory a new local run leaves at least (board-settings.json "local_free_mb_min", config.LOCAL_FREE_MB_MIN;
    0: no floor)."""
    try:
        return max(0, int(config.setting("local_free_mb_min", config.LOCAL_FREE_MB_MIN)))
    except (TypeError, ValueError):
        return config.LOCAL_FREE_MB_MIN


def memory_short() -> bool:
    """True while this host's free memory is under the floor (False where it can't be read). 26 Dec: a 16 GB VPS
    board without swap ran out of memory twice in an hour with four local runs testing at once."""
    floor = memory_floor_mb()
    free = hostmem.available_mb() if floor else None
    return free is not None and free < floor


def capacity(tid, t) -> tuple[str, int, int]:
    if not t.get("cloud"):
        if not counts_locally(tid, t):
            return "local", 0, local_running(but=tid)
        n = local_running(but=tid)
        local = local_cap()
        if n and memory_short():               # memory is short: no further local run (the first one always may start)
            local = min(local, n)
        return "local", local, n
    provider = cloud.provider(t)
    caps = config.setting("cloud_runs_max", {})
    cap = caps.get(provider) if isinstance(caps, dict) else None
    active = (store.state["threads"].get(x) or {} for x in store.procs.keys() | _reserved if x != tid)
    return provider, cap if type(cap) is int else 0, sum(1 for other in active if other.get("cloud") and cloud.provider(other) == provider)


def engine_known_out(tid, msg) -> tuple[bool, Any]:
    """The pre-start guard: a run on an engine the board already knows is out would only fail (18 Dec: three threads
    switched to Claude at 12:48 started Claude cloud runs at once and failed on 'weekly limit · resets 11am'). The
    thread moves to an engine that is in (continuity.rehome_one), or its message waits, queued, for the engine's
    reset plus a margin (a usage-limit wait, limits.resume_due starts it then). (True, None) when nothing may start
    now; (False, the message to start) after a move to an engine that is in; else (False, None).
    ORCH, reviews and probes are left out: their own fallbacks run on the failed run."""
    with store.lock:
        t = store.state["threads"].get(tid)
        if t and tid == "ORCH" and tid not in _starting and tid not in store.procs and t.get("run") != "running":
            continuity.orch_realign(t)           # an engine the settings left out is not started
        if t and tid == "ORCH" and not t.get("cloud") and continuity.enabled() \
                and continuity.is_out(continuity.engine_of(t)):
            # the orchestrator on an engine known to be out moves by its own order before the start, not after a
            # failed run (19 Dec: it kept starting on an exhausted engine and failing)
            eng = continuity.engine_of(t)
            acc = (store.state.get("accounts") or {}).get(continuity.account(eng)) or {}
            kind = str(acc.get("kind") or "limit")
            sig = {"engine": eng, "kind": kind if kind in continuity.KINDS else "limit",
                   "when": str(acc.get("when") or ""), "until": continuity.back_at(eng)}
            if continuity.failover(tid, t, msg, sig):
                return False, msg
        if not t or tid == "ORCH" or msg.get("review") or t.get("kind") in ("probe", "review"):
            return False, None
        if not continuity.is_out(continuity.engine_of(t)):
            return False, None
        is_cloud = bool(t.get("cloud"))
    ready = cloud.available_providers() if is_cloud and continuity.enabled() else None    # (outside the lock)
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or _closed_to(t, msg):
            return True, None
        eng = continuity.engine_of(t)
        if not continuity.is_out(eng):
            return False, None
        if msg.get("state") in (None, "failed", "pending"):
            msg["state"] = "queued"
        r = continuity.rehome_one(tid, t, available_cloud=ready)
        if not r and not isinstance(t.get("limit"), dict):
            back = continuity.back_at(eng)
            acc = (store.state.get("accounts") or {}).get(continuity.account(eng)) or {}
            t["limit"] = {"until": limits._stamp(continuity._secs(back) + limits.MARGIN_SECS), "when": str(acc.get("when") or ""),
                          "msg": msg.get("id"), "what": "run", "at": store.now(), "engine": continuity.account(eng),
                          "prestart": True}
            retries.record(t, "limit", "prestart", retries.count(t, "limit") + 1, t["limit"]["until"])
            t["run"], t["needs"] = "idle", ""
            t["now"] = (f"waits for {eng}: out until {continuity._when_text(back, store.now())}; the board starts this "
                        "message then")
    if r and r["start"]:
        store.save_and_push()
        return False, r["msg"]
    store.log_decision({"thread": tid, "decision": "start-held", "engine": eng, "source": "rule",
                        "message": textrules.short(msg.get("text"), 200), **({"movedTo": r["engine"]} if r else {}),
                        "reason": f"{eng} is known out: no run starts on it; the message waits for "
                                  + (f"{r['engine']} (back at {r['back']})" if r else "its reset")})
    store.save_and_push()
    limits.flush_rest_events()
    return True, None


def retry_exhausted(msg) -> bool:
    """The queue sweep gave up on this message (its retries ran out): it is finished and nothing starts or rewrites it."""
    return bool(msg.get("queueExhausted"))


def waits_for_slot(tid, msg) -> bool:
    """True when this run must wait for a free local slot: the message stays queued, the thread's row says so, and
    free_slots starts it when a local run ends. Otherwise the thread's wait (if any) ends and the run may start."""
    t = store.state["threads"].get(tid)
    if t is None:
        return False
    with store.lock:
        if _closed_to(t, msg):
            return True
        if store.message_finished(msg) or retry_exhausted(msg):
            return True                        # explicit retries use a fresh message; history never waits for a slot
        pool, cap, n = capacity(tid, t)
        if cap <= 0 or n < cap:
            if tid in _starting:
                _reserved.add(tid)
                refresh_local_running()
            t.pop("slotWait", None)
            return False
        first = not t.get("slotWait")
        t["slotWait"] = {"since": (t.get("slotWait") or {}).get("since") or store.now(), "msg": msg.get("id"),
                         "text": slot_text(n).replace("local", pool)}
        if msg.get("state") in (None, "failed"):
            msg["state"] = "queued"
        t["status"] = "working"
    if first:
        store.log_decision({"thread": tid, "decision": "slot-wait", "source": "rule",
                            "reason": f"waits for a free {pool} slot: at most {cap} runs at once"})
    store.save_and_push()
    return True


_dead_seen: dict[str, float] = {}    # slot holder -> when its process was first found gone (a slot check, below)


def slot_wait_deadline() -> float:
    """How long a thread may wait for a slot before the board checks who holds them: the longest a live run may stay
    silent (STALL_TOOL), the run's own timeout. A holder alive after that much silence is closed by the run's watchdog."""
    return STALL_TOOL


def holder_gone(p) -> bool:
    """The process a slot is held for has ended (the board's own child: poll reaps it; else its pid is asked)."""
    poll = getattr(p, "poll", None)
    if callable(poll):
        try:
            return poll() is not None
        except (OSError, ValueError):
            return False
    pid = getattr(p, "pid", 0)
    return type(pid) is int and pid > 0 and not pid_alive(pid)


def check_slot_waits() -> list[str]:
    """A thread that waited past slot_wait_deadline() has the slots' holders checked (a run that died without
    releasing its slot would hold it for ever): a holder whose process is gone since GIVE_UP seconds is let go, so its
    slot is free (the watchdog closes its thread's run as broken off), and a reservation nobody is starting is
    dropped. Each such check writes a decision line and tells the waiting thread's row, then waits one more deadline.
    Returns the holders let go. Call without the lock."""
    now = time.time()
    with store.lock:
        deadline = slot_wait_deadline()
        marks = {tid: max(store.ts(t["slotWait"].get("since")), store.ts(t["slotWait"].get("checked")))
                 for tid, t in store.state["threads"].items() if isinstance(t.get("slotWait"), dict)}
        due = [tid for tid, mark in marks.items() if mark and now - mark >= deadline]
        if not due:
            return []
        holders = dict(store.procs)
    gone = {tid for tid, p in holders.items() if holder_gone(p)}      # (outside the lock: it may ask the system)
    released: list[str] = []
    notes: list[dict] = []
    with store.lock:
        for tid in [x for x in _reserved if x not in store.procs and x not in _starting]:
            _reserved.discard(tid)               # admitted, but nothing started it any more
            released.append(tid)
        pending = False
        for tid in list(_dead_seen):
            if tid not in gone:
                del _dead_seen[tid]
        for tid in sorted(gone):
            if store.procs.get(tid) is not holders[tid]:
                continue                         # its run ended (or another began) while we looked
            first = _dead_seen.setdefault(tid, now)
            if now - first < GIVE_UP:
                pending = True                   # maybe its run is still closing: once more in a pass
                continue
            del store.procs[tid]
            del _dead_seen[tid]
            released.append(tid)
        refresh_local_running()
        for tid in due:
            t = store.state["threads"].get(tid)
            w = t.get("slotWait") if t else None
            if not isinstance(w, dict) or pending:
                continue
            pool, _cap, n = capacity(tid, t)
            w["checked"] = store.now()
            w["text"] = (slot_text(n).replace("local", pool) + f"; checked at {store.now()[11:16]}: "
                         + (f"{len(released)} slot(s) freed from runs that ended" if released else "every holder still runs"))
            notes.append({"thread": tid, "decision": "slot-wait-checked", "source": "rule",
                          "reason": f"waited over {round(deadline / 60)} min for a free {pool} slot: " +
                                    (f"freed the slot of {', '.join(released)} (its process was gone)" if released
                                     else f"all {n} holders still run, waiting goes on")})
    for entry in notes:
        store.log_decision(entry)
    if notes:
        store.save_and_push()
    return released


def free_slots() -> list[str]:
    """Start the threads that wait for a local or cloud slot, longest waiting first, while slots are free. Returns
    them. A pool that fills on the way (another run took its slot) is skipped from then on: the other pools' waiting
    threads still start."""
    check_slot_waits()                           # a holder that died without releasing its slot is let go first
    started: list[str] = []
    cleared_closed_wait = False
    blocked: set[str] = set()                    # pools found full in this pass
    for _ in range(len(store.state["threads"]) + 1):
        with store.lock:
            waiting = sorted((str(t["slotWait"].get("since") or ""), tid) for tid, t in store.state["threads"].items()
                             if isinstance(t.get("slotWait"), dict) and tid not in store.procs and tid not in _starting)
            if not waiting:
                break
            pool = ""
            for _, tid in waiting:
                candidate = store.state["threads"][tid]
                if _cloud_observation_wait(candidate) or (cloud.provider(candidate) if candidate.get("cloud") else "local") in blocked:
                    continue
                pool, cap, n = capacity(tid, candidate)
                if cap <= 0 or n < cap:
                    break
                blocked.add(pool)
            else:
                break
            t = store.state["threads"][tid]
            want = t["slotWait"].get("msg")
            queued = [m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "queued"
                      and not _closed_to(t, m) and not federation_guard.waits(tid, m)]
            m = next((m for m in queued if m.get("id") == want), None) or \
                next((m for m in queued if m.get("now")), queued[0] if queued else None)
            if m is None or stop_held(t):
                t.pop("slotWait", None)          # nothing to start: taken back, or held (its hold's end starts it)
                cleared_closed_wait |= t.get("status") == "done"
                continue
        start_run(tid, m)
        with store.lock:
            if store.state["threads"][tid].get("slotWait"):
                blocked.add(pool)                # it waits again (another run took the slot meanwhile): its pool is
                continue                         # full, the other pools' waiting threads may still start
        started.append(tid)
    if cleared_closed_wait:
        store.save_and_push()
    return started


_reserved: set[str] = set()  # admitted starts, excluding attempts still checking the cap
_starting: dict[str, int] = {}     # thread -> the Python thread starting a run in it right now (under store.lock)


def live_run(tid) -> bool:
    """A run of this thread is going: the board holds its process, or the state names one whose process still runs
    (started by an earlier board and not re-attached). Call with the lock."""
    if tid in store.procs:
        return True
    t = store.state["threads"].get(tid) or {}
    pid = t.get("pid")
    if t.get("run") != "running" or not pid or not pid_alive(pid):
        return False
    return not store.gone(t)


def is_current(tid, pid, run_id) -> bool:
    """Is this run (its process, its run id) the thread's current one? The one the board holds in procs, or, when it
    holds none, the one the state names; a run whose process the caller can't name (pid 0) counts as current, as
    before. Call with the lock."""
    if not pid or (store.state["threads"].get(tid) or {}).get("runId") in (None, run_id):
        return True
    held = store.procs.get(tid)
    return held is not None and getattr(held, "pid", None) == pid


def cloud_next(tid, t, queued):
    """The queued message a cloud thread's next turn sends to its session: the hand-over push its other messages wait
    for (quota.push_first), else the user's own, else one the board sends now, else the oldest. Call with the lock."""
    from . import delivery
    return quota.push_first(tid, t, queued) or delivery.next_message(queued)


def start_run(tid, msg):
    """Start msg as the thread's next run: one run per thread, always. Every caller checks "busy" and then starts,
    but between the two the lock is let go (a save, the orchestrator's notes), and on 13 Dec three callers started
    the orchestrator three times within one second, each resuming the same conversation (and a work thread three times). A
    start while another start or run of the thread is going is skipped: the message stays queued, and the going
    run's end (or the queue sweep) starts it. A review is the exception: it runs in a thread of its own."""
    if federation_guard.hold(tid, msg):
        return                                     # came through federation: it waits for the owner's click
    me = threading.get_ident()
    side = bool(msg.get("review")) and (store.state["threads"].get(tid) or {}).get("kind") != "review"
    with store.lock:
        # A stale start must not requeue history before the deeper launch checks see it.
        if (msg.get("state") == "stopped" or store.message_finished(msg) or retry_exhausted(msg)
                or _closed_to(store.state["threads"].get(tid) or {}, msg)):
            return
        from . import delivery
        t_now = store.state["threads"].get(tid) or {}
        paused_wait = (not side and bool(t_now.get("cloudPaused"))
                       and not delivery.answers_question(t_now, msg))
        if paused_wait and msg.get("state") in (None, "failed", "pending"):
            msg["state"] = "queued"
    if paused_wait:
        # the remote Codex thread waits for its question: only the user's own message written after it goes to it
        store.log_decision({"thread": tid, "decision": "start-skipped", "source": "rule",
                            "message": textrules.short(msg.get("text"), 200),
                            "reason": "its Codex Cloud turn waits for the user's answer: the message waits for it"})
        return
    with store.lock:
        # A sweep or completion may have finished the message since the first check.
        if (msg.get("state") == "stopped" or store.message_finished(msg) or retry_exhausted(msg)
                or _closed_to(store.state["threads"].get(tid) or {}, msg)):
            return
        owner = _starting.get(tid)
        mine = busy = False
        if owner == me or (side and owner is not None):
            pass                                   # this start's own next step, or a review next to a start
        elif owner is not None or (not side and live_run(tid)):
            busy = True
        elif not side or not live_run(tid):
            # Apply idle settings before reserving the start. Engine changes are frozen during launch.
            if tid == "ORCH" and not side and not quiet.RESTARTING.is_set():
                t = store.state["threads"].get(tid)
                if t and t.get("run") != "running":
                    continuity.orch_realign(t)
            _starting[tid], mine = me, True
        if busy and msg.get("state") in (None, "failed", "pending"):
            msg["state"] = "queued"
        if not busy and not side:
            # the user's own message starts (their answer after a Codex Cloud pause): the queue is free again, and
            # that answer goes first in the turn it starts (delivery.next_message)
            _t_ans = store.state["threads"].get(tid) or {}
            asked = _t_ans.pop("cloudPaused", None) if delivery.answers_question(_t_ans, msg) else None
            if asked:
                msg["cloudAnswer"] = asked
    if busy:
        store.log_decision({"thread": tid, "decision": "start-skipped", "source": "rule",
                            "message": textrules.short(msg.get("text"), 200),
                            "reason": "a run of this thread is already going or starting: the message waits for it"})
        return
    try:
        with quiet.doing("start", tid):
            if not quiet.RESTARTING.is_set():
                _start_run(tid, msg)
    finally:
        if mine:
            with store.lock:
                _starting.pop(tid, None)
                _reserved.discard(tid)
                refresh_local_running()


def stale_continue(tid, msg):
    """Under the lock: msg is the decider's continue of a stopped run (settle: msg['continues']) and that run's answer
    came in after it was queued (a cut-off cloud turn collected at the start), so continuing would run the turn again."""
    basis = msg.get("continues")
    if not basis or msg.get("state") != "queued":
        return False
    mine = [m for m in store.state["messages"] if m.get("thread") == tid and m.get("state") != "deleted"
            and m is not msg and not m.get("review") and not m.get("compact")]
    at = next((i for i, m in enumerate(mine) if m.get("id") == basis), None)
    if at is None:
        return False
    after = mine[at + 1:]
    return any(m.get("state") == "answered" for m in after)


def _refuse_federated(t, msg, reason):
    # A model policy refusal must never enter provider retries or review fallback.
    with store.lock:
        if _closed_to(t, msg) or store.message_finished(msg):
            return
        msg.update(state="failed", answer=reason, answeredAt=store.now())
        t.update(run="idle", status="need", needs=reason, updated=store.now())
    store.save_and_push()


def _start_run(tid, msg):
    from . import cloudturns
    with store.lock:
        t = store.state["threads"][tid]
        if store.message_finished(msg) or retry_exhausted(msg) or _cloud_observation_wait(t):
            return
        stale = stale_continue(tid, msg)
        if stale:
            msg.update(state="deleted", answer="not sent: the stopped run's answer came in meanwhile",
                       answeredAt=store.now())
    if stale:
        store.log_decision({"thread": tid, "decision": "continue-dropped", "source": "rule",
                            "message": textrules.short(msg.get("text"), 200),
                            "reason": "the run it would continue was answered after it was queued"})
        store.save_and_push()
        return
    with store.lock:
        t = store.state["threads"][tid]
        if _closed_to(t, msg) or _cloud_observation_wait(t):
            return
        if msg.get("deliveryId") and (msg.get("state") != "queued" or not t.get("cloud") or cloud.provider(t) not in cloud.PROVIDERS):
            return
        if t.get("cloud") and msg.get("state") == "queued" and not msg.get("review"):
            queued = [m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "queued"
                      and not _closed_to(t, m)]
            msg = cloud_next(tid, t, queued) or msg
            if any(m.get("remoteWait") for m in queued):
                return
        t_snap = dict(t)
        mid = str(msg.get("id") or "")
        retired = t.get("status") == "done" and not msg.get("review") and _retire_closed_notices(tid, t)
    if retired:
        store.save_and_push()
    blocked = cloudturns.reason(tid, t_snap, mid)
    if blocked:
        with store.lock:
            t = store.state["threads"].get(tid)
            if t:
                # Keep the queued request and all user holds/options; this is a wait, never another submission.
                if not msg.get("remoteWait"):
                    t["needs"] = blocked
                t.pop("limit", None)
        store.save_and_push()
        return
    federated = federation_model.required(t_snap, msg)
    if federated and (msg.get("compact") or msg.get("review")):
        return _refuse_federated(t, msg, "federation model supports inference only")
    if not federated and quota.hold_for_reset(tid, msg):
        return                                   # every build subscription is spent: it waits for a reset (pool_cycling)
    held, first = (False, None) if federated else engine_known_out(tid, msg)
    if held:
        return
    if first is not None and first is not msg:
        return start_run(tid, first)             # the re-home picked the thread's waiting message: that one goes first
    # a Claude cloud thread needing a new session while Claude's cloud is full starts on Codex cloud instead
    if not federated:
        cloudoverflow.before_start(tid, msg)
    # a local run beyond the cap waits in the queue for a free slot (a review is spawned in a thread of its own,
    # which waits there)
    reviewer0 = (store.state["threads"].get(tid) or {}).get("kind") == "review"
    if not (msg.get("review") and not reviewer0) and waits_for_slot(tid, msg):
        return
    if msg.get("compact"):                         # a "/compact" item: the engine's compaction, not a message
        return start_compact(tid, msg)
    with store.lock:
        _t_pend = store.state["threads"].get(tid) or {}
        _pend = _t_pend.pop("pendingBoundaryCompact", None) if not (federated or msg.get("review")) else None
        _boundary_msg = None
        if isinstance(_pend, dict):
            _should, _why = compaction.should_compact_boundary(
                tid, _t_pend,
                context_tokens=int(_pend.get("ctx") or _t_pend.get("lastContextTokens") or 0),
                now_s=time.time(),
                has_queued=False,
                compactable=not compact_blocked(_t_pend),
            )
            if _should:
                _boundary_msg = compact_message(
                    tid, principal="board", now=True, autoCompact=True,
                    compactTrigger="boundary", compactReason=_why,
                    preContextTokens=int(_pend.get("ctx") or _t_pend.get("lastContextTokens") or 0),
                    cacheState=compaction.cache_state(_t_pend.get("lastRunEndedAt"), time.time(), compaction.settings(_t_pend)),
                )
                store.state["messages"].append(_boundary_msg)
    if _boundary_msg is not None:
        return start_compact(tid, _boundary_msg)
    reviewer = store.state["threads"][tid].get("kind") == "review"
    if reviewer and msg.get("review"):
        reviews.place_review(tid)
    if msg.get("review") and not (reviewer and (store.state["threads"][tid].get("cloud")
                                              or store.state["threads"][tid].get("engine") in (engines.PI, engines.ANTIGRAVITY))):
        # an independent review runs in its own fresh agent, in its own thread. (A Pi reviewer runs below, as a Pi
        # thread does: its session and the board's gate; opening() gives it the review prompt)
        if reviewer:
            return reviews.start_review(tid, msg, msg["review"])
        reviews.spawn_review(tid, msg, msg["review"])
        with store.lock:                                 # the thread itself goes on with whatever is queued next
            nxt = next((m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "queued"), None)
            busy = tid in store.procs
        if nxt and not busy:
            start_run(tid, nxt)
        return
    t = store.state["threads"].get(tid) or {}
    why = continuity.over_cap(str(t.get("engine") or ""), str(t.get("reviewOf") or tid))
    if why:
        with store.lock:
            if _closed_to(t, msg):
                return
            msg.update(state="failed", answer=why, answeredAt=store.now())
            t.update(run="idle", status="need", needs=why, updated=store.now())
            from .delivery import question_waits_again
            question_waits_again(t, msg)         # an answer to its cloud task's question that never went
        store.save_and_push()
        return
    if not t.get("cwd"):
        return fail_start(tid, msg, "the thread has no working folder")
    if not local_worktree.prepare(tid, t, msg):
        return
    orch_cloud: tuple[bool, str] | None = None
    if tid == "ORCH":
        with store.lock:                 # what else waits for the orchestrator goes into this run, as one request
            intake.merge_queued(msg)
            orch_snap = dict(t)
        orch_cloud = cloud.orch_place(orch_snap)
    run_id = uuid.uuid4().hex[:8]
    # only a steerable Codex run sets these again below: a thread moved to Claude must not keep Codex's steering, or
    # messages typed during its runs go into a folder nothing reads and are all released at once (4 Dec)
    with store.lock:
        # Placement can change during preflight. Check the same row we snapshot for launch.
        if federation_guard.is_remote(msg) and (store.state["threads"].get(tid) is not t
                                                or federation_guard.waits(tid, msg)):
            return
        t["runner"] = False
        t.pop("steerDir", None)
        t.pop("runnerEngine", None)
        t.pop("cloudStopFile", None)
        if tid == "ORCH" and orch_cloud is not None:
            want_cloud, why_local = orch_cloud
            if want_cloud:
                t["cloud"] = True
                t["cloudProvider"] = engines.engine_of(t)
                t.pop("localWhy", None)
            else:
                t.pop("cloud", None)
                if cloud.orch_where() == "cloud" and why_local:
                    t["localWhy"] = why_local
                else:
                    t.pop("localWhy", None)
        if t.get("cloud"):
            cloud_thread = dict(t)
            msg["launchSkills"] = list(cloud_thread.get("cloudSkills") or [])
        else:
            cloud_thread = None
    prompt = None                                  # what goes on the agent's stdin (Claude's message)
    agent_exe = ""                                 # the agent program a runner starts (checked before it does)
    opus_plans = False                             # this run is an "Opus plans, Sonnet executes" thread's planning run
    env = agent_env(MCP_TOOL_TIMEOUT=str(7 * 24 * 3600 * 1000))
    # Claude's plan falls back to a fresh session if the saved transcript disappeared.
    # Check before composing the message, outside store.lock.
    if (tid == "ORCH" and cloud_thread is None and engines.engine_of(t) == engines.CLAUDE
            and t.get("ccid") and not agents.claude_transcript(t["ccid"])):
        orch.reset_view()
    text = (orch.notes(run_id) if tid == "ORCH" else "") + opening(tid, msg)
    host = board_host()                            # where the drivers put the run's folder and find their runner
    if federated or federation_model.required(t, msg):
        try:
            plan = federation_model.plan_run(RunContext(tid, dict(t), msg, run_id, text, host=host))
        except ValueError as exc:
            return _refuse_federated(t, msg, str(exc))
        args, prompt, agent_exe = plan.args, plan.prompt, plan.exe
    elif cloud_thread is not None:
        try:
            if cloud_thread.get("cloudSkills"):
                preflight = skills_check.cloud_skills_status(cloud_thread)
                if not preflight["ok"]:
                    raise RuntimeError(preflight["reason"])
            plan = engines.get(engines.CLOUD).plan_run(RunContext(tid, cloud_thread, msg, run_id, text, host=host))      # board/engines/cloud.py
        except agy_vm_limit.AgyVmLimitError as e:
            return fail_start_vm_limit(tid, msg, e)
        except RuntimeError as e:
            return fail_start(tid, msg, str(e)[:300])
        args, agent_exe = plan.args, plan.exe
    elif t.get("engine") == engines.PI:
        text += skills_check.link_text(engines.PI, msg["text"], agents.skill_refs(t, msg["text"]))
        try:
            with store.lock:
                pi_thread = dict(t)
            plan = engines.get(engines.PI).plan_run(RunContext(tid, pi_thread, msg, run_id, text, host=host))
            with store.lock:
                if pi_thread.get("pi_sid"):
                    t["pi_sid"] = pi_thread["pi_sid"]
        except RuntimeError as e:
            return fail_start(tid, msg, str(e)[:300])
        args, agent_exe = plan.args, plan.exe
        env.update(plan.env)
    elif t.get("engine") == engines.ANTIGRAVITY:
        text += skills_check.link_text(engines.ANTIGRAVITY, msg["text"], agents.skill_refs(t, msg["text"]))
        try:
            plan = engines.get(engines.ANTIGRAVITY).plan_run(RunContext(tid, t, msg, run_id, text, rules=rules_in_message(tid, t), host=host))
        except RuntimeError as e:
            return fail_start(tid, msg, str(e)[:300])
        args, agent_exe = plan.args, plan.exe
        env.update(plan.env)
    elif t.get("engine") == engines.FIXTURE:
        try:
            with store.lock:
                fx_thread = dict(t)
            plan = engines.get(engines.FIXTURE).plan_run(RunContext(tid, fx_thread, msg, run_id, text, host=host))
            with store.lock:
                if fx_thread.get("fixture_sid"):
                    t["fixture_sid"] = fx_thread["fixture_sid"]
        except RuntimeError as e:
            return fail_start(tid, msg, str(e)[:300])
        args, agent_exe = plan.args, plan.exe
        env.update(plan.env)
    elif t.get("engine") == engines.CODEX:
        plan = engines.get(engines.CODEX).plan_run(RunContext(tid, t, msg, run_id, text, rules=rules_in_message(tid, t), host=host))   # board/engines/codex.py
        args, prompt, agent_exe = plan.args, plan.prompt, plan.exe
        env.update(plan.env)
    else:
        text += skills_check.link_text(engines.CLAUDE, msg["text"], agents.skill_refs(t, msg["text"]))
        plan = engines.get(engines.CLAUDE).plan_run(RunContext(tid, t, msg, run_id, text, host=host))      # board/engines/claude.py
        args, prompt, agent_exe, opus_plans = plan.args, plan.prompt, plan.exe, plan.planned
        env.update(plan.env)
    with store.lock:
        if _closed_to(t, msg) or store.message_finished(msg) or retry_exhausted(msg):
            return
        if cloud_thread is not None and plan.stop_file:
            t["cloudStopFile"] = plan.stop_file
        elif plan.runner_engine:
            t["runner"], t["runnerEngine"], t["steerDir"], t["stopFile"] = True, plan.runner_engine, plan.steer_dir, plan.stop_file
    log_path = config.LOGS / f"{tid}-{run_id}.jsonl"
    try:
        # spawn checks args[0] (python); this checks the agent the runner starts
        engine = plan.runner_engine
        exe = agent_exe or config.CLAUDE
        why = host.refused(exe) if engine else ""
        if why:
            raise RuntimeError(why)
        # Claude Code's limit for one tool call is set far out for every tool of the run. How long a permission card
        # waits is the bridge's own clock (perm_mcp.py, BOARD_CARD_WAIT; agents.mcp_config keeps Claude Code out of it)
        facts = launch_facts(args)
        extra = {"codex_config": plan.codex_config} if engine == engines.CODEX and plan.codex_config else {}
        p = spawn(args, t["cwd"], log_path, env, prompt, **extra)
        started = time.time()
    except (OSError, RuntimeError) as e:
        return fail_start(tid, msg, str(e)[:300])
    pid_started = peers.started(p.pid)        # read process start time outside store.lock
    with store.lock:
        late = msg.get("state") == "stopped" or _closed_to(t, msg) or store.message_finished(msg) or retry_exhausted(msg)
        if not late:
            store.procs[tid] = p
            if federated:
                p.federated_run = True
            refresh_local_running()
            t["run"], t["runId"], t["status"], t["pid"], t["log"] = "running", run_id, "working", p.pid, str(log_path)
            t["pidStarted"] = pid_started        # so a number given to another process later isn't taken for it
            t["bridge"] = "http"                 # its permission bridge asks over HTTP, never through a file (permissions.FILE_BRIDGE_RUNS)
            if not quota.keeps_park(t, msg):
                t.pop("parked", None)            # it runs again: no longer waiting (a woken thread's push turn
                                                 # keeps it: its parked message waits for that push)
            t.pop("stopping", None)
            if not msg.get("review"):
                if str(t.get("needs") or "").startswith(("the run was stopped:", "the run broke off:", "the run went silent")):
                    t["needs"] = ""
                if any(o.get("label") in ("continue", "where did you stop?", holds.RELEASE_LABEL) for o in (t.get("options") or [])):
                    t["options"] = [o for o in (t.get("options") or [])
                                    if o.get("label") not in ("continue", "where did you stop?", holds.RELEASE_LABEL)]
            if opus_plans:
                # Opus plans in this one run at most: a run that never edits (it only asked, or wrote in a way the runner
                # can't see) still leaves the thread's next runs on Sonnet. A run that failed to start never planned
                t["planned"] = True
            grants.run_started(t, msg, run_id)   # the orchestrator's go-ahead for this message is this run's
            for key in ("answer", "answeredAt"):
                msg.pop(key, None)               # a failed or retried try's text is no answer of this run (store's restart check)
            msg.update(state="running", startedAt=store.now(), live="",
                       answerPrincipal="orchestrator" if tid == "ORCH" else "agent:" + usage.engine_of(t))
            if not msg.get("review"):
                t.setdefault("firstStartedAt", started)
            _start_cloud = cloud.provider(t) if t.get("cloud") else ""
            _start_eng = "cloud" if _start_cloud == engines.CLAUDE else (_start_cloud or str(t.get("engine") or engines.CLAUDE))
            _run_account_gen[run_id] = continuity.account_generation(_start_eng)
    if late:
        return _stopped_while_starting(p)
    usage.record_start(tid, run_id, t, msg, started_at=started, **facts)  # the run ledger (board/usage.py)
    store.save_and_push()
    threading.Thread(target=read_run, args=(tid, msg, p.pid, log_path), daemon=True).start()


def usage_limit(log):
    """'Dec 10th, 2026 10:40 AM' when the run's log ends on the account's usage-limit error, else ''."""
    try:
        with open(log, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8000))
            tail = f.read().decode("utf-8", "replace")
    except Exception:
        return ""
    return textrules.usage_limit_at(tail)


def pid_alive(pid: int, started: int | None = None) -> bool:
    """True while process `pid` is still running. When `started` (from peers.started) is given, a PID now held by a
    different process (different start timestamp, e.g. Windows PID reuse) counts as gone."""
    alive = False
    if sys.platform == "win32":                       # (sys.platform, not os.name: mypy then checks each branch on its own OS)
        # ask Windows directly (OpenProcess + exit code), not `tasklist`: on a busy PC tasklist sometimes fails, and one
        # failed check made the board think a working agent had died ("broke off"), then start a second, clashing run
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            alive = ctypes.GetLastError() == 5  # type: ignore[attr-defined]  # access denied: it exists; anything else: it's gone
        else:
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    alive = True                                   # can't tell: never declare a run dead on a failed check
                else:
                    alive = code.value == 259                      # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
    else:
        reaped = False
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:   # our own child that exited: reap it (a zombie still answers kill 0)
                reaped = True
        except ChildProcessError:
            # A previous board's child can remain a zombie when PID 1 does not reap it.
            if sys.platform == "linux":
                try:
                    stat = pathlib.Path(f"/proc/{pid}/stat").read_bytes()
                    if stat.rpartition(b") ")[2].startswith(b"Z "):
                        reaped = True
                except OSError:
                    pass
        if not reaped:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
    if not alive:
        return False
    if started is not None:
        actual = peers.started(int(pid))
        if actual is not None and actual != started:
            return False
    return True


def _pid_alive(pid: int, started: int | None = None) -> bool:
    """Call pid_alive with started when available, staying compatible with 1-arg test stubs."""
    if started is not None:
        try:
            return bool(pid_alive(pid, started=started))
        except TypeError:
            pass
    return bool(pid_alive(pid))


ABANDONED: set[int] = set()     # runs the board closed whose process would not go away: their reading ends anyway


class Line(str):
    """A log line, and the byte offset just past it in its file (end): where reading goes on after it."""
    end: int


def _lines(data: bytes, pos: int):
    """The lines of data read from pos on, each with the offset after it."""
    for raw in data.splitlines(keepends=True):
        pos += len(raw)
        ln = Line(raw.decode("utf-8", "replace"))
        ln.end = pos
        yield ln


def tail(path: str | pathlib.Path, pid: int, start: int = 0, started: int | None = None, *,
         process: subprocess.Popen[Any] | None = None) -> Iterator[Line]:
    """Yield lines from the log while the agent runs, then the rest once it exits (or once the board gave up on it).
    From byte `start` on (a run re-attached after a restart goes on where the board before it stopped). Read as bytes:
    a text file's position can't be counted on, and each line says where it ends (Line.end).
    An owned process handle gives definitive exit status without the PID-only debounce."""
    if process is not None and process.pid != pid:
        raise ValueError("log reader process does not match its PID")
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        alive = process.poll() is None if process is not None else _pid_alive(pid, started)
        if not alive:
            return
        raise
    with f:
        f.seek(start)
        pos, buf, idle = start, b"", 0
        while True:
            if pid in ABANDONED:
                ABANDONED.discard(pid)
                yield from _lines(buf + f.read(), pos)
                return
            chunk = f.readline()
            if chunk:
                buf += chunk
                if buf.endswith(b"\n"):
                    yield from _lines(buf, pos)
                    pos += len(buf)
                    buf = b""
                idle = 0
                continue
            idle += 1
            # A handle names this exact child even if Windows reuses its PID.
            # Reattached processes retain the conservative PID-only checks.
            exited = process is not None and process.poll() is not None
            if exited or (process is None and idle % 10 == 0 and not _pid_alive(pid, started)
                          and (bool(time.sleep(1)) or not _pid_alive(pid, started))):  # type: ignore[func-returns-value]
                yield from _lines(buf + f.read(), pos)
                return
            time.sleep(0.2)


SUMMARY_LINE = re.compile(r"(?m)^\W*DONE:")       # a run's report: the board reads its DONE / LEFT / NEEDS YOU lines


def _steer_replies(tid, pairs, live, msg, in_report=()):
    """Replies the agent wrote to steered messages: each goes under its own row (call with store.lock held). A reply
    that came as the run's report (in_report) points at that run's message: the page shows the report's summary there."""
    for mid, reply in pairs:
        sm = next((m for m in store.state["messages"] if m["id"] == mid), None)
        if sm and sm["thread"] == tid and not sm.get("reply"):   # a log read again after a restart: kept as it was
            sm.update(reply=reply, repliedAt=store.now())
            if msg.get("answerPrincipal"):
                sm["answerPrincipal"] = msg["answerPrincipal"]
            if mid in in_report:
                sm["replyIn"] = msg["id"]
            live.append("· it replied to your message" if sm.get("principal") == "user" else "· it replied to a message")
            msg["live"] = "\n".join(live)[-4000:]


def _steer_nudges(tid, pairs):
    """Remind the agent of steered messages it went past without a reply (call with store.lock held)."""
    t = store.state["threads"][tid]
    for mid, n, text in pairs:
        sm = next((m for m in store.state["messages"] if m["id"] == mid), None)
        # reminder n only once: a log read again after a board restart sends nothing the agent already had
        if sm and not sm.get("reply") and sm.get("reminded", 0) < n and steer.nudge(t, mid, text, n):
            sm["reminded"] = n


# A run that has ended in any way is closed and the next queued message starts (11 Dec: the orchestrator's run went
# silent after a refused card, for 18 minutes, while two messages waited behind it and nothing said why). Every run
# has a watchdog that reads its log's growth:
#   - no output for STALL_QUIET while the agent is not inside a tool call (the model is "thinking" and nothing comes),
#     or for STALL_TOOL while a tool call is open (Codex prints nothing while a command runs; Claude sends heartbeats),
#     and no permission card of the thread is open (a card has its own clock): the run is closed with a visible note;
#   - the agent's last message is in and every message it was given is answered ("board.finished" from the runner),
#     but the process doesn't go away within LINGER: it is ended, and its answer counts as usual;
#   - a process that doesn't end after the board ended it: its reading is given up after GIVE_UP, so the run closes.
STALL_QUIET = float(os.environ.get("BOARD_STALL_QUIET_S") or 15 * 60)
STALL_TOOL = float(os.environ.get("BOARD_STALL_TOOL_S") or 60 * 60)
LINGER = float(os.environ.get("BOARD_LINGER_S") or 120)
GIVE_UP = float(os.environ.get("BOARD_GIVE_UP_S") or 60)
WATCH_EVERY = float(os.environ.get("BOARD_WATCH_EVERY_S") or 15)
# The PC's sleep is nobody's silence (11 Dec: a cloud thread "went silent for 39 min" while the laptop was closed, and
# its cloud session worked on). Nothing runs while the PC sleeps, and on Windows both clocks count the sleep, so the
# watchdog sees it as a step that came back far later than WATCH_EVERY: a step late by more than SLEEP_GAP is taken as
# sleep, and its time is left out of every clock of the run (silence, lingering). A local agent was frozen with the
# PC, not stuck; a cloud runner reads what its session did meanwhile. Nothing of it is shown.
SLEEP_GAP = float(os.environ.get("BOARD_SLEEP_GAP_S") or 60)
# The account's usage limit is nobody's silence either (12 Dec, 00:57Z: six cloud runs were closed after 15 quiet
# minutes while their relay could not read the sessions, "You've hit your weekly limit · resets 11am"). A cloud
# runner tells every failed read ("board.unread", with the helper's own words); when those words are a usage-limit
# notice (continuity.classify), the silence clock waits until the reset it names (limits.until), and starts again from
# there: the runner reads the session again, and a session still silent after that is closed as before. Failed reads
# are never output themselves.
# A cloud run waiting for its launch slot is nobody's silence either, up to a bound (19 Dec: runs waiting up to 53 min
# for a slot of the board's spaced session creations wrote nothing but their first line, were closed after 15 quiet
# minutes and retried, and every retry claimed one more slot). The runner says it waits ("board.waiting", with the
# slot's time, every minute); the silence clock waits until that time plus SLOT_MARGIN and starts again from there, so
# a runner that never starts its session after its slot is closed as before. Its "waiting" lines are no output
# themselves. When the board closes a run that still held a slot, the slot is freed once its process is gone
# (cloud.release_launch), and a silent run's retry waits for the launch queue (limits.retry_run).
SLOT_MARGIN = float(os.environ.get("BOARD_SLOT_MARGIN_S") or 5 * 60)


class RunActivity:
    """What the watchdog needs to know of one run, kept up to date by read_run: the tool calls still open, and when
    the runner said the run is over."""

    def __init__(self):
        self.progress = 0
        self.tools: set[str] = set()
        self.finished_at = 0.0
        self.done = False
        self.unreadable = False       # the runner's latest read of its cloud session failed
        self.limit_until = 0.0        # ... on the account's usage limit: its reset (epoch seconds)
        self.limit_when = ""          # the reset as the notice names it ("11am (Europe/Berlin)")
        self.gate_file = None         # a Codex run with the board's command check: the file that check touches at every call
        self.command_at = 0.0         # ... when its first command started (monotonic); 0 until then
        self.remote_pending = False  # a remote RPC awaits its turn result; some providers omit individual tool events
        self.slot_until = 0.0         # a cloud runner waits for its launch slot until then (epoch seconds); 0: not waiting
        self.slot_why = ""            # ... "queue" (other launches before it) or "rate limit" (the cloud refused for now)
        self.slot_token = ""          # ... its claim in the launch file, freed when the board closes the run
        self.slot_file = ""
        self.slot_ahead = 0           # ... held in the board's launch queue: launches before it

    def see(self, ev, *, replay=False):
        ty = ev.get("type")
        if ty == "board.remote-request":
            self.remote_pending = bool(ev.get("pending"))
            return
        if ty == "board.unread":
            self.unreadable = True
            self._limit(str(ev.get("said") or ""), ev.get("at"))
            return
        if ty == "board.waiting":
            until = ev.get("until")
            self.slot_until = float(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else 0.0
            self.slot_why = str(ev.get("why") or "")[:40]
            self.slot_token = str(ev.get("slot") or "")[:64]
            self.slot_file = str(ev.get("file") or "")[:500]
            ahead = ev.get("queue")
            self.slot_ahead = ahead if type(ahead) is int and 0 <= ahead < 10 ** 6 else 0
            return
        if ty == "board.finished":
            self.finished_at = time.monotonic()
        if ty == "board.alive":
            # A successful read clears a read failure even when it yielded no provider events.
            self.unreadable, self.limit_until, self.limit_when = False, 0.0, ""
            return
        if ev.get("board_note") or ev.get("source") == "board-usage":
            return
        if not (events.shape(ev) or ty in ("user", "stream_event", "turn.completed", "turn.failed")):
            return
        if not replay:
            self.progress += 1
        if self.slot_until:
            self.slot_until, self.slot_token = 0.0, ""   # the runner went on: its slot came and is used
        self.unreadable, self.limit_until, self.limit_when = False, 0.0, ""   # the session was read again
        for e in events.read(ev):                    # the same for every engine's lines (board/engines/events.py)
            if e.kind == "tool_start":
                if e.is_command and self.gate_file and not self.command_at:
                    self.command_at = time.monotonic()
                if e.id:
                    self.tools.add(e.id)
            elif e.kind == "tool_end":
                self.tools.discard(e.id)
            elif e.kind == "turn_end":
                self.tools.clear()                   # a turn that ended has no tool call open
                self.remote_pending = False

    def _limit(self, said, at):
        """The reset of the account's limit when `said` (the relay helper's own answer) is one, counted from `at`,
        the time of the failed read (a log read again after a restart keeps its old resets)."""
        sig = continuity.classify(engines.CLAUDE, said)
        if sig.get("kind") not in ("limit", "quota"):
            return                               # another failure: its silence counts as usual
        at = float(at) if isinstance(at, (int, float)) else time.time()
        when = str(sig.get("when") or "")
        self.limit_when = re.sub(r"(?i)^resets?\s+", "", when)        # "resets in 2h" is shown as "it resets in 2h"
        self.limit_until = (float(calendar.timegm(time.strptime(limits.until(when, at), "%Y-%m-%dT%H:%M:%SZ")))
                            if when else at + continuity.OUT_SECS[sig["kind"]])


def card_open(tid) -> bool:
    """A permission card of the thread waits for an answer: silence is the user's, not a stall (call with the lock)."""
    return any(p.get("thread") == tid and p.get("state") in ("waiting", "deciding") for p in store.state["permissions"])


def _end_process(tid, pid, why):
    """End a run's process the board closed: soft first (the runner's stop file), then its whole tree; if it still
    reports alive after GIVE_UP, its reading is given up so the run closes anyway."""
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        p = store.procs.get(tid)
        stop_file = t.get("stopFile") if t.get("runner") else None
        pid_started = t.get("pidStarted")
    if stop_file:
        try:
            pathlib.Path(stop_file).write_text("stop", encoding="utf-8")
        except OSError:
            pass
    deadline = time.monotonic() + 20
    while stop_file and time.monotonic() < deadline and pid_alive(pid):
        time.sleep(1)
    if pid_started is not None and peers.started(pid) != pid_started:
        return
    if pid_alive(pid):
        kill_tree(p if p is not None and getattr(p, "pid", None) == pid else type("P", (), {"pid": pid})())
    deadline = time.monotonic() + GIVE_UP
    while time.monotonic() < deadline and pid_alive(pid):
        time.sleep(1)
    if pid_alive(pid):
        print(f"{tid}: run process {pid} did not end ({why}); the board closes the run without it", flush=True)
        ABANDONED.add(pid)


def slept_through(last: float, t: float, every: float | None = None) -> tuple[float, float]:
    """(seconds the PC slept since the step at `last`, the new `last`): a step due every `every` seconds that came
    back more than SLEEP_GAP late was asleep for all of its lateness; any other lateness is 0."""
    late = (t - last) - (WATCH_EVERY if every is None else every)
    return (late if late > SLEEP_GAP else 0.0), t


def watch_run(tid, msg, pid, log_path, act, now=time.monotonic, sleep=time.sleep, wall=time.time, *, resume=False):
    """The run's watchdog (see above). Returns what it did: "stalled", "lingered" or "" when the run ended by itself."""
    progress = 0
    since = store.ts(msg.get("providerAt"))
    if not since and not resume:
        since = store.ts(msg.get("startedAt"))
    # An attached run's start time cannot establish when it last produced output.
    quiet_from = now() - (max(0.0, wall() - since) if since > 0 else 0.0)
    last = now()
    while not act.done:
        sleep(WATCH_EVERY)
        if act.done:
            return ""
        slept, last = slept_through(last, now())
        if slept:                                   # the PC slept: that time is nobody's silence
            quiet_from += slept
            if act.finished_at:
                act.finished_at += slept
        with store.lock:
            if msg.get("state") != "running":       # stopped by the user, or already closed: their path ends it
                return ""
            if act.progress != progress:
                progress = act.progress
                if not act.unreadable and not act.slot_until:   # a failed read or a wait for a slot is no output
                    quiet_from = now()
                    store.state["threads"].get(tid, {})["lastOutputAt"] = msg["providerAt"] = store.now()
            if card_open(tid):
                quiet_from = now()
                continue
            if act.limit_until > wall():            # the account's usage limit: waited for, not silence
                quiet_from = now()
                note = "· the account's usage limit stops reading the cloud session" + \
                       (f" (it resets {act.limit_when})" if act.limit_when else "") + \
                       ": the board reads it again after the reset; the run stays open"
                if note not in (msg.get("live") or ""):
                    msg["live"] = ((msg.get("live") or "") + "\n" + note)[-4000:]
                continue
            if act.slot_until and wall() < act.slot_until + SLOT_MARGIN:   # waiting for its launch slot: alive
                quiet_from = now()
                continue
            quiet = now() - quiet_from
            if act.command_at and now() - act.command_at >= GATE_WAIT and not pathlib.Path(act.gate_file).exists():
                # a command started and the board's check never ran: Codex did not load its hook, so nothing looks at
                # the commands of this run (the steerable runner stops such a run itself, codex_runner.py)
                what = "ungated"
                msg["ungated"] = True
                msg["live"] = ((msg.get("live") or "") + "\n· " + UNGATED_NOTE)[-4000:]
            elif act.finished_at and now() - act.finished_at >= LINGER:
                what = "lingered"
            elif quiet >= (STALL_TOOL if act.tools or act.remote_pending else STALL_QUIET * (2 if msg.get("review") else 1)):
                what = "stalled"
                mins = max(1, round(quiet / 60))
                msg["stalled"] = mins
                note = f"· no output for {mins} min" + (" inside a tool call" if act.tools else " waiting for a remote reply" if act.remote_pending else
                                                         f" after its cloud launch slot ({slot_clock(act.slot_until)})" if act.slot_until else "") + \
                       ": the board closed this run so the queue goes on"
                msg["live"] = ((msg.get("live") or "") + "\n" + note)[-4000:]
            else:
                continue
        store.save_and_push()
        _end_process(tid, pid, what)
        free_slot(act, pid)
        return what
    return ""


def slot_clock(at: float) -> str:
    """A launch slot's time as the page shows it: the board PC's local HH:MM."""
    return time.strftime("%H:%M", time.localtime(at))


WAIT_LINES = ("· waiting for a cloud slot:", "· waiting for a cloud launch slot", "· waiting for the cloud task to start")


def slot_note(act: "RunActivity") -> str:
    if act.slot_why == "task start":            # the session is made; the cloud runs its task at that time
        return f"· waiting for the cloud task to start until {slot_clock(act.slot_until)}"
    if act.slot_why == "too many tasks":        # held in the board's launch queue (cloud_runner.py, queue): no end time
        return "· waiting for a cloud slot: the cloud runs too many tasks at once" + (
            f" ({act.slot_ahead} launch{'es' if act.slot_ahead != 1 else ''} ahead)" if act.slot_ahead else "")
    return (f"· waiting for a cloud launch slot until {slot_clock(act.slot_until)}"
            + (" (the cloud's rate limit)" if act.slot_why == "rate limit" else " (other launches go first)"))


def free_slot(act: "RunActivity", pid) -> None:
    """The board closed a run that still held a launch slot: once its process is really gone, the slot is freed so
    nothing queues behind it (call without the lock). A process still alive keeps its slot: it may yet launch."""
    if act.slot_token and not pid_alive(pid):
        cloud.release_launch(act.slot_file, act.slot_token)
        act.slot_token = ""


GATE_WAIT = 20.0          # seconds a started Codex command may go without a sign of life from the board's check
UNGATED_NOTE = "the board's command check did not run for a command of this run, so the board closed the run"


def gate_file_of(tid, log_path) -> str:
    """The file the board's command check touches at every call, for a Codex run started with that check ('' for any
    other run, and for a runner's: codex_runner.py watches its own)."""
    folder = config.DATA / "runs" / f"{tid}-{usage.run_id_of(log_path)}"
    with store.lock:
        runner = bool((store.state["threads"].get(tid) or {}).get("runner"))
    return "" if runner or not (folder / agents.CODEX_EXPECTED).is_file() else str(folder / agents.CODEX_ALIVE)


GATE_RAN_NOT = "command check did not run"

_title_lock = threading.Lock()


def _sync_title(tid, sid, title):
    """Serialize metadata writes outside the board lock. A failed rename never costs a reply."""
    with _title_lock:
        try:
            if not engines.get(engines.CODEX).set_title(sid, title):
                raise RuntimeError("rename refused")
            with store.lock:
                t = store.state["threads"].get(tid)
                if t and t.get("codex_sid") == sid:
                    t["codexTitle"] = [sid, title]
            store.save_and_push()
        except Exception as exc:
            print(f"{tid}: could not name the chat ({type(exc).__name__})", flush=True)


def read_run(tid, msg, pid, log_path, resume=False):
    """Follow a run's log to its end, then close the run. resume: a run re-attached after a restart (or adopted): its
    reading goes on where the board before stopped (resume_point), not from byte 0."""
    watch = steer.ReplyWatch()                           # replies to the messages steered into this run
    act = RunActivity()
    act.gate_file = gate_file_of(tid, log_path) or None
    threading.Thread(target=watch_run, args=(tid, msg, pid, log_path, act), kwargs={"resume": resume}, daemon=True).start()
    try:
        _read_run(tid, msg, pid, log_path, act, watch, resume)
    finally:
        act.done = True
        free_slot(act, pid)                             # stopped or ended while it still waited for its slot


# A restart must not read every running agent's log again from its first byte (13 Dec: each of 8 restarts re-read
# whole logs, one save per old line, and the page went stale). The reader keeps its place: the byte offset after the
# last line it has fully taken in (t["logOffset"], with the run's id in t["logOffsetRun"]) and what it gathered from
# the lines before (state["logCarry"][thread]: the answer so far, the cost, the token counts, the live lines, the
# engine's session ids, open tool calls, steered messages waiting for a reply, refused steps). Both are set together,
# under the lock, only where the reader saves anyway, so every save (and the restart's last one) carries a matching
# pair. The carry is kept beside the threads, not in them: the page never gets it.
CARRY_LIVE = 200        # live lines a reader keeps at most (the page shows their last 4000 characters)
CARRY_CHARS = 8000      # ... and about this many characters of them
CARRY_REFUSED = 50      # refused steps kept for the run's end
CARRY_USES = 50         # tool calls kept with them: what a refusal read after the restart names
CARRY_USE_CHARS = 2000  # a tool call's input kept up to this size


def _seen_of(carry) -> classifier.Seen:
    """What the classifier saw of the run up to the saved place, from its carry."""
    seen = classifier.Seen()
    seen.refused = {str(k): str(v) for k, v in (carry.get("refused") or {}).items()}
    seen.uses = {str(k): (str(v[0]), v[1]) for k, v in (carry.get("uses") or {}).items()
                 if isinstance(v, (list, tuple)) and len(v) == 2}
    return seen


def _small(inp):
    """A tool call's input for the carry: as it is while short; a long one (a whole file written) only by its keys."""
    try:
        return inp if len(json.dumps(inp)) <= CARRY_USE_CHARS else {k: "…" for k in inp} if isinstance(inp, dict) else None
    except (TypeError, ValueError):
        return None


def _seen_copy(seen: classifier.Seen) -> classifier.Seen:
    out = classifier.Seen()
    out.refused, out.uses = dict(seen.refused), dict(seen.uses)
    return out


def _trim_live(live, n=CARRY_LIVE):
    """The last live lines (at most n, about CARRY_CHARS characters), and the last thing the agent said before them
    if none of those is (a probe's partial answer: probes.probe_handback)."""
    keep: list[str] = []
    size = 0
    for x in reversed(live[-n:]):
        if keep and size + len(x) > CARRY_CHARS:
            break
        keep.append(x)
        size += len(x) + 1
    keep.reverse()
    if keep and all(not x or x.startswith("·") for x in keep):
        said = next((x for x in reversed(live) if x and not x.startswith("·")), None)
        if said:
            keep.insert(0, said)
    return keep


def _carry(run_id, off, final, live, cost, errored, told, codex_sid, agy_sid, refused, tokens, act, watch):
    """What the reader has gathered up to byte off, as plain data for the state (its own copies: the reader goes on
    changing its own while the state is written)."""
    return {"run": run_id, "offset": off, "final": final, "live": _trim_live(live), "cost": cost, "errored": errored,
            "told": told, "sessionA": codex_sid, "sessionB": agy_sid, "refused": dict(list(refused.refused.items())[-CARRY_REFUSED:]),
            # the tool calls a refusal after the restart may name (the newest ones: a refusal answers a recent call)
            "uses": {k: [n, _small(i)] for k, (n, i) in list(refused.uses.items())[-CARRY_USES:]},
            "tokens": {"total": tokens.claude, "turns": tokens.turns, "since": dict(tokens.since) if tokens.since is not None else None,
                       "use": {k: v.copy() for k, v in tokens.use.items()}, "useOk": tokens.use_ok,
                       "lastCum": dict(tokens.last_cum), "agentTurns": tokens.agent_turns,
                       "fresh": tokens.fresh, "resumedCodex": tokens.resumed_codex, "codexCum": tokens.codex_cum,
                       "sessionId": tokens.session_id, "modelHint": tokens.model_hint,
                       "serviceTier": tokens.service_tier, "cloudZero": tokens.cloud_zero,
                       "usageEvents": sorted(tokens.usage_events),
                       "priceSources": {model: sorted(sources) for model, sources in tokens.price_sources.items()},
                       "seenBoardUsage": tokens.seen_board_usage, "useSource": tokens.use_source},
            "remotePending": act.remote_pending,
            "tools": sorted(act.tools)[:200], "finished": bool(act.finished_at), "commanded": bool(act.command_at),
            "pending": {k: dict(v) for k, v in watch.pending.items()}, "inReport": sorted(watch.in_report)}


def _keep_place(tid, run_id, carry):
    """Note where the reading of run_id stands (call with the lock). Only for the thread's current run: a second run
    of the same thread never moves the current one's place."""
    t = store.state["threads"].get(tid)
    if not t or str(t.get("runId") or "") != run_id or carry.get("offset") is None:
        return
    t["logOffset"], t["logOffsetRun"] = carry["offset"], run_id
    store.state.setdefault("logCarry", {})[tid] = carry


def drop_place(tid):
    """The run ended (call with the lock): its place in its log is of no use any more."""
    t = store.state["threads"].get(tid) or {}
    t.pop("logOffset", None)
    t.pop("logOffsetRun", None)
    if isinstance(store.state.get("logCarry"), dict):
        store.state["logCarry"].pop(tid, None)


def resume_point(tid, run_id, log_path):
    """Where a re-attached run's reading goes on: (offset, what its reader had gathered up to there); (0, None) when
    nothing of this run is saved, or what is saved doesn't fit its log (another run's, a log that got shorter, an
    offset that is not at a line's end)."""
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        off = t.get("logOffset")
        carry = (store.state.get("logCarry") or {}).get(tid)
        if (t.get("logOffsetRun") != run_id or type(off) is not int or off <= 0 or not isinstance(carry, dict)
                or carry.get("run") != run_id or carry.get("offset") != off):
            return 0, None
        carry = json.loads(json.dumps(carry))
    try:
        with open(log_path, "rb") as f:
            f.seek(off - 1)
            if f.read(1) != b"\n":
                return 0, None
    except OSError:
        return 0, None
    return off, carry


def _restore(carry, tokens, act, watch):
    """Put a saved carry back into the reader's helpers. Raises on anything malformed (the caller then reads the log
    from its start)."""
    tk = carry["tokens"]
    if "use" not in tk:
        raise ValueError("pre-token-share carry requires replay")
    if tokens.engine() == engines.CODEX and "priceSources" not in tk:
        raise ValueError("Codex carry requires pricing provenance")
    tokens.use = {str(k): dict(v) for k, v in tk["use"].items()}
    tokens.use_ok = tk["useOk"]
    tokens.claude = None if tk.get("total") is None else int(tk["total"])
    tokens.turns, tokens.agent_turns = int(tk.get("turns") or 0), int(tk.get("agentTurns") or 0)
    tokens.since = None if tk.get("since") is None else {str(k): float(v) for k, v in tk["since"].items()}
    tokens.last_cum = {str(k): float(v) for k, v in (tk.get("lastCum") or {}).items()}
    if "fresh" in tk:
        tokens.fresh = bool(tk["fresh"])
    if "resumedCodex" in tk:
        tokens.resumed_codex = bool(tk["resumedCodex"])
    tokens.codex_cum = bool(tk.get("codexCum"))
    tokens.session_id = str(tk.get("sessionId") or "")
    tokens.model_hint = str(tk.get("modelHint") or "")
    tokens.service_tier = str(tk.get("serviceTier") or "")
    tokens.cloud_zero = bool(tk.get("cloudZero"))
    tokens.usage_events = set(tk.get("usageEvents") or [])
    tokens.price_sources = {str(k): set(v) for k, v in (tk.get("priceSources") or {}).items()}
    tokens.seen_board_usage = bool(tk.get("seenBoardUsage"))
    tokens.use_source = str(tk.get("useSource") or "")
    act.tools = {str(x) for x in carry.get("tools") or []}
    act.remote_pending = bool(carry.get("remotePending"))
    if carry.get("finished"):
        act.finished_at = time.monotonic()        # the runner said it was over: its linger counts from now
    if carry.get("commanded"):
        act.command_at = time.monotonic()         # (as a log read again would have set it)
    watch.pending = {str(k): dict(v) for k, v in (carry.get("pending") or {}).items()}
    watch.in_report = {str(x) for x in carry.get("inReport") or []}


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


SANDBOX_HELP = ("Codex cannot start commands because the Windows app runtime provisioning service is unavailable. "
                "Restart or repair the local Codex app and its sandbox service, then continue, or switch to cloud after pushing your changes.")


SANDBOX_PHRASES = (
    "app runtime provisioning service is unavailable",
    "registered core launch requires an installed app",
)


def sandbox_failure(ev):
    kind = ev.get("type")
    error = ev.get("error")
    if kind in ("item.completed", "item/completed"):
        item = ev.get("item") or {}
        if item.get("type") not in ("command_execution", "commandExecution") or item.get("status") != "failed":
            return False
        error = item.get("aggregated_output") or item.get("aggregatedOutput")
    elif kind not in ("error", "turn.failed", "turn.completed"):
        return False
    text = str(error or ev.get("message")).lower()
    return any(phrase in text for phrase in SANDBOX_PHRASES)


# Event types (from the runners' streams) that say the agent compacted its conversation on its own. After one,
# ORCH no longer holds the full board view it was given earlier: its next message must carry all of it again.
COMPACTED_EVENTS = ("context_compacted", "thread.compacted", "auto_compaction_end")


def _read_run(
    tid: str,
    msg: dict[str, Any],
    pid: int,
    log_path: str | pathlib.Path,
    act: RunActivity,
    watch: steer.ReplyWatch,
    resume: bool = False,
) -> None:
    final, live, cost = None, [], None
    errored = False                                # the run itself ended in an error (Claude's is_error result)
    activity_recorded = False
    call_id = call_kind = ""
    helper_calls: dict[str, dict[str, Any]] = {}
    run_id, told = usage.run_id_of(log_path), False
    refused = classifier.Seen()                     # steps Claude's own safety check refused (board/classifier.py)
    codex_sid = ""                                  # Codex's session: its file says the model and effort it ran with
    cloud_run = bool(store.state["threads"][tid].get("cloud"))
    with store.lock:
        _t_start = store.state["threads"].get(tid) or {}
        _start_cloud = cloud.provider(_t_start) if _t_start.get("cloud") else ""
        _start_eng = "cloud" if _start_cloud == engines.CLAUDE else (_start_cloud or str(_t_start.get("engine") or engines.CLAUDE))
        is_fresh = (not bool(_t_start.get("ccid")) and not bool(_t_start.get("cloudSession"))) or _t_start.get("kind") == "review" or bool(msg.get("review"))
        resumed_codex = bool(engines.engine_of(_t_start) == engines.CODEX and (_t_start.get("codex_sid") or (_t_start.get("cloud") and _t_start.get("cloudSession"))))
        init_session = str(_t_start.get("cloudSession") or _t_start.get("codex_sid") or "")
        run_account_gen = _run_account_gen.pop(run_id, None)
        if run_account_gen is None and not resume:
            run_account_gen = continuity.account_generation(_start_eng)
        _t_cwd = str(_t_start.get("cwd") or "")
        _taint_seed = taint.prepare_run_taint(_t_start, resume=resume, review=bool(msg.get("review")))
        run_started_at = str(msg.get("startedAt") or ("" if resume else store.now()))
    token_where, token_at = "cloud" if cloud_run else "local", store.ts(run_started_at)
    tokens = usage.TokenCount(fresh=is_fresh, resumed_codex=resumed_codex, session_id=init_session,
                              engine=_start_eng, where=token_where, at=token_at)
    local_codex = not cloud_run and engines.engine_of(store.state["threads"][tid]) == engines.CODEX
    sandbox_down = False
    cloud_driver = engines.get(engines.CLOUD)
    agy_sid = ""                                    # agy's conversation: its transcript says the model it ran on
    expected = skills_check.claude_plugins(str(msg.get("text") or "")) if engines.engine_of(store.state["threads"][tid]) == engines.CLAUDE else []
    turn = skills_check.TurnOne()
    push_tracker = ownbranches.PushTracker(tid)
    taint_tracker = taint.Tracker(cwd=_t_cwd, seed=_taint_seed)
    start, carry = resume_point(tid, run_id, log_path) if resume else (0, None)
    if carry is not None:
        try:
            _restore(carry, tokens, act, watch)
            if expected:
                receipt = carry["skills"]
                turn.called, turn.ids = set(receipt["called"]), set(receipt["ids"])
                turn.failed, turn.ended = receipt["failed"], receipt["ended"]
            final, live, cost = carry.get("final"), [str(x) for x in carry.get("live") or []], carry.get("cost")
            errored, told = bool(carry.get("errored")), bool(carry.get("told"))
            codex_sid, agy_sid = str(carry.get("sessionA") or ""), str(carry.get("sessionB") or "")
            refused = _seen_of(carry)
            call_id = str(carry.get("helperCallId") or "")
            call_kind = str(carry.get("helperCallKind") or "")
            if isinstance(carry.get("helperCalls"), dict):
                helper_calls = {str(k): dict(v) for k, v in carry["helperCalls"].items() if isinstance(v, dict)}
            if isinstance(carry.get("taint"), dict):
                taint_tracker.ingest_record(carry["taint"])
        except (KeyError, TypeError, ValueError, AttributeError):
            start, carry, tokens, act.tools, watch.pending, watch.in_report = (
                0, None, usage.TokenCount(fresh=is_fresh, resumed_codex=resumed_codex, session_id=init_session,
                                          engine=_start_eng, where=token_where, at=token_at), set(), {}, set())
    # re-attached with no place saved (a board before this one kept none, or it doesn't fit): the part of the log that
    # is there now is read once to know what the run said ("quiet"), without saves, ledger lines, reminders or
    # decisions for each old line. Steered messages' replies are still put in (once each: they are kept as they were)
    upto = _size(log_path) if resume and carry is None else 0
    off: int | None = start
    behind, held = False, None          # behind: the last line was read quietly; held: its last refused steps

    def keep_place():
        if off is not None:
            snapshot = _carry(run_id, off, final, live, cost, errored, told, codex_sid, agy_sid, refused,
                              tokens, act, watch)
            if call_id:
                snapshot.update(helperCallId=call_id, helperCallKind=call_kind)
            if helper_calls:
                snapshot["helperCalls"] = {k: dict(v) for k, v in list(helper_calls.items())[-32:]}
            if expected:
                snapshot["skills"] = {"called": sorted(turn.called), "ids": sorted(turn.ids),
                                      "failed": turn.failed, "ended": turn.ended}
            if taint_tracker.tainted:
                snapshot["taint"] = taint_tracker.record()
            _keep_place(tid, run_id, snapshot)

    def caught_up():
        """The old part is read: the live text, the place, and the refused steps of its last result, once."""
        nonlocal behind, held
        behind = False
        with store.lock:
            msg["live"] = "\n".join(live)[-4000:]
            keep_place()
        if held:
            classifier.record(tid, run_id, *held)
            held = None
        store.save_soon(tid)

    with store.lock:
        _t_cur = store.state["threads"].get(tid) or {}
        pid_started = _t_cur.get("pidStarted") if _t_cur.get("pid") == pid else None
    if pid_started is not None:
        try:
            _stream = tail(log_path, pid, start, started=pid_started)
        except TypeError:
            _stream = tail(log_path, pid, start) if start else tail(log_path, pid)
    else:
        _stream = tail(log_path, pid, start) if start else tail(log_path, pid)
    for line in _stream:
        end = getattr(line, "end", None)
        quiet = end is not None and end <= upto
        if behind and not quiet:
            caught_up()
        behind = quiet
        off = end if end is not None and off is not None else None     # a line without its offset: no place kept
        if len(live) > 2 * CARRY_LIVE:
            live[:] = _trim_live(live)
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            if (ev.get("type") == "system" and ev.get("subtype") == "compact_boundary") or ev.get("type") in COMPACTED_EVENTS:
                if tid == "ORCH":
                    orch.reset_view()
                if not quiet:
                    _pre_ac = max(int(((ev.get("compact_metadata") or {}).get("pre_tokens")) or 0), tokens.context_tokens())
                    with store.lock:
                        _t_ac = store.state["threads"].get(tid) or {}
                        _t_ac["lastCompactedAt"] = time.time()
                        _cfg_ac = compaction.settings(_t_ac)
                    usage.record_compaction(
                        tid, run_id, engine=_start_eng, model=tokens.model_hint,
                        trigger="engine_auto", mode=_cfg_ac.mode, ok=True, cache_state="warm",
                        pre_context_tokens=_pre_ac,
                        overhead_tokens=_engine_auto_overhead(ev),
                        reason=str(ev.get("subtype") or ev.get("type") or "engine_auto"),
                        experiment_arm=_cfg_ac.experiment_arm,
                    )
            if local_codex and sandbox_failure(ev):
                sandbox_down = True
            if expected:
                turn.see(ev)
            act.see(ev, replay=quiet)
            tokens.see(ev)                               # the tokens it used, for the run ledger
            if not quiet:
                quota.see(_start_eng, ev)                # the account's usage windows, when the line names them (Yellow/Red)
            classifier.see(ev, refused)
            if not told and ev.get("type") == "system" and ev.get("subtype") == "init":
                if not quiet:
                    usage.seen(run_id, ev)               # the model Claude runs on, for the run ledger
                told = True
        for command in (() if quiet else ownbranches.commands_in_event(ev)):
            ownbranches.record(tid, command)             # the branches this thread makes are its own to clean up
        push_tracker.see(ev, record=not quiet)           # record confirmed successful pushes separately from branch creation
        if taint_tracker.see(ev):
            with store.lock:
                _t_live = store.state["threads"].get(tid)
                if _t_live is not None:
                    _live_sess = "" if msg.get("review") else taint.session_key(_t_live)
                    _t_live["runTaint"] = taint_tracker.record(session=_live_sess)
        if cloud_run and not quiet:
            # a cloud session has no command check in front of it: each shell command it starts is read by the board's
            # check as the relay brings it, and what the policy keeps back is recorded (board/engines/cloud.py)
            for e in events.read(ev):
                if e.kind == "tool_start" and e.is_command and e.command:
                    cloud_driver.check_step(tid, store.state["threads"][tid], msg, e.command)
        parts = [e for e in events.read(ev) if e.kind in ("say", "work", "think")]     # what the agent said and did
        if parts:
            if not quiet and not activity_recorded:
                usage.record_first_activity(run_id)
                activity_recorded = True
            replies: list[tuple[str, str]] = []
            nudges: list[tuple[str, int, str]] = []
            for e in parts:
                if e.kind == "say":
                    live.append(e.text)
                    if e.data["final"]:
                        if final and e.text and SUMMARY_LINE.search(final) and not SUMMARY_LINE.search(e.text):
                            final = e.text + "\n\n" + final
                        else:
                            final = e.text                   # Codex/Pi/Antigravity: the last message is the answer
                        watch.spoke()
                    if e.data["main"]:
                        replies += watch.text(e.text)
                elif e.kind == "work":
                    if e.text:
                        live.append(e.text)
                    nudges += watch.tool() if e.data["main"] else []
                elif not live or live[-1] != "· thinking…":
                    live.append("· thinking…")
            if quiet:
                if replies:
                    with store.lock:
                        _steer_replies(tid, replies, live, msg, watch.in_report)
                continue
            with store.lock:
                msg["live"] = "\n".join(live)[-4000:]
                _steer_replies(tid, replies, live, msg, watch.in_report)
                _steer_nudges(tid, nudges)
                keep_place()
            if replies or nudges:
                store.save_and_push()
            else:
                store.save_soon(tid)   # live text alone: one save a second
        elif ev.get("type") == "user" and ev.get("isReplay"):  # Claude took a message into the conversation
            c = (ev.get("message") or {}).get("content")
            watch.took_in(c if isinstance(c, str) else " ".join(
                x.get("text", "") for x in (c or []) if isinstance(x, dict) and x.get("type") == "text"))
        elif ev.get("type") == "board.steered":             # a message sent while it worked went into the running turn
            with store.lock:
                sm = next((m for m in store.state["messages"] if m["id"] == ev.get("id")), None)
                fresh = not quiet or (sm or {}).get("state") == "steering"   # an old line: what came after it stands
                if sm:
                    if ev.get("ok"):
                        if fresh:
                            sm.update(state="steered", steeredAt=sm.get("steeredAt") or store.now())
                        # Claude says when it read the message (its replayed user line); Antigravity runs it as the
                        # next turn after turn.completed; Codex and Pi take it at their next model call.
                        reng = store.state["threads"][tid].get("runnerEngine")
                        delayed_delivery = reng in (engines.CLAUDE, engines.ANTIGRAVITY)
                        if not sm.get("reply"):
                            watch.steered(sm["id"], sm["text"], delivered=not delayed_delivery,
                                          grace=0 if delayed_delivery else steer.GRACE, ref=sm.get("ref", ""))
                        live.append("· you steered it: " + " ".join(sm["text"].split())[:100])
                        msg["live"] = "\n".join(live)[-4000:]
                    elif fresh:
                        sm["state"] = "queued"                    # too late to steer: it runs next, as a normal message
                if not quiet:
                    keep_place()
            if not quiet:
                store.save_and_push()
        elif ev.get("type") == "board.engine":            # the engine's own report of its model and effort (Pi)
            if not quiet:
                usage.seen(run_id, ev)
        elif ev.get("type") == "board.usage" and ev.get("kind") and (isinstance(ev.get("modelUsage"), dict) or isinstance(ev.get("usage"), dict)):
            if not quiet:
                helper = usage.TokenCount(fresh=True)
                if isinstance(ev.get("modelUsage"), dict):
                    helper.see({"type": "result", "modelUsage": ev["modelUsage"]})
                    ev_model = next(iter(ev["modelUsage"]), "")
                else:
                    ev_model = str(ev.get("model") or "")
                    helper.see({"type": "result", "model": ev_model, "usage": ev["usage"]})
                ev_cid = str(ev.get("callId") or (call_id if call_kind == ev["kind"] else ""))
                meta = helper_calls.pop(ev_cid, {}) if ev_cid else {}
                helper_engine = str(ev.get("engine") or meta.get("engine") or usage.engine_of(store.state["threads"].get(tid) or {}))
                usage.record_call_use(str(ev["kind"]), {"engine": helper_engine, "model": ev_model or str(meta.get("model") or "")},
                                      helper, tid, ev_cid)
                if ev_cid and ev_cid == call_id:
                    call_id = call_kind = ""
                elif not ev.get("callId") and call_kind == ev["kind"]:
                    call_id = call_kind = ""
                with store.lock:
                    keep_place()
        elif ev.get("type") == "board.call_end" and ev.get("kind"):
            if not quiet:
                ev_cid = str(ev.get("callId") or (call_id if call_kind == ev["kind"] else ""))
                meta = helper_calls.pop(ev_cid, {}) if ev_cid else {}
                helper_engine = str(ev.get("engine") or meta.get("engine") or usage.engine_of(store.state["threads"].get(tid) or {}))
                usage.record_call_end(ev_cid, str(ev["kind"]), {"engine": helper_engine},
                                      outcome=str(ev.get("outcome") or "error"), reason=str(ev.get("reason") or ""), thread=tid)
                if ev_cid and ev_cid == call_id:
                    call_id = call_kind = ""
                with store.lock:
                    keep_place()
        elif ev.get("type") == "board.call" and isinstance(ev.get("facts"), dict):   # a runner's own short engine call
            if not quiet:
                call_kind = str(ev.get("kind") or "call")
                call_id = usage.record_call(call_kind, ev["facts"], thread=tid, call_id=ev.get("callId"))
                helper_calls[call_id] = {"kind": call_kind, "engine": str(ev["facts"].get("engine") or ""),
                                         "model": str(ev["facts"].get("model") or "")}
                if len(helper_calls) > 64:
                    for old_k in list(helper_calls)[:-32]:
                        helper_calls.pop(old_k, None)
                with store.lock:
                    keep_place()
        elif ev.get("type") == "board.model":             # steer_runner.py: Opus planned, the run goes on on Sonnet
            if not quiet:
                usage.seen(run_id, ev)
            with store.lock:
                store.state["threads"][tid]["planned"] = True    # its next runs start on Sonnet (agents.claude_model)
                live.append(f"· planned; goes on on {ev.get('model')}")
                if not quiet:
                    msg["live"] = "\n".join(live)[-4000:]
                    keep_place()
            if not quiet:
                store.save_and_push()
        elif ev.get("type") == "board.retry" and not quiet and _start_eng == "cloud":
            attempt, deadline = ev.get("attempt"), ev.get("until")
            if type(attempt) is int and 0 < attempt <= 100 and isinstance(deadline, (float, int)) and 0 < deadline < 1e10:
                with store.lock:
                    failure = str(ev.get("failure") or "relay")[:40]
                    r = retries.record(store.state["threads"][tid], "relay", failure, attempt, limits._stamp(deadline))
                    r["relay"] = {"failure": failure, "attempt": attempt}
                    keep_place()
                store.save_and_push()
        elif ev.get("type") == "board.waiting":            # cloud_runner.py: no session yet, its launch slot is ahead
            note = slot_note(act) if act.slot_until else ""
            if note and (not live or live[-1] != note):
                # each kind of wait replaces only its own line: the queue's, the launch slot's, the task start's
                wait_kind = next((k for k in WAIT_LINES if note.startswith(k)), note)
                if live and live[-1].startswith(wait_kind):
                    live[-1] = note                      # the same wait moved (another rate limit): said once, as it is now
                else:
                    live.append(note)
                if not quiet:
                    with store.lock:
                        msg["live"] = "\n".join(live)[-4000:]
                        keep_place()
                    store.save_soon(tid)
        elif ev.get("type") == "board.refusal" and not quiet:   # cloud_runner.py: what held the account's cloud tasks
            from . import cloudcensus
            cloudcensus.record(tid, ev)
        elif ev.get("type") == "board.cloud-stopped":
            with store.lock:
                msg["remoteCancelConfirmed"] = ev.get("remote_cancel_confirmed") is True
                if not quiet:
                    msg["live"] = "\n".join(live)[-4000:]
                    keep_place()
            if not quiet:
                store.save_and_push()
        elif ev.get("type") == "board.cloud":             # cloud_runner.py: the thread's cloud session
            if not quiet:
                usage.seen(run_id, ev)
            with store.lock:
                t = store.state["threads"][tid]
                url = ev.get("url")
                t["cloudUrl"] = url if isinstance(url, str) and url.startswith("https://") else ""
                t["cloudSid"], t["cloudTrigger"] = ev.get("session"), ev.get("trigger")
                t["cloudModel"] = ev.get("model")
                t["cloudEffort"] = ev.get("effort")
                t["cloudSessionSkills"] = msg.get("launchSkills", [])
                t["cloudProvider"] = ev.get("provider") or engines.CLAUDE
                if "tool_events" in ev:
                    t["cloudToolEvents"] = bool(ev["tool_events"])
                t["cloudSessionEnv"] = ev.get("env") or (cloud.ENV_ID if cloud.provider(t) == engines.CLAUDE else "")
                if not quiet:
                    keep_place()
            if not quiet:
                store.save_and_push()
        elif ev.get("type") == "board.session" and ev.get("engine") in (engines.ANTIGRAVITY, engines.FIXTURE):
            if not quiet:
                usage.seen(run_id, ev)
            ev_eng = str(ev.get("engine") or "")
            if ev_eng == engines.ANTIGRAVITY:
                agy_sid = str(ev.get("id") or "")
            sid_field = engines.caps_of(ev_eng).sid_field
            with store.lock:
                th = store.state["threads"][tid]
                if ev.get("id") and sid_field and not msg.get("review") and th.get("engine") == ev_eng and not th.get(sid_field):
                    th[sid_field] = str(ev["id"])[:80]
                if not quiet:
                    keep_place()
            if not quiet:
                store.save_and_push()
        elif ev.get("type") == "thread.started":            # Codex: remember its session for the next message
            codex_sid = str(ev.get("thread_id") or "")
            with store.lock:
                if ev.get("thread_id") and not msg.get("review") and not store.state["threads"][tid].get("codex_sid"):
                    store.state["threads"][tid]["codex_sid"] = ev["thread_id"]
        elif ev.get("type") == "turn.failed" and GATE_RAN_NOT in str(ev.get("error")):
            msg["ungated"] = True                           # codex_runner.py stopped it: said as that, never continued by itself
        else:
            if ev.get("type") == "turn.completed":
                with store.lock:
                    is_agy = store.state["threads"][tid].get("runnerEngine") == engines.ANTIGRAVITY
                if is_agy:
                    watch.deliver_next()
            for e in events.read(ev):
                if e.kind == "turn_usage" and isinstance(e.data["cost"], (int, float)):
                    cost = e.data["cost"]                   # Pi (steer_runner.py): what the run's messages cost
                elif e.kind == "turn_end":
                    d = e.data
                    new = d["final"]
                    if d["subtype"] != "cloud_input_required" and final and new and SUMMARY_LINE.search(final) and not SUMMARY_LINE.search(new):
                        # a turn of its own only to reply to a steered message: the report before it stays the answer
                        final = new + "\n\n" + final
                    else:
                        final = new
                    with store.lock:
                        _steer_replies(tid, watch.text(new), live, msg, watch.in_report)
                    cost = d["cost"]
                    with store.lock:
                        # review runs too: their conversation is saved, so the orchestrator can ask the reviewer more
                        if d["session"] and not store.state["threads"][tid].get("ccid"):
                            store.state["threads"][tid]["ccid"] = d["session"]   # remember the new conversation
                        if any("No conversation found" in str(x) for x in d["errors"]):
                            # the conversation it resumes was never saved: the next run starts a fresh one (11 Dec: T126 and
                            # T127, review threads, failed on every message after their first)
                            store.state["threads"][tid].pop("ccid", None)
                    errored = d["is_error"]
                    with store.lock:
                        # a cloud reply cut in its session's log whose rest could not be read: kept on the message (on
                        # the message, not the reader, so a restart's re-read keeps it too); the last turn's counts
                        if d.get("incomplete"):
                            msg["incomplete"] = d["incomplete"]
                        else:
                            msg.pop("incomplete", None)
                    if d["is_error"] and not final:
                        final = "the run ended with an error: " + str(d["subtype"])
                    if quiet:                               # an old result: its refusals are noted once, caught up
                        held = (_seen_copy(refused), d["denials"])
                    else:
                        classifier.record(tid, run_id, refused, d["denials"])    # (none: the last run's notes go)
                        with store.lock:
                            keep_place()                    # (no save of its own: the next one, or the restart's, carries it)
    if behind:
        caught_up()                         # the run ended while no board read it: all of its log was the old part
    # reviews that already passed for the thread's changes as they are: not offered again below (measured before the
    # lock: it runs git and gh, and only for a thread with a passed review)
    passed_now = set() if msg.get("review") else reviewgate.still_passed(tid, store.state["threads"].get(tid) or {})
    with store.lock:
        t_snap = dict(store.state["threads"].get(tid) or {})
        msg_snap = dict(msg)
        is_cloud_thread = bool(t_snap.get("cloud"))
        src_cloud_snap = cloud.provider(t_snap) if is_cloud_thread else ""
        src_eng_snap = "cloud" if src_cloud_snap == engines.CLAUDE else (src_cloud_snap or str(t_snap.get("engine") or engines.CLAUDE))
    from . import cloudturns, delivery
    # A pause is a delivered request, not an engine failure. Only trust the owning relay's
    # durable receipt, never a phrase or a subtype copied into the stream.
    receipt = cloudturns.collected_receipt(tid, str(msg_snap.get("id") or "")) if errored and src_cloud_snap == engines.CODEX else None
    paused = bool(receipt and receipt.get("run") == run_id and receipt.get("status") == "paused"
                  and msg_snap.get("state") != "stopped" and not msg_snap.get("stalled"))
    need_cloud_probe = False
    if is_cloud_thread and not paused and msg.get("state") != "stopped" and not msg.get("stalled"):
        clean_answer = (
            bool(final and textrules.split_closing(final).strip())
            and not errored
            and not (final or "").startswith("the run ended with an error:")
            and not msg.get("ungated")
            and not msg.get("limit")
            and not msg.get("account")
            and not limits.notice(final)
            and not continuity.classify_trailing(src_eng_snap, final)
            and not (expected and not all(turn.verified(name) for name in expected))
        )
        need_cloud_probe = not clean_answer
        if not need_cloud_probe and (quota.leave_why(tid, t_snap, src_cloud_snap) or t_snap.get("redHandover")):
            need_cloud_probe = True          # a Red or reserved cloud thread hands over at this turn boundary (quota.red_handover)
    if is_cloud_thread and not paused and msg.get("review") and final:
        final = reviews.restore_cloud_review(final)
    review_error = bool(msg.get("review") and (errored or (
        re.search(r"(?i)running-environment limit|\[WinError 5\] Access is denied|hit your usage limit", final or "")
        and not reviews.verdict_block(final or ""))))
    if is_cloud_thread and not paused and msg.get("review") and (review_error or msg.get("stalled")):
        need_cloud_probe = True
    # Probe subscription cloud availability and cloud guard/request files outside store.lock.
    cloud_ready: frozenset[str] | None = cloud.available_providers() if need_cloud_probe else None
    # The end of a Red hand-over push turn: origin must hold its commit before the thread may leave the session
    # (git fetch, outside store.lock: quota.verify_wip)
    red_pending = t_snap.get("redHandover") if is_cloud_thread else None
    wip_proof = quota.verify_wip(tid, t_snap, final or "") if isinstance(red_pending, dict) and red_pending.get("msg") == msg.get("id") \
        else None
    overflow_repo = cloudoverflow.repo_of(t_snap) if need_cloud_probe else ""      # (git: outside the lock)
    overflow_local = need_cloud_probe and errored and cloudoverflow.local_ready(but=tid)   # (CLI, auth, memory: outside the lock)
    if errored and cloud_run and not paused:
        cloudoverflow.retire_failed_launch(tid, t_snap, final)     # an overflowed Codex launch that never reached Codex
    cloud_wait = cloudturns.reason(tid, t_snap) if cloud_run else ""
    unresolved_codex = bool(cloud_wait)
    rejected_record = delivery.rejected(tid, t_snap, msg_snap) if unresolved_codex else None
    with store.lock:
        t = store.state["threads"][tid]
        # the thread's current run is the one the board holds (or, held by none, the one the state names). A second
        # run of the same thread that ends (13 Dec: started twice by a race) must not take the current run's process
        # out of procs nor mark the thread idle: the thread would look free while its run goes on, and the next
        # message would start yet another run beside it
        current = is_current(tid, pid, run_id)
        unresolved = bool(current and unresolved_codex)
        paused = paused and not unresolved
        skip_recovery = unresolved or paused
        if unresolved:
            # A dead watcher can leave a plausible partial answer. It is not a terminal remote result.
            errored = True
            final = "the run ended with an error: " + cloud_wait + ("\n\nPartial output:\n" + final if final else "")

        # A stopped/failed snapshot may already be saving before its committed-ID
        # index is published. Preserve its identity before changing completion fields.
        store.preserve_finished(msg)
        if taint_tracker.tainted:
            sess_key = "" if msg.get("review") else taint.session_key(t)
            taint_rec = taint_tracker.record(session=sess_key)
            msg["taint"] = taint_rec
            t["lastRunTaint"] = {
                "run": msg.get("id"),
                "sources": list(taint_tracker.sources),
                **({"session": sess_key} if sess_key else {}),
            }
            if current and sess_key:
                t["sessionTaint"] = taint_rec
        else:
            msg["taintChecked"] = True
            if current and not msg.get("review"):
                cur_sess = taint.session_key(t)
                prev_sess = t.get("sessionTaint")
                if isinstance(prev_sess, dict) and (not cur_sess or prev_sess.get("session") != cur_sess):
                    t.pop("sessionTaint", None)
        if expected:
            msg["skillReceipts"] = {name: turn.verified(name) for name in expected}
        if current:
            t.pop("runTaint", None)
            store.procs.pop(tid, None)
            refresh_local_running()
        for o in (store.state["messages"] if current else ()):   # handed to the runner but never confirmed: it runs next
            if o["thread"] == tid and o["state"] == "steering":
                if store.steer_taken(t, o["id"]):      # the runner took the file: the agent has it, so it is never sent again
                    o.update(state="steered", steeredAt=o.get("steeredAt") or store.now(), noReply=True)
                else:
                    # its order id stands in the run's report: the agent read it. Otherwise it runs next, as usual
                    o["state"] = "answered" if orders.quoted(final, o.get("ref")) else "queued"
        # a stop that landed after the reviewer's whole verdict was read (the run's end not yet saved) does not undo
        # it: the findings are saved and handed back once, as if the stop had come just after (it overwrote them before)
        kept = not skip_recovery and reviews.verdict_before_stop(msg, final, errored)
        at_limit = "" if skip_recovery or msg.get("state") == "stopped" or msg.get("stalled") else limits.notice(final)
        # the end of the run may be its account's (a limit, a spent quota, a sign-in): read per engine
        src_cloud = cloud.provider(t) if t.get("cloud") else ""
        eng = "cloud" if src_cloud == engines.CLAUDE else (src_cloud or str(t.get("engine") or engines.CLAUDE))
        # only a run that ended in an error: Claude's is_error result, or the runners' own "the run ended with an
        # error: …" (Pi, Antigravity). An ordinary answer that mentions a login or a quota is an answer; however,
        # Antigravity ACP appends its trailing quota banner to a normal stream and closes with is_error=False.
        errored = errored or (final or "").startswith("the run ended with an error:")
        account = {} if skip_recovery or msg.get("state") == "stopped" or msg.get("stalled") else (
            continuity.classify(eng, final) if errored or review_error else continuity.classify_trailing(eng, final)
        )
        if not account and errored and not skip_recovery and msg.get("state") != "stopped" and not msg.get("stalled"):
            # its conversation or remote session is gone: resting and resuming it fails the same way (19 Dec: 15 rests
            # on "Session not found: ab3ac6ad-…"); the next engine of the user's order starts it fresh with a hand-over
            lost = continuity.session_lost(final)
            account = {"engine": eng, **lost} if lost else {}
        if not account and errored and not skip_recovery and cloudoverflow.busy_refusal(t, final):
            # Claude's cloud is full: no failure of the engine (never counted toward its failures in a row, never marks
            # the account out); the other cloud takes it over (cloudoverflow.after_run, below) or the run is retried
            account = {"engine": eng, "kind": cloudoverflow.BUSY_KIND}
        if not account and errored and not skip_recovery and msg.get("state") != "stopped" and not msg.get("stalled") \
                and not msg.get("review"):
            # an error ending no signature knows is still a failure of this engine: the second in a row hands the
            # thread to the next engine of its order (18-19 Dec: such endings were taken as ORCH's answers, 95 times)
            account = continuity.repeated_failure(tid, t, eng, str(msg.get("id") or ""))
        at_limit = at_limit or (account.get("when") or "unknown time" if account.get("kind") == "limit" else "")
        # Pop toCloud BEFORE marking msg finished so a committed finished row is never mutated later.
        to_cloud = bool(msg.pop("toCloud", None) if not store.message_finished(msg) else msg.get("toCloud"))
        if kept:
            msg["state"], msg["stoppedAfterVerdict"] = "answered", True
            msg["answer"] = textrules.split_closing(final)
        elif msg.get("state") == "stopped":
            note = ("remote turn stopped." if msg.get("remoteCancelConfirmed") else
                    "stopped watching; the remote task may still be running.") if cloud_run else "stopped by you."
            msg["answer"] = msg.get("answer") or note
        elif paused:
            msg.update(state="failed", answer=final, cloudInput=True)
            t["cloudPaused"] = msg["id"]         # queued messages wait for a new message, not the end of this run
            from . import delivery               # what waits in its queue goes after the user's answer to the question
            delivery.mark_before_question(tid, msg["id"])
            t.pop("autoContinue", None)
            t.pop("limit", None)
        elif sandbox_down:
            msg.update(state="failed", answer=SANDBOX_HELP)
            t.pop("autoContinue", None)
        elif msg.get("ungated"):
            msg["state"], msg["answer"] = "failed", UNGATED_NOTE + ": it was not continued by itself."
        elif msg.get("stalled"):
            # it went silent and the board closed it: said as that, with what it had written, never as an answer
            note = (f"no output for {msg['stalled']} min: the board closed this run so the queue could go on. "
                    "continue it, or ask where it stood.")
            msg["state"], msg["answer"] = "failed", note + ("\n\nwhat it had written before:\n\n" + final if final else "")
        elif at_limit:
            # the account's usage limit, not an answer: nothing is summarised or decided, the message starts again later
            msg["state"], msg["answer"], msg["limit"] = "failed", final, at_limit
        elif account:
            # a spent quota or a sign-in that no longer holds: no answer either (continuity.failover, below)
            msg["state"], msg["answer"], msg["account"] = "failed", final, account["kind"]
        elif expected and final and not all(msg["skillReceipts"].values()):
            missing = ", ".join(name for name in expected if not turn.verified(name))
            msg["state"], msg["answer"] = "failed", f"Missing native skill receipt for {missing}.\n\n{final}"
        elif review_error or (cloud_run and errored):
            msg["state"], msg["answer"] = "failed", final or "the subscription cloud failed without an answer"
        else:
            msg["state"] = "answered" if final is not None else "failed"
            msg["answer"] = textrules.split_closing(final) if final is not None else "the run ended without an answer. press play to continue it."
            if final is None:
                msg["brokeOff"] = True     # not stopped, no limit, no stall: the process ended (crash, kill, API drop)
        if msg.get("state") == "answered" and t.get("reviewPending") and not msg.get("review"):
            reviews.record_resolutions(t, msg.get("answer"))
            if msg.get("reviewFix") in t["reviewPending"]:
                missing = ", ".join(t["reviewPending"][msg["reviewFix"]])
                msg.update(state="failed", answer=f"Missing resolutions for {msg['reviewFix']} items {missing}.\n{msg['answer']}")
        if msg.get("state") != "answered":
            msg.pop("incomplete", None)        # only an answer is incomplete; a failed run says its own why
        msg["answeredAt"], msg["cost"] = store.now(), cost
        own = brakes.run_cost(tid, store.state["messages"], msg) if cost is not None else None
        if own is not None:
            msg["runCost"] = own                     # this run's own spend: msg["cost"] is its session's running total
        if codex_sid:
            usage.seen(run_id, {"type": "board.engine", "engine": engines.CODEX, **usage.codex_reported(codex_sid)})
            if not cloud_run:      # codex exec writes its usage windows only into its session file (token_count)
                quota.record(eng, quota.codex_session(agents.codex_session_file(codex_sid)), "codex-session")
            # Both exec and the steerable runner have persisted the first turn by now. Reviews have independent sessions.
            title = str(t.get("title") or "").strip() or tid
            if (t.get("runId") == run_id and (msg.get("review") or t.get("codex_sid") == codex_sid)
                    and t.get("codexTitle") != [codex_sid, title]):
                threading.Thread(target=_sync_title, args=(tid, codex_sid, title), daemon=True).start()
        if agy_sid:
            usage.seen(run_id, {"type": "board.engine", **usage.agy_reported(agy_sid)})
        usage.record_end(run_id, msg, tokens)
        if msg.get("reviewFix") and msg.get("state") == "answered":
            # the reviewed thread worked on a review's findings: a fix followed (for the stats, board/stats.py)
            store.log_decision({"thread": tid, "decision": "review-fixed", "from": msg["reviewFix"], "run": msg.get("id")})
        try:
            continuity.record_turn(tid, msg, eng, run_id)
        except Exception:
            logging.exception("Could not record turn for %s (%s)", tid, run_id)
        if to_cloud and not paused and t.get("cloud") and msg.get("state") != "stopped":
            # the agent moved its thread to the cloud while this run went (the user asked it to): the message goes
            # again, first in line, to the thread's cloud session
            store.state["messages"].append({"id": uuid.uuid4().hex[:10], "thread": tid, "text": msg["text"],
                                            "at": store.now(), "state": "queued", "now": True,
                                            "principal": "board" if msg.get("principal") == "user" else msg.get("principal", "unknown"),
                                            **{k: msg[k] for k in ("from_thread", "by_orch", "from_agent", "relay", "orch_kind", "ref", "decider") if msg.get(k)}})
        for mid in watch.unanswered():
            sm = next((m for m in store.state["messages"] if m["id"] == mid), None)
            if not sm or sm.get("state") != "steered":
                continue
            if msg.get("state") == "answered":
                # the run took it in but never replied: it goes again, as the thread's very next message
                if orders.quoted(final, sm.get("ref")):
                    # its report names the message's order id: it answered it, in words that carry no mark. Not sent again
                    sm.update(state="answered", answer=sm.get("answer") or "answered in the run's report",
                              answeredAt=store.now())
                    store.log_decision({"thread": tid, "decision": "answered-by-ref", "source": "rule", "ref": sm.get("ref"),
                                        "message": textrules.short(sm.get("text"), 120)})
                    continue
                if not any(m["thread"] == tid and m["state"] == "queued" and m.get("now") for m in store.state["messages"]):
                    sm["now"] = True
                sm.update(state="queued", resent=True)
            else:
                sm["noReply"] = True          # the run was stopped or broke off: the user decides what comes next
        if msg.get("repairPr") and not t.get("cloud"):
            from . import pr_recovery
            pr_recovery.judgement(tid, msg)
        if msg.get("answer") and msg.get("state") == "answered":
            msg["summarizing"] = True          # the thread stays "working" until its summary is written (show_need)
            threading.Thread(target=summaries.summarize_then_settle, args=(msg,), daemon=True).start()
        # a paused turn's answer is the board's own note with the remote question: summary lines inside the
        # question (GOAL REACHED, OPTION, ...) are the remote agent's text, never this thread's state or buttons
        summ = textrules.parse_summary("" if msg.get("stalled") or paused else msg["answer"])
        if msg.get("review"):
            pass                                   # a reviewer's lines don't replace the thread's own state
        elif summ.get("done") or summ.get("left") or summ.get("needs"):
            t["done"], t["left"], t["needs"] = summ.get("done", ""), summ.get("left", ""), summ.get("needs", "")
        elif msg.get("answer") and not msg.get("stalled"):
            first = next((ln.strip() for ln in msg["answer"].splitlines() if ln.strip()), "")
            # no summary lines: don't leave the old "missing"/"you" text behind, it would contradict this answer
            t["done"], t["left"], t["needs"] = first[:180], "", ""
        # every answer brings its own next-step buttons; old ones go away
        if paused:
            t.update(done="", left="", needs=msg["answer"], options=[])
        elif msg.get("state") in ("stopped", "failed"):
            # a run that was stopped or broke off: offer to go on, to hear where it stood, and keep the earlier next steps
            stamp = time.strftime("%H:%M")
            go_on = [] if unresolved else [{"label": "continue", "text": f"Continue where you stopped ({stamp}).", "rec": True},
                     {"label": "where did you stop?",
                      "text": f"Don't continue yet ({stamp}). In 3 short lines: what you were doing when the run ended, what's finished, and what's left."}]
            keep = [o for o in (t.get("options") or []) if o.get("label") not in ("continue", "where did you stop?")]
            for o in keep:
                o["rec"] = False
            t["options"] = (go_on + keep)[:textrules.MAX_BUTTONS]
            t["done"] = t.get("done") or ""
            t["needs"] = "the run was stopped: continue it, or ask where it stood" if msg.get("state") == "stopped" else \
                SANDBOX_HELP if sandbox_down else \
                UNGATED_NOTE + ": say if it may go on" if msg.get("ungated") else \
                f"the run went silent for {msg['stalled']} min and the board closed it: continue it, or ask where it stood" \
                if msg.get("stalled") else "the run broke off: continue it, or ask where it stood"
            limit = usage_limit(t.get("log")) if msg.get("state") == "failed" and not msg.get("stalled") else ""
            if limit:
                # the account is out of runs: say so, and don't offer "continue" first (it would fail the same way)
                t["needs"] = f"Codex usage limit reached: runs fail until {limit}"
                msg["answer"] = f"Codex usage limit reached. Runs fail until {limit}."
                msg["limit"] = limit         # the thread waits for the reset like any other (limits.hold, below)
                for o in t["options"]:
                    o["rec"] = False
            if msg.get("state") == "failed" and not unresolved and not msg.get("stalled") and not account:
                # the CLI's own error events (Codex): a quota, a sign-in or a refused model ends the run the same way
                account = continuity.from_log(eng, t.get("log"))
                if account.get("kind") == "limit":
                    msg["limit"] = msg.get("limit") or account.get("when") or "unknown time"
                elif account:
                    msg["account"] = account["kind"]
                elif not msg.get("limit"):
                    continuity.note_unclassified(tid, eng, final or " | ".join(continuity.log_errors(t.get("log"))[:3]))
                    if not msg.get("review"):
                        account = continuity.repeated_failure(tid, t, eng, str(msg.get("id") or ""))
                        if account:
                            msg["account"] = account["kind"]
        elif msg.get("review"):
            # after an independent review: fix what it found, or go on; the thread's earlier next steps stay
            kind = msg["review"]
            verdict = (summ.get("verdict") or "").lower()
            must = (summ.get("must_fix") or "").strip()
            prev = [dict(o, rec=False) for o in (t.get("options") or []) if not o.get("review")]
            opts = []
            if must and not re.match(r"(?i)^(nothing|none|-)\b", must):
                opts.append({"label": "fix the findings", "rec": True,
                             "text": f"An independent {kind} review found these must-fix items: {must} "
                                     f"Fix them, re-check, and report ({time.strftime('%H:%M')})."})
            t["options"] = (opts + prev)[:textrules.MAX_BUTTONS]
            t["needs"] = f"{kind} review: {verdict or 'done'}" + (f" — must fix: {must}" if opts else "")
        else:
            kinds = reviews.review_kinds(tid, t, summ, passed_now)
            # every choice the agent names stays a button (up to 6); the board's review buttons come after all of them
            t["options"] = batches.with_compare(t, buttons.vet(tid, summ["options"])[:textrules.MAX_BUTTONS] + [reviews.review_option(k) for k in kinds], tid,
                                                (summ.get("goal_reached") or "").lower().startswith("yes"))
            wall = " ".join([summ.get("needs") or ""] + [o["label"] + " " + o["text"] for o in summ["options"]])
            if status.read_only_probe(t) and t.get("probeDone") and probes.PERMISSION_WALL.search(wall):
                # a read-only probe can't be switched to writing: the change goes to a work thread of its own
                req = next((m["text"] for m in reversed(store.state["messages"]) if m["thread"] == tid and not m.get("by_orch")
                            and not m.get("review") and m is not msg and m.get("state") == "answered"), "") or msg.get("text") or ""
                t["options"] = [probes.work_thread_option(req)] + [dict(o, rec=False) for o in t["options"]]
        # three states only: working (a run is going), done (goal reached), needs you (everything else)
        # the agent saying "goal reached" doesn't close the thread: you confirm it with "move to done" on the board
        if not msg.get("review"):
            # the agent's own "GOAL REACHED: yes" is only a claim: "complete" (and "move to done") comes only from the
            # decision engine after it checked the thread's original task (the user, 3 Dec: agents judged themselves done)
            t["claimsDone"] = (summ.get("goal_reached") or "").lower().startswith("yes")
            t["complete"] = False
        if not quota.keeps_park(t, msg):
            t.pop("parked", None)            # every finished run is judged fresh (a woken thread's push turn keeps
                                             # it: its parked message waits for that push)
        t.pop("handoff", None)               # (an item the orchestrator had: this run is its answer)
        closed = t.get("status") == "done"
        if current and not closed:
            if t.get("claimsDone") and delivery.pending(tid):
                t.update(claimsDone=False, complete=False)
            status.show_need(tid, t, msg, check_latest=False)
        moved = bool(t.get("kind") != "review" and not closed and not skip_recovery and (msg.get("limit") or msg.get("account")) and continuity.failover(tid, t, msg, account or {
            "engine": eng, "kind": "limit", "when": "" if msg.get("limit") == "unknown time" else msg.get("limit") or "",
            "until": limits.until(msg.get("limit"), engine=eng)}, available_cloud=cloud_ready))
        if not closed and not moved and current and not skip_recovery and not t.get("handoff") and t.get("cloud"):
            # its cloud refused the launch (Claude full, Codex unreachable or out): the other cloud takes it over
            moved = cloudoverflow.after_run(tid, t, msg, final, errored, overflow_repo, available_cloud=cloud_ready, before=t_snap,
                                           local_ok=overflow_local)
        if not skip_recovery and not closed and not moved and t.get("kind") == "review" and not t.get("reviewDone"):
            # a review that ended without a verdict because its engine failed starts again on another engine (Claude
            # first), whether or not continuity is on; the engine is out for reviews until its reset
            moved = reviews.engine_fallback(tid, t, msg, account or ({"engine": eng, "kind": "limit",
                    "when": "" if msg.get("limit") == "unknown time" else msg.get("limit") or "",
                    "until": limits.until(msg.get("limit"), engine=eng)} if msg.get("limit") else {}), eng,
                    available_cloud=cloud_ready)
        if unresolved and not closed:
            if not delivery.wait(tid, t, msg, record=rejected_record):
                t["needs"] = cloud_wait
            t.pop("autoContinue", None)
            t.pop("limit", None)
        if msg.get("state") == "answered":
            if current:
                for scope in ("run", "limit", "outage", "relay", "failover"):
                    retries.reset(t, scope)
            t.pop("chainExhausted", None)    # an engine works for it again: the next failure may fail over again
            t.pop("outageResumes", None)     # (and the next outage gets its own restarts)
            if (t.get("failStreak") or {}).get("run") != msg.get("id"):
                t.pop("failStreak", None)    # (and its failures in a row start counting again; an error ending
                                             # taken as an answer is the one just counted, not a success)
            gen_for_eng = run_account_gen if continuity.account(eng) == continuity.account(_start_eng) else None
            continuity.clear(eng, started_gen=gen_for_eng, started_at=run_started_at)  # only clear if no newer outage started after this run began
            if current and not closed and not moved and not msg.get("review"):
                quota.finish_turn(tid, t, msg, run_id,
                                   available_cloud=cloud_ready, wip_proof=wip_proof)
        if not moved and msg.get("account") == continuity.SESSION and not closed:
            continuity.exhaust(tid, t, msg, f"session lost on {eng}, and no other engine of your order can take it",
                               continuity.SESSION)
        if closed or moved or paused or t.get("handoff"):
            pass                             # closed by the user while stopping, or moved to the next engine
        elif t.get("chainExhausted"):
            pass                             # every engine failed: the user decides, nothing goes on by itself
        elif isinstance(t.get("limit"), dict) and t["limit"].get("outage") and t["limit"].get("msg") == msg.get("id"):
            pass                             # every engine failed on an outage: it waits for one to be back (continuity.wait_out)
        elif msg.get("limit") and tid != "ORCH" and not msg.get("review") and t.get("kind") not in ("probe", "review"):
            limits.hold(tid, t, msg, "run")  # it waits for the reset: the board starts this message again then
        elif account.get("vmLimit") and tid != "ORCH" and not msg.get("review") and t.get("kind") not in ("probe", "review") \
                and msg.get("state") == "failed":
            continuity.vm_hold(tid, t, msg, account)    # a VM limit no failover took: held to its reset or cooldown, no retry_run
        elif (current and not sandbox_down and msg.get("state") == "failed" and not msg.get("review") and not msg.get("brokeOff") and not msg.get("ungated")
              and not msg.get("skillReceipts") and not any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"])):
            # a run that went silent or failed otherwise is nobody's question: the board continues it by itself after
            # a short wait (a few times in a row; after that the thread waits as before). A run that crashed has its
            # own retry (auto_continue, below); a run stopped by the user is theirs
            limits.retry_run(tid, t, msg, "it went silent and the board closed it" if msg.get("stalled")
                             else textrules.short(msg.get("answer") or "it ended without an answer", 160))
        if tid == "ORCH":
            if current:
                orch.finish_view(run_id, t, msg.get("state") == "answered" and not errored)
            intake.settle_merged(msg)        # the messages merged into this run end with it (or wait again)
            intake.main_ended(t)             # a question its intake run left on the row stays, unless this one asks
            orch.drop_closing(t)             # no button on ORCH's row closes threads: only the user does, on their rows
            orch.drop_restated(t)            # what a thread's own row already asks is not asked again on ORCH's row
        permissions.run_ended(tid)           # a question this run still had open has nobody waiting for its answer
        if current:
            t["run"], t["updated"] = "idle", store.now()
            t.pop("stopping", None)
            drop_place(tid)
            if msg.get("state") == "answered" and not msg.get("review"):
                _ctx_tok = tokens.context_tokens()
                if _ctx_tok > 0:
                    t["lastContextTokens"] = _ctx_tok
                t["lastRunEndedAt"] = time.time()
        if (current and not closed and not unresolved and msg.get("answer")
                and msg.get("state") == "answered" and not msg.get("review")):
            from . import rounds as _rounds
            pr_refs = _rounds.prs_of(tid, t)
            if pr_refs:
                ref_repo, _, ref_num = pr_refs[-1].rpartition("#")
                if ref_repo and ref_num.isdigit():
                    status.bind_pr(t, ref_repo, int(ref_num), verified=False)
        if (current and not closed and not unresolved and t.get("cloud") and msg.get("answer")
                and msg.get("state") == "answered" and not msg.get("review")):
            if not winverify.handle(tid, msg):
                cloudmerge.handle(tid, msg)
        # every finished run goes to the decision engine (decide_next), never for ORCH: it waits for the user by design.
        # a stopped or failed run waits for the user; a queued message (the user's) always goes first.
        # a probe answers once: its RESULT / EVIDENCE / CONFIDENCE go to the parent, and the probe waits for "move to done"
        handback = rhand = None
        later = False
        # a probe's first answer and a review's verdict go back to the parent; once that is done (probeDone /
        # reviewDone) a probe is an ordinary thread, and its runs are decided like any other thread's; a review thread's
        # later answers go on to the reviewed thread (below)
        hands_back = ((t.get("kind") == "probe" and not t.get("probeDone"))
                      or (t.get("kind") == "review" and not t.get("reviewDone")))
        if t.get("kind") == "probe" and not t.get("probeDone") and not msg.get("review") and not moved and not paused:
            handback = probes.probe_handback(tid, t, msg, live)
        # (a run the user stopped hands back as broken off: its parent must not wait for it forever)
        # (a paused turn is no verdict and no break-off: the review waits for the answer to its question)
        if t.get("kind") == "review" and not t.get("reviewDone") and not moved and not unresolved and not paused:
            rhand = (*reviews.review_handback(tid, t, msg), t.get("reviewKind") or msg.get("review") or "review", msg.get("answer") or "", msg.get("state") != "answered")
        # a parent waiting for its probe gets nothing else meanwhile; a probe or review still handing back doesn't either
        route = (not closed and current and tid != "ORCH" and msg.get("state") == "answered" and not hands_back
                 and not t.get("waitingProbe") and not t.get("waitingWinVerify")
                 and not any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"]))
        # a review thread that already handed back and answers again (asked more, or run again): what it found goes
        # to the reviewed thread, and the review thread closes instead of waiting in "needs you"
        later = route and t.get("kind") == "review" and bool(t.get("reviewDone")) and bool(t.get("reviewOf"))
        if later:
            route = False
        if route:
            t["asked"] = "" if textrules.is_none(t.get("needs")) else (t.get("needs") or "")
            t["deciding"] = True
            t["status"] = "working"   # not "needs you" while the engine decides: nothing for the user to click yet
            t["needs"] = status.DECIDING_NOTE
        nxt = _next_queued(tid)
        if closed or unresolved or t.get("limit") or not current:
            nxt = None                       # closed, at the limit, or beside the current run: don't start next
        if stop_held(t):
            nxt = None                       # held with stop: the user's queued messages wait for the hold to end
        if paused:
            nxt = None                       # the remote thread waits for its question: a queued turn would be refused
        if (current and not closed and not unresolved and not paused and not moved and not hands_back
                and not t.get("limit") and not stop_held(t) and msg.get("state") == "answered"
                and not msg.get("review") and not nxt):
            _now_b = time.time()
            _ctx_b = int(t.get("lastContextTokens") or 0)
            _should_b, _why_b = compaction.should_compact_boundary(
                tid, t, context_tokens=_ctx_b, now_s=_now_b, has_queued=False, compactable=not compact_blocked(t),
            )
            if _should_b:
                if route:
                    t["pendingBoundaryCompact"] = {"ctx": _ctx_b, "at": _now_b, "reason": _why_b}
                else:
                    _cmsg = compact_message(
                        tid, principal="board", autoCompact=True, compactTrigger="boundary",
                        compactReason=_why_b, preContextTokens=_ctx_b, cacheState="warm",
                    )
                    store.state["messages"].append(_cmsg)
                    nxt = _cmsg
        # a run that broke off by itself (not the user's stop, no limit) is continued by the board, a few times with a
        # pause, before it is the user's (11 Dec: the user had to press "continue" on every one)
        retry = None
        if (current and msg.get("brokeOff") and not t.get("handoff") and not msg.get("limit") and not t.get("limit") and not nxt and not hands_back
                and (tid != "ORCH" or resume) and not stop_held(t) and not isinstance(t.get("hold"), dict)
                and t.get("status") != "done"):
            n, due = retries.schedule_run(t, msg, "crash", AUTO_BACKOFF)
            if due:
                retry = (AUTO_BACKOFF[n - 1], n)
                t["status"] = "working"
                t["needs"] = f"the run broke off: the board continues it in {retry[0]} s (try {n} of {len(AUTO_BACKOFF)})"
                # a dated entry in the state, not a timer in this process: a restart in between keeps it (auto_continue_due)
                t["autoContinue"] = {"due": due, "msg": msg["id"], "n": n}
            else:
                # its retries are used up: the orchestrator gets it as a board event, never "needs you"
                limits.broke_off_again(tid, t, msg, n, textrules.short(msg.get("answer") or "the run ended without an answer", 140))
        t_card_snap = dict(t)
        msg_card_snap = dict(msg)
    store.save_and_push()
    from . import result_cards
    result_cards.record_turn_card(tid, t_card_snap, msg_card_snap, summ)
    limits.flush_rest_events()
    if handback and handback[0]:
        probes.deliver_probe_result(handback[0], tid, handback[1])
    if rhand and rhand[0]:
        parent, s, kind, answer, failed = rhand
        reviews.deliver_review(parent, tid, kind, s, answer, failed)
    if later:
        reviews.forward_findings(tid, msg.get("answer") or "", tid)
    if nxt:
        start_run(tid, nxt)
    elif route:
        threading.Thread(target=decisions.decide_next, args=(tid, msg, summ), daemon=True).start()
    elif not paused:
        # a paused turn's needs is the remote question: untrusted text never makes buttons nor loses the question
        buttons.match_decision_buttons(tid)        # not decided (review, probe, stopped run): its own text gets its buttons
    free_slots()                                   # a local slot may be free: the longest waiting thread starts


def steer_into(t, m):
    """Hand a message to the running run (board/steer.py: one interface for every engine)."""
    steer.steer_into(t, m)


# "/compact" (optionally followed by instructions, as in Claude Code) is a queue item like any message: when its turn
# comes the conversation is compacted instead of the text being sent to the agent. The compact button queues the same.
COMPACT_RE = re.compile(r"(?is)^\s*/compact(?:\s+(.*?))?\s*$")
COMPACT_ENGINES = engines.names(work=True, compact=True)


def compact_message(tid, text="/compact", **extra):
    """A queued compaction item for tid; text is what the user typed ("/compact" and any instructions)."""
    mt = COMPACT_RE.match(text or "")
    return {"id": uuid.uuid4().hex[:10], "thread": tid, "text": (text or "/compact").strip(), "at": store.now(),
            "principal": "board", "state": "queued", "compact": True, "compactWith": (mt.group(1) or "").strip() if mt else "", **extra}


def compact_blocked(t) -> str:
    """Why this thread's conversation can't be compacted (empty when it can)."""
    eng = t.get("engine") or engines.CLAUDE
    if eng not in COMPACT_ENGINES:
        return f"{eng} has no compaction: nothing was sent to the agent."
    if not t.get(engines.sid_fields().get(eng) or engines.caps_of(engines.CLAUDE).sid_field):
        return "there's no conversation to compact yet: nothing was sent to the agent."
    return ""


def compact_prompt(tid, extra=""):
    """The board's compact prompt (hard for ORCH), with the user's own instructions after it when they gave some."""
    base = prompts.COMPACT_PROMPTS["orch" if tid == "ORCH" else "thread"]
    return base + (" The user's own instructions for this summary, which come first: " + " ".join(extra.split())
                   if extra and extra.strip() else "")


def _next_queued(tid):
    t = store.state["threads"].get(tid) or {}
    queued = [m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "queued"
              and not _closed_to(t, m) and not federation_guard.waits(tid, m)]
    if t.get("waitingWinVerify"):
        queued = [m for m in queued if not m.get("by_orch") or m.get("orch_kind") == "win-verify"]
    if tid == "ORCH":                    # one lane per thread: what the intake run holds waits for it to end
        queued = [m for m in queued if not intake.claimed(m)]
    return next((m for m in queued if m.get("now")), queued[0] if queued else None)


def start_compact(tid, msg):
    """Start a queued compaction item: the engine's own compaction, in the thread's conversation. The process is
    waited for in a thread of its own; what is queued after it starts when it is done."""
    with store.lock:
        t = store.state["threads"][tid]
        msg.pop("now", None)
        why = compact_blocked(t)
        if why:
            msg.update(state="failed", answer="compact didn't run: " + why, title="compact didn't run",
                       startedAt=store.now(), answeredAt=store.now(), live="")
            nxt = None if tid in store.procs else _next_queued(tid)
    if why:
        store.save_and_push()
        if nxt:
            start_run(tid, nxt)
        return
    with store.lock:
        orch_row = tid == "ORCH"
        prompt = compact_prompt(tid, msg.get("compactWith") or "")
        before = {k: t.get(k) for k in ("status", "needs")}
        msg.update(state="running", startedAt=store.now(), live="· compacting the conversation…")
        run_id = uuid.uuid4().hex[:8]
        log_path = config.LOGS / f"{tid}-{run_id}-compact.jsonl"
        env = agent_env()
        not_started = None
        if t.get("engine") == engines.CODEX:
            args = engines.get(engines.CODEX).plan_compact(tid, t, run_id, prompt).args
        elif t.get("engine") == engines.PI:
            # Pi's own compaction over rpc (steer_runner.py), in the thread's session, with the board's prompt
            try:
                plan = engines.get(engines.PI).plan_compact(tid, t, run_id, prompt)
                args, env = plan.args, {**env, **plan.env}
            except RuntimeError as e:
                args, not_started = None, e          # nothing to start: the item ends as failed below
        else:
            # the board's compact prompt, no message text: the slash command goes as the argument
            args = engines.get(engines.CLAUDE).compact_args(tid, t, prompt)     # the board's compact prompt, no message text
        cwd = t["cwd"]
    try:
        if not_started:
            raise not_started
        facts = launch_facts(args)
        p = spawn(args, cwd, log_path, env)
    except (OSError, RuntimeError) as e:
        with store.lock:
            msg.update(state="failed", answer=f"compacting couldn't start: {str(e)[:300]}", answeredAt=store.now(), live="",
                       title="compact didn't run")
            t["needs"] = before["needs"] or ""
            t["lastCompactionAttemptAt"] = time.time()          # back-off: the periodic watch never retries this at once
            _cfg_f = compaction.settings(t)
            _reserved.discard(tid)
            refresh_local_running()
        usage.record_compaction(
            tid, run_id, engine=str(t.get("engine") or engines.CLAUDE), model=usage.model_of(t),
            trigger=str(msg.get("compactTrigger") or ("auto" if msg.get("autoCompact") else "manual")), mode=_cfg_f.mode,
            ok=False, cache_state=str(msg.get("cacheState") or "unknown"),
            pre_context_tokens=int(msg.get("preContextTokens") or 0),
            reason="spawn_failed", experiment_arm=_cfg_f.experiment_arm,
        )
        store.save_and_push()
        free_slots()
        return
    pid_started = peers.started(p.pid)
    with store.lock:
        t["log"] = str(log_path)
        store.procs[tid] = p
        refresh_local_running()
        t["runner"] = False                   # nothing to steer into while it compacts: messages wait their turn
        t.pop("steerDir", None)
        t.pop("runnerEngine", None)
        t["run"], t["status"], t["needs"], t["pid"], t["updated"] = "running", "working", "compacting the conversation…", p.pid, store.now()
        t["pidStarted"] = pid_started
        stopped = msg.get("state") == "stopped"
    if stopped:  # stop_run may have raced the unlocked spawn
        kill_tree(p)
    usage.record_start(tid, usage.run_id_of(log_path), t, msg, kind="compact", **facts)
    store.save_and_push()
    threading.Thread(target=_compact_wait, args=(tid, msg, p, log_path, before, orch_row), daemon=True).start()


def _engine_auto_overhead(ev: dict[str, Any]) -> dict[str, int]:
    """Tokens the engine's own compaction used, when its boundary event reports them; zeros otherwise (the summary
    ran inside the turn, whose usage the run's own ledger holds). The context it read is pre_context_tokens, never
    counted here as uncached input."""
    meta: dict[str, Any] = ev["compact_metadata"] if isinstance(ev.get("compact_metadata"), dict) else {}
    u: dict[str, Any] = meta["usage"] if isinstance(meta.get("usage"), dict) else {}
    def n(*keys: str) -> int:
        for k in keys:
            v = u.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                return int(v)
        return 0
    parts = {"in": n("input_tokens", "inputTokens"), "cw": n("cache_creation_input_tokens", "cacheCreationInputTokens"),
             "out": n("output_tokens", "outputTokens"), "cr": n("cache_read_input_tokens", "cacheReadInputTokens")}
    parts["total"] = parts["in"] + parts["cw"] + parts["out"]
    parts["total_with_cr"] = parts["total"] + parts["cr"]
    return parts


def _compact_wait(tid, msg, p, log_path, before, orch_row):
    try:
        p.wait(1800)
    except Exception:
        kill_tree(p)
    raw = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    with store.lock:
        t = store.state["threads"][tid]
        t_engine = t.get("engine")
    rid = usage.run_id_of(log_path)
    if t_engine in (engines.CODEX, engines.PI):
        ok = '"type": "board.compacted", "ok": true' in raw
        for line in raw.splitlines():
            if '"board.engine"' in line:                 # Pi's own state: the model and effort it ran with
                try:
                    usage.seen(rid, json.loads(line))
                except ValueError:
                    pass
    else:
        end = None
        for line in reversed(raw.splitlines()):          # Claude's one json reply, after the board's first line
            try:
                found = [e for e in events.read(json.loads(line)) if e.kind == "turn_end"]
            except ValueError:
                continue
            if found:
                end = found[0]
                break
        ok = end is not None and not end.data["is_error"]
        models = list(end.data["model_usage"] or {}) if end is not None else []
        if models:                                       # the model it really ran on, as Claude reports it
            usage.seen(rid, {"type": "board.engine", "model": models[0]})
    # A resumed session: its modelUsage / total_cost_usd are cumulative over the whole conversation, so only
    # model_usage_since_last_result is this compaction's own share (never fresh=True here).
    tokens = usage.TokenCount(fresh=False, session_id=str(t.get("ccid") or ""), engine=str(t_engine or ""),
                              model=usage.model_of(t))
    cost_usd = None
    compact_meta: dict = {}
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            tokens.see(ev)
            if ev.get("type") == "system" and ev.get("subtype") == "compact_boundary" \
                    and isinstance(ev.get("compact_metadata"), dict):
                compact_meta = ev["compact_metadata"]
            if ev.get("type") == "result" and isinstance(ev.get("total_cost_usd"), (int, float)) \
                    and isinstance(ev.get("model_usage_since_last_result"), dict):
                cost_usd = float(ev["total_cost_usd"])   # (only a result that also carries its own share)
    fields = tokens.fields()
    if t_engine in (engines.CODEX, engines.PI) or not fields.get("cum"):
        overhead_tokens, overhead_usd = compaction.overhead_from_fields(fields)
    else:        # Claude's legacy json reply: only cumulative totals of the whole session, no share of its own
        overhead_tokens, overhead_usd = compaction.overhead_from_fields({})
    if overhead_usd is None and cost_usd is not None and cost_usd >= 0:
        overhead_usd = round(cost_usd, 6)
    # What the compaction run read is the context BEFORE it (not what is left): after a good one the thread's
    # context is unknown until its next turn measures it. The summary the agent wrote (its output) is the estimate.
    post_tok, pre_tok = compact_meta.get("post_tokens"), compact_meta.get("pre_tokens")
    post_ctx = (post_tok if isinstance(post_tok, int) and not isinstance(post_tok, bool) and post_tok > 0
                else int(overhead_tokens.get("out") or 0) or None)
    now_ts = time.time()
    with store.lock:
        store.procs.pop(tid, None)
        refresh_local_running()
        stopped = msg.get("state") == "stopped"
        msg.update(state="stopped" if stopped else "answered", answeredAt=store.now(), live="",
                   answer=("stopped by you." if stopped else
                           "compacted: the conversation was shortened" + (" hard" if orch_row else "") +
                           "; the agent goes on from its summary." if ok else
                           "compacting didn't work this time; the conversation is unchanged."))
        msg["title"] = "conversation compacted" if ok and not stopped else "compact didn't run"
        t["run"], t["updated"] = "idle", store.now()
        t["status"], t["needs"] = before["status"] or "need", before["needs"] or ""
        if orch_row and ok:
            orch.reset_view()
        cfg_c = compaction.settings(t)
        trigger = str(msg.get("compactTrigger") or ("auto" if msg.get("autoCompact") else "manual"))
        pre_ctx = int(msg.get("preContextTokens") or t.get("lastContextTokens") or 0)
        if pre_ctx == 0 and isinstance(pre_tok, int) and not isinstance(pre_tok, bool) and pre_tok > 0:
            pre_ctx = pre_tok
        cstate = str(msg.get("cacheState") or compaction.cache_state(t.get("lastRunEndedAt"), now_ts, cfg_c))
        if ok and not stopped:
            t["lastCompactedAt"] = now_ts
            t["lastContextTokens"] = 0               # cleared: the next turn measures the real post-compaction context
            t.pop("pendingBoundaryCompact", None)
        else:
            t["lastCompactionAttemptAt"] = now_ts    # failed or stopped: back-off against a retry storm
        t.setdefault("compactions", []).append({
            "at": store.now(), "ok": ok, "hard": orch_row, "trigger": trigger, "mode": cfg_c.mode,
        })
        c_engine = str(t.get("engine") or engines.CLAUDE)
        c_model = tokens.model_hint or usage.model_of(t)
        nxt = None if (tid in _starting or live_run(tid)) else _next_queued(tid)
    usage.record_end(rid, msg, tokens)
    usage.record_compaction(
        tid, rid, engine=c_engine, model=c_model, trigger=trigger, mode=cfg_c.mode,
        ok=bool(ok and not stopped), cache_state=cstate, pre_context_tokens=pre_ctx,
        post_context_tokens=post_ctx if (ok and not stopped) else None,
        overhead_tokens=overhead_tokens, overhead_usd=overhead_usd,
        reason=str(msg.get("compactReason") or ("" if ok and not stopped else "stopped" if stopped else "failed")),
        experiment_arm=cfg_c.experiment_arm,
    )
    store.save_and_push()
    if nxt:
        start_run(tid, nxt)
    free_slots()


def auto_compact_due(now_s: float | None = None) -> list[str]:
    """Periodic watch: queue pre-idle compactions (and settled pending boundary compactions) for eligible idle threads."""
    now = time.time() if now_s is None else float(now_s)
    to_start: list[tuple[str, dict[str, Any]]] = []
    with store.lock:
        queued_threads = {
            m["thread"] for m in store.state["messages"]
            if m.get("state") in ("queued", "running", "steering", "pending", "intake")
        }
        for tid, t in store.state["threads"].items():
            if tid in store.procs or t.get("run") == "running" or tid in _starting or tid in _reserved:
                continue
            has_q = tid in queued_threads
            pend = t.get("pendingBoundaryCompact")
            if isinstance(pend, dict) and not t.get("deciding"):
                should_b, why_b = compaction.should_compact_boundary(
                    tid, t,
                    context_tokens=int(pend.get("ctx") or t.get("lastContextTokens") or 0),
                    now_s=now, has_queued=has_q, compactable=not compact_blocked(t),
                )
                if why_b != "followup_queued":       # a deferred decision stays pending: it is taken when the queue is empty
                    t.pop("pendingBoundaryCompact", None)
                if should_b:
                    cfg = compaction.settings(t)
                    cmsg = compact_message(
                        tid, principal="board", autoCompact=True, compactTrigger="boundary",
                        compactReason=why_b,
                        preContextTokens=int(pend.get("ctx") or t.get("lastContextTokens") or 0),
                        cacheState=compaction.cache_state(t.get("lastRunEndedAt"), now, cfg),
                    )
                    store.state["messages"].append(cmsg)
                    to_start.append((tid, cmsg))
                    continue
            should_i, why_i = compaction.should_compact_pre_idle(
                tid, t, now_s=now, has_queued=has_q, busy=False, compactable=not compact_blocked(t),
            )
            if should_i:
                cfg = compaction.settings(t)
                cmsg = compact_message(
                    tid, principal="board", autoCompact=True, compactTrigger="pre_idle",
                    compactReason=why_i,
                    preContextTokens=int(t.get("lastContextTokens") or 0),
                    cacheState=compaction.cache_state(t.get("lastRunEndedAt"), now, cfg),
                )
                store.state["messages"].append(cmsg)
                to_start.append((tid, cmsg))
    if to_start:
        store.save_and_push()
        for tid, cmsg in to_start:
            start_run(tid, cmsg)
    return [tid for tid, _ in to_start]


def compact_thread(tid):
    """The compact button: queue a compaction item, and start it when nothing runs."""
    with store.lock:
        msg = compact_message(tid, principal="user")
        store.state["messages"].append(msg)
        busy = tid in store.procs
    store.save_and_push()
    if not busy:
        start_run(tid, msg)
    return msg


def can_steer(tid, t, m=None):
    return steer.can_steer(tid, t, m)


def _clear_stop_loops(t: dict[str, Any]) -> None:
    """Drop all automatic retry, recovery, rest and observation loops when a thread is explicitly stopped.
    Under store.lock."""
    for key in ("autoContinue", "cutOff", "limit", "retry", "redecideAtStart", "deciding",
                "observingCloud", "cloudObservedPending", "slotWait"):
        t.pop(key, None)


def _finish_stopped_state(tid: str, expected_proc: Any = None) -> None:
    """Immediately transition a stopped thread out of running state once its process is gone or killed."""
    with store.lock:
        if expected_proc is not None and store.procs.get(tid) is expected_proc:
            store.procs.pop(tid, None)
            refresh_local_running()
        t = store.state["threads"].get(tid)
        if t is not None and tid not in store.procs:
            if t.get("run") == "running":
                t["run"] = "idle"
            if t.get("status") == "working":
                t["status"] = "need"
            t.pop("stopping", None)
            t["updated"] = store.now()


def stop_run(tid, by="user", *, force: bool = False):
    """Stop one thread's run: with `force=True` or on a plain run, kill the full process tree immediately and
    transition state to idle; a steerable runner without `force` gets its stop file plus a hard-kill fallback.
    Clears all retry/recovery/auto-resume loops (`autoContinue`, `cutOff`, `limit`, `retry`, `redecideAtStart`,
    `deciding`, `observingCloud`, `cloudObservedPending`, `slotWait`) so a user-stopped thread never silently
    restarts. Cloud threads also signal/mark remote cancellation (Claude session stop order; Codex cloud guard
    cancellation mark; Antigravity cancel mark)."""
    if tid == "ORCH":
        intake.stop()                # the orchestrator's intake run stops with it
    with store.lock:
        p = store.procs.get(tid)
        m = next((m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "running"), None)
        if m:
            m["state"], m["stoppedBy"] = "stopped", by    # (stopped on purpose, unlike a turn a restart cut off)
            if force or p is None:
                m["answeredAt"] = m.get("answeredAt") or store.now()
        t = store.state["threads"].get(tid) or {}
        if t:
            _clear_stop_loops(t)
            t["stoppedBy"] = by
            t["stoppedAt"] = store.now()
        rhand = None
        if not p and not m and t.get("kind") == "review" and not t.get("reviewDone"):
            # a review whose run just ended without a verdict and was queued again on another engine: the restart is
            # not started yet (or is starting). The stop ends it as if it had come while the run went: the queued
            # message is stopped and the review hands back, so no restart follows and the parent no longer waits
            q = next((x for x in store.state["messages"] if x["thread"] == tid and x["state"] == "queued" and x.get("review")), None)
            if q:
                q.update(state="stopped", stoppedBy=by, answeredAt=store.now())
                t["run"] = "idle"
                parent, s = reviews.review_handback(tid, t, q)
                rhand = (parent, s, t.get("reviewKind") or q.get("review") or "review", q.get("answer") or "")
        was_live = bool(p or m or t.get("run") == "running")
        if was_live:
            t["stopping"] = True
        is_cloud = bool(t.get("cloud"))
        prov = cloud.provider(t) if is_cloud else ""
        run_id = str(t.get("runId") or "")
        if is_cloud and (was_live or t.get("cloudSid") or run_id):
            if m is not None:
                m["remoteCancelRequested"] = True
            t["cloudCancel"] = {"by": by, "at": store.now(), "run": run_id, "provider": prov}
        cloud_sid = (str(t.get("cloudSid") or "") if is_cloud and was_live and prov == engines.CLAUDE else "")
        if not cloud_sid and not p and not m and tid != "ORCH":
            cloud_sid = cloudend.loose(tid, t)      # no run going, but its session went on after the last one ended
        codex_cancel = bool(is_cloud and prov == engines.CODEX and tid != "ORCH")
        store.invalidate_decision(t)
        stop_file = str(t.get("cloudStopFile") or (t.get("stopFile") if t.get("runner") else "") or "")
        pid_started = t.get("pidStarted")
    if rhand:
        store.save_and_push()
        if rhand[0]:
            reviews.deliver_review(rhand[0], tid, rhand[2], rhand[1], rhand[3], True)
    if cloud_sid:
        cloudend.start_send(tid, cloud_sid, by)
    if codex_cancel:
        from . import cloudturns
        try:
            cloudturns.mark_cancelled(tid, by=by, run_id=run_id)
        except Exception:
            logging.warning("cloudturns.mark_cancelled failed for %s", tid)
    if stop_file and p and not force:
        pid = p.pid

        def force_stop():
            with store.lock:
                if store.procs.get(tid) is not p:
                    return
            if pid_started is None or peers.started(pid) == pid_started:
                kill_tree(p)
                _finish_stopped_state(tid, expected_proc=p)

        try:
            pathlib.Path(stop_file).write_text("stop", encoding="utf-8")
        except OSError:
            force_stop()
            return
        threading.Timer(20, force_stop).start()
    elif p:
        if stop_file:
            try:
                pathlib.Path(stop_file).write_text("stop", encoding="utf-8")
            except OSError:
                pass
        if pid_started is None or peers.started(p.pid) in (None, pid_started):
            kill_tree(p)
        if force:
            _finish_stopped_state(tid, expected_proc=p)
    else:
        _finish_stopped_state(tid)


def restart_blockers() -> list[str]:
    """Why the board can't restart right now: a decision being made would be lost, and a running thread without a
    process id couldn't be re-attached afterwards. Empty when a restart is safe."""
    with store.lock:
        deciding = [tid for tid, t in store.state["threads"].items() if t.get("deciding")]
        lost = [tid for tid, t in store.state["threads"].items() if t.get("run") == "running" and not t.get("pid")]
    return ([f"the orchestrator is deciding {', '.join(deciding)}"] if deciding else []) +            ([f"{', '.join(lost)} run without a process id"] if lost else [])


_restart_lock = threading.Lock()


def restart_board(wait_s: float = 10.0):
    with _restart_lock:
        quiet.RESTARTING.set()
        try:
            left = quiet.wait_quiet(wait_s)
            if left:
                logging.warning("Restarting after wait timeout (%s)", "; ".join(left))
            _restart_board()  # RESTARTING keeps new work out; never hold store.lock across subprocess I/O
        finally:
            quiet.RESTARTING.clear()


def server_log():
    """The new board process's output file: board-server.log, else one of this restart's own, else nowhere. On Windows
    another process (an old server, a launcher, an editor) can hold board-server.log without sharing it; on 18 Dec the
    open raised PermissionError after the board had stopped taking work, the old code kept running, and self-update
    tried again every 30 min. A log file never blocks a restart."""
    import contextlib
    for name in ("board-server.log", f"board-server-{os.getpid()}-{int(time.time())}.log"):
        try:
            return open(config.LOGS / name, "a", encoding="utf-8")
        except OSError as exc:
            logging.warning("restart: can't write %s (%s)", name, exc)
    return contextlib.nullcontext(subprocess.DEVNULL)


def _restart_board():
    """Save, start a fresh board process (detached, so it outlives this one), and exit. The new process waits for the
    port. Graceful restart detaches Windows jobs; crashes still kill contained runs.
    Surviving runs are re-attached at startup."""
    store.save_and_push()
    if store.background:
        store.flush(isolate_conflicts=True)
    runtime = config.DATA / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    config.LOGS.mkdir(parents=True, exist_ok=True)
    # Keep the hidden console policy: DETACHED_PROCESS can make later children flash windows.
    # Request job breakaway below, independently of console/process-group creation.
    flags = (0x00000200 | config.NO_WINDOW) if os.name == "nt" else 0
    fd, path = tempfile.mkstemp(dir=runtime, prefix="session-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handoff:
            handoff.write(config.SESSION)
        env = config.clean_env(strip_session=True)
        env["BOARD_SESSION_FILE"] = path
        from . import selfupdate
        command = [sys.executable, "-I", str(config.HERE / "server.py")]
        env.pop("BOARD_ROLLBACK_SHA", None)
        if selfupdate.ROLLBACK_SHA:
            env["BOARD_ROLLBACK_SHA"] = selfupdate.ROLLBACK_SHA
            command = selfupdate.supervisor_command()
        with server_log() as log:
            try:
                fresh = subprocess.Popen(command, cwd=str(config.HERE),
                                         stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         creationflags=flags | (0x01000000 if os.name == "nt" else 0),
                                         close_fds=True, env=env)  # CREATE_BREAKAWAY_FROM_JOB when allowed
            except OSError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) != 5:
                    raise
                # An enclosing job may forbid breakaway. Our own run jobs are already detached.
                fresh = subprocess.Popen(command, cwd=str(config.HERE),
                                         stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         creationflags=flags, close_fds=True, env=env)
        from . import systemd
        systemd.hand_over(fresh.pid)        # as a systemd service: the fresh process is the service from now on
        peers.detach_for_restart()
        if store.background:
            store.stop_writer()
        from . import app
        app.release_for_restart()
    except Exception:
        pathlib.Path(path).unlink(missing_ok=True)
        raise
    os._exit(0)


def _child_pids(pid: int) -> list[int]:
    """Direct children of pid: /proc on Linux, `ps` on macOS/BSD."""
    kids: set[int] = set()
    task_dir = pathlib.Path(f"/proc/{pid}/task")
    if task_dir.is_dir():
        try:
            for task in task_dir.iterdir():
                try:
                    kids.update(int(x) for x in (task / "children").read_text().split())
                except (OSError, ValueError):
                    continue
        except OSError:
            pass
        return sorted(kids)
    try:
        out = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == str(pid) and parts[0].isdigit():
            kids.add(int(parts[0]))
    return sorted(kids)


def _descendant_pids(root: int) -> list[int]:
    """Every live descendant of root (breadth first), whatever session or group it moved to."""
    seen: set[int] = {root}
    order: list[int] = []
    queue = [root]
    while queue:
        for kid in _child_pids(queue.pop(0)):
            if kid not in seen:
                seen.add(kid)
                order.append(kid)
                queue.append(kid)
    return order


def _kill_posix_tree(root: int) -> bool:
    """SIGKILL a runner and everything under it. A runner's child CLI owns its own session (steer_runner
    start_new_session), so killing the runner's group alone would orphan it: kill each descendant's group and pid
    first, then the runner, then sweep once more for anything that raced the first pass. Never our own group."""
    if sys.platform == "win32":
        return False
    mine, my_pid = os.getpgrp(), os.getpid()
    try:
        root_group = os.getpgid(root)
    except OSError:
        root_group = None
    groups: set[int] = set()
    pids: set[int] = set()

    def sweep() -> None:
        for pid in _descendant_pids(root):
            if pid == my_pid:
                continue
            pids.add(pid)
            try:
                group = os.getpgid(pid)
            except OSError:
                continue
            if group > 1 and group != mine:
                groups.add(group)

    struck_groups: set[int] = set()
    struck_pids: set[int] = set()

    def strike() -> None:
        for group in list(groups - struck_groups):
            struck_groups.add(group)
            try:
                os.killpg(group, signal.SIGKILL)
            except OSError:
                pass
        for pid in list(pids - struck_pids):
            struck_pids.add(pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    sweep()
    if root_group == root and root_group != mine:
        groups.add(root_group)
    strike()
    pids.add(root)
    try:
        os.kill(root, signal.SIGKILL)
    except OSError:
        pass
    sweep()                                    # a child forked while the first pass ran
    strike()
    return root_group is not None and (root_group == root and root_group != mine)


def kill_tree(p):
    """Explicit stop/cancellation: kill the full tree, including jobs detached for restart."""
    if sys.platform == "win32":
        contained = peers.terminate_job(p.pid)
        try:
            if subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, timeout=15).returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        if contained:
            return
    else:
        if _kill_posix_tree(p.pid):
            return
    try:
        p.kill()
    except AttributeError:                     # a run re-attached after a restart: only its process id is known
        try:
            os.kill(p.pid, 9)
        except OSError:
            pass
    except OSError:
        pass


# Nothing queued is ever stranded: every round of the board's loop (orch.WATCHES) a thread with a queued message and
# no run going starts it. The usual paths start it already (a run's end, a send to an idle thread); this catches
# whatever ended without that (a run that broke off before its end was read, a restart, a start that failed midway).
SWEEP_AFTER = float(os.environ.get("BOARD_SWEEP_AFTER_S") or 20)   # quiet this long first: a start under way finishes


AUTO_CONTINUE = "The run broke off before it gave an answer (not your doing). Continue where you stopped."
AUTO_BACKOFF = (30, 120, 600)      # seconds before the board's 1st, 2nd and 3rd continue; after that it is the user's


RESUME_PER_ROUND = 2        # threads one round of the board's loop (every 10 s) takes up again: after a long stop, or when
                            # seven usage limits reset together, they go on over a few rounds and not in one second


def auto_continue_due(now: str | None = None) -> list[str]:
    """Called every round by the board: the continues it promised for runs that broke off (t["autoContinue"], a dated
    entry in the state, so a restart keeps it) whose time has come, at most RESUME_PER_ROUND at a time; the others stay
    for the next round. auto_continue drops one nothing waits for any more."""
    now = now or store.now()
    with store.lock:
        due = [(tid, dict(t["autoContinue"])) for tid, t in store.state["threads"].items()
               if isinstance(t.get("autoContinue"), dict) and str(t["autoContinue"].get("due") or "") <= now][:RESUME_PER_ROUND]
        for tid, _a in due:
            t = store.state["threads"][tid]
            t.pop("autoContinue", None)
            _a["n"] = retries.count(t, "run", int(_a.get("n") or 1))
    for tid, a in due:
        auto_continue(tid, a.get("msg"), int(a.get("n") or 1))
    return [tid for tid, _a in due]


def auto_continue(tid, mid, n):
    """The board's own "continue" for a run that broke off, unless something newer took over meanwhile."""
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        t.pop("autoContinue", None)
        last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m["state"] != "deleted"), None)
        if not last or last["id"] != mid or tid in store.procs:
            return                              # the user (or something newer) took over
        t_snap = dict(t)
    from . import cloudturns
    blocked = cloudturns.reason(tid, t_snap)
    should_save = False
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m["state"] != "deleted"), None)
        if not last or last["id"] != mid or tid in store.procs:
            return
        if blocked:
            if t.get("status") != "done" and not stop_held(t):
                t["needs"] = blocked
            return
        if stop_held(t) or isinstance(t.get("hold"), dict) or t.get("limit") or t.get("status") == "done":
            t["status"], t["needs"] = "need", "the run broke off: continue it, or ask where it stood"
            should_save = True
    if should_save:
        store.save_and_push()
        return
    store.log_decision({"thread": tid, "decision": "auto-continue", "source": "rule", "attempt": n,
                        "reason": f"the run ended without an answer; the board continues it (try {n} of {len(AUTO_BACKOFF)})"})
    _enqueue(tid, AUTO_CONTINUE, autoRetry=n, auto=True, by_orch=True)


def _enqueue(tid, text, **flags):
    from . import threads                       # threads imports runs
    threads.enqueue(tid, text, **flags)


def stop_held(t) -> bool:
    """Held with stop (board/holds.py): what waits in its queue waits for the hold to end. Never blocks ORCH."""
    if (t or {}).get("id") == "ORCH":
        return False
    return isinstance(t.get("hold"), dict) and bool(t["hold"].get("stop"))


def _cloud_observation_wait(t) -> bool:
    return bool(t.get("cloud") and cloud.provider(t) == engines.CODEX
                and (t.get("cloudObservedPending") or t.get("hold")))


def stranded(now_s=None) -> list[tuple[str, dict]]:
    """(thread, its next queued message) for every thread whose queue waits on nothing (call with the lock)."""
    from . import delivery
    now_s = time.time() if now_s is None else now_s
    # Recover any ORCH messages left in "merged" when their lead failed or stopped without settling them,
    # and index queued messages by thread in a single pass.
    messages = store.state["messages"]
    by_id: dict[Any, dict] = {}
    orch_merged: list[dict] = []
    queued_by_tid: dict[str, list[dict]] = {}
    for m in messages:
        by_id[m.get("id")] = m
        st = m.get("state")
        if st == "queued":
            if not federation_guard.waits(m["thread"], m):      # one from another board waits for the owner's click
                queued_by_tid.setdefault(m["thread"], []).append(m)
        elif st == "merged" and m.get("thread") == "ORCH":
            orch_merged.append(m)
    if orch_merged:
        intake_cur = intake.running() or {}
        intake_ids = set(intake_cur.get("msgs") or ())
        for m in orch_merged:
            if m.get("id") not in intake_ids:
                lead = by_id.get(m.get("mergedInto"))
                if not lead or lead.get("state") in ("failed", "stopped", "deleted"):
                    m.update(state="queued")
                    m.pop("mergedInto", None)
                    m.pop("lane", None)
                    queued_by_tid.setdefault("ORCH", []).append(m)
    out = []
    for tid, t in store.state["threads"].items():
        # a thread whose cloud task waits for its question goes on only with the user's written answer from after it
        answer_waits = bool(t.get("cloudPaused")) and any(
            delivery.answers_question(t, m) for m in queued_by_tid.get(tid, ()))
        if tid in store.procs or tid in _starting or t.get("run") == "running" or t.get("deciding") or t.get("limit") or t.get("slotWait") or t.get("localWorktreePending") \
                or t.get("startWhen") or t.get("waitFor") or _cloud_observation_wait(t) \
                or t.get("driver") not in ("board", None) or stop_held(t) or status.cloud_blocked(t) \
                or (t.get("cloudPaused") and not answer_waits) or quota.sweep_leaves(tid, t):
            continue                         # a thread that waits to start, or on a condition, has its queue waiting on
                                             # that, not on nothing; a cloud-blocked thread goes on only by its cloud
                                             # observer or the user; work parked for a quota reset by its wake, held
                                             # or not (its hand-over push turn, once queued, starts from here)
        queued = queued_by_tid.get(tid)
        if not queued:
            continue
        if answer_waits:                     # what was written before the question stays behind that answer
            queued = [m for m in queued if delivery.answers_question(t, m)]
        if store.ts(t.get("updated")) > now_s - SWEEP_AFTER:
            continue
        if t.get("status") == "done":        # a closed thread is reopened by its owner or by a relayed supervisor order,
                                             # never by an old automatic notice
            queued = [m for m in queued if not _closed_to(t, m)]
        if t.get("waitingProbe"):            # only the probe's own result goes in while the thread waits for its probe
            queued = [m for m in queued if not m.get("by_orch") or m.get("orch_kind") == "probe"]
        if t.get("waitingWinVerify"):        # only the verification receipt goes in while staging verification runs
            queued = [m for m in queued if not m.get("by_orch") or m.get("orch_kind") == "win-verify"]
        nxt = next((m for m in queued if m.get("now")), queued[0] if queued else None)
        if nxt and not any(m.get("remoteWait") for m in queued) and store.ts(nxt.get("at")) <= now_s - SWEEP_AFTER \
                and float(nxt.get("sweepNext") or 0) <= now_s:
            out.append((tid, nxt))
    return out


def _closed_to(t, msg):
    # Native cloud needs a recorded send to distinguish a new order from a local copy of an earlier turn.
    return t.get("status") == "done" and (
        not senders.reopens_closed(msg)
        or bool(t.get("cloud") and cloud.provider(t) == engines.CODEX and not msg.get("ref"))
    )


def _retire_closed_notices(tid, t) -> bool:
    """Before a closed queue resumes, keep its obsolete notices in history without delivering them. Under the lock."""
    changed = False
    for msg in store.state["messages"]:
        if msg.get("thread") == tid and msg.get("state") == "queued" and _closed_to(t, msg):
            msg.update(state="stopped", answer="not sent: the thread was closed", answeredAt=store.now())
            changed = True
    return changed


SWEEP_TRIES = 3                              # starts the sweep tries for one queued message before it asks the user


def _sweep_waits(tid: str) -> bool:
    """The thread is in a wait of its own after a start (call with the lock): not a refusal of the sweep's start."""
    t = store.state["threads"].get(tid) or {}
    if t and not t.get("cloud"):
        _pool, cap, n = capacity(tid, t)
        if cap > 0 and n >= cap:
            return True                      # every local slot is busy: it waits for one (free_slots starts it), not refused
    return bool(tid in _starting or t.get("slotWait") or t.get("localWorktreePending") or t.get("limit") or t.get("deciding")
                or _cloud_observation_wait(t) or status.cloud_blocked(t) or t.get("cloudPaused") or stop_held(t)
                or t.get("status") == "done" or quota.sweep_leaves(tid, t))


def sweep_queue() -> list[str]:
    """Start what waits on nothing; returns the threads started.

    A start the board refuses (nothing runs afterwards, the message still queued, the thread in no wait of its own)
    is tried again after a doubling pause, SWEEP_TRIES times in all, counted on the message so a restart does not
    reset it. After the last refusal the message fails with the reason and the thread asks the user, once; nothing
    starts it again by itself. A decision line is written for a real start, the first refusal and the give-up only:
    on 18-19 Dec four cloud-blocked threads logged ~1,400 queue-unstuck lines an hour each without one start."""
    started = free_slots()                   # what waits for a local slot, when one is free (after a restart too)
    cloudend.report_queued(SWEEP_AFTER)      # a cloud thread's message the board will not start is said once
    with store.lock:
        todo = stranded()
    for tid, m in todo:
        with store.lock:                     # still so (a run may have started meanwhile)
            if tid in store.procs or tid in _starting or m.get("state") != "queued":
                continue
        start_run(tid, m)
        with store.lock:
            t = store.state["threads"].get(tid) or {}
            if store.message_finished(m):
                retries.reset(t, "queue")
                continue                     # a completion won the race: even its retry metadata is now history
            ran = tid in store.procs or t.get("run") == "running" or m.get("state") == "running"
            went = ran or m.get("state") != "queued" or _sweep_waits(tid)
            tries = retries.count(t, "queue", int(m.get("sweepTries") or 0)) + (0 if went else 1)
            why = textrules.short(str(t.get("needs") or "the board did not start a run for it"), 200)
            gave_up = not went and tries >= SWEEP_TRIES
            if went:
                retries.reset(t, "queue")
                m.pop("sweepTries", None)
                m.pop("sweepNext", None)
            elif gave_up:
                m.pop("sweepNext", None)
                m.update(state="failed", sweepTries=tries, queueExhausted=True, answeredAt=store.now(),
                         answer=f"the queued message couldn't start after {tries} tries: {why}")
                if t:
                    t["run"], t["updated"] = "idle", store.now()
                    retries.exhaust(tid, t, m, "queue", "launch-refused", tries, m["answer"], "queue retries exhausted")
            else:
                m.update(sweepTries=tries, sweepNext=time.time() + SWEEP_AFTER * (2 ** tries))
                retries.record(t, "queue", "launch-refused", tries, limits._stamp(m["sweepNext"]))
        if went:
            if ran:
                store.log_decision({"thread": tid, "decision": "queue-unstuck", "source": "rule",
                                    "message": textrules.short(m["text"], 200),
                                    "reason": "a queued message waited while no run was going: it started"})
                started.append(tid)
            continue
        if tries == 1 or gave_up:
            store.log_decision({"thread": tid, "decision": "queue-gave-up" if gave_up else "queue-start-refused",
                                "source": "rule", "message": textrules.short(m["text"], 200), "reason": why,
                                "tries": tries})
        store.save_and_push()
        limits.flush_rest_events()
    return started
