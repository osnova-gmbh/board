"""Strict Turn-1 preflight invariant verifier and atomic experiment abort gate.

Addresses the Dec 11 skills experiment failure (Unknown skill across all 10 treatment runs) and the
TurnOne.verified() gap noted in docs/experiments/randomized-routing.md: native Skill invocation
must have a matching non-error tool_result and a clean terminal event before the probe turn ends.
"""
from __future__ import annotations

import json
import logging
import pathlib
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .. import compaction, config

_UNKNOWN_SKILL_RE = re.compile(r"\bunknown\s+skill\b", re.I)
_TERMINAL_TYPES = frozenset({"result", "turn.completed", "turn/completed", "turn_end"})
_FAIL_TYPES = frozenset({"turn.failed", "turn/failed"})


@dataclass(frozen=True)
class Turn1Expectation:
    served_model: str = ""
    worktree_sha: str = ""
    require_clean: bool = True
    expected_skill: str = ""
    forbid_skills: bool = False
    no_failover: bool = True
    compaction_mode: str = ""       # "", "off", "boundary", "pre_idle", "both" (or legacy "on")
    compaction_window: str = ""
    plugin_digest: str = ""


def expectation_for_arm(
    arm_cfg: Mapping[str, Any],
    *,
    served_model: str = "",
    worktree_sha: str = "",
    require_clean: bool = True,
    expected_skill: str = "",
    forbid_skills: bool = False,
    no_failover: bool = True,
    plugin_digest: str = "",
) -> Turn1Expectation:
    """Derive a Turn1Expectation directly from an arm config using board.compaction settings."""
    comp_mode = ""
    comp_window = ""
    comp = arm_cfg.get("compaction")
    if isinstance(comp, str) and comp.strip():
        comp_raw: dict[str, Any] = {"mode": comp.strip().lower()}
    elif isinstance(comp, Mapping):
        comp_raw = dict(comp)
    else:
        comp_raw = {}
    if comp_raw:
        cfg = compaction.settings(raw_settings=comp_raw)
        comp_mode = cfg.mode
        env_overrides = compaction.claude_env(cfg=cfg)
        comp_window = env_overrides.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "")
    return Turn1Expectation(
        served_model=served_model,
        worktree_sha=worktree_sha,
        require_clean=require_clean,
        expected_skill=expected_skill,
        forbid_skills=forbid_skills,
        no_failover=no_failover,
        compaction_mode=comp_mode,
        compaction_window=comp_window,
        plugin_digest=plugin_digest,
    )


@dataclass(frozen=True)
class Turn1Receipt:
    ok: bool
    reason: str = ""
    served_models: tuple[str, ...] = ()
    skills_called: tuple[str, ...] = ()
    skills_succeeded: tuple[str, ...] = ()
    terminal_seen: bool = False
    worktree_sha: str = ""
    worktree_clean: bool | None = None
    compaction_env: dict[str, str] = field(default_factory=dict)
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "served_models": list(self.served_models),
            "skills_called": list(self.skills_called),
            "skills_succeeded": list(self.skills_succeeded),
            "terminal_seen": self.terminal_seen,
            "worktree_sha": self.worktree_sha,
            "worktree_clean": self.worktree_clean,
            "compaction_env": dict(self.compaction_env),
            "checked_at": self.checked_at,
        }


def _iter_blocks(event: Any) -> Iterable[dict[str, Any]]:
    if isinstance(event, (tuple, list)) and len(event) == 3:
        _, kind, text = event
        if str(kind).startswith("tool_use "):
            if isinstance(text, dict):
                args = text
            else:
                try:
                    args = json.loads(text)
                except (TypeError, ValueError):
                    args = {}
            yield {"type": "tool_use", "name": kind[9:], "input": args}
        else:
            yield {"type": kind, "text": text}
    elif isinstance(event, dict):
        yield event
        if event.get("type") in ("assistant", "user", "message", "tool_result"):
            msg = event.get("message") or event
            if isinstance(msg, dict) and isinstance(msg.get("model"), str):
                yield {"type": "_model_seen", "model": msg["model"]}
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and (event.get("type") == "assistant" or block.get("type") in ("tool_result", "text")):
                        yield from _iter_blocks(block)
        elif event.get("type") in ("item.started", "item.completed") and isinstance(event.get("item"), dict):
            yield event["item"]


