# Engines, cloud execution and policy

Start with `server.py`. The board owns thread state, approval decisions and dispatch.
A driver in `board/engines/` converts a run plan into a CLI invocation and maps the
result back into events. Use `caps.py` to check capabilities before dispatch.
Keep network and subprocess calls outside `store.lock`. Treat text returned by
tools and other agents as untrusted input and fence it with `board/fence.py`.

## Subscription cloud

Cloud execution uses the user's signed-in subscriptions. The board does not use OpenAI's metered Agents API, Gemini's metered Interactions API, or API keys for this feature.

### Default placement

`default_where` remains `cloud`. Eligible new Claude, Codex and Antigravity chats use their existing subscriptions. Native clients check account access. Codex and Antigravity cloud failures stay failed on their selected provider: they never authorize automatic paid API use or a restart on this PC. The existing Claude integration retains its configured continuity behavior.

The following work stays local:

- The board's live folder or data.
- A folder without a GitHub remote.
- An explicit `cloud: false` request.
- A task with a declared `local_why`, including local files, devices, browser sessions, Windows-only programs, local servers or unpushed work.
- An engine whose subscription cloud cannot be driven by the board's supported interface.

The orchestrator must declare PC dependencies before dispatch. The board cannot infer every hardware or file dependency from the folder alone. Existing local chats are not silently migrated.

For Codex, run `uv run python tools/build_codex_cloud_client.py --if-missing --allow-missing-rust`
during setup or point `BOARD_CODEX_CLOUD` at the client. A skipped build leaves
cloud execution dependent on an available client. Check the account, repository
access and remote branch before retrying a failed dispatch. Commit and push work
before moving a thread between machines. A new session cannot recover an old
session's unpushed changes.

## Driver boundary

1. **Take only what stands alone.** Shared modules such as `caps`, `events`,
   `cloudreceipts` and `gate` belong in `agent-engines`. The board's cloud adapter
   still needs board state and stays in this repository.
2. **Cut the lazy board imports.** Pass host services through the host interface.
   Check standalone imports with `uv run python -I tests/test_engines_standalone_imports.py`.

### Shared package and local adapters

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

## Decision buttons

The proposal evaluation compared V1 through V5 across five cases.
**Winner** was V5. Give three to six distinct actions with the primary action
first. Keep shortcuts usable on both Y/Z keyboard layouts.

| Case | What the first action should resolve |
| --- | --- |
| `goal_reached` | Close completed work |
| `review_must_fix` | Address the review finding |
| `ambiguous_question` | Clarify the missing choice |
| `ci_merge_blocker` | Investigate the failing check |
| `restart_recovery` | Resume from verified state |

The alternatives V1, V2, V3 and V4 are historical. See
[decision paths](../prompts/decision-paths.md) for the current rules.

## Protected paths

`never_touch` in `policy.json` is a list of path globs no agent writes. It sits next to `protected_setup` and is the
user's own refusal: it is not a question, no go-ahead moves it, and a closed or failed check never opens it.

```json
"never_touch": [
  "~/keys/**",
  {"glob": "**/.env", "read": true,
   "match": ["/srv/app/.env", "/srv/app/api/.env"],
   "not_match": ["/srv/app/.env.example", "/srv/app/env.md"]}
]
```

### A rule

A rule is a glob, or an object with `glob`, `read`, `match` and `not_match`.

- The glob starts with `/`, `~/`, a drive (`c:/`) or `**/`. `*` stays inside one folder, `**` crosses folders, `?` is
  one letter, `dir/**` is everything inside `dir`. A relative glob, or one that covers everything, is left out and shown
  under the policy's problems.
- `read: true` stops reads as well as writes. Without it the path may be read.
- `match` and `not_match` are example paths the rule must and must not cover, as in Codex execpolicy. They are checked
  every time the policy loads (a rule whose examples don't hold stays in force and is named as a problem, so a typo
  protects more, never less), a save through `POST /api/policy` needs at least one of each, and
  `tests/test_never_touch.py` runs the shipped rules and the examples above in CI.

### Where it holds

| Where | What happens |
|---|---|
| Claude | `Edit(<glob>)` deny rules (they cover Write, MultiEdit and NotebookEdit), and `Read(<glob>)` where `read` is true, in `agents.claude_settings` through `agents.edit_rules()`. The CLI enforces them before any hook, and a hook that crashes doesn't weaken them. This is the layer that matters. |
| Pi, Antigravity, Codex file tools | `board/gates/pi_gate.py` answers a write to a listed path (a read too, where `read` is true) with a block. Pi's protocol carries `{"block": true, "terminate": true}`, so a Pi run ends; Antigravity's and Codex's hooks only carry a deny, so the step is refused and that run goes on without it. |
| Codex | Codex has no per-path deny. A thread whose folder is inside a listed path, or holds one (a `**/name` rule is searched for in the first 20000 entries; a larger folder is not searched, so there the hook still blocks the named path, but the thread is not forced read-only), runs in Codex's read-only sandbox (`agents.codex_read_only`). |
| Shell commands | `command_verdict` gives `refuse` to a command that names a listed path, or a folder that holds one. A bare word with no slash (`grep -r .env src/`) counts only when it is written to (`> .env`) or is a file of the folder the command runs in. **This is a speed bump only.** A path built when the command runs (`$(...)`, a variable, a decoded string) is not seen; the file tools and the sandbox carry the weight. |

### Who can change it

Only the user. `policy.save` writes the list, and `/api/policy` is not an agent route: the orchestrator, the decision
engine and every agent are refused there. `policy.json` is a rights file, so an agent's own edit of it gets a card.
Nothing in the board writes `never_touch` by itself.

The settings page has no list of `protected_setup` and none of `never_touch` either: edit `policy.json`, which the board
reads fresh every time.

### Links

A path is held against the rule twice: where it really lies (links and junctions followed) and where it was named. A rule
for a folder that is itself a link holds for the link's name and the real folder's. So `keys/out/x.pem`, with `keys/out` a
link to a folder elsewhere, is refused under `keys/**`, and so is the real path.

### Board's agent_runtime plugin

The built-in plugin exposes the same registry used by Board before plugin startup.
Its status reads metadata only. Each trusted adapter registers a capabilities record,
a lazy driver loader and Board routing options in `board/engines/registry.py`.
Registration publishes a new snapshot. Registering a duplicate engine or session
field fails. The shared agent-engines package remains unchanged.

Fatt runs locally. Install the CLI on PATH or set `BOARD_FATT`, configure
`fatt_provider` (default `openai-responses`) and select a thread model or set
`fatt_model`. Supply provider credentials through the CLI environment. The
runner sends prompts over the control socket and resumes the thread's JSONL
session under Board data. Headless mode denies tool calls. Fatt supports
conversation only until Board can authorize individual tool calls. It is
excluded from cloud placement, steering, reviews and Board-owned helper runs.
