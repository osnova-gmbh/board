# engines: one contract for every agent CLI

*13 Dec 2026. Versions looked at: Claude Code (current), Codex CLI 0.163.0, Antigravity CLI (`agy`) 1.5.30, Pi 1.6.1.
Facts marked "unverified" were read from documentation or source and not run on this PC. The design is in the last
three sections; the first four are the evidence for it.*

## the problem in one paragraph

The board promises that it is the one place where "may this agent take this step?" is decided (`policy.json`, the
permission cards, the go-aheads). Every agent CLI ships its own approval layer in front of or behind that decision. On
Claude it is the auto-mode classifier, which refused steps the board had approved. On Codex it is the sandbox, the
execpolicy rules and an automatic reviewer. Antigravity has permission rules and a review mode. Pi has none, which is
why the board gives it a gate. The rule that comes out of this is the same for each: **the board decides; the engine's
own layer must never be the one that says no, and when it still says no, the board must see it and record it.** The
code that sets this up is, today, spread over `agents.py`, `runs.py`, the runners, `continuity.py`, `decider.py`,
`usage.py` and about twenty more places. The last sections of this document describe the one interface that replaces it.

## 1. what each engine has built in

| | Claude Code | Codex CLI | Antigravity CLI (`agy`) | Pi |
|---|---|---|---|---|
| ask-before-acting setting | `--permission-mode` (default, acceptEdits, plan, auto, bypassPermissions); `permissions.allow/ask/deny` rules | `approval_policy`: `on-request` or `never` (`untrusted` and `on-failure` are gone); `codex exec` has no `-a`, use `-c approval_policy=...` | `permissions.allow/ask/deny` in its settings (deny beats ask beats allow), `toolPermission` (strict, proceed-in-sandbox, request-review, always-proceed), `--mode accept-edits\|auto\|plan` | none for tools. Only project trust (`--approve`/`--no-approve`) and the tool list (`--tools`, `--exclude-tools`) |
| sandbox | none of its own (the OS user is the limit) | `-s read-only \| workspace-write \| danger-full-access`; `codex exec` defaults to read-only | `--sandbox` (terminal sandbox, optional) | none |
| a model deciding for you | **auto-mode classifier**, in front of every tool call the board's hook did not answer | **automatic reviewer** (`--approve-for-me`, `approvals_reviewer = "auto_review"`) | none known | none |
| rule files | `settings.json` rules | Starlark `.rules` (`prefix_rule(..., decision = allow \| prompt \| forbidden)`), `--ignore-rules` skips them | `settings.json` | none |
| bypass flag | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` (`--yolo`) | `--dangerously-skip-permissions` | not needed |
| a hook before a tool runs | `PreToolUse` (Bash, PowerShell, and every other tool by matcher) | `PreToolUse` and `PermissionRequest` in `hooks.json`, `config.toml` or `<repo>/.codex/`; a hook must be trusted first (`--dangerously-bypass-hook-trust` skips that); `[features] hooks = false` turns them off | `PreToolUse` in `~/.gemini/config/hooks.json` or `<project>/.agents/hooks.json` (not in `settings.json`) | extension event `tool_call` (`pi -e <file>`) |
| hook answers | allow, ask, deny (JSON on stdout) | `PreToolUse`: deny (JSON or exit 2); `ask` is parsed but not supported; `PermissionRequest`: allow or deny | `allow`, `auto_approve`, `deny`, `ask`, `force_ask`, `deny_unless_prior_grant` | `{block: true, reason}` |
| a hook that fails | the board's hook now answers `ask` (before: "nothing", so the classifier decided) | **fails open**: unsupported output or a failure is logged and the tool call continues. The hook script itself must exit 2 on any internal error | not documented (the board's gate therefore answers on every path, errors as deny) | **fails closed**: an error in a `tool_call` handler blocks the tool |
| other tools than shell | hook matchers cover them; the board registers Bash and PowerShell only | `PreToolUse` also covers apply_patch and MCP calls | `PreToolUse` matcher `*` (the board's gate takes every tool) | `tool_call` covers every tool |
| an outside program answers approvals live | `--permission-prompt-tool` (MCP): the board's bridge | app-server: `item/commandExecution/requestApproval` answered `accept`, `acceptForSession`, `decline`, `cancel` | `agy acp` (client approves; unverified in detail) | RPC `extension_ui_request` / `extension_ui_response` from `ctx.ui.confirm()` |
| unanswered approval in a headless run | the call is refused | `codex exec` rejects it: "approval is not supported in exec mode" (source, main branch) | soft-denied: the run goes on, exit code 0, a notice on stderr | not applicable |

Sources: Claude Code settings and hooks documentation; `codex --help`, `codex exec --help`, `codex features list` on 0.163.0,
the Codex documentation pages for approvals and hooks, and `codex-rs/exec` and `codex-rs/execpolicy` in the repository;
`agy --help` on 1.5.30 and antigravity.google/docs (permissions, hooks, headless); Pi's `docs/security.md`, extensions and
RPC documentation shipped with 1.6.1.

### what this means, engine by engine

- **Claude** has two deciders in front of the board: its own rules, and the classifier for what the hook leaves alone.
  The board's answer must be explicit (`allow` for an approved step, `ask` for a step the board decides) because
  "nothing" hands the step to the classifier. Tools other than the shell never reach the board's command check. What the
  classifier refuses is visible only in the run's stream (a `permission_denied` event with reason type `classifier`) and
  must be recorded from there.
- **Codex** has three deciders: the sandbox (a command that needs the network or a write outside the folder asks for
  approval), the reviewer model, and execpolicy rules. `codex exec` cannot ask anybody: whatever needs approval is
  rejected, and a command that runs inside the sandbox never asks at all. So an approval answer alone cannot be the board's
  gate; a command that stays inside the sandbox (a local git commit, a file write) does not reach it. The board's gate
  has to be a `PreToolUse` hook. The app-server route (already used for steering) adds a live channel for escalations.
- **Antigravity** has permission rules that a user may have set (deny always wins, so a user's own deny rule is stricter
  than the board and may stay), plus a review mode. The hook can answer `auto_approve`, so the board's answer decides
  instead of the review prompt. In headless mode, what would ask is silently refused with exit code 0, so a refusal
  looks like success unless the run's stderr is read.
- **Pi** asks nobody. Its only layer is the one the board adds (the `tool_call` extension), and it fails closed. It is the
  reference for what "the board is the only decider" looks like.

## 2. what the board does today per engine

| | Claude | Codex | Antigravity | Pi | Cloud (Claude on claude.ai) |
|---|---|---|---|---|---|
| command check | `board/gates/policy_hook.py` as `PreToolUse` for Bash and PowerShell | **none**: prompt text, plus the sandbox | `board/gates/pi_gate.py --agy` as `PreToolUse` on every tool | `board/gates/pi_gate.ts` then `board/gates/pi_gate.py` on every tool | none: approvals are on claude.ai, not shown |
| permission bridge (cards) | `board/gates/perm_mcp.py` through `--permission-prompt-tool` | none: the app-server runner declines every approval request | `board/gates/pi_gate.py` asks the board over the same bridge code | same | none |
| fail mode | hook error: `ask` (in flight) | n/a | gate error: deny | gate error: block | n/a |
| classifier or reviewer refusals seen by the board | recorded from the stream (in flight) | not seen | not seen | none exist | not seen |
| write protection | `edit_rules()` deny/ask rules in `--settings` | sandbox only | gate: rights files ask, live data deny | gate: same | none |

## 3. making each engine follow the board's decisions

One rule for all four: **install a board check on every tool call, make the engine's own layer say yes to everything
that check let through, and read the engine's own refusals back into `decisions.jsonl`.**

| engine | the board's check | the engine's own layer | what is still open |
|---|---|---|---|
| Claude | `board/gates/policy_hook.py` answers `allow` (policy or go-ahead in force), `ask` (the board decides) or `deny`; hook errors answer `ask`; register it for the other write tools too (Edit, Write, WebFetch, MCP) | tell the classifier what is approved (`autoMode.environment`), and record its refusals from the stream (`classifier-denied`) | whether `allow` from the hook always overrules the classifier for non-shell tools: prove with a run |
| Codex | a `PreToolUse` hook on every tool that calls the same `policy_hook.decide`, exiting 2 on any error (the engine fails open, so the script must fail closed). The steerable runner (`codex app-server`) answers `requestApproval` by asking the board instead of declining, and starts the thread with `approvalsReviewer: "user"` so no reviewer model decides | `approval_policy="never"` with a sandbox the board picks per thread (read-only for plan mode and probes; workspace-write otherwise), and `--ignore-rules` so a user's own `.rules` never overrule the board | per-run hook installation: the documented places for hooks are user config and the repository's `.codex/` folder. The board must not write into the thread's project and must not copy the user's sign-in. Check whether `-c` overrides or a per-run profile (`-p`, `$CODEX_HOME/<name>.config.toml`) can carry the hook. Also: `PermissionRequest` in `codex exec` is unverified, and the hook timeout behaviour is undocumented |
| Antigravity | `board/gates/pi_gate.py --agy` as today; every path answers `auto_approve` or `deny` | session `--settings` with the allow rules the run needs; a user's deny rules stay | exit code 0 on a soft denial: read the run's stderr notice and turn it into a recorded refusal |
| Pi | `board/gates/pi_gate.ts` as today | none | nothing beyond keeping `--no-approve` and the extension in the argv |

The common piece is the **gate contract**, one function the four engines' hooks all end in: `board.gate.check(engine,
tool, input, cwd, thread, run) -> allow | ask | deny, why`. It is built: `pi_gate.gate()` (the command check is `policy_hook.decide`; files and secrets are checked there), with a
translator per engine in `pi_gate.FORMATS` (Pi, Antigravity, Codex) and Claude's own hook program next to it. Each wrapper
only translates the engine's JSON into `(tool, input, cwd)` and the answer back. A new engine adds one translator and
inherits the decision, the fail-closed rule, the runtime-copy sha check and the logging.

In flight, not part of this design: the hook answering `allow` for what a go-ahead covers and recording classifier
denials (Claude), and the command check for every engine, including the unreadable-command class and the fail-to-`ask`
rule. The adapter interface below gives both a place to live. The Codex hook and the app-server answer are new work and
come after them, because they need the spike in the table above.

## 4. what each engine reports back

| | Claude | Codex | Antigravity | Pi |
|---|---|---|---|---|
| session id | `session_id` in the result line | `thread.started.thread_id` | `conversation_id` in the result | the board makes it (`--session-id`) |
| model | `system/init`, `result.modelUsage` | **not in the stream**: read from the session file's last `turn_context` | `init` only when set by flag; the board reads its transcript | every `message_end`: `provider`, `model`, `responseModel` |
| effort | the flag the board passed | the flag (`model_reasoning_effort`); session file | not reported; the model slug can end in it | `thinkingLevel` on `message_end` |
| tokens and cost | `usage`, `modelUsage`, `total_cost_usd` | `turn.completed.usage` (no cost) | `usage` in the result (no cost) | `message_end.usage.cost` |
| usage limit | a result line with text such as "You've hit your 5-hour limit" | `turn.failed` or `error` text "You've hit your usage limit ... try again at ...", and in the app-server `codexErrorInfo: usageLimitExceeded` | stderr and `cli.log`: "Individual quota reached ... Resets in ..."; `agy usage --json` | `stopReason: "error"` with the provider's error text; `auto_retry_start/end` |
| steer a running turn | stream-json user line on stdin | app-server `turn/steer` (needs `expectedTurnId`) | stream-json user line (next turn) | RPC `steer` (after the current tool calls) or `follow_up` |
| stop | `control_request interrupt`, then kill | `turn/interrupt`, then kill | close stdin, terminate | RPC `abort`, then kill |
| resume | `--resume <id>` | `codex exec resume <id>`, `thread/resume` | `--conversation <id>` | `--session-id <id>` |

The board recognises the same four things in four different texts. The signatures are in `continuity.SIGNATURES`; the
adapter takes over that table (see below).

## 5. the adapter interface

One class per engine, in `board/engines/`. Everything the board knows about an engine's command line, stream, sign-in
and limits lives behind it. Nothing outside `board/engines/` compares an engine's name to a string.

```python
@dataclass(frozen=True)
class Capabilities:                 # replaces ENGINES, WORK_ONLY, PAID, READ_ONLY_ENGINES, REVIEW_ENGINES,
    name: str                       #   COMPACT_ENGINES, steer.LIVE, continuity.SIDS, threads.ENGINE_SID
    sid_field: str                  # thread field holding the engine's session id ("ccid", "codex_sid", ...)
    account: str                    # the account it spends ("claude" for cloud), for limits and failover
    work: bool                      # may run a work thread
    own_runs: bool                  # may run the board's own runs (decider, reviews, summaries, orchestrator)
    steerable: bool                 # takes a message mid-run
    read_only: bool                 # can run a plan-mode or probe thread without write access
    compact: bool                   # has its own compaction
    paid_per_token: bool            # gets the user's cost caps
    system_prompt: bool             # takes the board's rules as a system prompt (else they go in the message)
    native_skills: bool             # takes skill inputs (else a link text)
    stop: str                       # "soft" (interrupt, then kill) | "kill"


