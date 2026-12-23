# Never-touch paths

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

## A rule

A rule is a glob, or an object with `glob`, `read`, `match` and `not_match`.

- The glob starts with `/`, `~/`, a drive (`c:/`) or `**/`. `*` stays inside one folder, `**` crosses folders, `?` is
  one letter, `dir/**` is everything inside `dir`. A relative glob, or one that covers everything, is left out and shown
  under the policy's problems.
- `read: true` stops reads as well as writes. Without it the path may be read.
- `match` and `not_match` are example paths the rule must and must not cover, as in Codex execpolicy. They are checked
  every time the policy loads (a rule whose examples don't hold stays in force and is named as a problem, so a typo
  protects more, never less), a save through `POST /api/policy` needs at least one of each, and
  `tests/test_never_touch.py` runs the shipped rules and the examples above in CI.

## Where it holds

| Where | What happens |
|---|---|
| Claude | `Edit(<glob>)` deny rules (they cover Write, MultiEdit and NotebookEdit), and `Read(<glob>)` where `read` is true, in `agents.claude_settings` through `agents.edit_rules()`. The CLI enforces them before any hook, and a hook that crashes doesn't weaken them. This is the layer that matters. |
| Pi, Antigravity, Codex file tools | `board/gates/pi_gate.py` answers a write to a listed path (a read too, where `read` is true) with a block. Pi's protocol carries `{"block": true, "terminate": true}`, so a Pi run ends; Antigravity's and Codex's hooks only carry a deny, so the step is refused and that run goes on without it. |
| Codex | Codex has no per-path deny. A thread whose folder is inside a listed path, or holds one (a `**/name` rule is searched for in the first 20000 entries; a larger folder is not searched, so there the hook still blocks the named path, but the thread is not forced read-only), runs in Codex's read-only sandbox (`agents.codex_read_only`). |
| Shell commands | `command_verdict` gives `refuse` to a command that names a listed path, or a folder that holds one. A bare word with no slash (`grep -r .env src/`) counts only when it is written to (`> .env`) or is a file of the folder the command runs in. **This is a speed bump only.** A path built when the command runs (`$(...)`, a variable, a decoded string) is not seen; the file tools and the sandbox carry the weight. |

## Who can change it

Only the user. `policy.save` writes the list, and `/api/policy` is not an agent route: the orchestrator, the decision
engine and every agent are refused there. `policy.json` is a rights file, so an agent's own edit of it gets a card.
Nothing in the board writes `never_touch` by itself.

The settings page has no list of `protected_setup` and none of `never_touch` either: edit `policy.json`, which the board
reads fresh every time.

## Links

A path is held against the rule twice: where it really lies (links and junctions followed) and where it was named. A rule
for a folder that is itself a link holds for the link's name and the real folder's. So `keys/out/x.pem`, with `keys/out` a
link to a folder elsewhere, is refused under `keys/**`, and so is the real path.
