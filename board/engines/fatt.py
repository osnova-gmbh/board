"""Fatt live sessions. Headless mode denies tools until a Board approval bridge exists."""
import json
import os
import re
import shutil
import uuid

from ..core import config
from .base import RunContext, RunPlan
from .registry import FATT, REGISTRY


class Fatt:
    caps = REGISTRY[FATT]

    @staticmethod
    def _executable() -> str:
        return shutil.which(os.environ.get("BOARD_FATT") or FATT) or ""

    def missing(self) -> str:
        exe = self._executable()
        if not exe:
            return "fatt was not found: install it or set BOARD_FATT"
        return config.refused_exe(exe)

    def plan_run(self, ctx: RunContext) -> RunPlan:
        from .. import agents, continuity
        t = ctx.thread
        exe = self._executable()
        if not exe:
            raise RuntimeError("fatt was not found")
        why = ctx.refused(exe) or continuity.over_cap(FATT, ctx.tid)
        if why:
            raise RuntimeError(why)
        model = config.own_model(t, FATT) or config.setting("fatt_model", "")
        provider = config.setting("fatt_provider", "openai-responses")
        if not model or not isinstance(model, str) or not isinstance(provider, str):
            raise RuntimeError("select a Fatt model or set fatt_model")
        sid = t.get(self.caps.sid_field)
        if not isinstance(sid, str) or not re.fullmatch("[a-f0-9]{32}", sid):
            sid = uuid.uuid4().hex
        folder = config.DATA / "fatt"
        folder.mkdir(parents=True, exist_ok=True)
        session = folder / (sid + ".jsonl")
        argv = [exe, "run", "--headless", "--provider", provider, "--model", model, "--session", str(session)]
        text = ctx.text
        if session.is_file():
            argv.append("--continue")
        elif REGISTRY.has_history(t, FATT):
            text = agents.takeover(ctx.tid, t, FATT) + "\n\nThe user's message:\n" + text
        t[self.caps.sid_field] = sid
        run = ctx.run_dir()
        run.mkdir(parents=True, exist_ok=True)
        path = run / "run.json"
        path.write_text(json.dumps({"engine": FATT, "model": model, "argv": argv}), encoding="utf-8")
        return RunPlan(ctx.runner_args("fatt_runner.py", path), exe=exe, prompt=ctx.rules + "\n\n" + text)


ENGINE = Fatt()