class Engine(Protocol):
    caps: Capabilities

    # availability and choice
    def missing(self) -> str: ...                                  # why this PC can't run it ('' when it can)
    def pick_model(self, model: str) -> tuple[str, str]: ...       # (model, why not): validation and the default
    def model_unavailable(self, model: str) -> str: ...            # the account cannot use this model right now

    # start and resume
    def plan_run(self, ctx: RunContext) -> RunPlan: ...            # argv or runner config, env, files, hand-over text,
                                                                   # the session to resume; no process is started here
    def first_facts(self, plan: RunPlan) -> RunFacts: ...          # model and effort the command line asks for

    # steer and stop (only what the plan's runner can do; the process stays the runner's)
    def steer(self, run: RunHandle, message: Message) -> None: ...
    def stop(self, run: RunHandle) -> None: ...

    # the permission hook
    def install_gate(self, ctx: RunContext) -> GateInstall: ...    # argv, env and files that make every tool call end in
                                                                   # board.gate.check; fail-closed; its sha is checked
    def refusals(self, event: Event) -> Refusal | None: ...        # the engine's own "no" (classifier, sandbox, soft deny)

    # reading the run back
    def read(self, line: str) -> Event | None: ...                 # one stream line in the board's one event shape:
                                                                   # session, text, tool use, usage, model, effort, result
    def reported(self, run: RunHandle) -> RunFacts: ...            # model and effort from the engine's own files after a run

    # limits
    def classify_ending(self, text: str) -> Ending | None: ...     # limit, quota, auth, model: the engine's wording

    # the hand-over when the work moves to or from this engine
    def transcript(self, thread: Thread) -> str: ...               # path to its own history, '' when none
    def handover(self, thread: Thread, from_engine: str) -> str: ...
