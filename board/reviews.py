"""Independent reviews at decision points: when to offer which, and the temporary review threads that run them."""
import pathlib
import re
import threading
import time
from . import agents, config, decisions, events, prompts, runs, status, store, textrules, threads, useronly

# Independent reviews at decision points. Each kind runs one of the user's own skills, in a fresh read-only agent
# that did not do the work. The board decides WHEN (its rules plus the agent's CHECKPOINT line); the kind decides WHICH.
SKILLS = pathlib.Path.home() / ".agents" / "skills"
REVIEWS = {
    "security":     {"label": "check security",        "skill": "audit-security",
                     "focus": "auth, secrets and credentials, permissions, injection, network exposure, unsafe defaults"},
    "quality":      {"label": "check quality",         "skill": "review-work",
                     "focus": "does it really work: the actual diff, tests and evidence against the claims; what is unproven"},
    "architecture": {"label": "check the architecture", "skill": "eval-architect",
                     "focus": "does the design fit the system, what it costs later, simpler alternatives"},
    "approach":     {"label": "step back: right approach?", "skill": "critique-plan",
                     "focus": "the thread may be going in circles: is the current approach right, what should change"},
}
RISKY = re.compile(r"(?i)\b(push|merge|deploy|release|install|roll ?out|production|prod\b|credential|secret|password|token|"
                   r"sign-?in|api key|spend|purchase|delete|drop|restart|migrat)")


def review_kinds(tid, t, summ):
    """When to offer which independent review (at most 2, most important first)."""
    kinds = []
    cp = (summ.get("checkpoint") or "").lower()
    needs = summ.get("needs") or ""
    open_needs = bool(needs) and not re.match(r"(?i)^\s*(nothing|none|-)", needs)
    # a feature-branch push or a PR opening is the thread's own step (the user's rule, 4 Dec): no release review for it
    feature_only = open_needs and bool(RISKY.search(needs)) and not RISKY.search(useronly.without_feature_steps(needs))
    if (cp.startswith("release") and not feature_only) or (open_needs and RISKY.search(useronly.without_feature_steps(needs))):
        kinds += ["security", "quality"]
    if cp.startswith("security"):
        kinds.append("security")
    if (summ.get("goal_reached") or "").lower().startswith("yes") or cp.startswith("quality"):
        kinds.append("quality")
    if cp.startswith("approach"):
        kinds.append("architecture")
    dones = [textrules.parse_summary(m.get("answer") or "").get("done", "").strip().lower()
             for m in store.state["messages"] if m["thread"] == tid and m.get("state") == "answered" and not m.get("review")][-3:]
    if len(dones) == 3 and len(set(dones)) == 1:       # three answers in a row with the same "done": going in circles
        kinds.append("approach")
    out = []
    for k in ("security", "quality", "architecture", "approach"):
        if k in kinds and k not in out:
            out.append(k)
    return out[:2]


def review_option(kind):
    r = REVIEWS[kind]
    return {"label": r["label"], "text": f"Independent {kind} review ({time.strftime('%H:%M')})", "review": kind, "rec": False}


def spawn_review(tid, msg, kind):
    """A review asked for a thread runs in a temporary review thread of its own, never in the thread or in ORCH:
    independent, and the reviewed thread can keep working meanwhile. The verdict goes back when it's done."""
    with store.lock:
        t = store.state["threads"][tid]
        open_rv = next((k for k, v in store.state["threads"].items() if v.get("kind") == "review" and v.get("reviewOf") == tid
                        and v.get("reviewKind") == kind and not v.get("reviewDone")), None)
    if open_rv:
        rtid = open_rv                          # the same review is already running: don't start a second one
    else:
        rtid = threads.new_thread(f"{kind} review of {tid}", f"independent {kind} review of {tid}: {t.get('title', '')}",
                          t["cwd"], f"Independent {kind} review of {tid} ({time.strftime('%H:%M')})",
                          f"{kind} review for {tid} · {pathlib.Path(t['cwd']).name}",
                          msg_flags={"review": kind, "orch_reason": msg.get("orch_reason") or "asked by you on the board"},
                          kind="review", spawned_by=tid, reviewOf=tid, reviewKind=kind,
                          model=config.codex_model(t), effort=t.get("effort") or "high",
                          tier=agents.tier_of(t), steering=False, engine=agents.agents_engine())
    with store.lock:
        msg.update(state="answered", answeredAt=store.now(), reviewThread=rtid,
                   answer=f"the {kind} review runs independently in {rtid}; its verdict comes back here.")
        t["options"] = [o for o in (t.get("options") or []) if o.get("review") != kind]
        # waiting for its own review is not "needs you": nothing to decide until the verdict is back
        t["waitingReview"] = rtid
        # also when its only ask is "accept as done": that waits for the verdict too (11 Dec: T123 sat in "needs
        # you" with accept buttons while T126 reviewed it)
        if t.get("run") != "running" and (textrules.is_none(t.get("needs")) or t.get("complete")):
            t["status"] = "working"
    store.log_decision({"thread": tid, "decision": "review-thread", "review": kind, "child": rtid})
    store.save_and_push()
    return rtid