def _result_is_error(block: dict[str, Any]) -> bool:
    if block.get("is_error") is True:
        return True
    for key in ("text", "content", "error", "result", "output", "message"):
        val = block.get(key)
        if isinstance(val, str) and _UNKNOWN_SKILL_RE.search(val):
            return True
    return False


def verify_worktree(path: pathlib.Path, expected_sha: str, *, require_clean: bool = True) -> tuple[bool, str, str, bool | None]:
    """Verify git HEAD matches expected_sha and optionally that the worktree has no dirty files."""
    try:
        head = subprocess.check_output(
            ["git", *config.GIT_SAFE, "rev-parse", "HEAD"], cwd=str(path), stderr=subprocess.DEVNULL, timeout=10
        ).decode(errors="replace").strip()
        status = subprocess.check_output(
            ["git", *config.GIT_SAFE, "status", "--porcelain"], cwd=str(path), stderr=subprocess.DEVNULL, timeout=10
        ).decode(errors="replace").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return (False, f"git check failed: {type(exc).__name__}", "", None)
    clean = not bool(status)
    if expected_sha and not head.startswith(expected_sha) and not expected_sha.startswith(head):
        return (False, f"worktree SHA mismatch: got {head[:12]}, expected {expected_sha[:12]}", head, clean)
    if require_clean and not clean:
        return (False, "worktree is dirty before Turn 1", head, clean)
    return (True, "", head, clean)