```

Fallback does **not** move into the adapter: which engine is next is the user's order, the accounts that are out and
the caps (`continuity.py`). It reads `caps` and calls `missing`, `model_unavailable` and `classify_ending`, and no
longer holds a list of engines of its own. The one-shot calls the decision engine, the reviews and the summaries make
(`decider.run_engine_*`, `reviews.start_review`, `summaries`) become one more method, `ask(prompt, cwd, read_only)`,
so each engine's argv is built in exactly one place. Today the Claude argv is built in six places and the Codex one in
three.

### the one event shape

`runs._read_run` today understands two shapes: Claude's stream-json and Codex's exec JSON, with Pi, Antigravity and the
Codex app-server translated into the second by the runners and cloud sessions written out as the first. The event the
adapter returns replaces both: `Event(kind, text, tool, session, model, effort, tokens, cost, error)`. The runners keep
writing what they write now; each adapter's `read` is the only place that knows the shape, so `_read_run` stops
branching.

### the mapping

| method | Claude | Codex | Antigravity | Pi | Cloud |
|---|---|---|---|---|---|
| `plan_run` | `claude_args`, settings with hook and classifier notes, system prompt file, MCP bridge, opus-plans switch; runner `board/runners/steer_runner.py` | `codex_exec_args` (read-only or `--approve-for-me` today; `approval_policy=never` plus the gate in the design), or the app-server config for `board/runners/codex_runner.py` | `agy_args`, hook folder, `--settings` git rules; runner `board/runners/steer_runner.py` | `pi_args`, session id, extension, `BOARD_PI_GATE`; runner `board/runners/steer_runner.py` | `cloud.run_config`; runner `board/runners/cloud_runner.py` |
| `install_gate` | `PreToolUse` hook plus the permission-prompt MCP bridge | `PreToolUse` hook and `requestApproval` answer (design) | `.agents/hooks.json` in a run folder | `-e pi_gate.ts` | none possible: refused when a user-tier go-ahead is in force |
| `steer` / `stop` | stream-json line / interrupt | `turn/steer` / `turn/interrupt` | stream-json line / terminate | RPC `steer` / `abort` | none / stop watching only |
| `classify_ending` | its five signatures | its four | its three | its four | Claude's |
| `reported` | stream `init` | session file | transcript | stream | none (effort "unknown (cloud)") |
| `handover` | `takeover` | `codex_handover` (own format) | `takeover` | `takeover` | `cloud.handover` |
| `caps` | steerable, read-only, compact, system prompt, native skills | steerable (app-server), read-only (sandbox), compact, native skills | steerable, read-only (`--mode plan`), paid | steerable, read-only (tool list), compact, paid | not steerable, no read-only, no compact |

## 6. who owns what, and what changes for each decision

The adapter takes the parts of these that name an engine; the rest stays where it is (see `repository-structure.md`).

| decision point (architecture review) | today | after |
|---|---|---|
| 1 command hook | three wrappers, none for Codex | one `board.gate.check`, one translator per engine |
| 2 classifier | invisible | `refusals()` turns every engine's own "no" into a decision on record |
| 16, 20 limits and failover | signatures in `continuity.py`, a second copy in `limits.py`, a third in `textrules.py`, ad hoc regexes in `decider.py` | one `classify_ending` per adapter; `continuity` keeps the order, accounts and caps |
| 8 decision engine, 10 review gate | `decider.run_engine_*`, `reviews.start_review` branch by engine | `engine.ask(...)` |
| usage, model, effort | `usage.facts_of` parses argv per engine; four readers of the engine's own files | `first_facts`, `reported` |

## 7. what is not decided here

- ~~Whether Codex's hook can be installed per run without touching the thread's folder or the user's sign-in.~~ It can
  (answered on 0.163.0, checked with real runs): `-c hooks.PreToolUse=[...]`, `-c features.hooks=true` (the user's own
  config may say `hooks = false`) and `--dangerously-bypass-hook-trust`, which is an option of `codex` itself, so for
  `codex app-server` it stands in front of the subcommand. PowerShell runs the hook's command on Windows, so the command
  line is `& "python" ...`. A hook can say no but not ask: `board/gates/pi_gate.py --codex` asks the board's bridge itself and
  answers nothing (yes) or a deny. The runner stops a run in which a command starts while the check never ran. Still
  open: `PermissionRequest` in `codex exec`, and what Codex does when a hook process cannot start.
- Whether `agy`'s hook runs in `-p` mode and fails closed. The board's gate answers on every path, so the open question
  is only what agy does when the hook process itself cannot start.
- Cloud sessions have no command check. Until they do, a thread holding a user-tier go-ahead should not be moved there;
  that rule belongs to the failover and cloud-move code, and is a one-line check on `caps`.

## 8. where the migration stands

The steps are in `repository-structure.md`. What each one left behind:

| step | state | where |
|---|---|---|
| table of capabilities, the contract, the registry | done | `board/engines/caps.py`, `base.py`, `__init__.py`; `tests/test_engine_table.py` holds the ratchet |
| Pi behind the interface | done | `board/engines/pi.py` |
| Antigravity behind the interface | done | `board/engines/antigravity.py`: command line, the run's hook folder, the git folders it may write, the transcript reader, hand-over, availability. `board/engines/wording.py` holds the limit wording of Pi and Antigravity (pure data, so `continuity.py` and the drivers can both read it) |
| the gate as one function | done | `pi_gate.gate()` decides for Pi, Antigravity and Codex; each engine is one translator and one answer in `pi_gate.FORMATS`, chosen by the launch flag. The launchers that start every hook (and say what a changed copy answers) are built in one place, `board/engines/gate.py`. `tests/test_engine_gate.py` checks that the same step gets the same decision on every engine and that every hook fails closed in its own answer shape. Claude's hook (`board/gates/policy_hook.py`) stays its own program: it speaks Claude's form and relies on Claude's own rules for files |
| Claude behind the interface | done for what a thread's run starts | `board/engines/claude.py` plans the run (hand-over, steerable runner or plain probe run, the opus-plans marker), checks availability and gives the hand-over. Still in `agents.py`: the command line itself (`claude_args`, `claude_settings`, model and effort routing), because reviews, the decision engine, summaries and the orchestrator's intake build Claude's command line there too; they move with the one-shot calls. The limit wording of Claude and Codex is now in `engines/wording.py` too |
| one event shape | done for the readers of what the agent says, does and ends with | `board/engines/events.py`: `read(line)` turns a line of either shape (Claude's stream-json, the `codex exec --json` shape that the runners also write Pi, Antigravity and the Codex app-server in) into the same events: a tool call starting (and whether it is a shell command) and ending, what the agent said (`say`, the answer of a Codex run marked final) and does (`work`, with its live line) and thinks, a turn ending with its result (`turn_end`: the reply, cost, conversation id, errors, usage, denials), a Codex-shaped turn's tokens and cost (`turn_usage`) and the first line (`init`: model, folder, conversation); `shape(line)` names the shape. `RunActivity`, `ownbranches`, `usage._head_facts`, `intake.read`, `runs._compact_wait` and the assistant, item, result and cost branches of `runs._read_run` read through it. **Still shape-aware:** `usage.TokenCount` (it now also reads the cloud runner's usage line, Pi's own lines and Pi's print-mode messages for the token statistics, a reader of its own that takes its own pull request), and in `_read_run` the session lines (`thread.started` for Codex, `board.session` for Antigravity, the `isReplay` user line of Claude), which belong with each driver's session handling, and the board's own runner lines (`board.*`), which are the runners' protocol, not an engine's shape |
| Codex behind the interface | done for what a thread's run and compaction start | `board/engines/codex.py` plans the run (the rules in the message, the hand-over, skill links, the board's command check, a plain `codex exec` or the steerable `board/runners/codex_runner.py`, read-only threads in Codex's read-only sandbox) and the compaction, checks availability and gives the hand-over. `agents.codex_exec_args` and `agents.codex_gate` stay in `agents.py` because reviews and the decision engine build a Codex command line there too; they move with the one-shot calls. **Not done, and the open part of section 3:** `approval_policy=never` with a sandbox the board picks, and answering the app-server's `requestApproval` through the board instead of declining it. Both change what Codex does and need their own proof on a second board, so they are not part of the move |
| one-shot calls: the decision engine | done | `Engine.ask(prompt, cwd, effort=, model=)` in `board/engines/claude.py`, `codex.py` and `pi.py` is the read-only call the decision engine makes (read-only tools or sandbox, the prompt on stdin where the CLI takes it, the reply, the cost, the account's limit and the failure as `info`). `decider.run_engine_*` are one-line calls of it, so the fallback order and the tests keep their names. Pi's `thinking()` and `reply()` live in `pi.py` |
| one-shot calls: the command-line builders and their callers | done | `claude_args`, `claude_settings` (with the version read and the hook's `onFailure` rule) now live in `board/engines/claude.py` (`ENGINE.args`, `.settings`, `.version`, `.hook_fails_closed`), `codex_exec_args` and `codex_gate` in `board/engines/codex.py` (`ENGINE.exec_args`, `.gate`); `agents.py` keeps one-line wrappers under the old names so that every caller and test patch point stays. The other command lines are driver methods too: `review_args` (Claude and Codex; `reviews.start_review` calls them), `summary_args` and `compact_args` (Claude; `summaries.py` and `runs.start_compact`). The orchestrator's intake run builds its line through `agents.claude_args`, so it too comes from the driver. Callers name an engine by `engines.CLAUDE`, `.CODEX`, `.PI`, `.ANTIGRAVITY`, so no module outside the package spells one. **Still in `agents.py` on purpose:** Claude's model and effort routing (`claude_model`, `claude_route`, `plan_switch`, `claude_effort` and their constants), because the thread list, usage and the settings page read them, and are data about threads more than a command line |
| Codex's approval layers | done, proven on a second board | Codex's own layers now answer to the board. A plain `codex exec` runs with `approval_policy=never` (no approval question, no reviewer model), the sandbox the board picks (read-only for a read-only thread, workspace-write otherwise) and `--ignore-rules` (a user's own execpolicy rules neither loosen nor tighten what the board decided). A steerable run (`board/runners/codex_runner.py`, the app-server) keeps `on-request` so that the sandbox can ask for more, with `approvalsReviewer: user` (no reviewer model), and the runner answers the request through the board's check: `board/gates/pi_gate.py --codex` writes a line to the run's folder for every shell command it lets through, and the runner accepts a `requestApproval` only for a command written there (once, within ten minutes, also when Codex wraps it in a shell), declining every other command and every file change. `tests/test_codex_gate.py` (TheBoardAnswersTheSandbox, TheCheckRecordsWhatItLetsThrough) tests this against a stand-in app-server. `tests/real_codex_approval_once.py` ran it with a real Codex on a second board (own port and data folder, hands-off policy, a local bare repository outside the scratch folder, the orchestrator replaced by a stand-in): a push the board approved reached the bare repository (the runner accepted the sandbox's request after the check's yes); a push the board refused did not; on a plain `codex exec` a board-approved push is stopped by the sandbox (never ask, never overrule): the plain run's boundary, which is why a thread that may need more than its workspace runs steerable |
| limits in one place | done | `board/engines/wording.py` holds every engine's limit wording: the per-engine signatures (`SIGNATURES`), the notice pattern the board reads a stopped run with (`NOTICE`, which `limits.NOTICE` is, and of which Claude's signature is the first part), Codex's "try again at" sentence (`textrules.usage_limit_at` reads it from there) and the words the one-shot calls look for when a call ends without a reply (`SAYS_LIMIT`). `tests/test_engine_table.py` (OneWording) checks that the readers use them |
| cloud | done, as detection and a guard, not prevention | `board/engines/cloud.py` plans a cloud run (the session config and the hand-over for a new session; no GitHub remote means no start), checks availability and gives the hand-over. **The command check cannot stand in front of a cloud session:** it runs on Anthropic's machines and cannot reach the board (which listens on this PC only), and a hook in its repository would be a file the board writes into the user's project. What the board does instead: (1) `check_step` reads every shell command the runner relays from the session with the same command check as a local one (`policy.command_verdict`, with the go-aheads in force), and a step the policy keeps for the orchestrator or the user is recorded as a `cloud-step` decision, kept on the message (`cloudSteps`), said in its live text and handed to the orchestrator as an open item; that is after the step ran. (2) `cloud.set_cloud` refuses to move a thread that holds the user's yes to the cloud, because the session would use it with nothing in front of it. Prevention needs the session to ask the board first, which needs a path from the cloud to the board (a relay), and that is a design of its own |
| failover selection and the hand-over note | done | `board/engines/handover.py` (pure: no board state, no lock, no settings) holds the rotation after a failed engine with Pi last (`paid_last`, `rotation`), the accounts a thread's open failovers mark out (`out_accounts`, `gone_until`), the pick of the next engine and of a re-home target from a `usable` check, a `back` time and a kept supervisor engine (`pick_next`, `pick_rehome`), the decision engine's and the review's order (`decider_order`, `decider_default`, `review_candidates`) and the text the next engine and the thread's row read (`history_text`, `note_text`, `row_note`, `when_text`). `board/continuity.py` stays the board's adapter: it reads the user's order, the accounts, the cost caps, the models and the thread, passes them in, and keeps every old name (`next_engine`, `rehome_target`, `handover_note`, `history`, `row_note`, `paid_last`, `PAID_LAST`). `tests/test_engines_handover.py` tests the helpers without a store; `tests/test_layers.py` keeps the module pure |
| `fixture-agent` replay & chaos CLI | done (opt-in synthetic) | `board/runners/fixture_agent.py` + `board/engines/fixture_agent.py` + `FixtureAdapter` in `board/runners/steer_runner.py`: opt-in (`BOARD_FIXTURE_AGENT=1` or `fixture_agent.enabled=true`), marked `synthetic=True` in `board/engines/caps.py` so production engine lists, reviews, and UI dropdowns stay unchanged. Replays anonymized multi-turn corpora (small/medium/large/mixed or `--corpus`), supports chaos modes (`mid_turn_exit`, `malformed_jsonl`, `slow_chunks`, `reconnect`, `mix`), and provides zero-cost deterministic `ask()` (subprocess or fast in-process `stub`) for decider and summary loops in `scripts/benchmark_scale.py` |
| the pure modules (Phase A) | done | `text.py` (short lines, a tool call in words, Codex's "try again at"), `limits.py` (what a run's end says about a limit, auth, model or session; when to try again), `pricing.py` (API list prices, provenance; an unknown model is unpriced, never $0), `usage.py` (stream, log, session and command-line usage parsing), `quota.py` (usage windows and their arithmetic: level, burn rate, spare allowance), `handover.py` and `cloudreceipts.py` (above and below). `board/usage.py`, `limits.py`, `quota.py`, `textrules.py` and `continuity.py` keep the board's state and re-export the old names |
| the standalone contract | done | `board/engines/host.py`: `Host` and `LocalHost` (PATH, `os.environ`, `subprocess`), `SessionSpec`, `Invocation`, `AskResult` and the one-shot `ask`. `board/engines/base.py`: `RunHost` (the run's folder, the runner programs, the interpreter), `BoardHost` (the board's refused programs and clean environment, read when a call is made) and `plan_session(driver, spec, host, ...)`, which plans a run for a caller with no board. `tests/test_engines_host.py`, `tests/test_engines_plan_session.py` |
| cloud-request guard, pure part | done | `board/engines/cloudreceipts.py`: the wording a relay recognises or writes, the hashed names of a guard, a collected receipt and an abandoned-run archive, and the link check every legacy receipt path passes. Standard library only, so a runner started with `python -I` loads no settings or store. `board/cloudturns.py` keeps the claims in `board.db` |
| standalone-import proof | done | `tests/test_engines_standalone_imports.py` starts a fresh `python -I` per module with an import hook that refuses `board.config`, `board.store`, `board.db` and `board.threads`, for the pure modules and the runner programs |
| operational reports | done | read-only programs that never write to the board: `scripts/health_report.py [--json] [--data DIR] [--gemini-dir DIR]` (disk pressure, `.gemini` footprint, host memory, last housekeeping run), `scripts/quota_report.py [DATA] [--settings FILE] [--json]` (per subscription: live level, usage, next reset; a reading nobody took is `unreported`) and `scripts/cycle_time_report.py` (cycle and burn-rate times of a snapshot; `--by-engine`, `--json`). The first two read a copy of the data, the third a private temporary copy of `board.db` |

What is left of the steps that are not done:

- **Step 7, one event shape:** only the session lines of `_read_run` (above) are left; they move with the drivers'
  session handling (resume, steer, stop).
- **Steps 12 and 13, package moves and the layer test:** not started; they come last so that no open pull request
  conflicts with a rename.

One note on the checks: the Windows run on the merge of step 6 failed on the leftover-folder check (a test run's temp
folder held read-only git files that Windows will not delete). That is not an engine failure; it was fixed on main by
making the test run and the board's cleanup remove read-only files.

## 9. Phase B: extraction and scrub checklist (`osnova-gmbh/agent-engines`, `v0.1.0`, MIT)

Phase A is finished: every step above is merged. Phase B copies the package into its own public repository. It changes
no behaviour; it removes what must not leave this repository. Do the list in order and stop at the first failure.

1. **Take only what stands alone.** The modules that load no board code at import: `base`, `caps`,
   `cloudreceipts`, `codex_paths`, `events`, `gate`, `git`, `handover`, `host`, `limits`, `oneshot`, `pricing`, `quota`,
   `text`, `usage`, `wording` (the list in `tests/test_engines_standalone_imports.py`). `cloud.py` is not on it: it is the
   board's cloud adapter and waits for `0.2.0`. The drivers (`claude.py`,
   `codex.py`, `pi.py`, `antigravity.py`, `antigravity_cloud.py`, `codex_cloud.py`, `fixture_agent.py`) still call
   `board.config` and `board.agents`; they stay here until that coupling is cut, or go with a thin adapter.
2. **Cut the lazy board imports.** `base.BoardHost` and a few functions reach `board.config` inside a call. In the new
   repository `LocalHost` is the default and the board's host stays here.
3. **Scrub, then test.** `tests/test_engines_public_scrub.py` fails on a personal home folder (Windows, Linux, macOS,
   `/root`), a credential pattern, an e-mail address, the owner's account or repository name and an internal host name
   in any `board/engines/*.py`. Run it, and read the diff by eye as well: it catches obvious leaks, not every private
   idea. As of this audit the modules are clean; the only home-relative paths are the engines' own, documented ones
   (`~/.gemini/antigravity-cli/...`, the Codex and Claude session folders).
4. **Fixtures.** Copy `tests/fixtures/continuity/` only after reading each file. Audit result: no token, e-mail or
   account id. `fake_claude.py` names this repository in its `MERGE_LINE` (`MERGE REQUEST: <owner>/board#42 ...`), and
   `tests/test_cloud_full_answers.py` asserts that name, so it is left here; replace it in both when copying (it is the
   only repository name in the fixtures). `codex-review-limit-run.jsonl` holds the placeholder `C:\Users\person\.codex`, which is fine. Keep the user name
   `person` and the all-zero conversation ids; replace anything else before copying.
5. **Wording.** No hosting provider, server, host or location name anywhere in the new repository
   (`tests/test_vps_provider_neutrality.py` is the check here); no attribution lines in its commits.
6. **History.** Start the new repository from a clean tree, not from this history: old commits hold paths and names.
7. **Licence and release.** `LICENSE` (MIT), a README that says what the package is, `pyproject.toml` with no
   dependency (the pure modules use the standard library), tag `v0.1.0`.
8. **Run it there.** `python -I tests/test_engines_standalone_imports.py` and the pure modules' tests pass in the new
   repository before this one switches to importing it.

### where Phase B stands: published, and the board imports it

`osnova-gmbh/agent-engines` is published (MIT, standard library only) and tagged `v0.1.0`. The board depends on that
tag (`pyproject.toml`, pinned in `uv.lock`), and `board/engines/` no longer carries copies of the pure modules:

- `caps`, `cloudreceipts`, `codex_paths`, `events`, `gate`, `git`, `handover`, `host`, `limits`, `oneshot`, `pricing`,
  `quota`, `text`, `usage` and `wording` re-export `agent_engines.<module>`. Every name a board module or test reads
  keeps its old import path and is the very same object (`tests/test_agent_engines_shared.py`).
- `base` re-exports the contract (`Engine`, `RunPlan`, `RunHost`, `json_line`, `kill_child_tree`, the `host` types) and
  keeps what is the board's: `BoardHost` and `board_host()`, a `RunContext` that plans on the board's host when none is
  given, and `plan_session` defaulting to it (the shared package defaults to `LocalHost`).
- `usage.TokenCount` is a subclass that also keeps the latest call's context size (`context_tokens()`, read by
  compaction): `v0.1.0` does not track it yet. It moves to the package in its next release.
- The drivers (`claude.py`, `codex.py`, `pi.py`, `antigravity.py`, `fixture_agent.py`, the cloud adapters) stay here:
  their `plan_run`, the ledger and `board.agents` are the board's. They read the shared types through the re-exports.
- `python -I tests/test_engines_standalone_imports.py` still passes with the `.venv` interpreter: the pure modules and
  the runners load no `board.config`, `board.store`, `board.db` or `board.threads` at import. A runner the board starts
  with `sys.executable -I` finds `agent_engines` in the same `.venv`, so a checkout needs `uv sync` after this change.
- A fix to a pure module now lands in `agent-engines` first, then here by moving the tag.
