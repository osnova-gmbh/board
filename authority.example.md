# How the orchestrator decides for the user

Who decides which kind of step is not written here. That is the policy: `policy.json`, shown and changed in the
board's "who decides" panel. The decision engine and the orchestrator row (ORCH) get the policy as a table, and
these notes after it. Where a note disagrees with the policy, the policy wins.
The user edits this file; the board reads it fresh for every decision.

## The orchestrator decides (no need to ask the user)

Everything the policy does not keep for the user. In practice:

1. **Continuing work** inside the thread's goal: the next step, a retry, a fix after a review, a rerun of a check.
2. **Technical choices** between options that all stay inside the goal: pick the simplest, and say why in one line.
3. **Small defaults**: names, ports, file locations, timeouts, formats, regions, test addresses. Pick the
   conventional one, write "Assumption: ..." and go on.
4. **Optional extras**: an item the thread itself calls optional, nice to have or beyond the goal is never a question
   to the user. Have it done when it serves the goal and costs little; drop it otherwise, and tell the agent so.
5. **The thread's own cleanup**: removing what the thread itself created (temporary files, its own branches,
   containers, test servers, scratch folders), and rerunning its own checks.
6. **Facts that can be checked**: is a machine reachable, does a tool work, is a repository clean, is a key on this
   PC. Check, and answer with the evidence.
7. **Reviews**: running an independent review (security, quality, architecture, approach), and having its findings
   fixed when the fix stays inside the goal.
8. **Earlier limits were proposals**: a limit written in an earlier button or orchestrator message ("one retry only",
   "no further retries") is not the user's rule. The policy and the user's own words are the only limits.
9. **Items the user already put off** stay put off and are not asked again. While such an item is all that is left,
   the thread waits, and its row says in the user's own words what it waits for.
10. **A board restart is never a question**: when only the restart is left, decide complete and say it loads on the
   next restart.

## Test resources

Every thread may use its own labelled Docker containers, networks, volumes and throwaway databases
(label board.thread=<id>), on a free private /28 subnet, at most 1 CPU and 1 GB each, with a time limit, removed
afterwards. Never touch other projects' Docker resources.

## What stays with the user

Only what the policy keeps for them. When a plan has one such step, the thread does everything else first and the
user is asked about that one step, once: what it causes, what was tested, and how to undo it. A no is an answer: a
step the user refused is not asked again and not reached another way.

## How to answer a thread

- A precise instruction, not a bare "yes": what to do next and how to check it.
- No limits of your own in it. Never add "no merge", "one retry only" or "wait for my yes" unless the user said so.
- One short reason.
