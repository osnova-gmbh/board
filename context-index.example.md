# Context index

A generic template. The board keeps your own copy in its data folder (`<data>/context/index.md`), which never goes
into Git. Fill it with pointers, not with the documents themselves. Agents read this file only when a task needs it
(`GET /api/context/index`, optionally `?section=<heading>`); it is never preloaded into a prompt.

## Machine and routing overview

- Machines: `<machine-name>`: what runs there (the board, local agents, test browsers).
- Routing: which work stays on this machine, which goes to cloud sessions, and why.
- Ports and services: `<service>` on `localhost:<port>`.

## Local and remote repositories

| Repository | Local folder | Remote | Target branch | Notes |
| --- | --- | --- | --- | --- |
| `<owner>/<repo>` | `<path/to/checkout>` | `https://github.com/<owner>/<repo>` | `staging` | what it is |

## Information sources and links

- Docs: `<https://docs.example.com/...>`
- Dashboards: `<https://dashboards.example.com/...>`
- Issue trackers: `<https://issues.example.com/...>`
- Knowledge links: `<https://wiki.example.com/...>`

## Owner and company master profile

- Master profile: `<path/or/uri/to/master-profile.md>`: who the owner is, the company, tone and standing preferences.
  Read it on demand, only when the task needs it.

## Curated Obsidian vault folders

Only the folders listed here may be looked up, and only on demand:

- `<vault>/<folder-a>`: what it holds.
- `<vault>/<folder-b>`: what it holds.

## On-demand lookup policy

- Do NOT preload this index, the master profile or any vault folder into a prompt by default.
- Look up one section when the task needs it (`?section=<heading>`), then only the files it points to.
- Never copy secrets, credentials or personal data from these sources into a commit, pull request or public text.
