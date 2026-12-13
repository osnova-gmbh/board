"""The board's check of every tool call, on the board's side: how each engine starts it and what it answers when the
copy of the check was changed after the run began. Pure data and string building, no board imports, so agents.py and
every driver can use it.

One check for all engines (docs/engines.md, section 3): the engine's own hook starts a small launcher, which runs the
runtime copy of the check (policy_hook.py for Claude, pi_gate.py for Pi, Antigravity and Codex) only when its bytes
are the ones the board started with. What differs per engine is the shape of the answer the engine reads, and that
is all this table holds:

  claude   a PreToolUse hook; a changed copy asks (the board decides the command)
  pi       pi_gate.ts reads {block, reason}; a changed copy blocks the call
  agy      agy's hook reads {decision, reason}; a changed copy denies it
  codex    Codex's hook reads hookSpecificOutput; it can only say no, so a changed copy denies

The launcher is one line without double quotes (a hook with "args" runs without a shell, and agy and Codex read the
command as one command line)."""
CHANGED = {
    "claude": "the command check of the board was changed on disk since this run started: the user decides this command",
    "pi": "the board's check was changed on disk since this run started: the step was not run; name it under NEEDS YOU",
    "agy": "The check of the board was changed on disk since this run started: the step was not run. Name it under NEEDS YOU.",
    "codex": "The check of the board was changed on disk since this run started: the step was not run. Name it under NEEDS YOU.",
}

# what the launcher prints when the copy was changed: the engine's own answer shape
DENY = {
    "claude": lambda why: {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                                  "permissionDecisionReason": why}},
    "pi": lambda why: {"block": True, "reason": why},
    "agy": lambda why: {"decision": "deny", "reason": why},
    "codex": lambda why: {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": why}},
}

# the program's path and sha256 follow the code as arguments; the program itself runs only when the bytes match
CHECKED = ("import hashlib,json,pathlib,sys;p,w=sys.argv[1:3];q=pathlib.Path(p);"
           "b=q.read_bytes() if q.is_file() else b'';sys.argv=[p]+sys.argv[3:];"
           "hashlib.sha256(b).hexdigest()==w or (ON_CHANGE);"
           "exec(compile(b,p,'exec'),{'__name__':'__main__','__file__':p})")


def launcher(kind: str) -> str:
    """The code a hook runs with `python -I -S -c`, for an engine kind (claude, pi, agy, codex)."""
    # the answer as Python code that prints it. repr() writes it with single quotes; a reason with an apostrophe would
    # get double quotes, so the reasons of agy and Codex (read as one command line) have none (tests/test_engine_gate.py)
    obj = repr(DENY[kind](CHANGED[kind]))
    return CHECKED.replace("ON_CHANGE", f"sys.stdout.write(json.dumps({obj})),sys.exit(0)")


# the launchers the board hands out, one per engine kind (agents.py and the drivers read these)
CLAUDE, PI, AGY, CODEX = (launcher(k) for k in ("claude", "pi", "agy", "codex"))
