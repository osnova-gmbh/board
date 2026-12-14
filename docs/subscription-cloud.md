# Subscription cloud execution

Cloud execution uses the user's signed-in subscriptions. The board does not use OpenAI's metered Agents API, Gemini's metered Interactions API, or API keys for this feature.

## Default placement

`default_where` remains `cloud`. New Claude chats use the existing Claude cloud integration. New Codex chats use `codex exec --cloud --json` when the installed CLI supports it. Codex requires a saved ChatGPT login with Codex Cloud access; its native client checks subscription access. A missing login or unavailable cloud service is an explicit run failure, never an automatic paid API or local execution fallback.

The following work stays local:

- The board's live folder or data.
- A folder without a GitHub remote.
- An explicit `cloud: false` request.
- A task with a declared `local_why`, including local files, devices, browser sessions, Windows-only programs, local servers or unpushed work.
- An engine whose subscription cloud cannot be driven by the board's supported interface.

The orchestrator must declare PC dependencies before dispatch. The board cannot infer every hardware or file dependency from the folder alone. Existing local chats are not silently migrated.

## Codex

The native client selects a cloud project from the local repository. `codex_cloud_env` optionally selects a saved cloud environment for new sessions. A thread may override it with `cloud_env` on creation or `env` when moved. Configure repository access, tools and credentials in Codex Cloud using the existing ChatGPT account.

The relay sends the prompt on stdin, preserves UTF-8 and line endings, reads JSONL events, and records the remote UUID in `cloudSid`. It never places that UUID in `codex_sid`, so returning to local work cannot attach to a remote conversation. Follow-up messages use `exec --cloud --json resume <UUID> -`. Changing provider, cloud model or environment does not reuse an incompatible remote conversation.

The native client owns cloud permissions. Local sandbox flags, hooks, approval bypass flags and API-key authentication are not passed to it. The existing grant restriction and after-the-fact cloud command checking still apply. API keys inherited by the board are removed from the relay child's environment.

Stopping the relay requests interruption on platforms with the native signal channel. On Windows it detaches the watcher; this is **not confirmation that remote execution stopped**. The session remains on the provider. This limitation also exists for the Claude cloud integration. No local or remote task is restarted automatically by the relay after a submission failure.

## Antigravity: subscription integration blocked

Google provides subscription Remote Agents. This is different from Remote Control, which continues to execute on the user's own computer.

However, Antigravity CLI 1.5.30 explicitly rejects the board's non-interactive transport:

> error: --remote-agent does not support --print yet

Its ACP server also exposes no documented remote-agent option. The board therefore keeps these chats local and states the actual interface limitation. Antigravity subscription cloud support is **not implemented** by this change. A reliable adapter needs a supported subscription remote control protocol or remote print/streaming support; adding a cloud flag to the current print-mode runner would fail. No separately billed API substitute is enabled.

Sources: [Codex with a ChatGPT plan](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan), the installed `codex exec --help` / `codex exec resume --help`, [official Codex cloud execution source](https://github.com/openai/codex/blob/main/codex-rs/exec/src/remote.rs), and [Antigravity Remote Agents limitations](https://antigravity.google/docs/remote-agents/#current-limitations).

## Validation scope

Regression coverage uses isolated temporary data and deterministic CLI stand-ins. It checks placement, provider identity, incompatible session changes, launch/resume arguments, large Unicode messages, subscription-only authentication, failure reporting and pre-launch stopping. Live subscription execution requires the user's account and environment; stand-ins do not establish that a particular account currently has provider access.

Verified on Windows with Python 3.11 on 14 December 2026: 467 regression tests passed, with 36 subtests; Ruff passed; mypy passed for 89 source files; JavaScript syntax and Git whitespace checks passed. No live cloud task or paid API request was used for verification. The implementation is preserved on an isolated local branch and has not been merged, installed or used to migrate existing chats.
