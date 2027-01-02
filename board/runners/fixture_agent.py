"""Standalone zero-cost replay fixture-agent CLI for Board scale and chaos benchmarks.

Speaks the same newline-delimited stream-JSON protocol as real agent CLIs driven by
steer_runner.py (and one-shot `--ask` mode for Board's decider and summary calls).

Examples:
  python -I board/runners/fixture_agent.py --input-format stream-json --output-format stream-json --session s1
  python -I board/runners/fixture_agent.py --model fixture-large/chaos:malformed_jsonl --session s2
  python -I board/runners/fixture_agent.py --ask --decision auto < prompt.txt
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import signal
import sys
import time
from typing import Any

# Ensure UTF-8 stdout/stdin even on Windows redirected pipes.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_MODEL = "fixture-mixed"
PROFILES = ("small", "medium", "large", "mixed")
CHAOS_MODES = ("none", "mid_turn_exit", "malformed_jsonl", "slow_chunks", "reconnect", "mix")

# Anonymized engineering scenarios for deterministic corpus synthesis (no PII, no real repos/hosts).
SCENARIOS: tuple[dict[str, Any], ...] = (
    {
        "domain": "storage-wal",
        "title": "SQLite WAL checkpoint and busy timeout verification",
        "files": ("board/db.py", "board/store.py", "tests/test_sqlite_wal.py"),
        "commands": (
            "git status --short",
            "pytest -q tests/test_sqlite_save_perf_and_wal_concurrency.py",
            "python -I -c \"import sqlite3; print('wal-ok')\"",
        ),
        "finding": "Verified WAL journal mode, incremental snapshot diffing, and busy_timeout retry behavior.",
    },
    {
        "domain": "sse-feed",
        "title": "SSE incremental delta framing and listener cleanup",
        "files": ("board/payload.py", "board/web.py", "tests/test_state_size.py"),
        "commands": (
            "rg -n \"feed\\.subscribe\" board/",
            "pytest -q tests/test_state_size.py",
            "python -I -c \"print('sse-delta-ok')\"",
        ),
        "finding": "Confirmed incremental SSE frames stay bounded and disconnected listeners are unsubscribed cleanly.",
    },
    {
        "domain": "decision-queue",
        "title": "Decision engine brake thresholds and continuation routing",
        "files": ("board/plugins/core/orchestration/decisions.py", "board/plugins/core/orchestration/engine.py", "board/brakes.py"),
        "commands": (
            "rg -n \"decide_next\" board/",
            "pytest -q tests/test_real_http_lifecycle.py",
            "python -I -c \"print('decider-queue-ok')\"",
        ),
        "finding": "Validated decision queue admission, streak brakes, and deterministic continuation handoff.",
    },
    {
        "domain": "runner-stream",
        "title": "Subprocess stream parser resilience and steering protocol",
        "files": ("board/runners/steer_runner.py", "board/runs.py", "board/steer.py"),
        "commands": (
            "rg -n \"board\\.steered\" board/",
            "pytest -q tests/test_steering.py",
            "python -I -c \"print('steer-protocol-ok')\"",
        ),
        "finding": "Checked mid-turn steering acknowledgement, EOF shutdown, and malformed line tolerance.",
    },
    {
        "domain": "http-api",
        "title": "Lazy board state pagination and thread tab filtering",
        "files": ("board/web.py", "board/payload.py", "board/status.py"),
        "commands": (
            "rg -n \"/api/threads\" board/web.py",
            "pytest -q tests/test_send_capacity_http.py",
            "python -I -c \"print('http-api-ok')\"",
        ),
        "finding": "Measured /api/state?lazy=1 and /api/threads?tab=all payload sizes under concurrent readers.",
    },
    {
        "domain": "recovery",
        "title": "Server restart reconciliation and interrupted run recovery",
        "files": ("board/app.py", "board/store.py", "tests/test_server_restart_http.py"),
        "commands": (
            "rg -n \"reconcile_startup_state\" board/",
            "pytest -q tests/test_server_restart_http.py",
            "python -I -c \"print('restart-recovery-ok')\"",
        ),
        "finding": "Confirmed cutOff reconciliation, WAL replay, and clean resumption after abrupt termination.",
    },
)

STEER_MARK_RE = re.compile(r'To your message \[([0-9A-Za-z_-]{1,40})\]:')


def _digest_int(seed: str, salt: str = "") -> int:
    raw = hashlib.sha256(f"{seed}:{salt}".encode("utf-8", "replace")).digest()
    return int.from_bytes(raw[:8], "big")


def parse_model_spec(model: str) -> dict[str, Any]:
    """Parse optional inline parameters encoded in the fixture model string.

    Examples:
      fixture-mixed
      fixture-large/chaos:malformed_jsonl
      fixture-small/chaos:slow_chunks:25/turns:2/bytes:4096
      fixture-medium/chaos:reconnect:1
    """
    spec: dict[str, Any] = {
        "profile": "mixed",
        "chaos": "",
        "chaos_arg": "",
        "turns": 0,
        "payload_bytes": 0,
    }
    raw = (model or "").strip()
    if not raw:
        return spec
    parts = [p for p in raw.split("/") if p]
    head = parts[0].lower()
    if head.startswith("fixture-"):
        prof = head[len("fixture-"):]
        if prof in PROFILES:
            spec["profile"] = prof
    elif head in PROFILES:
        spec["profile"] = head
    for token in parts[1:]:
        if ":" not in token:
            continue
        key, val = token.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if key == "chaos":
            if ":" in val:
                c_name, c_arg = val.split(":", 1)
                spec["chaos"] = c_name.strip().lower()
                spec["chaos_arg"] = c_arg.strip()
            else:
                spec["chaos"] = val.lower()
        elif key == "turns" and val.isdigit():
            spec["turns"] = max(1, min(int(val), 20))
        elif key in ("bytes", "payload_bytes") and val.isdigit():
            spec["payload_bytes"] = max(0, min(int(val), 256 * 1024))
    return spec


def parse_chaos_flag(raw: str) -> tuple[str, str]:
    text = (raw or "").strip().lower()
    if not text:
        return "none", ""
    if ":" in text:
        mode, arg = text.split(":", 1)
        return mode.strip(), arg.strip()
    return text, ""


def resolve_profile(profile: str, seed: str) -> str:
    if profile in ("small", "medium", "large"):
        return profile
    bucket = _digest_int(seed, "profile") % 100
    if bucket < 55:
        return "small"
    if bucket < 85:
        return "medium"
    return "large"


def resolve_chaos(mode: str, arg: str, seed: str) -> tuple[str, str]:
    if mode != "mix":
        return (mode if mode in CHAOS_MODES else "none"), arg
    pct = int(arg) if arg.isdigit() else 15
    pct = max(0, min(pct, 100))
    if (_digest_int(seed, "chaos-hit") % 100) >= pct:
        return "none", ""
    choices = (("mid_turn_exit", "1"), ("malformed_jsonl", ""), ("slow_chunks", "25"), ("reconnect", "1"))
    return choices[_digest_int(seed, "chaos-kind") % len(choices)]


def load_corpus(path: str) -> list[dict[str, Any]]:
    """Load an external anonymized corpus (JSON array or JSONL of conversation records)."""
    if not path:
        return []
    p = pathlib.Path(path)
    if not p.is_file():
        return []
    text = p.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
            return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
        except ValueError:
            return []
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _padding_block(seed: str, target_bytes: int) -> str:
    if target_bytes <= 0:
        return ""
    lines: list[str] = ["", "### Anonymized Verification Trace", "| Metric | Shard | Observed | Status |", "| --- | --- | --- | --- |"]
    size = sum(len(x) + 1 for x in lines)
    idx = 0
    while size < target_bytes:
        h = hashlib.sha256(f"{seed}:row:{idx}".encode()).hexdigest()[:12]
        row = f"| check_{idx:03d} | shard-{idx % 16:02d} | digest={h} latency_ms={(idx * 7 + 3) % 97} | ok |"
        lines.append(row)
        size += len(row) + 1
        idx += 1
    return "\n".join(lines)


def build_turn_plan(
    *,
    session_id: str,
    turn_num: int,
    total_turns: int,
    prompt_text: str,
    profile: str,
    payload_bytes: int,
    corpus: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build one deterministic turn: tool calls, streamed chunks, final response, and token usage."""
    seed = f"{session_id}:turn:{turn_num}"
    steer_match = STEER_MARK_RE.search(prompt_text)
    steer_prefix = f"To your message [{steer_match.group(1)}]: Acknowledged mid-run steer on fixture turn {turn_num}.\n\n" if steer_match else ""

    if corpus:
        rec = corpus[_digest_int(session_id, "corpus-idx") % len(corpus)]
        turns = rec.get("turns") if isinstance(rec.get("turns"), list) else None
        entry = turns[(turn_num - 1) % len(turns)] if turns else rec
        if isinstance(entry, dict):
            raw_tools = entry.get("tools")
            tools_list: list[Any] = raw_tools if isinstance(raw_tools, list) else []
            raw_chunks = entry.get("chunks")
            chunks_list: list[Any] = raw_chunks if isinstance(raw_chunks, list) else []
            response = str(entry.get("response") or entry.get("answer") or "Fixture corpus turn completed.")
            if steer_prefix and not response.startswith("To your message"):
                response = steer_prefix + response
            if payload_bytes > len(response.encode("utf-8")):
                response += _padding_block(seed, payload_bytes - len(response.encode("utf-8")))
            raw_usage = entry.get("usage")
            usage_map: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
            if not chunks_list:
                chunks_list = _split_chunks(response, 4)
            raw_events = entry.get("events")
            return {
                # stream lines of a real CLI the turn writes as they are, before its result (a usage event, say)
                "events": [e for e in raw_events if isinstance(e, dict)] if isinstance(raw_events, list) else [],
                "tools": [str(t) for t in tools_list],
                "chunks": [str(c) for c in chunks_list],
                "response": response,
                "usage": {
                    "input_tokens": int(usage_map.get("input_tokens") or max(256, len(prompt_text) // 4)),
                    "cache_read_tokens": int(usage_map.get("cache_read_tokens") or 128),
                    "output_tokens": int(usage_map.get("output_tokens") or max(128, len(response) // 4)),
                    "thinking_tokens": int(usage_map.get("thinking_tokens") or 64),
                },
            }

    eff_profile = resolve_profile(profile, session_id)
    scenario = SCENARIOS[_digest_int(session_id, "scenario") % len(SCENARIOS)]
    if eff_profile == "small":
        tool_count, chunk_count, default_bytes, tok_scale = 1, 3, 450, 1
    elif eff_profile == "medium":
        tool_count, chunk_count, default_bytes, tok_scale = 3, 6, 2600, 4
    else:
        tool_count, chunk_count, default_bytes, tok_scale = 6, 12, 18000, 14

    cmds = list(scenario["commands"])
    tools = [cmds[i % len(cmds)] for i in range(tool_count)]
    files = ", ".join(scenario["files"])
    is_final = turn_num >= total_turns
    snippet = " ".join(prompt_text.split())[:140]
    body_lines = [
        f"{steer_prefix}Completed replay turn {turn_num}/{total_turns} ({scenario['domain']}, profile={eff_profile}) for session `{session_id}`.",
        f"Scope: {scenario['title']} ({files}).",
        f"Finding: {scenario['finding']}",
        f"Prompt excerpt: {snippet}" if snippet else "Prompt excerpt: (empty)",
    ]
    target = max(payload_bytes, default_bytes)
    base_text = "\n".join(body_lines)
    if target > len(base_text.encode("utf-8")) + 160:
        base_text += _padding_block(seed, target - len(base_text.encode("utf-8")) - 160)

    if is_final:
        closing = (
            f"\n\nDONE: Verified {scenario['domain']} replay turn {turn_num}/{total_turns} across {tool_count} tool checks.\n"
            "LEFT: none\n"
            "NEEDS YOU: nothing\n"
            "GOAL REACHED: yes"
        )
    else:
        closing = (
            f"\n\nDONE: Completed phase {turn_num} of {total_turns} for {scenario['domain']}.\n"
            f"LEFT: Execute remaining replay phase {turn_num + 1} of {total_turns} and verify final assertions.\n"
            "NEEDS YOU: nothing\n"
            "GOAL REACHED: no"
        )
    response = base_text + closing
    chunks = _split_chunks(response, chunk_count)
    in_tokens = max(300, len(prompt_text) // 4) * tok_scale
    out_tokens = max(120, len(response) // 4)
    return {
        "tools": tools,
        "chunks": chunks,
        "response": response,
        "usage": {
            "input_tokens": in_tokens,
            "cache_read_tokens": in_tokens // 2,
            "output_tokens": out_tokens,
            "thinking_tokens": max(32, out_tokens // 3),
        },
    }


def _split_chunks(text: str, count: int) -> list[str]:
    if not text:
        return [""]
    n = max(1, min(count, len(text)))
    step = max(1, (len(text) + n - 1) // n)
    return [text[i:i + step] for i in range(0, len(text), step)]


def _session_state_path(state_dir: str, session_id: str) -> pathlib.Path | None:
    if not state_dir:
        return None
    safe = re.sub(r"[^0-9A-Za-z._-]", "_", session_id)[:80] or "default"
    root = pathlib.Path(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root / f"{safe}.json"


def _load_session_state(path: pathlib.Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"attempts": 0, "turns_completed": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"attempts": 0, "turns_completed": 0}
    except (OSError, ValueError):
        return {"attempts": 0, "turns_completed": 0}


def _save_session_state(path: pathlib.Path | None, state: dict[str, Any]) -> None:
    if path is None:
        return
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def emit_raw(line: str) -> None:
    sys.stdout.write(line if line.endswith("\n") else line + "\n")
    sys.stdout.flush()


def emit_json(obj: dict[str, Any]) -> None:
    emit_raw(json.dumps(obj, ensure_ascii=False).encode("utf-8", "replace").decode("utf-8"))


def decide_prompt(prompt: str, *, mode: str = "auto", summary: bool = False) -> str:
    """Deterministic zero-cost response for Board decider, step-gate, ORCH rewrite, and summary calls."""
    text = prompt or ""
    if summary or "Return ONLY a JSON object" in text or ('"subtitle"' in text and '"summary"' in text):
        first_line = ""
        if "Report:\n" in text:
            report = text.split("Report:\n", 1)[1].strip()
            first_line = next((ln.strip() for ln in report.splitlines() if ln.strip()), "")
        summary_body = first_line[:240] or "Completed fixture replay turn cleanly."
        open_item = ""
        left_match = re.search(r"(?im)^LEFT:\s*(.+)$", text)
        if left_match and left_match.group(1).strip().lower() not in ("none", "nothing", "n/a", "-"):
            open_item = left_match.group(1).strip()[:200]
        return json.dumps({
            "title": "Fixture replay turn",
            "subtitle": "Deterministic zero-cost summary",
            "summary": summary_body,
            "open": open_item,
            "buttons": [],
        }, ensure_ascii=False)

    if "You rewrite the board orchestrator's question" in text:
        return "NEEDS YOU: nothing"

    if "STEP:" in text and "DECISION ENGINE" not in text:
        if mode == "allow":
            return "STEP: allow\nREASON: Fixture decider approved benchmark command."
        return "STEP: ask-user\nREASON: Fixture decider escalated benchmark command for confirmation."

    if mode == "ask-user":
        return (
            "DECISION: ask-user\n"
            "REASON: Fixture decider configured to request user confirmation.\n"
            "ASK USER: Confirm how to proceed with this fixture thread?\n"
            "OPTION: Continue replay | Continue with the next deterministic fixture step.\n"
            "OPTION: Pause thread | Pause this benchmark thread."
        )
    if mode == "park":
        return (
            "DECISION: park\n"
            "REASON: Fixture decider configured to park after replay.\n"
            "WAITS FOR: External benchmark verification signal."
        )
    if mode == "complete" or (mode == "auto" and "complete is available" in text):
        return (
            "DECISION: complete\n"
            "REASON: Fixture agent reported goal reached with no remaining work."
        )
    return (
        "DECISION: continue\n"
        "REASON: Fixture replay has remaining verification phases to complete.\n"
        "MESSAGE: Execute the next fixture replay phase and report final DONE/LEFT/NEEDS YOU/GOAL REACHED lines."
    )


def _extract_user_text(raw_line: str) -> str | None:
    try:
        ev = json.loads(raw_line)
    except ValueError:
        return None
    if not isinstance(ev, dict):
        return None
    # Agy/fixture format: {"event": "user", "message": {"content": "..."}}
    if ev.get("event") == "user":
        msg = ev.get("message") or {}
        if isinstance(msg, dict):
            return str(msg.get("content") or "")
        return ""
    # Claude stream-json format: {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "..."}]}}
    if ev.get("type") == "user":
        msg = ev.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(str(x.get("text") or "") for x in content if isinstance(x, dict) and x.get("type") == "text")
    return None


def run_stream(args: argparse.Namespace) -> int:
    model_spec = parse_model_spec(args.model)
    profile = args.profile or model_spec["profile"] or "mixed"
    total_turns = args.turns or model_spec["turns"] or 1
    payload_bytes = args.payload_bytes or model_spec["payload_bytes"] or 0
    raw_chaos = args.chaos or (f"{model_spec['chaos']}:{model_spec['chaos_arg']}" if model_spec["chaos"] else "")
    chaos_mode, chaos_arg = parse_chaos_flag(raw_chaos)
    session_id = args.session or f"fix-{hashlib.sha256(f'{os.getpid()}:{time.time_ns()}'.encode()).hexdigest()[:12]}"
    chaos_mode, chaos_arg = resolve_chaos(chaos_mode, chaos_arg, session_id)
    corpus = load_corpus(args.corpus or os.environ.get("BOARD_FIXTURE_CORPUS", ""))
    chunk_delay_ms = args.chunk_delay_ms
    if chaos_mode == "slow_chunks" and chunk_delay_ms <= 0:
        chunk_delay_ms = int(chaos_arg) if chaos_arg.isdigit() else 40

    state_path = _session_state_path(args.state_dir, session_id)
    sess = _load_session_state(state_path)
    sess["attempts"] = int(sess.get("attempts") or 0) + 1
    _save_session_state(state_path, sess)

    emit_json({
        "event": "init",
        "init": {
            "conversation_id": session_id,
            "model": args.model or DEFAULT_MODEL,
            "profile": profile,
            "chaos": chaos_mode,
            "attempt": sess["attempts"],
        },
    })

    stop_requested = False

    def _on_sigterm(_sig: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _on_sigterm)
        except (ValueError, OSError):
            pass

    for raw_line in sys.stdin:
        if stop_requested:
            return 0
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        prompt_text = _extract_user_text(raw_line)
        if prompt_text is None:
            continue

        turn_num = int(sess.get("turns_completed") or 0) + 1
        plan = build_turn_plan(
            session_id=session_id,
            turn_num=turn_num,
            total_turns=total_turns,
            prompt_text=prompt_text,
            profile=profile,
            payload_bytes=payload_bytes,
            corpus=corpus,
        )

        # Emit simulated tool calls
        for idx, cmd in enumerate(plan["tools"], start=1):
            if stop_requested:
                return 0
            emit_json({
                "event": "step_update",
                "step_update": {
                    "step_index": idx,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": cmd}},
                },
            })
            if chunk_delay_ms > 0:
                time.sleep(min(chunk_delay_ms, 500) / 1000.0)
            emit_json({
                "event": "step_update",
                "step_update": {
                    "step_index": idx,
                    "step_type": "tool",
                    "state": "DONE",
                    "tool_name": "write_file" if idx == len(plan["tools"]) else "run_command",
                },
            })

        # Chaos: reconnect drops stream on first N attempts, then recovers cleanly on resume
        if chaos_mode == "reconnect":
            fail_attempts = int(chaos_arg) if chaos_arg.isdigit() else 1
            if sess["attempts"] <= fail_attempts:
                emit_json({
                    "event": "step_update",
                    "step_update": {
                        "step_index": 99,
                        "step_type": "agent_response",
                        "state": "ACTIVE",
                        "text_delta": f"Streaming partial output before simulated disconnect (attempt {sess['attempts']})...",
                    },
                })
                sys.stderr.write(f"fixture-agent reconnect chaos: simulated disconnect on attempt {sess['attempts']}\n")
                sys.stderr.flush()
                return 2

        # Stream chunks with optional chaos injection
        chunks: list[str] = plan["chunks"]
        step_idx = len(plan["tools"]) + 1
        exit_after = int(chaos_arg) if (chaos_mode == "mid_turn_exit" and chaos_arg.isdigit()) else max(1, len(chunks) // 2)
        for c_i, chunk in enumerate(chunks, start=1):
            if stop_requested:
                return 0
            if chaos_mode == "malformed_jsonl" and c_i == max(1, len(chunks) // 2):
                # Inject truncated JSON fragment + non-JSON garbage line mid-stream
                emit_raw('{"event": "step_update", "step_update": {"step_index": 999, "text_del')
                emit_raw("<<<FIXTURE_CORRUPT_LINE_NON_JSON>>>")
                if chaos_arg == "fatal":
                    return 3
            state_label = "DONE" if c_i == len(chunks) else "ACTIVE"
            emit_json({
                "event": "step_update",
                "step_update": {
                    "step_index": step_idx,
                    "step_type": "agent_response",
                    "state": state_label,
                    "text_delta": chunk,
                },
            })
            if chaos_mode == "mid_turn_exit" and c_i >= exit_after:
                sys.stderr.write(f"fixture-agent mid_turn_exit chaos: terminating after chunk {c_i}/{len(chunks)}\n")
                sys.stderr.flush()
                return 1
            if chunk_delay_ms > 0:
                time.sleep(min(chunk_delay_ms, 500) / 1000.0)

        for raw_event in plan.get("events") or []:
            emit_json(raw_event)
        sess["turns_completed"] = turn_num
        _save_session_state(state_path, sess)
        emit_json({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "conversation_id": session_id,
                "response": plan["response"],
                "usage": plan["usage"],
            },
        })
    return 0


def run_ask(args: argparse.Namespace) -> int:
    delay_ms = args.decider_delay_ms
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)
    raw = sys.stdin.read()
    extracted = _extract_user_text(raw.strip()) if raw.strip().startswith("{") else None
    prompt = extracted if extracted is not None else raw
    answer = decide_prompt(prompt, mode=args.decision, summary=args.summary)
    if args.output_format == "stream-json":
        emit_json({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": answer,
                "usage": {"input_tokens": max(64, len(prompt) // 4), "output_tokens": max(32, len(answer) // 4)},
            },
        })
    else:
        emit_raw(answer)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Standalone zero-cost replay fixture-agent CLI for Board.")
    p.add_argument("--input-format", default="stream-json")
    p.add_argument("--output-format", default="stream-json")
    p.add_argument("--session", "--conversation", dest="session", default="")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--effort", default="high")
    p.add_argument("--profile", default="", choices=("", *PROFILES))
    p.add_argument("--corpus", default="")
    p.add_argument("--chaos", default="")
    p.add_argument("--turns", type=int, default=0)
    p.add_argument("--payload-bytes", type=int, default=0)
    p.add_argument("--chunk-delay-ms", type=int, default=0)
    p.add_argument("--state-dir", default="")
    p.add_argument("--mode", default="default")
    p.add_argument("--ask", action="store_true", help="One-shot deterministic decider/summary mode.")
    p.add_argument("--summary", action="store_true", help="Emit deterministic JSON summary note in --ask mode.")
    p.add_argument("--decision", default=os.environ.get("BOARD_FIXTURE_DECISION", "auto"))
    p.add_argument("--decider-delay-ms", type=int, default=int(os.environ.get("BOARD_FIXTURE_DECIDER_DELAY_MS", "0") or 0))
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.ask:
        return run_ask(args)
    return run_stream(args)


if __name__ == "__main__":
    raise SystemExit(main())