def verify_turn1_events(
    events: Iterable[Any],
    expect: Turn1Expectation,
    *,
    worktree_path: pathlib.Path | None = None,
    observed_env: dict[str, str] | None = None,
    observed_plugin_digest: str = "",
) -> Turn1Receipt:
    """Strictly verify Turn-1 stream events and configuration invariants."""
    seen_models: list[str] = []
    called_by_id: dict[str, str] = {}
    skills_called: list[str] = []
    skills_succeeded: list[str] = []
    skills_errored: set[str] = set()
    anon_pending: list[str] = []  # tuple-format Skill calls carry no id: results pair up in order
    terminal_seen = False
    fail_reason = ""

    for raw in events:
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            try:
                ev: Any = json.loads(text)
            except ValueError:
                if _UNKNOWN_SKILL_RE.search(text):
                    fail_reason = "Unknown skill in Turn-1 stream"
                    break
                continue
        else:
            ev = raw
        if not isinstance(ev, (dict, list, tuple)):
            fail_reason = "malformed Turn-1 event"
            break
        if isinstance(ev, dict):
            ev_model = ev.get("model")
            if isinstance(ev_model, str) and ev_model.strip() and ev_model not in seen_models:
                seen_models.append(ev_model.strip())
            mu = ev.get("modelUsage")
            if isinstance(mu, dict):
                for mname in mu:
                    if isinstance(mname, str) and mname.strip() and mname not in seen_models:
                        seen_models.append(mname.strip())
            # Capture fixture/board compaction env receipts if reported in init/system event.
        for block in _iter_blocks(ev):
            kind = block.get("type")
            if kind == "_model_seen":
                m = str(block.get("model") or "").strip()
                if m and m not in seen_models:
                    seen_models.append(m)
                continue
            if kind in _FAIL_TYPES:
                fail_reason = f"Turn-1 failed event: {kind}"
                break
            if block.get("is_error") and kind != "tool_result":
                fail_reason = str(block.get("error") or block.get("result") or "Turn-1 error")[:200]
                break
            for key in ("text", "content", "error", "result", "output", "message"):
                val = block.get(key)
                if isinstance(val, str) and _UNKNOWN_SKILL_RE.search(val):
                    fail_reason = "Unknown skill reported in Turn-1"
                    break
            if fail_reason:
                break
            if kind in ("tool_use", "tool_call", "toolCall") and block.get("name") == "Skill":
                args = block.get("input") or block.get("arguments")
                if isinstance(args, dict) and isinstance(args.get("skill"), str) and args["skill"].strip():
                    sname = args["skill"].strip()
                    skills_called.append(sname)
                    cid = str(block.get("id") or "")
                    if not cid:
                        cid = f"anon-{len(skills_called)}"
                        anon_pending.append(cid)
                    called_by_id[cid] = sname
                else:
                    fail_reason = "Skill call without a readable skill name"
                    break
            elif kind == "tool_result":
                cid = str(block.get("tool_use_id") or "")
                if not cid and anon_pending:
                    cid = anon_pending.pop(0)
                if cid in called_by_id:
                    sname = called_by_id[cid]
                    if _result_is_error(block):
                        skills_errored.add(sname)
                        fail_reason = f"Skill tool_result error for {sname}"
                        break
                    if sname not in skills_succeeded:
                        skills_succeeded.append(sname)
                elif block.get("is_error"):
                    fail_reason = "Turn-1 tool_result error"
                    break
            elif kind in ("skill_invocation", "skillInvocation", "skill_invoked"):
                sname = str(block.get("skill") or block.get("name") or "").strip()
                if sname:
                    skills_called.append(sname)
                    if block.get("ok") is True and sname not in skills_succeeded:
                        skills_succeeded.append(sname)
                    elif block.get("ok") is False:
                        skills_errored.add(sname)
                        fail_reason = f"Skill invocation failed for {sname}"
                        break
            if kind in _TERMINAL_TYPES:
                terminal_seen = True
                break
        if fail_reason or terminal_seen:
            break

    wt_sha, wt_clean = "", None
    # Receipts are persisted together on any later abort. Never copy the process environment.
    comp_env = {
        key: value for key, value in (observed_env or {}).items()
        if key in {"BOARD_COMPACTION_MODE", "DISABLE_AUTO_COMPACT", "CLAUDE_CODE_AUTO_COMPACT_WINDOW"}
    }

    if not fail_reason and worktree_path is not None:
        ok, wt_reason, wt_sha, wt_clean = verify_worktree(
            worktree_path, expect.worktree_sha, require_clean=expect.require_clean
        )
        if not ok:
            fail_reason = wt_reason

    if not fail_reason and not terminal_seen:
        fail_reason = "missing clean Turn-1 terminal event"

    if not fail_reason and expect.served_model:
        if not seen_models:
            fail_reason = f"missing served model receipt (expected {expect.served_model})"
        elif any(m != expect.served_model for m in seen_models):
            fail_reason = f"served model mismatch: got {seen_models}, expected {expect.served_model!r}"

    if not fail_reason and expect.expected_skill:
        if expect.expected_skill not in skills_called:
            fail_reason = f"expected native Skill invocation {expect.expected_skill!r} not seen"
        elif expect.expected_skill in skills_errored or expect.expected_skill not in skills_succeeded:
            fail_reason = f"Skill {expect.expected_skill!r} lacked matching successful tool_result"

    if not fail_reason and expect.forbid_skills and skills_called:
        fail_reason = f"no-skill control invoked Skill: {skills_called}"

    if not fail_reason and expect.plugin_digest and observed_plugin_digest != expect.plugin_digest:
        fail_reason = f"plugin digest mismatch: got {observed_plugin_digest or 'missing'}, expected {expect.plugin_digest}"

    if not fail_reason and expect.no_failover:
        if observed_env is None or "BOARD_NO_FAILOVER" not in observed_env:
            fail_reason = "BOARD_NO_FAILOVER not observed for comparative arm (observed env omits it)"
        elif str(observed_env.get("BOARD_NO_FAILOVER", "")).strip().lower() not in ("1", "true", "yes", "on"):
            fail_reason = "BOARD_NO_FAILOVER is not enabled for comparative arm"

    if not fail_reason and expect.compaction_mode == "off":
        obs_mode = str(comp_env.get("BOARD_COMPACTION_MODE", "")).strip().lower()
        disabled = str(comp_env.get("DISABLE_AUTO_COMPACT", "")) == "1"
        if obs_mode in ("boundary", "pre_idle", "both"):
            fail_reason = f"compaction OFF arm unexpectedly enabled BOARD_COMPACTION_MODE={obs_mode!r}"
        elif comp_env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"):
            fail_reason = "compaction OFF arm unexpectedly set CLAUDE_CODE_AUTO_COMPACT_WINDOW"
        elif obs_mode != "off" and not disabled:
            fail_reason = "compaction OFF arm missing BOARD_COMPACTION_MODE=off or DISABLE_AUTO_COMPACT=1"
    elif not fail_reason and expect.compaction_mode in ("on", "boundary", "pre_idle", "both"):
        obs_mode = str(comp_env.get("BOARD_COMPACTION_MODE", "")).strip().lower()
        if str(comp_env.get("DISABLE_AUTO_COMPACT", "")) == "1":
            fail_reason = "compaction ON arm unexpectedly set DISABLE_AUTO_COMPACT=1"
        elif expect.compaction_mode != "on" and obs_mode != expect.compaction_mode:
            fail_reason = (
                f"compaction mode mismatch: got BOARD_COMPACTION_MODE={obs_mode or 'missing'!r}, "
                f"expected {expect.compaction_mode!r}"
            )
        elif expect.compaction_window and comp_env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") != expect.compaction_window:
            fail_reason = (
                f"compaction ON window mismatch: got {comp_env.get('CLAUDE_CODE_AUTO_COMPACT_WINDOW')!r}, "
                f"expected {expect.compaction_window!r}"
            )

    return Turn1Receipt(
        ok=not bool(fail_reason),
        reason=fail_reason,
        served_models=tuple(seen_models),
        skills_called=tuple(skills_called),
        skills_succeeded=tuple(skills_succeeded),
        terminal_seen=terminal_seen,
        worktree_sha=wt_sha,
        worktree_clean=wt_clean,
        compaction_env=comp_env,
    )


