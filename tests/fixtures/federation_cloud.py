"""Start a peer with a local, steerable cloud driver or run one of its subprocesses.

Board owns queue admission, spawn, stream parsing, PR extraction, stop and persistence.
Only the cloud engine is substituted. No account or network service is needed.
"""
import json
from pathlib import Path
import sys
import time


def serve():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from board import app, config, federation, federation_model
    from board.engines import cloud
    from board.engines.base import RunPlan

    class FixtureCloud(cloud.Cloud):
        def plan_run(self, ctx):
            folder = config.DATA / ctx.tid
            folder.mkdir()
            (folder / "prompt").write_text(ctx.text, encoding="utf-8")
            return RunPlan([sys.executable, "-I", __file__, str(folder)], exe=sys.executable,
                           runner_engine=ctx.thread["engine"], steer_dir=str(folder / "steer"))

    cloud.ENGINE = FixtureCloud()
    # This process tests the queue and steering protocol with a bounded non-model worker.
    defaults = federation.live_thread_defaults
    federation.live_thread_defaults = lambda: {**defaults(), "federationLocalApproval": False, "engine": "claude"}
    federation_model.plan_run = cloud.ENGINE.plan_run
    app.main()


def run(folder):
    inbox = folder / "steer"
    inbox.mkdir()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if (folder.parent / "end-trial").exists():
            return
        for path in inbox.glob("*.json"):
            try:
                message = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue  # the writer is still filling the file
            path.unlink()
            (folder / "received").write_text(message["text"], encoding="utf-8")
            print(json.dumps({"type": "board.steered", "id": message["id"], "ok": True}), flush=True)
        if (folder / "finish").exists():
            answer = "DONE: Build checked https://github.com/example/project/pull/42\nLEFT: nothing\nGOAL REACHED: yes"
            print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": answer}), flush=True)
            return
        time.sleep(0.05)
    raise SystemExit("fixture timed out")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        serve()
    else:
        run(Path(sys.argv[1]))
