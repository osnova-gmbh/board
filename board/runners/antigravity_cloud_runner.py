"""Subscription Remote Agents: native CLI creates the cloud session; ACP carries actual work and replies.

Print mode cannot run remotely. The small interactive bootstrap never gets the task, only a no-tools handshake.
Its private log must identify BACKEND_TYPE_REMOTE_AICODE before ACP may load it. No terminal screen scraping,
private HTTP API, automatic folder trust, API-key billing or local execution fallback.
"""
import io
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
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # started with -I: the board's folder, above board/runners/
from board.engines.base import json_line, kill_child_tree

REMOTE = re.compile(r"Created conversation ([0-9a-f-]{36}) \(backend=BACKEND_TYPE_REMOTE_AICODE\)")
RESUME = re.compile(r"--conversation=([0-9a-f-]{36})")
ANSI = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])")
ONBOARDING_PROMPTS = ("Choose your color scheme:", "Terms of Service & Data Use")
PROVIDER, CLI = "antigravity", "agy"


def emit(event: dict[str, Any]) -> None:
    print(json_line(event), flush=True)


def finish(child: subprocess.Popen[str]) -> None:
    kill_child_tree(child)
    child.wait(timeout=5)


class Terminal:
    """A private terminal, without opening a desktop window or accepting any trust/permission dialog."""

    def __init__(self, args: list[str], cwd: str, env: dict[str, str]):
        self.proc: Any
        self.fd: int                     # POSIX only; the Windows branch owns a ConPTY handle instead
        if sys.platform == "win32":
            from winpty import PtyProcess
            self.proc = PtyProcess.spawn(args, cwd=cwd, env=env, dimensions=(40, 200))
        else:
            import pty
            self.fd, slave = pty.openpty()
            try:
                self.proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                                             text=True, start_new_session=True)
            finally:
                os.close(slave)

    def read(self) -> str:
        return str(self.proc.read(65536)) if sys.platform == "win32" else os.read(self.fd, 65536).decode("utf-8", errors="replace")

    def write(self, text: str) -> None:
        if sys.platform == "win32":
            self.proc.write(text)
        else:
            os.write(self.fd, text.encode("utf-8"))

    def close(self) -> None:
        if sys.platform == "win32":
            try:
                if self.proc.isalive():
                    subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True, timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                self.proc.close(force=True)
        else:
            finish(self.proc)
            os.close(self.fd)


def terminal_lines(terminal: Terminal, lines: queue.Queue[str | None]) -> None:
    try:
        while chunk := terminal.read():
            lines.put(chunk)
    except (OSError, EOFError):
        pass
    finally:
        lines.put(None)


