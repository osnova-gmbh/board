"""The board's modules. server.py starts it; see board/app.py.

Layers, lowest first (a module only imports from its own layer's left or from lower layers at import time):
  shapes, config -> store -> textrules, useronly, permissions, prompts -> status, events, brakes
  -> agents, decider, buttons, summaries -> threads, reviews, probes, decisions, orch, runs -> web -> app
The flow modules (threads, reviews, probes, decisions, orch, runs) call each other while the board runs (a run ends,
the engine decides, a message is queued, the next run starts). They import each other as modules and use names only
inside functions, as module.name: so a test patches a name once, in the module that owns it, and every caller sees it.
"""
import os as _os

# BOARD_DATA_DIR is the container-friendly name of BOARD_DATA (which wins when both are set). Exported as BOARD_DATA so
# every module, the policy hook and the agents' child processes read one folder.
if _os.environ.get("BOARD_DATA_DIR", "").strip() and not _os.environ.get("BOARD_DATA", "").strip():
    _os.environ["BOARD_DATA"] = _os.environ["BOARD_DATA_DIR"].strip()