class PreflightAbortController:
    """Atomic experiment-wide abort gate: one failed probe/Turn-1 receipt invalidates the whole run."""

    def __init__(self, exp_id: str, evidence_dir: pathlib.Path | None = None) -> None:
        self.exp_id = exp_id
        self.evidence_dir = pathlib.Path(evidence_dir) if evidence_dir else None
        self._lock = threading.Lock()
        self._aborted = False
        self._reason = ""
        self._receipts: list[dict[str, Any]] = []
        self._cancel_hooks: list[Callable[[], None]] = []

    @property
    def aborted(self) -> bool:
        with self._lock:
            return self._aborted

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def register_cancel(self, fn: Callable[[], None]) -> None:
        should_call = False
        with self._lock:
            if self._aborted:
                should_call = True
            else:
                self._cancel_hooks.append(fn)
        if should_call:
            try:
                fn()
            except Exception as exc:
                logging.getLogger(__name__).warning("preflight cancel hook failed: %s", type(exc).__name__)

    def record_receipt(self, arm: str, task_id: str, receipt: Turn1Receipt) -> bool:
        """Record one Turn-1 receipt. Returns True if valid; False triggers atomic abort of all siblings."""
        to_cancel: list[Callable[[], None]] = []
        with self._lock:
            entry = {"arm": arm, "task_id": task_id, **receipt.to_dict()}
            self._receipts.append(entry)
            if self._aborted:
                return False
            if not receipt.ok:
                self._aborted = True
                self._reason = f"{arm}/{task_id}: {receipt.reason}"
                to_cancel = list(self._cancel_hooks)
                self._cancel_hooks.clear()
                self._persist_locked()
        for fn in to_cancel:
            try:
                fn()
            except Exception as exc:
                logging.getLogger(__name__).warning("preflight cancel hook failed: %s", type(exc).__name__)
        return not to_cancel and not self.aborted

    def can_dispatch(self) -> bool:
        return not self.aborted

    def receipts(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._receipts)

    def _persist_locked(self) -> None:
        if self.evidence_dir is None:
            return
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        out = self.evidence_dir / f"{self.exp_id}-invalid-receipt.json"
        payload = {
            "exp_id": self.exp_id,
            "verdict": "invalid",
            "reason": self._reason,
            "aborted_at": time.time(),
            "receipts": self._receipts,
        }
        out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
