# Board Skills Marketplace

Installable skill marketplace for [Board](https://github.com/osnova-gmbh/board),
structured and validated following [Foundation Skillplane](https://github.com/osnova-gmbh/foundation-skillplane)
conventions for Claude Code, Codex, Cursor, Pi, and the universal Skills CLI.

## Included Skills (`plugins/board/skills/`)

| Skill | Purpose |
| --- | --- |
| [design-board](./plugins/board/skills/design-board/SKILL.md) | Sketch-first UI design with three structural SVG/HTML options and owner selection before production UI edits. |
| [recover-board](./plugins/board/skills/recover-board/SKILL.md) | End-to-end Board emergency recovery and full-stack health sweeps across audit, planning, cloud execution, and live verification. |
| [audit-board](./plugins/board/skills/audit-board/SKILL.md) | Standalone evidence-based audit of Board settings, backend/runners, test authenticity, and live UI. |
| [plan-board-recovery](./plugins/board/skills/plan-board-recovery/SKILL.md) | Rollback anchors, severity triage, conflict-free cloud recovery waves, and live verification criteria. |
| [execute-board-recovery](./plugins/board/skills/execute-board-recovery/SKILL.md) | Cloud-only recovery wave dispatch, supervision, behavioral verification, and PR landing through repository merge policy. |
| [verify-board-live](./plugins/board/skills/verify-board-live/SKILL.md) | Real-instance Playwright desktop/mobile UAT, interaction video, vision critique, and API/restart/queue checks. |
| [dispatch-from-board](./plugins/board/skills/dispatch-from-board/SKILL.md) | Discover a remote or local Board instance, authenticate, dispatch cloud threads, inspect state, and send follow-ups. |

Each skill ships a Foundation-format `evals.yaml` with `triggers`, `distractors`,
and behavioral `cases`.

## Installation

This package is authored in `board-skills/plugins/board/skills/` and installed
into hosts rather than committed to repo-root `.agents/skills/` or
`.claude/skills/` (both are git-ignored at the repository root).
Project-local installation may create these ignored host directories; they are
installation output, never the tracked source of skills. Repository checks reject
tracked copies while allowing this documented installation workflow.

### Universal Skills CLI (`npx skills`) — Claude Code, Codex, and Pi

Install project-locally from the `osnova-gmbh/board` repository root for all
target hosts (pass `-g` only when you want a user-global installation):

```sh
npx --yes skills add ./board-skills/plugins/board/skills -s '*' -a claude-code -a codex -a pi -y
```

Or with the default host selection:

```sh
npx skills add ./board-skills/plugins/board/skills -s '*'
```

Or directly from GitHub:

```sh
npx skills add https://github.com/osnova-gmbh/board/tree/main/board-skills/plugins/board/skills -s '*'
```

### Claude Code Plugin Marketplace

Uses `.claude-plugin/marketplace.json` and `plugins/board/.claude-plugin/plugin.json`:

```text
/plugin marketplace add ./board-skills
/plugin install board@board-skills
```

### Codex Plugin Marketplace

Uses `.agents/plugins/marketplace.json` and `plugins/board/plugin.json`. From
inside `board-skills/`, add this folder as a local marketplace and enable
**Board Skills** in Plugins:

```sh
codex plugin marketplace add "$(pwd)"
```

On Windows PowerShell:

```powershell
codex plugin marketplace add (Get-Location).Path
```

### Cursor Plugin Marketplace

Uses `.cursor-plugin/marketplace.json`. Add `board-skills/` as a Cursor plugin
marketplace and install `board@board-skills`.

## Host Invocation & Reload Rules

Installed copies do not automatically track edits to the source tree. After
changing or updating skills (`npx skills update`, `update-skills`, or re-running
`npx skills add ./board-skills/plugins/board/skills -s '*'`), **start a new
agent session** so the host reloads skills.

| Host | Reads | Invoke a skill as | Notes |
| --- | --- | --- | --- |
| Claude Code | `.claude/skills` or plugin | Skill tool or `/<name>` | `claude -p` hides skills under `--tools ""`; pass `--tools Skill`. |
| Codex | `.agents/skills` or local marketplace | `$<name>` | Local marketplace uses `.agents/plugins/marketplace.json`. |
| Pi | `.agents/skills` in trusted projects | `/skill:<name>` | Trust the project first (accept the trust prompt or start with `pi -a`). |
| Cursor | `.cursor-plugin/marketplace.json` | Cursor plugin skills | Installs the `board` plugin from `board-skills/`. |

## Verify Locally

Run the Foundation-aligned offline maintainer checks from `board-skills/` (or
`python board-skills/tooling/check.py` from the repository root):

```sh
python tooling/check.py
```

This checks manifest identity agreement, skill frontmatter and trigger phrases,
line budgets, reachable resource links, and `evals.yaml` fixture structure
without model invocation.