def review_handback(rtid, t, msg):
    """The review thread's run ended: close it (it was temporary) and say what goes back. Called under the lock."""
    s = textrules.parse_summary(msg.get("answer") or "")
    t["reviewDone"], t["complete"], t["status"], t["options"] = True, True, "done", []
    return t.get("reviewOf"), s


def deliver_review(parent, rtid, kind, s, answer, failed):
    """The verdict reaches the reviewed thread: must-fix items go to it for fixing (the orchestrator's call by
    authority rule 4), a decision that is only the user's goes to the user, an ok verdict is just recorded there."""
    with store.lock:
        pt = store.state["threads"].get(parent)
        if not pt:
            return
        pm = next((m for m in reversed(store.state["messages"]) if m["thread"] == parent and m.get("reviewThread") == rtid), None)
        verdict, must, ask = (s.get("verdict") or "").lower(), (s.get("must_fix") or "").strip(), (s.get("needs") or "").strip()
        if pm:
            pm["answer"] = (f"{rtid} ({kind} review) " + ("broke off without a verdict." if failed else "reported:\n\n" + answer))
            pm["answeredAt"] = store.now()
        if pt.get("waitingReview") == rtid:
            pt.pop("waitingReview", None)
    store.log_decision({"thread": parent, "decision": "review-result", "from": rtid, "review": kind, "verdict": verdict,
                  "must_fix": textrules.short(must, 300), "ask_user": textrules.short(ask, 200)})
    # a review that broke off is no question for the user: the orchestrator decides the next step with that in hand
    # (below), as for a review that found nothing to fix
    if not failed and not textrules.is_none(ask) and useronly.affirms_user_only(ask):
        with store.lock:
            pt["needs"], pt["status"] = f"{kind} review ({rtid}): {ask}", "need"
            pt["options"] = pt.get("options") or status.fallback_options(pt)
        store.save_and_push()
        events.record_event(parent, "ask-user", f"{kind} review: {textrules.short(ask, 120)}", events.event_level("ask-user", ""))
        return
    if not failed and must and not textrules.is_none(must):
        threads.enqueue(parent, f"Orchestrator (from {rtid}, independent {kind} review): must-fix items: {must.rstrip('. ')}. "
                        f"Fix them, re-check, and report ({time.strftime('%H:%M')}). Anything in them that only the user may do "
                        "(merge, push to the default, staging or production branch, deploy, credentials, live systems, spending) stays deferred: note it and do the rest.",
                        read_as=must,     # the backstop reads the findings, not the board's own deferral sentence
                        by_orch=True, orch_kind="review-fix", orch_reason=f"must-fix items from {rtid}")
        return
    # nothing to fix: the decision engine picks the next step with the verdict in hand, so no stale "needs you" stays
    with store.lock:
        go = (pm is not None and parent not in store.procs and not pt.get("deciding")
              and not any(m["thread"] == parent and m["state"] == "queued" for m in store.state["messages"]))
        if go:
            pt["asked"] = "" if textrules.is_none(pt.get("needs")) else pt.get("needs", "")
            pt["deciding"], pt["status"], pt["needs"] = True, "working", status.DECIDING_NOTE
        elif failed and parent not in store.procs and pt.get("status") == "working" and not pt.get("deciding"):
            pt["status"] = "need"          # its review broke off and nothing else can move it: back as it stood
    store.save_and_push()
    if go:
        threading.Thread(target=decisions.decide_next, args=(parent, pm, {} if failed else s), daemon=True).start()