def bootstrap(cfg: dict[str, Any], env: dict[str, str]) -> tuple[str, str]:
    """Use the CLI's actual resume command: its first diagnostic ID is a provisional ID, never resumable."""
    log = pathlib.Path(cfg["stop_file"]).parent / "cloud-bootstrap.log"
    log.write_text("", encoding="utf-8")      # never accept a session ID left by an earlier process
    marker = "BOARD_REMOTE_READY_" + uuid.uuid4().hex
    prompt = f"Reply exactly {marker}. Do not use tools, inspect files, or change anything."
    args = [cfg[CLI], "--remote-agent", "--prompt-interactive=" + prompt, "--mode", "plan",
            "--log-file", str(log)]
    if cfg.get("cwd"):
        # Scope session-only trust strictly to the thread's folder without altering user settings or accepting TUI prompts.
        # agy checks first-run onboarding from cache/onboarding.json and rejects unknown --settings keys, so only valid
        # session settings are passed here.
        args += ["--settings", json.dumps({"trustedWorkspaces": [cfg["cwd"]]})]
    if cfg.get("environment"):
        args += ["--project", cfg["environment"]]
    terminal = Terminal(args, cfg["cwd"], {**env, "AGY_CLI_GRAPHICS": "off"})
    lines: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=terminal_lines, args=(terminal, lines), daemon=True).start()
    buffer, exiting, busy = "", False, False
    try:
        end = time.monotonic() + 120
        while time.monotonic() < end:
            if pathlib.Path(cfg["stop_file"]).exists():
                raise InterruptedError("stopped before the task was submitted")
            try:
                chunk = lines.get(timeout=.2)
            except queue.Empty:
                continue
            if chunk is None:
                break
            buffer = (buffer + chunk)[-65536:]
            log.with_name("cloud-bootstrap-terminal.txt").write_text(buffer, encoding="utf-8")
            plain = ANSI.sub("", buffer)
            if "Do you trust the contents of this project?" in plain:
                raise RuntimeError(f"Antigravity needs folder trust: open agy --remote-agent in {cfg['cwd']} and approve that folder.")
            if not busy and any(prompt in plain for prompt in ONBOARDING_PROMPTS):
                raise RuntimeError(
                    "Antigravity CLI needs one-time first-run onboarding before cloud startup "
                    "(Choose your color scheme / Terms of Service). Run agy once interactively "
                    "on this host to finish first-run setup (writes ~/.gemini/antigravity-cli/cache/onboarding.json), "
                    "then retry."
                )
            kind = vm_limit_kind(plain)
            if kind:
                line = next((ln for ln in plain.splitlines() if vm_limit_kind(ln) == kind), plain[-600:])
                label = "VM daily limit" if kind == "daily_compute" else "running-environment limit"
                raise RuntimeError(f"Antigravity cloud {label}: " + " ".join(line.split())[:600])
            if "resource_exhausted:" in buffer:
                raise RuntimeError("Antigravity Remote Agents reached its running-environment limit; stop an unused cloud environment and retry.")
            failure = re.search(r"Failed to send message:\s*([^\r\n\x1b]+)", buffer)
            if failure:
                raise RuntimeError("Antigravity cloud: " + failure[1][:600])
            if cfg.get("environment") and "Project Not Found" in buffer:
                raise RuntimeError("Antigravity remote project was not found; refusing its fallback project")
            busy = busy or "esc to cancel" in buffer
            if busy and not exiting and buffer.rfind("? for shortcuts") > buffer.rfind("esc to cancel"):
                # The native cloud client replaces its provisional ID only after the handshake turn. Its idle
                # input hint ends this disposable greeting; actual task completion is always ACP's end_turn.
                for _ in range(2):
                    terminal.write("\x03")
                    time.sleep(.3)
                exiting = True
                buffer = ""              # only the native exit handler's resume command, never text in the greeting
            match = RESUME.search(buffer)
            if exiting and match and REMOTE.search(log.read_text(encoding="utf-8", errors="replace")):
                return match[1], marker
        raise RuntimeError("Antigravity cloud startup did not produce a verified remote session. Open agy --remote-agent "
                           f"in {cfg['cwd']} once to check sign-in, first-run onboarding, and folder trust. Diagnostic log: {log}")
    finally:
        terminal.close()


def exit_code(update: dict[str, Any]) -> Any:
    """The exit code a tool update reports (a command that ran to its end can still have failed), else None."""
    raw = update.get("rawOutput")
    if not isinstance(raw, dict):
        return None
    for key in ("exitCode", "exit_code", "ExitCode"):
        if key in raw:
            code = raw[key]
            return code if type(code) is int else "unknown"
    return None


