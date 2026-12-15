# Board Skills Marketplace

Installable skill marketplace for [Board](https://github.com/osnova-gmbh/board), structured to match the Foundation / `cogit-foundation` multi-client plugin marketplace layout (Claude, Codex, Cursor, and `skills` CLI).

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

Each skill includes an `evals.yaml` with positive trigger prompts and negative distractors.

## Installation

### Claude Code Plugin Marketplace

Uses `.claude-plugin/marketplace.json` and `plugins/board/.claude-plugin/plugin.json`.

From a local checkout of `osnova-gmbh/board`, register the `board-skills` subfolder as a marketplace and install the `board` plugin:

```text
/plugin marketplace add ./board-skills
/plugin install board@board-skills
```

### Codex / Agents Plugin Marketplace

Uses `.agents/plugins/marketplace.json` and `plugins/board/plugin.json`.

Point your Codex / OpenAI Agents plugin marketplace configuration at the `board-skills/` directory and install the `board` plugin (`board@board-skills`).

### Cursor Plugin Marketplace

Uses `.cursor-plugin/marketplace.json`.

Add the `board-skills/` directory as a Cursor plugin marketplace and install the `board` plugin (`board@board-skills`).

### Universal `skills` CLI (`npx skills`)

Install all skills directly from a local checkout (run from the `osnova-gmbh/board` repo root):

```sh
npx skills add ./board-skills/plugins/board/skills -s '*'
```

Or install directly from GitHub:

```sh
npx skills add https://github.com/osnova-gmbh/board/tree/main/board-skills/plugins/board/skills -s '*'
```

### Updating Installed Skills

To pull the latest skill updates after changes land on `osnova-gmbh/board`:

- **`skills` CLI**: run `npx skills update` (or your environment's `update-skills` helper/command, or re-run `npx skills add ./board-skills/plugins/board/skills -s '*'`).
- **Claude / Codex / Cursor plugin marketplaces**: pull the latest `osnova-gmbh/board` checkout and refresh/update the `board@board-skills` plugin from the marketplace.

### Optional: Loading Directly in Board's Folder Scanner

Board's `skills.py` scans `BOARD_SKILL_ROOTS` (in addition to installed user skill folders). To expose these skills directly from a checkout without installing globally:

```sh
export BOARD_SKILL_ROOTS="/path/to/board/board-skills/plugins/board/skills"
```
