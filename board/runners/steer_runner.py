"""One Claude Code, Pi or Antigravity run for the board that the user can steer while it works (Codex has codex_runner.py).

Started detached by the board:  python -I board/runners/steer_runner.py <run.json>
run.json: {engine: "claude" | "pi" | "antigravity", argv: [...], cwd, text, steer_dir, stop_file}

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
  antigravity  `agy --input-format stream-json --output-format stream-json -p=`: each message is one {"event":"user"}
          line, run as its own turn after the one before; the run ends when every message has its "result".

Protocol with the board (the same as codex_runner.py):
  the board drops <steer_dir>/<message id>.json = {"id", "text"}; the runner answers on stdout with
  {"type": "board.steered", "id": ..., "ok": true|false, "error": ...}. ok=false means "too late": the board queues
  the message for the next run. The board creates stop_file to stop: the runner interrupts softly and ends.
stdout: Claude's own stream-json lines unchanged (the board already reads them); Pi's events translated into the
`codex exec --json` lines the board reads (item.started / item.completed / turn.completed); agy's the same way.
"""
import logging
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # started with -I: the board's folder, above board/runners/
from board.engines.base import json_line, kill_child_tree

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
    emit_line(json_line(ev))


QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")


def shell_writes(cmd, writes, raw=""):
    """Does this shell command change files? `writes` is matched with its quoted text blanked out (a ">" in a grep
    pattern or a script is no redirect), `raw` against the whole command (a script that opens a file to write)."""
    try:
        return bool((writes and re.search(writes, QUOTED.sub("Q", cmd))) or (raw and re.search(raw, cmd)))
    except re.error:
        return False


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
        self.proc.stdin.write(json_line(obj) + "\n")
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
        # Opus plans, Sonnet executes (run.json "switch_model": {"to": model, "at": [tool names], "from": model}): at
        # the first of those tool calls Claude Code is told to go on on the other model (its set_model control
        # request, as the Agent SDK's setModel sends it); its next model call already runs on it
        self.switch, self.switch_id = None, ""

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
            # Retry with isolated UTF-16 code units replaced.
            emit_line(json_line(ev) if ev is not None else line.encode("ascii", "replace").decode())
        if not isinstance(ev, dict):
            return
        if self.switch and ev.get("type") == "assistant":
            if any(self._edits(c) for c in (ev.get("message") or {}).get("content") or []):
                self._switch_model()
        elif self.switch is not None and self.switch_id and ev.get("type") == "control_response":
            r = ev.get("response") or {}
            if r.get("request_id") == self.switch_id:
                self.switch_id = ""
                if r.get("subtype") == "success":
                    emit({"type": "board.model", "from": self.switch.get("from") or "",
                          "model": (r.get("response") or {}).get("model") or self.switch.get("to")})
                else:
                    emit({"type": "board.note", "text": "runner: the model switch was refused: "
                          + str(r.get("error") or "")[:200]})
                self.switch = None
        if ev.get("type") == "user" and ev.get("isReplay") and ev.get("uuid"):
            with self.lock:
                self.answered.add(ev["uuid"])        # taken into the conversation (answered by this or the next result)
        elif ev.get("type") == "result":
            with self.lock:
                self.answered.update(ev.get("user_message_uuids") or [])
                if all(u in self.answered for u in self.sent):
                    self.finish()                    # nothing it was given is still waiting: the run is over

    def _edits(self, c):
        """A tool call that changes files: an edit tool ("at"), or a shell command ("shell") whose text writes
        ("writes", a regular expression: sed -i, a redirect, a heredoc, Set-Content, git commit ...)."""
        if self.switch is None or not (isinstance(c, dict) and c.get("type") == "tool_use"):
            return False
        if c.get("name") in (self.switch.get("at") or []):
            return True
        if c.get("name") in (self.switch.get("shell") or []):
            return shell_writes(str((c.get("input") or {}).get("command") or ""), self.switch.get("writes") or "",
                                self.switch.get("writes_raw") or "")
        return False

    def _switch_model(self):
        with self.lock:
            if self.switch is None or self.switch_id or self.closing:
                return
            self.switch_id = "board-model-" + uuid.uuid4().hex[:6]
            try:
                self.write({"type": "control_request", "request_id": self.switch_id,
                            "request": {"subtype": "set_model", "model": self.switch.get("to")}})
            except OSError:
                self.switch, self.switch_id = None, ""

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
            # Pi's own word on the model and thinking level it runs with (it can differ from --thinking: a model
            # takes only the levels it has); the board's run ledger records it (board.engine)
            self.write({"id": "board-state", "type": "get_state"})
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

    def _usage(self, m: dict) -> None:
        """One model call's tokens, for the board's run ledger (board.usage): new input, cache writes, output, cache
        reads and the dollars Pi's provider reported."""
        u = m.get("usage") if isinstance(m.get("usage"), dict) else {}
        if not u:
            return
        try:
            cost = (u.get("cost") or {}).get("total")
            emit({"type": "board.usage",
                  "model": "/".join(str(x) for x in (m.get("provider"), m.get("model")) if x),
                  "in": int(u.get("input") or 0), "cw": int(u.get("cacheWrite") or 0), "out": int(u.get("output") or 0),
                  "cr": int(u.get("cacheRead") or 0), **({"usd": float(cost)} if isinstance(cost, (int, float)) else {})})
        except (TypeError, ValueError, AttributeError):
            pass

    def on_line(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        ty = ev.get("type")
        if ty == "response" and ev.get("id") in self.waiting:
            self.replies[ev["id"]] = ev
            self.waiting.pop(ev["id"]).set()
        elif ty == "response" and ev.get("id") == "board-state":
            data = value if isinstance(value := ev.get("data"), dict) else {}
            m = value if isinstance(value := data.get("model"), dict) else {}
            model = "/".join(str(x) for x in (m.get("provider"), m.get("id")) if x)
            emit({"type": "board.engine", "engine": "pi", "model": model, "effort": str(data.get("thinkingLevel") or "")})
        elif ty == "response" and ev.get("id") == "board-compact":
            emit({"type": "board.compacted", "ok": bool(ev.get("success"))})
            with self.lock:
                self.finish()
        elif ty == "response" and ev.get("id") == "board-start" and not ev.get("success"):
            emit({"type": "turn.failed", "error": str(ev.get("error"))[:300]})
            with self.lock:
                self.finish()
        elif ty == "auto_compaction_end" and not ev.get("aborted"):
            emit({"type": "auto_compaction_end"})    # Pi compacted on its own: the board must hear it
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
                self._usage(m)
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


class AgyAdapter(Adapter):
    """agy (the Antigravity CLI) in print mode with stream-json in and out: each message is one {"event": "user"} line,
    and agy runs one turn for each, in the order given; every turn ends with a "result" event. The run ends when every
    message sent has its result. agy's events are translated into the `codex exec --json` lines the board reads, and
    its conversation id is passed on (board.session) so the next run resumes it."""

    SHELL = ("run_command",)

    def __init__(self, proc):
        super().__init__(proc)
        self.sent = 0
        self.results = 0
        self.texts: dict[str | None, str] = {}       # step id -> text; None collects chunks without a usable id
        self.last = ""
        self.sid = ""
        self.model = ""                              # the model agy's init event says it runs (the served slug)
        self.errors: list[str] = []                  # what agy wrote on stderr (an auth or quota error says it there)
        self.answered = False                        # agy gave a turn's result: its stderr is no longer the answer
        self.slash = False                           # agy expands a message starting with /name (no --disable-slash-commands)

    @staticmethod
    def argv(argv):
        return list(argv)

    def _user(self, text):
        if self.slash and str(text or "").lstrip().startswith("/"):
            text = "The user's message: " + str(text)   # text, never an agy slash command (it could leave plan mode)
        self.write({"event": "user", "message": {"content": text}})
        self.sent += 1

    def start(self, text):
        with self.lock:
            self._user(text)

    def steer(self, mid, text):
        with self.lock:
            if self.closing:
                raise TooLate("the turn had ended")
            self._user(text)                         # agy takes it as its next turn, in the same conversation

    def _said(self, text):
        text = (text or "").strip()
        if text and text != self.last:
            self.last = text
            emit({"type": "item.completed", "item": {"type": "agent_message", "text": text}})

    def on_line(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        kind = ev.get("event")
        body = value if isinstance(value := ev.get(kind), dict) else {}
        sid = body.get("conversation_id") or ev.get("conversation_id")
        if kind == "init" and body.get("model"):
            self.model = str(body["model"])
        if sid and sid != self.sid:
            self.sid = sid
            emit({"type": "board.session", "engine": "antigravity", "id": sid,
                  "model": (body.get("model") if kind == "init" else "") or ""})
        if kind == "step_update":
            step, state, ty = body.get("step_index"), body.get("state"), body.get("step_type")
            if ty == "agent_response":
                # Preserve text even when the CLI omits the index or sends a different JSON type.
                # Numeric string and integer indexes identify the same step.
                step = str(step) if isinstance(step, (int, str)) else None
                self.texts[step] = self.texts.get(step, "") + str(body.get("text_delta") or "")
                if state == "DONE":
                    self._said(self.texts.pop(step, ""))
            elif ty == "tool" and state == "ACTIVE":
                info = body.get("tool_info") or {}
                args = info.get("parameters") or {}
                name = str(body.get("tool_name") or info.get("name") or "tool")
                cmd = args.get("CommandLine") if name in self.SHELL else ""
                emit({"type": "item.started", "item": {"type": "command_execution", "command": cmd or name}})
            elif ty == "tool" and state == "DONE" and any(w in str(body.get("tool_name") or "") for w in ("write", "edit")):
                emit({"type": "item.completed", "item": {"type": "file_change"}})
        elif kind == "result":
            u = body.get("usage") or {}
            status = str(body.get("status") or "")
            if status and status != "SUCCESS":
                err = body.get("error")
                err = err.get("message") if isinstance(err, dict) else err
                # always in the runners' own error form: only that is read as an account notice (continuity)
                self._said("the run ended with an error: " + str(err or body.get("response") or status)[:500])
            else:
                self._said(body.get("response") or "".join(self.texts.values()))
            self.answered = True
            self.last = ""                           # reset per-turn dedup so a later steered turn's reply isn't dropped
            self.texts.clear()                       # no partial text leaks into the next turn
            # agy's result.usage is the whole conversation's running total, not this turn's: say so, with the session,
            # so the board keeps the last total and subtracts the previous run's instead of adding every turn again
            emit({"type": "turn.completed", "model": self.model, "cumulative": True, "session": self.sid or "", "usage": {
                "input_tokens": int(u.get("input_tokens") or 0) + int(u.get("cache_read_tokens") or 0),
                "cached_input_tokens": int(u.get("cache_read_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0),
                "reasoning_output_tokens": int(u.get("thinking_tokens") or 0)}})
            with self.lock:
                self.results += 1
                if self.results >= self.sent:
                    self.finish()                    # every message it was given has its answer

    def on_err(self, line):
        line = line.strip()
        if line:
            self.errors.append(line)
            del self.errors[:-20]

    def ended(self):
        """agy went away: when it gave no answer at all, what it said on stderr is the run's answer (an auth or quota
        error comes there), so the run doesn't end silent. Never after an answer: a warning agy printed at startup
        ("--mode plan has no effect ...", 26-27 Dec) replaced every review's VERDICT with "the run ended with an error"."""
        if not self.answered and not self.last and self.errors:
            self._said("the run ended with an error: " + " ".join(self.errors)[-500:])

    def stop(self):
        self.close_input()                           # agy ends after the turn it is in; the runner kills it after EXIT_WAIT
        time.sleep(1)
        try:
            kill_child_tree(self.proc)
        except OSError:
            pass


class FixtureAdapter(AgyAdapter):
    """Standalone fixture_agent.py replay CLI: same stream-JSON wire format as AgyAdapter, with live commentary
    updates during chunk streaming, raw pass-through on malformed JSONL (exercising runs.py resilience), and
    unmasked mid-turn exits so chaos crashes register cleanly as brokeOff failures."""

    def on_line(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            # Forward malformed/partial JSONL lines so runs.py also exercises malformed-log tolerance.
            emit_line(line)
            return
        if not isinstance(ev, dict):
            return
        if ev.get("type") in ("rate_limit_event", "event_msg") or ev.get("method") == "account/rateLimits/updated":
            emit_line(line)                          # a provider's usage line, as Claude's and Codex's own CLIs write it
            return
        kind = ev.get("event")
        body = value if isinstance(value := ev.get(kind), dict) else {}
        sid = body.get("conversation_id") or ev.get("conversation_id")
        if sid and sid != self.sid:
            self.sid = sid
            emit({"type": "board.session", "engine": "fixture-agent", "id": sid,
                  "model": (body.get("model") if kind == "init" else "") or ""})
        if kind == "step_update":
            step, state, ty = body.get("step_index"), body.get("state"), body.get("step_type")
            if ty == "agent_response":
                step_key = str(step) if isinstance(step, (int, str)) else None
                delta = str(body.get("text_delta") or "")
                self.texts[step_key] = self.texts.get(step_key, "") + delta
                if delta.strip():
                    emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary",
                                                             "text": delta.strip()[:400]}})
            elif ty == "tool" and state == "ACTIVE":
                info = body.get("tool_info") or {}
                t_args = info.get("parameters") or {}
                name = str(body.get("tool_name") or info.get("name") or "tool")
                cmd = t_args.get("CommandLine") if name in self.SHELL else ""
                emit({"type": "item.started", "item": {"type": "command_execution", "id": str(step or name),
                                                       "command": cmd or name}})
            elif ty == "tool" and state == "DONE":
                emit({"type": "item.completed", "item": {"type": "command_execution", "id": str(step or "tool")}})
                if any(w in str(body.get("tool_name") or "") for w in ("write", "edit")):
                    emit({"type": "item.completed", "item": {"type": "file_change"}})
        elif kind == "result":
            u = body.get("usage") or {}
            status = str(body.get("status") or "")
            if status and status != "SUCCESS":
                err = body.get("error")
                err = err.get("message") if isinstance(err, dict) else err
                self._said("the run ended with an error: " + str(err or body.get("response") or status)[:500])
            else:
                self._said(body.get("response") or "".join(self.texts.values()))
            self.last = ""
            self.texts.clear()
            emit({"type": "turn.completed", "total_cost_usd": 0.0, "usage": {
                "input_tokens": int(u.get("input_tokens") or 0) + int(u.get("cache_read_tokens") or 0),
                "cached_input_tokens": int(u.get("cache_read_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0)}})
            with self.lock:
                self.results += 1
                if self.results >= self.sent:
                    self.finish()

    def ended(self):
        """Mid-turn crash/disconnect: leave final unset so Board records brokeOff=True instead of faking an answer."""
        if self.results < self.sent and self.errors:
            emit({"type": "board.note", "text": "fixture stderr: " + " ".join(self.errors)[-300:]})


ADAPTERS: dict[str, type[ClaudeAdapter] | type[PiAdapter] | type[AgyAdapter] | type[FixtureAdapter]] = {
    "claude": ClaudeAdapter,
    "pi": PiAdapter,
    "antigravity": AgyAdapter,
    "fixture-agent": FixtureAdapter,
}


def take_steers(steer_dir, adapter, stop_file=None):
    stopping = bool(stop_file and stop_file.exists())
    for f in sorted(steer_dir.glob("*.json")):
        try:
            req = json.loads(f.read_text(encoding="utf-8"))
            inflight = f.with_suffix(".inflight")
            f.rename(inflight)
        except (OSError, ValueError):
            continue
        try:
            if stopping or (stop_file and stop_file.exists()):
                raise TooLate("the run is stopping")
            adapter.steer(req.get("id"), req["text"])
            inflight.rename(inflight.with_suffix(".taken"))
            emit({"type": "board.steered", "id": req.get("id"), "ok": True})
        except (TooLate, OSError, KeyError) as e:
            try:
                inflight.rename(inflight.with_suffix(".rejected"))
            except OSError:
                pass
            emit({"type": "board.steered", "id": req.get("id"), "ok": False, "error": str(e)[:200]})


HOOK_CHANGED = ("the run was stopped: the board's check of its tool calls (its hook file) was changed while it ran. "
                "Nothing after that change was let through; the user decides how to go on.")


class HookGuard:
    """The hook file of an Antigravity run (the board's check of every tool call, engines/antigravity.py gate): agy reads it again
    while it runs, so a run that rewrites it would turn the check off. On Windows the runner holds the file and its two
    folders open for the whole run, sharing them for reading only: nobody can write, delete or rename them. On every
    system the runner also compares the file with what it was at the start, and stops the run when it changed."""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.data = self.path.read_bytes()             # missing: OSError, and the run doesn't start
        self.handles = []
        if sys.platform == "win32":
            self._hold()

    def _hold(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows hook handles unavailable")
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        generic_read, share_read, share_write, open_existing, backup = 0x80000000, 1, 2, 3, 0x02000000
        # the file: others may read it (agy does), never write or delete it; its folders: never deleted or renamed
        for p, share, flags in ((self.path, share_read, 0), (self.path.parent, share_read | share_write, backup),
                                (self.path.parent.parent, share_read | share_write, backup)):
            h = k32.CreateFileW(str(p), generic_read, share, None, open_existing, flags, None)
            if h in (None, wintypes.HANDLE(-1).value):
                raise OSError(ctypes.get_last_error(), f"can't hold {p}")
            self.handles.append((k32, h))

    def changed(self):
        try:
            return self.path.read_bytes() != self.data
        except OSError:
            return True

    def close(self):
        for k32, h in self.handles:
            k32.CloseHandle(h)
        self.handles = []


def hook_file(argv):
    """The hook file an Antigravity run's arguments name (--add-dir <the run's hook folder>), or ''."""
    for i, a in enumerate(argv[:-1]):
        if a == "--add-dir" and pathlib.Path(str(argv[i + 1])).name == "agy-gate":
            return str(pathlib.Path(str(argv[i + 1])) / ".agents" / "hooks.json")
    return ""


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
    for k in ("CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "BOARD_SESSION", "BOARD_SESSION_FILE",
              "CODEX_WINDOWS_REGISTERED_CORE", "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", "CODEX_SANDBOX",
              "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
              "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_WORK_DESKTOP"):
        env.pop(k, None)
    guard = None
    if engine == "antigravity":
        # its hook file is the board's check of every tool call: held and watched for the whole run (HookGuard). A run
        # whose hook file is missing or can't be held never starts: it would run unchecked
        try:
            guard = HookGuard(hook_file(cfg["argv"]) or "missing-hook-file")
        except OSError as e:
            emit({"type": "item.completed", "item": {"type": "agent_message", "text": "the run ended with an error: "
                  f"the board's check of its tool calls could not be set up ({type(e).__name__}), so it did not start"}})
            emit({"type": "board.finished", "stopped": False})
            return 1
    errs = hasattr(cls, "on_err")                   # agy says an auth or quota error on stderr: the runner reads it
    proc = subprocess.Popen(cls.argv(cfg["argv"]), cwd=cfg.get("cwd") or None, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE if errs else subprocess.DEVNULL, env=env,
                            text=True, encoding="utf-8", errors="replace", bufsize=1,
                            start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    ad = cls(proc)
    if type(ad) is AgyAdapter:                      # the fixture CLI expands nothing
        ad.slash = "--disable-slash-commands" not in [str(a) for a in cfg["argv"]]
    if errs:
        def err_reader():
            try:
                if proc.stderr is None:
                    return
                for line in proc.stderr:
                    if isinstance(ad, AgyAdapter):
                        ad.on_err(line)
            except (OSError, ValueError):
                pass
        threading.Thread(target=err_reader, daemon=True).start()
    if isinstance(ad, PiAdapter) and cfg.get("compact"):
        ad.compact = str(cfg.get("compact_prompt") or "Summarize the conversation so far.")
    if isinstance(ad, ClaudeAdapter) and isinstance(cfg.get("switch_model"), dict) and cfg["switch_model"].get("to"):
        argv = list(cfg["argv"])
        ad.switch = dict(cfg["switch_model"], **{"from": argv[argv.index("--model") + 1] if "--model" in argv[:-1] else ""})

    def reader():
        # this thread must never die while the agent runs: a dead reader leaves the agent blocked on a full pipe and
        # the run "working" forever (6 Dec: a character the console code page couldn't encode killed it). A line
        # that fails is noted and skipped; whatever happens, the run is finished at the end
        try:
            if proc.stdout is None:
                return
            for line in proc.stdout:
                if not line.strip():
                    continue
                try:
                    ad.on_line(line)
                except Exception as e:
                    try:
                        emit({"type": "board.note", "text": f"runner skipped a line: {type(e).__name__}: {str(e)[:200]}"})
                    except Exception as error:
                        logging.getLogger(__name__).warning("reader failed (%s)", type(error).__name__)
        finally:
            if errs:
                try:
                    time.sleep(0.5)                # the last stderr lines
                    if isinstance(ad, AgyAdapter):
                        ad.ended()
                except Exception as error:
                    logging.getLogger(__name__).warning("reader failed (%s)", type(error).__name__)
            with ad.lock:
                ad.finish()                        # the agent went away
    rd = threading.Thread(target=reader, daemon=True)
    rd.start()
    hook_changed = threading.Event()
    hook_watcher = None
    if guard is not None:
        def watch_hook():
            while proc.poll() is None:
                if guard.changed():
                    hook_changed.set()               # publish before killing: reader EOF can finish the adapter
                    kill_child_tree(proc)                    # at once: the next tool call would pass unchecked
                    if isinstance(ad, AgyAdapter):
                        ad._said(HOOK_CHANGED)
                    with ad.lock:
                        ad.finish()
                    return
                time.sleep(0.05)
        hook_watcher = threading.Thread(target=watch_hook, daemon=True)
        hook_watcher.start()
    stopped = False
    try:
        ad.start(cfg.get("text") or "")
        while not ad.finished.is_set():
            if stop_file.exists() and not stopped:
                stopped = True
                take_steers(steer_dir, ad, stop_file=stop_file)
                try:
                    ad.stop()
                    ad.finished.wait(2)
                finally:
                    kill_child_tree(proc)
                break
            take_steers(steer_dir, ad, stop_file=stop_file)
            ad.finished.wait(0.4)
    except KeyboardInterrupt:
        stopped = True
        kill_child_tree(proc)
    except OSError as e:
        emit({"type": "board.note", "text": f"runner: {type(e).__name__}: {str(e)[:200]}"})
    ad.close_input()                               # Claude / Pi end once their input is closed
    if hook_watcher is not None and hook_changed.is_set():
        # Killing the child can wake the reader before the watcher emits its security notice.
        # Let both finish before the terminal event, or the daemon watcher can lose the notice on exit.
        hook_watcher.join()
        rd.join(10)
    # the run's answer is in: the board closes the run from here even if the agent's process lingers (its watchdog
    # ends it after a while), so what is queued next never waits behind a process that has nothing left to say
    emit({"type": "board.finished", "stopped": stopped})
    deadline = time.monotonic() + EXIT_WAIT        # Claude may finish background work first, briefly
    while proc.poll() is None and time.monotonic() < deadline:
        take_steers(steer_dir, ad, stop_file=stop_file)   # what arrives too late is queued again by the board, at once
        time.sleep(0.4)
    if proc.poll() is None:
        emit({"type": "board.note", "text": f"the agent had not exited {int(EXIT_WAIT)} s after its last answer: ended"})
        kill_child_tree(proc)
    take_steers(steer_dir, ad, stop_file=stop_file)
    rd.join(10)
    if guard is not None:
        guard.close()
    if isinstance(ad, PiAdapter):
        emit({"type": "turn.completed", "status": "interrupted" if stopped else "completed",
              "total_cost_usd": round(ad.cost, 6)})
    return 0


if __name__ == "__main__":
    raise SystemExit(run(json.load(open(sys.argv[1], encoding="utf-8"))))