class ACP:
    """One native client and one outstanding request; restored history never becomes this turn's answer."""

    def __init__(self, cfg: dict[str, Any], env: dict[str, str]):
        self.cfg, self.number = cfg, 0
        self.live = False
        self.turn_usage: dict[str, Any] | None = None      # this turn's usage_update (session/load replays older ones: not live)
        self.context: dict[str, Any] = {}
        self.answer = ""
        self.history = ""
        self.blocked = False
        self.stopping = False
        self.cancel_confirmed = False
        self.commands: set[str] = set()
        self.lines: queue.Queue[str | None] = queue.Queue()
        log = pathlib.Path(cfg["stop_file"]).parent / "cloud-acp.log"
        self.errors = log.with_name("cloud-stderr.log").open("w", encoding="utf-8")
        self.child = subprocess.Popen([cfg[CLI], "acp", "--stdio", "--log-file", str(log)], cwd=cfg["cwd"],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors,
                                      text=True, encoding="utf-8", errors="replace", env=env,
                                      start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if isinstance(self.child.stdin, io.TextIOWrapper):
            self.child.stdin.reconfigure(newline="")
        threading.Thread(target=self.read, daemon=True).start()

    def read(self) -> None:
        try:
            if self.child.stdout:
                for line in self.child.stdout:
                    self.lines.put(line)
        finally:
            self.lines.put(None)

    def send(self, value: dict[str, Any]) -> None:
        if self.child.stdin is None:
            raise RuntimeError("Antigravity ACP has no input stream")
        self.child.stdin.write(json_line({"jsonrpc": "2.0", **value}) + "\n")
        self.child.stdin.flush()

    def next(self, end: float) -> dict[str, Any]:
        while time.monotonic() < end:
            if pathlib.Path(self.cfg["stop_file"]).exists() and not self.live:
                raise InterruptedError("stopped before the task was submitted")
            try:
                line = self.lines.get(timeout=.2)
            except queue.Empty:
                return {}
            if line is None:
                raise RuntimeError("Antigravity ACP disconnected; the remote task may still be running")
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                return event
        raise TimeoutError("Antigravity did not confirm the remote operation")

    def update(self, event: dict[str, Any]) -> None:
        if "id" in event and "method" in event:
            self.blocked = True
            if event["method"] == "session/request_permission":
                options = event.get("params", {}).get("options", [])
                reject = next((o["optionId"] for o in options if o.get("kind") == "reject_once"), None)
                outcome = {"outcome": "selected", "optionId": reject} if reject else {"outcome": "cancelled"}
                self.send({"id": event["id"], "result": {"outcome": outcome}})
            else:
                self.send({"id": event["id"], "error": {"code": -32601, "message": "Local client tools are unavailable"}})
            return
        if event.get("method") != "session/update":
            return
        if event.get("params", {}).get("sessionId") != self.cfg["session"]:
            return
        update = event.get("params", {}).get("update", {})
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            # the turn's usage arrives here and again as session/prompt's result: the same report, counted once (result).
            # `used`/`size` are the context window's fill, not tokens spent
            tu = ((update.get("_meta") or {}).get("antigravity") or {}).get("turnUsage")
            if self.live and isinstance(tu, dict):
                self.turn_usage = tu
                self.context = {"used": update.get("used"), "size": update.get("size")}
            return
        content = update.get("content") or {}
        text = content.get("text", "") if isinstance(content, dict) else ""
        if kind == "agent_message_chunk":
            if self.live:
                self.answer += text
                emit({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
            else:
                self.history += text
        elif self.live and kind in ("tool_call", "tool_call_update"):
            raw = update.get("rawInput")
            raw = raw if isinstance(raw, dict) else {}
            command = raw.get("command") or raw.get("CommandLine") or raw.get("commandLine")
            tool = {"type": "tool_use", "id": update.get("toolCallId"),
                    "name": "Bash" if isinstance(command, str) else update.get("name") or update.get("title") or "tool",
                    "input": {**raw, **({"command": command} if isinstance(command, str) else {})}}
            iid = str(tool["id"] or "")
            new_command = isinstance(command, str) and iid not in self.commands
            if new_command:
                self.commands.add(iid)
            if kind == "tool_call" or new_command:
                emit({"type": "assistant", "message": {"content": [tool]}})
            if update.get("status") in ("completed", "failed"):
                emit({"type": "user", "message": {"content": [{
                    "type": "tool_result", "tool_use_id": tool["id"],
                    "is_error": update.get("status") == "failed" or (
                        exit_code(update) != 0 if iid in self.commands else exit_code(update) not in (None, 0)),
                    "exit_code": exit_code(update),
                }]}})
        elif self.live and kind == "agent_thought_chunk":
            emit({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": ""}]}})

    def request(self, method: str, params: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
        self.number += 1
        number = self.number
        self.send({"id": number, "method": method, "params": params})
        end = time.monotonic() + timeout
        while True:
            if self.live and pathlib.Path(self.cfg["stop_file"]).exists() and not self.stopping:
                self.send({"method": "session/cancel", "params": {"sessionId": self.cfg["session"]}})
                self.stopping, end = True, time.monotonic() + 10
            event = self.next(end)
            if event.get("id") == number and "method" not in event:
                if "error" in event:
                    raise RuntimeError(str(event["error"].get("message") or "Antigravity request failed"))
                result: dict[str, Any] = event.get("result") or {}
                self.cancel_confirmed = self.stopping and result.get("stopReason") == "cancelled"
                return result
            self.update(event)

    def close(self) -> None:
        if self.child.stdin:
            try:
                self.child.stdin.close()
            except OSError:
                pass
        if self.child.poll() is None:
            try:
                self.child.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        if self.child.poll() is None:
            finish(self.child)
        for stream in (self.child.stdout, self.errors):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass


def turn(cfg: dict[str, Any], env: dict[str, str], marker: str) -> int:
    acp = ACP(cfg, env)
    try:
        acp.request("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                  "clientInfo": {"name": "board", "version": "1"}})
        loaded = acp.request("session/load", {"sessionId": cfg["session"], "cwd": cfg["cwd"], "mcpServers": []})
        end = time.monotonic() + 60
        while marker and marker not in acp.history:
            acp.update(acp.next(end))       # verify the bootstrap's nonce from replayed history before sending work
        model = str(cfg.get("model") or "")
        suffix = re.search(r"-(none|low|medium|high|xhigh|max)$", model)
        if model:
            base = model[:suffix.start()] if suffix else model
            loaded = acp.request("session/set_config_option", {"sessionId": cfg["session"], "configId": "model", "value": base}) or loaded
        effort = suffix[1] if suffix else cfg.get("effort")
        effort = "max" if effort == "ultra" else effort
        if effort and any(o.get("id") == "thought_level" for o in loaded.get("configOptions", [])):
            acp.request("session/set_config_option", {"sessionId": cfg["session"], "configId": "thought_level", "value": effort})
        acp.request("session/set_mode", {"sessionId": cfg["session"], "modeId": "plan" if cfg.get("read_only") else "default"})
        acp.live = True
        emit({"type": "board.remote-request", "pending": True})
        result = acp.request("session/prompt", {"sessionId": cfg["session"],
                             "prompt": [{"type": "text", "text": cfg["text"]}]}, timeout=365 * 86400)
        if acp.stopping:
            return 0
        if acp.blocked:
            raise RuntimeError("Antigravity requested permission or a local client tool. It was declined; review it in Antigravity.")
        if result.get("stopReason") != "end_turn":
            raise RuntimeError("Antigravity ended without completing: " + str(result.get("stopReason")))
        usage = result.get("usage") or acp.turn_usage or {}
        in_tok = int(usage.get("inputTokens") or 0)
        out_tok = int(usage.get("outputTokens") or 0)
        cached_tok = int(usage.get("cachedReadTokens") or 0)
        thought_tok = int(usage.get("thoughtTokens") or 0)
        if usage:
            # inputTokens leaves out the cache reads and outputTokens holds the thought tokens already (totalTokens is
            # input + cache reads + output): reported apart, never added again
            emit({"type": "board.usage", "model": model or "", "scope": "delta", "in": in_tok,
                  "cw": int(usage.get("cachedWriteTokens") or 0), "out": out_tok, "cr": cached_tok, "re": thought_tok})
        emit({"type": "result", "is_error": False, "result": acp.answer,
              "usage": {"input_tokens": in_tok, "output_tokens": out_tok,
                        "cache_read_input_tokens": cached_tok, "thought_tokens": thought_tok}})
        return 0
    finally:
        emit({"type": "board.remote-request", "pending": False})
        if pathlib.Path(cfg["stop_file"]).exists():
            emit({"type": "board.cloud-stopped", "provider": PROVIDER, "remote_cancel_confirmed": acp.cancel_confirmed})
        acp.close()


def run(cfg: dict[str, Any]) -> int:
    if pathlib.Path(cfg["stop_file"]).exists():
        return 0
    env = dict(os.environ)
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION"):
        env.pop(key, None)
    marker = ""
    try:
        if not cfg.get("session"):
            cfg["session"], marker = bootstrap(cfg, env)
            vm_launched(cfg)
        if not re.fullmatch(r"[0-9a-f-]{36}", str(cfg["session"])):
            raise ValueError("invalid Antigravity cloud conversation ID")
        emit({"type": "board.cloud", "provider": PROVIDER, "session": cfg["session"], "url": "", "trigger": "",
              "model": cfg.get("model") or "", "env": cfg.get("environment") or "", "tool_events": False})
        return turn(cfg, env, marker)
    except RuntimeError as error:
        replaced = vm_limit(cfg, error)
        if replaced is error:
            raise
        raise replaced from error


def vm_limit_kind(text: str) -> str:
    """board/agy_vm_limit.py's VM-limit kind (daily_compute, concurrent_env or ""), loaded when first needed: the runner
    imports no board module at start."""
    from board import agy_vm_limit
    return agy_vm_limit.classify_vm_limit(text)


def vm_launched(cfg: dict[str, Any]) -> None:
    """A verified remote session is a cloud VM launched today (board/agy_vm_limit.py counts it per Pacific day)."""
    if not cfg.get("vm_usage_file"):
        return
    from board import agy_vm_limit
    try:
        agy_vm_limit.record_launch(path=cfg["vm_usage_file"])
    except (OSError, TimeoutError):
        pass                                    # the count is advisory; the run itself goes on


def vm_limit(cfg: dict[str, Any], error: RuntimeError) -> RuntimeError:
    """An error that is the daily cloud VM limit is recorded with the launch count it was hit at, and says when the
    allowance resets; the running-environment cap is recorded with its short cooldown; any other error is returned
    unchanged."""
    text = str(error)
    kind = vm_limit_kind(text) if cfg.get("vm_usage_file") else ""
    if not kind:
        return error
    from board import agy_vm_limit
    if kind == agy_vm_limit.CONCURRENT:
        try:
            state = agy_vm_limit.record_concurrent_hit(text, path=cfg["vm_usage_file"])
        except (OSError, TimeoutError):
            state = agy_vm_limit.load(path=cfg["vm_usage_file"])
        emit({"type": "board.agy-vm-limit", "provider": PROVIDER, "kind": kind, "pacificDay": state["pacificDay"],
              "launches": state["launches"], "retryAt": state["concurrentRetryAt"]})
        return RuntimeError(f"{text} (running-environment cap: finished or cancelled Antigravity environments count until "
                            f"they are cleaned up; new cloud launches wait until {state['concurrentRetryAt']} or overflow)")
    try:
        state = agy_vm_limit.record_limit_hit(text, path=cfg["vm_usage_file"])
    except (OSError, TimeoutError):
        state = agy_vm_limit.load(path=cfg["vm_usage_file"])
    emit({"type": "board.agy-vm-limit", "provider": PROVIDER, "kind": kind, "pacificDay": state["pacificDay"],
          "launches": state["launches"], "limitHitCount": state["limitHitCount"], "resetAt": state["resetAt"]})
    return RuntimeError(f"{text} (daily cloud VM limit hit after {state['limitHitCount']} launches on Pacific day "
                        f"{state['pacificDay']}; no new Antigravity cloud VM launches until {state['resetAt']})")


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    try:
        return run(json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")))
    except InterruptedError:
        return 0
    except (OSError, ValueError, KeyError, IndexError, RuntimeError, ImportError, subprocess.SubprocessError) as error:
        emit({"type": "result", "is_error": True, "result": f"the run ended with an error: {error}"})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