def start_review(tid, msg, kind):
    """A fresh, read-only Codex agent (in a review thread) reviews another thread's work with the user's skill;
    it never touches that thread's own session."""
    t = store.state["threads"][store.state["threads"][tid].get("reviewOf") or tid]
    tid_run, tid = tid, store.state["threads"][tid].get("reviewOf") or tid
    r = REVIEWS[kind]
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer") and not m.get("review")), None)
    hist = agents.claude_transcript(t.get("ccid"))
    prompt = "\n".join([
        "You are an INDEPENDENT reviewer with a fresh context: you did not do this work. You are a full agent: prove or",
        "disprove the claims yourself by running the thread's tests, builds, type checks, a clean install, and whatever",
        "else the task requires. Don't change the reviewed work itself (no edits to its source, no commits): put what you",
        "create (environments, scratch files, logs) in a temporary folder, remove it afterwards, and say what you ran.",
        "Hard limits: no push, merge, deploy, publishing or real email; no changes to credentials, sign-ins or ssh-agent"
        + (f" or {prompts.protected()}" if prompts.protected() else "") + ";",
        "never print secrets; no new clones or worktrees. Docker only as test containers in your own",
        f"sandbox labelled board.thread={tid_run}, at most 1 CPU and 1 GB, removed afterwards; never touch other resources.",
        f"Follow the skill in {SKILLS / r['skill'] / 'SKILL.md'} for a {kind} review. Focus: {r['focus']}.",
        f"Why this review was asked: {msg.get('orch_reason') or 'a routine check'}",
        f"Thread {tid}: {t.get('title', '')}. Goal: {t.get('goal', '')}. Where: {t.get('where') or t.get('cwd', '')}.",
        f"Where it stands: {t.get('done') or t.get('now', '')}. Left: {t.get('left', '')}. It asks the user: {t.get('needs') or 'nothing'}.",
        ("Its latest answer:\n" + last["answer"][:6000]) if last else "",
        (f"Its earlier history (Claude, JSONL): {hist}" if hist else ""),
        "Judge what is actually there (code, diffs, tests, configs, evidence), not the claims.",
        "Keep the reply short and plain. End with exactly these lines:",
        "VERDICT: <ok | concerns | stop>",
        "MUST FIX: <the must-fix items in one line, or 'nothing'>",
        "DONE: <what you reviewed, at most 15 words>",
        "LEFT: <what you could not check, at most 15 words>",
        "NEEDS YOU: <only a decision that is the user's alone (push, merge, deploy, credentials, spending, live systems, a business choice), at most 15 words; otherwise 'nothing'. Fixing the must-fix items is not a user decision: the orchestrator sends them back for fixing. If something the task requires can only be proven with the user's yes (a push so hosted CI runs, a release, live access), name that here>",
        "Judge against the thread's ORIGINAL TASK below (and any task document it names: read it), not only the latest change.",
        "Name required parts that are missing, stubbed, copied from a template rather than built, or only proven locally",
        "when the task asks for more: those are MUST FIX (or NEEDS YOU when only the user can unblock them). Saved logs are",
        "claims; say plainly what you could not re-run. VERDICT ok only if the task's required parts are really there.",
        "ORIGINAL TASK (the thread's first message):\n" + (status.first_task(tid) or "(none recorded)"),
    ])
    if store.state["threads"][tid_run].get("engine") == "claude":
        # a full Claude agent with a fresh conversation in the reviewed thread's folder
        args = [config.CLAUDE, "-p", "--settings", agents.claude_settings(), "--output-format", "stream-json", "--verbose",
                "--permission-mode", "auto", "--strict-mcp-config",   # saved: the orchestrator may ask it more
                "--append-system-prompt", prompts.rules(), "--disallowedTools", "SendMessage,ListAgents"]
    else:
        args = [agents.find_codex(), "exec", "--json", *(["-m", config.codex_model(t)] if config.codex_model(t) else []),
                "-c", f"model_reasoning_effort={t.get('effort', 'high')}", "-c", f"service_tier={agents.tier_of(t)}",
                "--skip-git-repo-check", "-s", "workspace-write", "-C", t["cwd"], prompt]   # a full agent, like the threads
    runs.launch(tid_run, msg, args, t["cwd"], prompt if args[0] == config.CLAUDE else None)   # Claude reads it on stdin
