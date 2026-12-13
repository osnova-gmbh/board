# Ideas for later

Ideas the user raised while running the board, kept for reference. Nothing here is decided or built unless it says
so. The levers for the stats goals are in [levers.md](levers.md). The longer write-up on the board as a self-evolving
agent workspace is in [self-evolving-workspace.md](self-evolving-workspace.md).

## The board as a self-evolving agent workspace

- **Name:** "agent workspace" says best what the board is: an execution environment for AI agents.
- **What could make it unique:**
  - The user sets performance metrics.
  - The workspace evolves to improve them.
  - It is not "self-improving AI". It is a harness that lets you:
    - set metrics;
    - identify decisions;
    - run experiments;
    - arrive at the parameters that agents apply back to the board.
- **The user's metrics:**
  - **Maximize:** threads or merged PRs per day (7-day moving average) at a given difficulty, counting only
    successful completions.
  - **Minimize:** decisions that reach the user, per hour, per thread, or both. This measures autonomy.
  - **Constraints:** thread size (turns, tokens) and complexity must not fall, or the count grows from slivers.
- **Other users, other metrics:**
  - Examples: code quality, cycle time, drift from the specification.
  - Each is measured differently.
  - Run the same board for a month under different metric sets and it ends up in different places.
  - Choosing metrics is a first-class user act.
- **Metrics are for everyone:**
  - The user sees them on the stats page and in occasional notifications: for example, "merging this PR cut your
    decision rate by 5 points".
  - The orchestrator, agents in threads and outside agents can read them too, so the system can optimize itself.
- **Inspirations:**
  - Karpathy-style autoresearch: an agent loop that runs experiments against a fixed metric and keeps what helps.
  - Evolutionary learning: the experiments below are evolutionary strategies. They are far coarser than normal
    mutations, and may need to be simplified before they can be run often.
- **The board can suggest experiments to the user.**
- **Decision-making could change paradigm:**
  - Today an LLM triages and an LLM decides, one or two threads at a time.
  - Optimizing metrics may mean looking at hundreds of threads at once.
  - Possible approaches: mathematical optimization and operations research, forecasting, sequential decision
    analysis, new kinds of verification.

## Experiments

- **Skills or not:**
  - Run the same tasks with and without a skills library plus a prompt telling agents to use it.
  - Measure time, tokens, errors and an LLM judge's quality score.
  - Lesson from the first run: verify at the start of each run that the setup really loaded. Plugins installed
    mid-session do not load.
- **One spec, built three ways:**
  - Write a business specification: written the way a client would write it, with no framework or code references,
    and with a golden set of 100 or more documents checked against the existing system.
  - Rebuild the system independently:
    1. with a framework, build first and evals after;
    2. with a framework, evals first;
    3. with no framework: the spec goes straight to a board orchestrator.
  - Compare the three.
- **A post-mortem before a rebuild:**
  - Classify what went wrong in a long project, with counts and the fixing commit for each error.
  - Categories: architecture, specification, access and permissions, tooling, third-party, missing information,
    purely technical.

## Independent reviews

- The board decides whether a review is needed from the task's complexity. Simple work with green tests skips it.
- The reviewer's model and effort scale with the task, on every engine (Claude, Codex, Pi). Built as the review
  gate.
- A review's findings go back to the thread that did the work, which fixes them.

## Batches and hierarchy

- Related threads (for example, all threads of one phase or one repository) are grouped, so the user sees them
  together and hears once the whole group is finished.
- A thread in a batch compares its work with its sibling threads, and can ask the orchestrator for a follow-up thread
  to reconcile or fix things. This is the orchestrator's feedback from its threads.

## The orchestrator

- The orchestrator is the bottleneck, so it hands out nearly everything, even small tasks.
- The next step of a plan the user gave is the orchestrator's to confirm. "Plan only" stays plan only.
- Agents may merge green PRs with admin bypass. The user does not confirm each merge.
- A review round every 15 minutes checks every thread and moves stuck ones on.
- Prune the tests that are not needed. Many are odd or redundant.

## The panel

- After the user replies to a thread under "needs you", focus jumps back to the orchestrator. After writing to a
  thread under "working", focus stays on it.
- Decision cards are one scrollable stack inside the orchestrator panel, not a table.
- Every text on the panel must read as plain sentences. Labels such as "kept for you" that need explaining are
  defects.
- A thread the user is talking to shows under "working", not "needs you".
- Only the latest message per thread loads. Older ones load on a click.

## Cloud and continuity

- Cloud is not a separate engine. It is one command-line flag.
- Cloud work goes on while the laptop sleeps.
- When a subscription runs out, the board:
  - recognizes the error deterministically;
  - hands the work to another CLI (Codex, Pi with another model provider, Antigravity), which picks up the history;
  - has cloud sessions commit and push, so nothing is lost.
- Watch CI: a red PR or a red main reaches the orchestrator.

## Levers the user listed

The details are in [levers.md](levers.md).

- Better decision quality, or other decision models.
- A critic of the orchestrator's plan.
- A redesign of permissions, with deterministic and stochastic controls.
- Separate accounts for the orchestrator and the agents.
- 5–10 roles that the orchestrator assigns.
- Bigger models for planning.
- More threads through delegation, and through taking bigger chunks of work and splitting them.

## Meadows' leverage points

From weakest to strongest:

- numbers;
- buffers;
- stock-and-flow structure;
- delays;
- balancing loops;
- reinforcing loops;
- information flows;
- rules;
- self-organization;
- goals;
- paradigm;
- transcending paradigms.
