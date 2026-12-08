"""Starting the board: the clean-ups at start, the background loops, re-attaching running agents, then serving."""
import os
import pathlib
import re
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer
from . import config, decisions, grants, limits, orch, permissions, runs, status, steps, store, summaries, textrules, threads, web

def main() -> None:
    for name in config.copy_examples():           # first start: the user's own copies of the example files
        print(f"made {name} from its example: edit it freely, it stays out of git", flush=True)
    if threads.ensure_orch():                     # a fresh board: the orchestrator's row, where the first task goes
        print("made the orchestrator's row", flush=True)
    for _tid, _t in store.state["threads"].items():   # threads whose last run was stopped get "continue" / "where did you stop?"
        _lm = next((m for m in reversed(store.state["messages"]) if m["thread"] == _tid and m["state"] not in ("deleted", "queued")), None)
        if _lm and _lm["state"] in ("stopped", "failed") and _t.get("run") != "running" \
                and not any(o.get("label") == "continue" for o in (_t.get("options") or [])):
            _st = time.strftime("%H:%M")
            _t["options"] = ([{"label": "continue", "text": f"Continue where you stopped ({_st}).", "rec": True},
                              {"label": "where did you stop?", "text": f"Don't continue yet ({_st}). In 3 short lines: what you were doing when the run ended, what's finished, and what's left."}]
                             + [dict(o, rec=False) for o in (_t.get("options") or [])])[:4]
    for _tid in list(store.state["threads"]):
        _last = next((m for m in reversed(store.state["messages"]) if m["thread"] == _tid and m.get("answer") and m.get("state") == "answered"), None)
        if _last and not _last.get("subtitle"):
            threading.Thread(target=summaries.summarize, args=(_last,), daemon=True).start()
    # a restart never takes buttons away. a waiting thread without any gets them back from its last answer:
    # after a review "fix the findings", otherwise the agent's own next steps, and at least "continue".
    for _tid, _t in store.state["threads"].items():
        if _t.get("run") == "running" or _t.get("options") or _t.get("status") == "done" or _tid == "ORCH":
            continue
        _last = next((m for m in reversed(store.state["messages"]) if m["thread"] == _tid and m.get("answer")), None)
        if not _last or _last.get("state") in ("stopped", "failed"):
            continue
        _s = textrules.parse_summary(_last["answer"])
        _must = (_s.get("must_fix") or "").strip()
        if _last.get("review") and _must and not re.match(r"(?i)^(nothing|none|-)\b", _must):
            _t["options"] = [{"label": "fix the findings", "rec": True,
                              "text": f"An independent {_last['review']} review found these must-fix items: {_must} Fix them, re-check, and report."}]
        else:
            _t["options"] = _s["options"][:3]
        if not _t["options"] and not _t.get("complete"):
            _t["options"] = [{"label": "continue", "rec": True, "text": "Do the next item from your LEFT line now, check it works, and report."}]
    for _t in store.state["threads"].values():   # moved to done by the board, not by the user (the user's close clears complete):
        if _t.get("status") == "done" and _t.get("complete") and _t.get("run") != "running" \
                and _t.get("kind") not in ("review", "probe"):   # back to needs you (reviews and probes close themselves)
            _t["status"] = "need"
    summaries.recheck_complete_at_start()
    with store.lock:                             # there is no "waiting" state: a parked thread shows what is open
        for _tid in status.parked_to_needs():
            store.log_decision({"thread": _tid, "decision": "park-to-needs", "source": "rule",
                                "reason": "no waiting state any more: a thread the board can't take further is in needs you"})
    with store.lock:                             # a yes that stands on words the engine quoted is read again by today's rule
        _back = {_tid: grants.recheck_said(_t, store.state["messages"]) for _tid, _t in store.state["threads"].items()}
    for _tid, _gone in _back.items():
        if _gone:
            store.log_decision({"thread": _tid, "decision": "go-ahead-taken-back", "source": "rule", "classes": _gone,
                                "reason": "the words of yours it stood on are no yes to this step: they put it off, rule "
                                          "it out or ask about it"})
    store.save_and_push()                        # the startup clean-ups (expired snoozes, probe titles) reach state.json now
    threading.Thread(target=permissions.watch_permissions, daemon=True).start()
    steps.resume()                               # steps the orchestrator was deciding when the board stopped
    orch.WATCHES.append(decisions.policy_changed)   # policy.json edited by hand: waiting threads are decided again
    orch.WATCHES.append(limits.resume_due)          # threads that wait for the usage limit go on after its reset
    threading.Thread(target=orch.events_loop, daemon=True).start()      # batched engine events to ORCH (pending ones survive a restart)
    for tid, m, pid, log in store.REATTACH:
        store.procs[tid] = type("P", (), {"pid": pid})()
        threading.Thread(target=runs.read_run, args=(tid, m, pid, pathlib.Path(log)), daemon=True).start()
    for _try in range(40):                 # after a restart from the menu the old process may hold the port a moment
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", config.PORT), web.H)
            break
        except OSError:
            if _try == 39:
                raise
            time.sleep(0.5)
    print(f"the board: http://127.0.0.1:{config.PORT}", flush=True)
    sign_in()
    srv.serve_forever()


def sign_in() -> None:
    """At a fresh start: open the board page in the browser (BOARD_NO_BROWSER=1 skips that). There is no sign-in:
    the page hands the browser its cookie (see web.py). After a restart from the board's menu the page is open already."""
    if config.RESTARTED:
        return
    url = f"http://127.0.0.1:{config.PORT}/"
    if os.environ.get("BOARD_NO_BROWSER") != "1":
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
