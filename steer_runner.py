"""One Claude Code or Pi run for the board that the user can steer while it works (Codex has codex_runner.py).

Started detached by the board:  python -I steer_runner.py <run.json>
run.json: {engine: "claude" | "pi", argv: [...], cwd, text, steer_dir, stop_file}

The runner owns the agent's stdin and stdout, so a message the user sends while the agent works goes into the same
conversation instead of stopping the run:
  claude  `claude -p --input-format stream-json --output-format stream-json --replay-user-messages`: each message is
          one {"type":"user",...} line on stdin. Claude reads it as soon as the tool calls it is running finish (same
          turn); if the turn already ended, it starts the next turn in the same process. Each turn ends with a
          "result" line whose user_message_uuids say which messages it answered. The run ends when every message
          sent was answered: then stdin is closed and Claude exits.
  pi      `pi --mode rpc`: the first message is {"type":"prompt"}, later ones {"type":"steer"} (delivered after the
          current tool calls, before the next model call). The run ends at agent_settled (or agent_end with nothing
          queued) once every steer was delivered.

Protocol with the board (the same as codex_runner.py):
  the board drops <steer_dir>/<message id>.json = {"id", "text"}; the runner answers on stdout with
  {"type": "board.steered", "id": ..., "ok": true|false, "error": ...}. ok=false means "too late": the board queues
  the message for the next run. The board creates stop_file to stop: the runner interrupts softly and ends.
stdout: Claude's own stream-json lines unchanged (the board already reads them); Pi's events translated into the
`codex exec --json` lines the board reads (item.started / item.completed / turn.completed).
"""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid

OUT_LOCK = threading.Lock()
EXIT_WAIT = float(os.environ.get("BOARD_RUNNER_EXIT_S") or 60)   # how long the agent may take to exit after its answer
# the board reads the log as UTF-8; on Windows a redirected stdout would otherwise use the ANSI code page and fail on
# (or garble) any character outside it
sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]


def emit_line(s):
    with OUT_LOCK:
        sys.stdout.write(s if s.endswith("\n") else s + "\n")
        sys.stdout.flush()


def emit(ev):
    emit_line(json.dumps(ev, ensure_ascii=True))


class TooLate(Exception):
    """The run is ending: the message can't go into it any more."""


class Adapter:
    """What every engine gives the runner: start(text), steer(id, text), on_line(line), stop(). `finished` is set
    when the agent is idle and every message it was given has been taken in; the runner then closes stdin."""

    def __init__(self, proc):
        self.proc = proc
        self.lock = threading.Lock()
        self.closing = False
        self.finished = threading.Event()

    def write(self, obj):
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def finish(self):
        """Called with self.lock held: no message is taken in from here on."""
        self.closing = True
        self.finished.set()

    def close_input(self):
        with self.lock:
            self.closing = True
        try:
            self.proc.stdin.close()
        except OSError:
            pass


