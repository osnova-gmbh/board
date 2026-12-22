"""Subscription-cloud dispatcher: native Codex and Antigravity adapters, or a Claude Code session on claude.ai.
For the Claude adapter (cloud_runner.py), the thread's work runs in a session of its own, with
the repositories it needs. The board puts each message into the session and writes the session's replies and tool calls
out as Claude's own lines.

What the board can and cannot do for such a session (docs/engines.md, section 3):
  - it cannot put its command check in front of the session's tool calls: the session runs on Anthropic's machines and
    cannot reach the board (the board listens on this PC only), and a hook in the session's repository would be a file
    the board writes into the user's project;
  - so the check runs after the fact, on what the runner relays: every shell command the session starts is read by the
    same command check as a local one (check_step). A step the policy keeps for the orchestrator or the user, without a
    go-ahead in force, is recorded as a decision, said in the run's live text and handed to the orchestrator as an open
    item. That is detection, not prevention: the step has run by then;
  - and so a thread that holds the user's go-ahead is not moved there (refusal in board/cloud.py set_cloud), because the
    session would use it with nothing in front of it.
Native adapters use the same grant restriction. After-the-fact auditing requires relayed tool events;
the verified Codex and Antigravity streams omit remote tool steps, so native permissions apply without that audit."""
import json
import sys
from typing import Any

from .. import config
from .base import RunContext, RunPlan
from .caps import CAPS
from .wording import SIGNATURES as _WORDING

SIGNATURES = _WORDING["claude"]               # a cloud session is Claude: its account is the Claude account
MESSAGE_MARK = "\n\nThe user's message:\n"
STEPS_MAX = 20                                # steps kept on a message


class Cloud:
    caps = CAPS["cloud"]

    def missing(self) -> str:
        """Why a cloud run can't start from this PC ('' when it can): it starts through the claude program."""
        from . import claude
        return claude.ENGINE.missing()

    def handover(self, thread: dict[str, Any], tid: str = "") -> str:
        """Where the thread stands, for its first cloud run (the session is new and has never seen it)."""
        from .. import cloud
        return cloud.handover(tid, thread)

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """The user's "run in the cloud": cloud_runner.py puts the message into the thread's cloud session (a new one, told
        where the thread stands, on its first cloud run) and writes its replies out as Claude's lines. Raises RuntimeError
        when the thread's folder has no GitHub repository to clone into the session."""
        from .. import cloud, store
        tid, t, run_id, text = ctx.tid, ctx.thread, ctx.run_id, ctx.text
        if cloud.provider(t) == "codex":
            from . import codex_cloud
            return codex_cloud.plan_run(ctx)
        if cloud.provider(t) == "antigravity":
            from . import antigravity_cloud
            return antigravity_cloud.plan_run(ctx)
        known = cloud.session(t)
        if not known and cloud.off_refused(t):         # (t is this run's copy: the thread keeps the model too)
            with store.lock:
                cloud.off_refused(store.state["threads"][tid])
            known = cloud.session(t)
        start = self.handover(t, tid) + MESSAGE_MARK
        if not known:
            # a brand-new thread's first message is its whole task: nothing in front of it (cloud.opening)
            first = cloud.opening(tid, t)
            text = (first + MESSAGE_MARK + text) if first else text
        cfg = cloud.run_config(tid, t, text)
        # Creation can be interrupted before there is a session to attach to.
        # Only the replacement runner inherits the interrupted operation's budget.
        if ctx.message.get("resumed") or ctx.message.get("attachSince"):
            cfg["relay_retry"] = dict(t.get("retry", {}).get("relay", {}))
        if known and ctx.message.get("attachSince"):
            cfg["attach_since"] = ctx.message["attachSince"]          # after a restart: look before sending
        if known:
            # the saved session may have been archived since: the runner then starts a new one with this opening
            # (the thread's goal and its last report) in front of the message
            cfg["handover"] = start
        if not cfg["repos"]:
            raise RuntimeError("no GitHub repository for its cloud session: its folder has no GitHub remote")
        rdir = config.DATA / "runs" / f"{tid}-{run_id}"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        return RunPlan([sys.executable, "-I", str(config.RUNNERS / self.caps.runner), str(rdir / "run.json")])

    def check_step(self, tid: str, t: dict[str, Any], msg: dict[str, Any], command: str, cwd: str = "") -> dict[str, Any] | None:
        """The board's command check, after the fact, for one shell command the session started. None when the policy
        has nothing against it (it is nobody's business, or the policy lets the agent take it, or a go-ahead in force
        covers it); else what the check says: {"action", "classes", "why"}, recorded as a "cloud-step" decision, kept on the
        message, said in its live text and handed to the orchestrator as an open item. Under no lock."""
        from .. import events, grants, ownbranches, policy, store, textrules
        with store.lock:
            granted = grants.current(t, command=command)
        try:
            v = policy.command_verdict(command, cwd or str(t.get("cwd") or ""), granted, ownbranches.of(tid))
        except Exception:
            return None                          # a command the rules cannot read is no finding here: the local check asks
        if v.action not in ("user", "orchestrator", "refuse"):
            return None
        step = {"command": textrules.short(" ".join(command.split()), 160), "action": v.action, "classes": list(v.classes),
                "why": textrules.short(v.why, 200)}
        with store.lock:
            steps = msg.setdefault("cloudSteps", [])
            if len(steps) < STEPS_MAX:
                steps.append(step)
            msg["live"] = ((msg.get("live") or "") + "\n· the board's check, after the fact: " + step["why"])[-4000:]
        store.log_decision({"thread": tid, "decision": "cloud-step", "source": "rule", "verdict": v.action, "classes": step["classes"],
                            "command": step["command"], "reason": "a cloud session ran a step the policy keeps back: detected after it ran"})
        who = "the user's" if v.action == "user" else "the orchestrator's" if v.action == "orchestrator" else "refused"
        events.record_event(tid, "handoff", f"its cloud session ran a step that is {who} to decide, after the fact: {step['command']}")
        return step


ENGINE = Cloud()