class ClaudeAdapter(Adapter):
    def __init__(self, proc):
        super().__init__(proc)
        self.sent, self.answered = [], set()

    @staticmethod
    def argv(argv):
        argv = list(argv)
        if "--input-format" not in argv:
            argv += ["--input-format", "stream-json"]
        if "--replay-user-messages" not in argv:
            argv += ["--replay-user-messages"]
        if "--output-format" not in argv:
            argv += ["--output-format", "stream-json", "--verbose"]
        return argv

    def _user(self, text):
        u = str(uuid.uuid4())
        self.write({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                    "parent_tool_use_id": None, "session_id": "", "uuid": u})
        self.sent.append(u)

    def start(self, text):
        with self.lock:
            self._user(text)

    def steer(self, mid, text):
        with self.lock:
            if self.closing:
                raise TooLate("the turn had ended")
            self._user(text)

    def on_line(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        try:
            emit_line(line)                          # Claude's own lines go to the board's log unchanged
        except (UnicodeError, ValueError):
            # the same JSON in plain ASCII (\uXXXX escapes): the board still gets the line, the answer included
            emit_line(json.dumps(ev, ensure_ascii=True) if ev is not None else line.encode("ascii", "replace").decode())
        if not isinstance(ev, dict):
            return
        if ev.get("type") == "user" and ev.get("isReplay") and ev.get("uuid"):
            with self.lock:
                self.answered.add(ev["uuid"])        # taken into the conversation (answered by this or the next result)
        elif ev.get("type") == "result":
            with self.lock:
                self.answered.update(ev.get("user_message_uuids") or [])
                if all(u in self.answered for u in self.sent):
                    self.finish()                    # nothing it was given is still waiting: the run is over

    def stop(self):
        try:
            self.write({"type": "control_request", "request_id": "board-stop-" + uuid.uuid4().hex[:6],
                        "request": {"subtype": "interrupt"}})
        except OSError:
            pass
        self.close_input()


class PiAdapter(Adapter):
    def __init__(self, proc):
        super().__init__(proc)
        self.waiting = {}                            # steer request id -> Event; answered by a "response" line
        self.replies = {}
        self.undelivered = []                        # steer texts not yet seen as a user message in the conversation
        self.queue_empty = True
        self.ended_at = None
        self.final = None
        self.cost = 0.0                              # the run's cost in USD: Pi gives it per assistant message
        self.compact = ""                            # the "compact" button: compact with this prompt, then end
        threading.Thread(target=self._settle_watch, daemon=True).start()

    @staticmethod
    def argv(argv):
        argv = list(argv)
        if "--mode" not in argv:
            argv += ["--mode", "rpc"]
        return argv

    def start(self, text):
        with self.lock:
            if self.compact:
                self.write({"id": "board-compact", "type": "compact", "customInstructions": self.compact})
            else:
                self.write({"id": "board-start", "type": "prompt", "message": text})

    def steer(self, mid, text):
        rid = "board-steer-" + str(mid)
        ev = threading.Event()
        with self.lock:
            if self.closing:
                raise TooLate("the turn had ended")
            self.waiting[rid] = ev
            self.undelivered.append(text)
            self.ended_at = None                     # a steer is on its way: don't end the run under it
            self.write({"id": rid, "type": "steer", "message": text})
        if not ev.wait(30):
            raise TooLate("pi did not confirm the message")
        r = self.replies.pop(rid, {})
        if not r.get("success"):
            with self.lock:
                if text in self.undelivered:
                    self.undelivered.remove(text)
            raise TooLate(str(r.get("error") or "pi refused the message")[:200])

    @staticmethod
    def _text(msg):
        c = msg.get("content")
        if isinstance(c, str):
            return c
        return "".join(x.get("text", "") for x in (c or []) if isinstance(x, dict) and x.get("type") == "text")

    def on_line(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        ty = ev.get("type")
        if ty == "response" and ev.get("id") in self.waiting:
            self.replies[ev["id"]] = ev
            self.waiting.pop(ev["id"]).set()
        elif ty == "response" and ev.get("id") == "board-compact":
            emit({"type": "board.compacted", "ok": bool(ev.get("success"))})
            with self.lock:
                self.finish()
        elif ty == "response" and ev.get("id") == "board-start" and not ev.get("success"):
            emit({"type": "turn.failed", "error": str(ev.get("error"))[:300]})
            with self.lock:
                self.finish()
        elif ty == "queue_update":
            with self.lock:
                self.queue_empty = not (ev.get("steering") or ev.get("followUp"))
        elif ty == "agent_start":
            with self.lock:
                self.ended_at = None
        elif ty == "message_end":
            m = ev.get("message") or {}
            if m.get("role") == "user":
                with self.lock:
                    t = self._text(m)
                    if t in self.undelivered:
                        self.undelivered.remove(t)
            elif m.get("role") == "assistant":
                try:
                    self.cost += float(((m.get("usage") or {}).get("cost") or {}).get("total") or 0)
                except (TypeError, ValueError, AttributeError):
                    pass
                text = self._text(m).strip()
                if m.get("stopReason") == "error" and not text:
                    # the model's error is the answer the user sees: a run that ends on it is not a silent failure
                    text = "the run ended with an error: " + str(m.get("errorMessage") or "unknown")[:500]
                if text:
                    self.final = text
                    emit({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        elif ty == "tool_execution_start":
            a = ev.get("args") or {}
            emit({"type": "item.started", "item": {"type": "command_execution",
                                                   "command": a.get("command") or ev.get("toolName") or "tool"}})
        elif ty in ("agent_end", "agent_settled"):
            with self.lock:
                if ty == "agent_settled" and not self.undelivered:
                    self.finish()
                elif not ev.get("willRetry"):
                    self.ended_at = time.monotonic()

    def _settle_watch(self):
        """Pi versions without agent_settled: agent_end, nothing queued, no steer on its way, and 2 s of quiet."""
        while not self.finished.is_set():
            time.sleep(0.25)
            with self.lock:
                if self.ended_at and time.monotonic() - self.ended_at > 2 and self.queue_empty \
                        and not self.undelivered and not self.waiting:
                    self.finish()

    def stop(self):
        try:
            self.write({"type": "abort"})
        except OSError:
            pass
        time.sleep(1)
        self.close_input()


ADAPTERS = {"claude": ClaudeAdapter, "pi": PiAdapter}


def take_steers(steer_dir, adapter):
    for f in sorted(steer_dir.glob("*.json")):
        try:
            req = json.loads(f.read_text(encoding="utf-8"))
            f.rename(f.with_suffix(".taken"))
        except (OSError, ValueError):
            continue
        try:
            adapter.steer(req.get("id"), req["text"])
            emit({"type": "board.steered", "id": req.get("id"), "ok": True})
        except (TooLate, OSError, KeyError) as e:
            emit({"type": "board.steered", "id": req.get("id"), "ok": False, "error": str(e)[:200]})


def run(cfg):
    engine = cfg.get("engine")
    if engine not in ADAPTERS:
        emit({"type": "turn.failed", "error": f"unknown engine {engine!r}"})
        return 1
    if pathlib.Path(str(cfg["argv"][0])).suffix.lower() in (".cmd", ".bat"):
        # cmd.exe would read its own meaning into the arguments: the board never starts a .cmd/.bat agent
        emit({"type": "turn.failed", "error": f"{engine} is a .cmd/.bat script"})
        return 1
    steer_dir = pathlib.Path(cfg["steer_dir"])
    steer_dir.mkdir(parents=True, exist_ok=True)
    stop_file = pathlib.Path(cfg["stop_file"])
    cls = ADAPTERS[engine]
    if cfg.get("compact") and engine != "pi":
        emit({"type": "turn.failed", "error": f"the runner can't compact a {engine} conversation"})
        return 1
    env = dict(os.environ)
    for k in ("CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "BOARD_SESSION"):
        env.pop(k, None)
    proc = subprocess.Popen(cls.argv(cfg["argv"]), cwd=cfg.get("cwd") or None, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True, encoding="utf-8",
                            errors="replace", bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    ad = cls(proc)
    if cfg.get("compact"):
        ad.compact = str(cfg.get("compact_prompt") or "Summarize the conversation so far.")

    def reader():
        # this thread must never die while the agent runs: a dead reader leaves the agent blocked on a full pipe and
        # the run "working" forever (6 Dec: a character the console code page couldn't encode killed it). A line
        # that fails is noted and skipped; whatever happens, the run is finished at the end
        try:
            for line in proc.stdout:
                if not line.strip():
                    continue
                try:
                    ad.on_line(line)
                except Exception as e:
                    try:
                        emit({"type": "board.note", "text": f"runner skipped a line: {type(e).__name__}: {str(e)[:200]}"})
                    except Exception:
                        pass
        finally:
            with ad.lock:
                ad.finish()                        # the agent went away
    rd = threading.Thread(target=reader, daemon=True)
    rd.start()
    stopped = False
    try:
        ad.start(cfg.get("text") or "")
        while not ad.finished.is_set():
            take_steers(steer_dir, ad)
            if stop_file.exists() and not stopped:
                stopped = True
                ad.stop()
            ad.finished.wait(0.4)
    except OSError as e:
        emit({"type": "board.note", "text": f"runner: {type(e).__name__}: {str(e)[:200]}"})
    ad.close_input()                               # Claude / Pi end once their input is closed
    # the run's answer is in: the board closes the run from here even if the agent's process lingers (its watchdog
    # ends it after a while), so what is queued next never waits behind a process that has nothing left to say
    emit({"type": "board.finished", "stopped": stopped})
    deadline = time.monotonic() + EXIT_WAIT        # Claude may finish background work first, briefly
    while proc.poll() is None and time.monotonic() < deadline:
        take_steers(steer_dir, ad)                 # what arrives too late is queued again by the board, at once
        time.sleep(0.4)
    if proc.poll() is None:
        emit({"type": "board.note", "text": f"the agent had not exited {int(EXIT_WAIT)} s after its last answer: ended"})
        proc.kill()
    take_steers(steer_dir, ad)
    rd.join(10)
    if engine == "pi":
        emit({"type": "turn.completed", "status": "interrupted" if stopped else "completed",
              "total_cost_usd": round(ad.cost, 6)})
    return 0


if __name__ == "__main__":
    raise SystemExit(run(json.load(open(sys.argv[1], encoding="utf-8"))))
