# Continuity: when an account runs out, the work moves to another engine

When the Claude subscription runs out overnight, threads should not just sit until the reset. The board recognises
the engine's own notice, deterministically and per engine, and moves the thread to the next engine in the user's
order (Codex, Pi with DeepSeek, Antigravity). The new engine continues the same thread from the board's own record of
it. This document is the design. `board/continuity.py` holds the first slice, which was tested end to end (see
[Spike](#spike)).

## What is already there

| piece | where | what it does today |
|---|---|---|
| limit notice | `board/limits.py` `notice()`, `until()` | reads Claude's and Codex's usage-limit notice and its reset time; the thread waits (`hold`) and the same message starts again after the reset |
| Codex limit in a log | `runs.usage_limit()`, `textrules.usage_limit_at()` | Codex's `error` event ("try again at Dec 10th, 2026 10:40 AM") |
| engine change | `threads.change_engine`, `agents.*_handover` | the user's "run on …": the next run starts a fresh conversation and gets a hand-over (task, where it stands, last answer, the path of the earlier engine's JSONL) |
| decision fallback | `decider.ask_engine` | Codex at its limit means the decision is asked once more on Claude |
| cloud | `board/runners/cloud_runner.py`, `cloud.handover` | cloud sessions' replies are read into `data/logs/<thread>-<run>.jsonl`; cloud threads push their branch |
| left out | `limits.retry_run`, `runs.read_run` | ORCH, reviews and probes end as a failed run with the notice as their text |

## 1. Detection

### Rules

- **Per engine.** Each engine has its own list of signatures (`continuity.SIGNATURES[engine]`). A notice counts only
  for the engine that ran. `402:` means a spent quota from Pi, and nothing from Claude.
- **Only the end of a run.** Only the run's final text (Claude's `result`, Pi's `errorMessage`, the cloud runner's
  last line) or the CLI's own `error` event in the log tail (Codex) is read. Only a short text counts (at most 600
  characters). A report that talks about limits is never a notice. This is the same guard `limits.notice` has.
- **Four kinds.** Each kind has its own consequence:

| kind | means | default response |
|---|---|---|
| `limit` | the plan's window is used up, with a reset time | reset within `wait_minutes`: wait (as today). Otherwise move on, and mark the engine as out until the reset |
| `quota` | credits or balance spent (paid API, OpenRouter) | move on. The engine stays out until the user tops it up (no reset time) |
| `auth` | the sign-in no longer holds (expired token, logged out) | move on, plus one event for ORCH and the user, because signing in again is only theirs |
| `model` | the account refuses the configured model | move on, plus one event: the setting is wrong. (Seen on 11 Dec, see the spike). A Claude or Codex model: see "A refused model" below |

- **Not a failover:** rate limits that clear in seconds (`429` without a plan notice), `overloaded`, 5xx, network
  errors (`ECONNRESET`, `ENOTFOUND`, `WebSocket error`), and aborted requests. These keep today's retry
  (`limits.retry_run`, `AUTO_BACKOFF`).

### Signatures per engine

Real samples come from this PC's logs (Claude and Codex transcripts, Pi sessions). Every row has a fixture in
`tests/fixtures/continuity/`, and `tests/test_continuity.py` checks each one.

| engine | kind | sample (fixture) | source |
|---|---|---|---|
| claude | limit | `You've hit your 5-hour limit · resets 4:30am (Europe/Berlin)` (`claude-limit`) | real, 5 Dec |
| claude | limit | `… · out of usage credits (error type rate_limit, HTTP 429)` (`claude-limit-credits`) | real, Dec |
| claude | auth | `Invalid API key · Please run /login` (`claude-auth`) | CLI wording, no sample yet |
| cloud | limit | the Claude notice, as the cloud runner writes it (`cloud-limit`) | same as Claude |
| codex | limit | `You've hit your usage limit. Upgrade to Pro or try again at Dec 10th, 2026 10:40 AM.` (`codex-limit`) | real, 10 Dec |
| codex | limit | `You've hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Nov 11th, 2026 1:57 PM.` (`codex-limit-credits`) | real, 11 Nov |
| codex | auth | `Provided authentication token is expired.` (`codex-auth`) | real (the same ChatGPT sign-in, through Pi) |
| codex | model | `The 'gpt-6-astra' model is not supported when using Codex with a ChatGPT account.` (`code: model_not_found`) | real, 11 Dec. Not in the slice yet |
| pi (DeepSeek via OpenRouter) | quota | `402: {"message":"This request would exceed your available credits …"}` (`pi-quota`) | real, Dec |
| pi (ChatGPT provider) | limit | `You have hit your ChatGPT usage limit (plus plan). Try again in ~254 min.` (`pi-limit`) | real, Dec |
| pi | auth | `401: {"error":{"message":"No auth credentials found"}}` (`pi-auth`) | OpenRouter wording, no sample yet |
| antigravity | limit | `You've reached your quota limit. Resets 2026-12-18T22:34:56Z.`, `… weekly quota limit. Resets in 6 days, 23 hours.`, `You have exhausted your quota on this model.` (`antigravity-limit*`), `MODEL_CAPACITY_EXHAUSTED` | the agy CLI's wording, from its engine's runner; the code is named in its binary |
| antigravity | quota | `GEMINI_ENTERPRISE_USER_QUOTA_EXHAUSTED` (`antigravity-quota`) | code named in its binary |
| antigravity | auth | `Error: authentication required: run agy once to sign in` (`antigravity-auth`) | the agy CLI's wording, from its engine's runner |

The rows marked "no sample yet" are replaced by real ones the first time they occur. The board appends every
unclassified failed-run ending to `data/logs/unclassified-endings.jsonl`, so a new wording is seen and added as a
fixture. The Antigravity rows come from its engine's runner, which reports agy's stderr as the run's answer; a
sample from a real account running out replaces them when one occurs.

Relative resets (`Try again in ~254 min`, `reset after 2h13m`) are turned into a time. Clock resets go through
`limits.until`.

## 2. Policy

Set by the user in `board-settings.json`. Failover is off by default, and turning it on is the user's choice:

```json
"continuity": {
  "enabled": true,
  "order": {
    "work":    ["claude", "codex", "pi", "antigravity"],
    "orch":    ["claude", "codex"],
    "decider": ["codex", "claude", "pi"],
    "review":  ["claude", "codex"],
    "probe":   ["claude", "codex", "pi"]
  },
  "wait_minutes": 45,
  "return": "stay",
  "cost_caps_usd": {"pi": {"per_thread": 5, "per_day": 20}, "antigravity": {"per_day": 0}},
  "notify_on": ["auth", "model", "quota"]
}
```

- **Order per thread kind.** A thread uses the order for its kind. A thread started on an engine that is not in the
  order is not moved; the board waits for that engine, as it does today.
- **Wait instead.** A `limit` whose reset is within `wait_minutes` is waited for. The thread keeps its engine and its
  conversation. A move costs a fresh conversation, so a reset at 4:30 for a 4:10 cut-off is not worth it.
- **Accounts are board-wide.** The board keeps `state.accounts[engine] = {kind, until, at, sample}`. When one thread
  finds Claude out, every other thread skips Claude for new runs until `until`, without trying it first. A run that
  finds the account working again clears the entry. When `clear()` removes it, matching unexpired thread
  `failovers` records are stamped with `clearedAt` in saved state: their old reset no longer excludes that account,
  including after a restart. A rejected or no-op clear leaves the records alone.
- **Skipping:** an engine that is out, missing on this PC (`agents.engine_missing`), or over its cost cap is skipped.
  A thread also skips accounts it left whose recorded reset is still in the future, unless a successful account
  clear has stamped that record. This applies to both failover and re-homing.
  If no engine is left, the thread waits for the earliest reset (today's `limits.hold`).
- **Cost caps.** Pi (DeepSeek through OpenRouter) and Antigravity bill per token. The board already records each
  run's cost in `data/usage.jsonl` (`usage.record_end`). Before a paid engine takes a thread, the board adds up that
  engine's cost for the thread and for the day. Reaching a cap counts as a `quota` for that engine. Caps are in USD
  and belong to the user. The defaults ship as 5 per thread and 20 per day, inside the board's general spending rule
  (25 per step, 100 per thread). Pi runs also get `--max-budget-usd`-style caps where the CLI offers them.
- **Auth and model** failures move the thread too. They also send one event to ORCH (`notify_on`), because only the
  user can sign in again or change the model setting.
- **A refused model** is not the account: its other models work, so no other thread is touched and Claude is not
  marked out. When a run ends because the account refuses its Claude model (Claude Code's own notice, or the API's 404
  or 400), the same message starts again once on the model before it (`config.CLAUDE_BEFORE`: Opus 5.6 to 5.5, Sonnet
  5.6 to 5.5), local, in the cloud (a new session: a session keeps its model) and for reviews (`model_before`). For six
  hours no run asks for the refused model; ORCH's row hears it once. Like Codex's, the memory is the process's: after
  a restart the next run that names the model asks again. With no model before it the thread follows its order.
- **A named model** survives a turn on another engine: when a thread leaves Claude its own model, or the one picked for
  its cloud session, is kept (`keep_named`) and used again when it comes back.

### Lost sessions and the one-pass budget

- A run that ends with its conversation or remote session gone ("Session not found", Claude's "No conversation found
  with session ID", an Antigravity cloud startup without a verified remote session) is kind `session`. The thread moves
  to the next engine of its order with a hand-over, as for a limit, but the account is **not** marked out: other
  threads on it are fine. Resting and resuming the same session would fail the same way.
- Each thread gets one pass along its order: `len(order) - 1` failovers within `CHAIN_HOURS` (6 h).
- When that pass (or a lost session with no engine left) ends on an **outage** (`OUTAGES`: `limit`, `quota`, `auth`,
  `capacity`, `session`), nobody is asked: the thread waits like a usage-limit wait (`t["limit"]` with `"outage"`, its
  order's `"engines"` and a `"notBefore"` floor of `RESUME_FLOOR_SECS`, 5 min). `limits.due` ends the wait at the
  earliest of its recorded reset or the moment any engine of the order is no longer `is_out` (its reset passed, or a run
  marked it in); the check reads state only, under the lock, with no probe. `limits.resume_due` (every round, and after a
  restart, since the wait is in the state) then starts the same message once; the pre-start guard moves it to an engine
  that is in when its own is still out. A lost session starts fresh: the dead conversation id is dropped and the run
  gets a hand-over. Each restart is counted on the thread (`outageResumes`); after `RESUMES_MAX` (3) within
  `CHAIN_HOURS`, the next exhaustion asks as below. A run that answers clears the count.
- Any other exhaustion (a refused model, a given-up handoff), or an outage past that count, goes to needs-you with one
  question ("Retry it, or move it to done?") and `chainExhausted` is set. Then nothing continues it by itself: no retry
  rest and no wait for a reset. It survives a restart. A run that answers clears it.
- Threads an older board left in needs-you on those endings are looked at once more on start (`board/parked.py`,
  before the board's watches; cloud threads after their probe, in the background): a given-up handoff ("The
  orchestrator left this handoff unresolved…") and Antigravity's environment cap move to the next engine of the order;
  a Codex "Cloud request unresolved" thread does too, only when its request guard is no longer active (a guard is never
  retired here); "Blocked on external outage/limit", a limit, quota, sign-in or lost-session ending, or the old
  one-pass question on one of them gets the outage wait. Held, snoozed or otherwise waiting threads are left alone; the
  caps stay. Each handled thread is marked `parkedRecovered` and logged `parked-recovered` (source `rule`), so a
  second start changes nothing.
- Antigravity's cap on cloud environments running at once ("reached its running-environment limit") is kind
  `capacity`: an account notice like a limit, out for 15 minutes (environments free up as runs end), and the thread
  moves to the next engine.
- A handoff the orchestrator leaves unresolved for three rounds is kind `handoff` (the thread's, not the account's):
  the next engine takes it over with a hand-over and the handoff's message, within the same one-pass budget. Only
  when continuity is off or no engine is left does it go to needs-you as before.
- The decision engine doesn't log a retry for an engine already known to be out: it goes straight to the next one in
  the decider order. A limit that names no reset puts the engine out for `wait_minutes`.

## 3. Handover

### What the next engine gets

`agents.continuity_handover(tid, t)` replaces the three `*_handover` functions, which differ only slightly:

1. the thread's title and **goal**, and its **first message** (the original task)
2. **every user message**, verbatim, in order (messages that are not `by_orch`), plus the orchestrator's
   instructions marked as such
3. a **condensed history** from the portable transcript (below): the last N turns (default 12) with the agent's
   final answers in full, and tool calls as one line each (`ran: pytest -q → 3 failed`, `edited: board/runs.py`)
4. **where:** the folder, the worktree, the branch (`ownbranches.of(tid)`), the last commit, and `git status --short`
5. the **last checkpoint**: the last answer's DONE, LEFT, NEEDS YOU and CHECKPOINT lines
6. **why it moved:** "Claude ended at its usage limit at 02:14; you continue the same message. Don't redo or undo
   what is done: check the files first."
7. the path of the earlier engine's own log, for detail (Claude's JSONL, the Codex rollout, the Pi session)

The message itself follows (the same message that was cut off). The go-aheads it carried still hold, because
nothing ran on them.

### Portable transcript

`data/transcripts/<thread>.jsonl` is one engine-neutral line per event, appended when a run ends:

```json
{"at": "2026-12-12T02:14:03Z", "run": "8c4a290f", "engine": "claude", "role": "user|agent|tool|board",
 "text": "…", "tool": "Bash", "files": ["board/runs.py"], "final": true}
```

It is built by one reader per engine from `data/logs/<thread>-<run>.jsonl`: Claude stream-json (the cloud runner
writes the same format), Codex `exec --json`/app-server events, Pi rpc events, and Antigravity's format. Long tool
output is cut to its first and last lines. The transcript survives an engine change, a cloud move and a board
restart. Any engine can continue from it, and the hand-over is built from it. Size: at most about 2 MB per thread.
Older lines are folded into one summary line, like the decider's summaries.

### A run cut off mid-change

Before the thread moves, the board itself commits the work in progress. The agent can't always do it: Codex's
sandbox keeps `.git` read-only, as the spike showed.

- The commit happens only on the thread's own branch (`ownbranches.of(tid)`, never main, master or a release branch),
  and only if the tree has changes. The board runs `git add` on the changed and new files it can name
  (`git status --porcelain`, ignored files excluded), never `-A` on a folder it shares with others. The commit message
  is `wip: <title> (cut off: usage limit)`. It is not pushed unless the thread is a cloud thread or already pushes
  that branch.
- On a shared folder or a branch that isn't the thread's own, nothing is committed. The next engine works in the
  same folder, so the files are still there, and the hand-over lists them (`git status --short`).

## 4. Cloud threads

**Order.** A cloud thread fails over only between subscription clouds (Claude, Codex, Antigravity) that its kind's `order` lists, never onto Pi or this PC. When the provider the thread runs on is not in that `order`, it does not move: the board waits for the reset, the same as for any engine the user left out of the order. The overflow of a full Claude cloud (`cloudoverflow.py`) goes only to a cloud of `order.work` too.

A cloud session's history lives on claude.ai. The board can't give it to another engine. What it can do:

- **Push at every checkpoint.** A rule in the cloud hand-over and the cloud prompt: at every report (every
  DONE/LEFT block), commit and push the work in progress to the thread's branch. A cut-off session then loses at most
  its last step.
- **The board's log is the history.** `board/runners/cloud_runner.py` already writes the session's replies into
  `data/logs/<thread>-<run>.jsonl` as Claude stream-json. The portable transcript is built from it like any other
  run's.
- **Detection.** The cloud runner reads Claude's notice in the session log. These are Claude's signatures, read as
  engine `cloud`.
- **A session the limit makes unreadable.** The reads go through a short Claude run (the relay's helper), which needs
  the same account. When the account runs out while the session works, every read fails with the notice. With
  continuity on, the runner ends the run with that notice (`end_on_limit` in its run.json), as a local Claude run
  ends, so the move, or the wait for a near reset, is the same as for any thread. Before this the runner kept
  reading until the reset and the thread never moved (found by `tests/continuity_e2e.py`).
- **Moving to a local engine.** The thread turns `cloud: false`. The board fetches the pushed branch into the thread's
  worktree (a new worktree from `origin/<branch>` if there is none). The local engine gets the same hand-over, with
  "the work is on branch X, pushed at <time>; anything after that push is lost".
- **Not possible:** taking the rest of a cloud session's conversation, or its uncommitted files. Nothing reaches them
  once the session stops answering. Pushing at every checkpoint is the remedy.

## 5. The board's own runs

If ORCH stops when Claude runs out, the board stops deciding overnight. Every kind of run gets an order:

| run | today | with continuity |
|---|---|---|
| ORCH | fails with the notice as its text | moves by `order.orch`. ORCH's hand-over is the board view it already gets every run (`orch.notes()`), plus its last 20 messages. ORCH returns to its first engine at the first message after the reset (its conversation carries the most context) |
| decision engine | Codex falls back to Claude once | `decider.ask_engine` walks `order.decider` (one try per engine), skipping engines marked out. `ENGINE_FALLBACK` becomes a list |
| reviews | fail | a review is a fresh run anyway, so it takes the first engine of `order.review` that is in. A review never runs on the engine whose work it reviews when another is in. Also with continuity off: a review that ends without a verdict because its engine failed (usage limit, spent quota, sign-in, crash, empty output) starts again on the next engine that can run it, Claude first, each engine once per review (`reviews.engine_fallback`). A usage limit marks the engine out for reviews until its reset (`reviews.reviewer_engine` skips it). Such a review does not count toward the three-review limit (`reviewgate.refund`, at most `reviews.MAX_BROKEN` per thread) |
| probes | fail | the same, by `order.probe`. The probe's cost cap carries over to the new engine |
| summaries | Claude or Codex | the same as the decider |

## 6. Back again

When the first account resets (its `accounts` entry expires, or a probe of the engine succeeds), the user's
`return` setting decides:

- `stay` (default): a thread that moved stays on its new engine until it ends. A move costs a fresh conversation, and
  going back would cost another. New threads start on the first engine of the order again.
- `return`: at its next message after the reset, the thread moves back. Its old conversation is resumed (`ccid` is
  kept, never cleared by the move) with a delta hand-over: "while you were out, codex did: …" from the transcript.
- ORCH always returns (above).
- Never to an engine the user has taken out of the order since. Such an engine gets no comeback probe either.

### Re-home when an engine resets (`rehome_due`)

`failover()` picks the next engine only when a run ends at a limit. On 18 Dec every engine was out at that moment,
so threads waited for their own engine's reset, days away, and nothing looked at them again when Claude came back.
`continuity.rehome_due()` fills that gap.

- **Trigger:** called every round of the board loop (`orch.WATCHES`, next to `return_due` and
  `limits.resume_due`), only with continuity enabled. `runs.start_run` uses the same move (`rehome_one`) as a
  pre-start guard: no run is spawned on an engine the board knows is out (`is_out`); the thread is re-homed, or its
  message stays queued behind a `prestart` limit wait for that engine's reset (or until a run or a probe on it works).
- **After a start** a mark may be hours old: nothing moves off an engine the board found marked out until its first
  probe has answered, at most two minutes (`comeback.awaited`).
- **Which threads:** idle, not done, not held by the user, with a message waiting to run (a usage-limit wait, a
  queued message, or a last run that ended on an account notice), whose engine is out until later than another engine
  of the user's order is in or back. The target follows `next_engine`'s rules: `cloud_only` for cloud threads (never
  pi, never local), read-only threads only onto read-only engines, cost caps, the model the account has. Adopted
  PR repair threads in cloud move between subscription clouds by the same rules; local repair threads stay put. A reset within `wait_minutes` is waited for instead.
- **The `limit`:** the old engine's wait is cleared (it belongs to that account). The message is queued again and
  starts at once when the new engine is in; when the new engine is still out but back sooner, the message waits until
  that engine's `accounts[...].until + MARGIN_SECS`. `threads.change_engine` drops a foreign-account `limit` the same
  way, and `limits.until` uses the account's known reset when a notice's time of day has already passed.
- **Row note:** `next run on claude at 11:01 (codex out until 22 Dec)` (`movedFrom.note`, shown by `row_note`
  instead of the "moved from" line). The move is logged as `{"decision": "rehome", "from", "to", "resets", "back"}`.
- **ORCH notice:** one board event per round and engine: `claude is back: N threads moved to it`, or, when that
  engine is still out, `N threads moved to claude: their next run is at 11:01, once it is back`.

Design note: ORCH, reviews and probes are not re-homed. They keep their own fallbacks (ORCH and probes fail over by
their orders when a run ends at a limit, reviews through `reviews.engine_fallback`), so `rehome_due` only moves
ordinary work threads.

## 7. Visibility

- **Row:** `moved from claude to codex: usage limit` (`continuity.row_note`), shown under the title for as long as
  the thread runs on the new engine. Hovering shows the time and the notice.
- **Decision log:** `{"decision": "failover", "from", "to", "kind", "resets"}` per move, plus `failback` for a return.
- **ORCH:** one board event per engine going out ("claude is out until 04:30: 3 threads moved to codex"), not one per
  thread.
- **Stats:** failovers per `from>to` and per kind (`continuity.count`), hours each engine was out, and cost on the
  paid engines after a move. These go next to threads per day in `stats.py`.

## Spike

Built in this change, off by default (`continuity.enabled`):

- `board/continuity.py`: `classify(engine, text)` with the signatures above. `failover(tid, t, msg, sig)` moves a
  work thread to the next engine of `order.work`, honours `wait_minutes`, skips engines still out, and records
  `failovers`, `movedFrom` and the `failover` decision. `row_note` and `count` are included.
- `board/runs.py`: at a run's end, the engine's notice is classified. A `limit`, `quota` or `auth` that the policy
  moves restarts the same message on the next engine (with today's hand-over). Otherwise the thread waits, as before.
- `tests/fixtures/continuity/*.json`: 14 fixtures. `tests/test_continuity.py` has 12 tests: every fixture, the
  per-engine rule, the long-report guard, the move, waiting for a near reset, off by default, the last engine, Pi's
  quota, reviews left out, and skipping an engine still out.
- `tests/real_failover_once.py`: **real end-to-end check, passed on 11 Dec.** On a test copy (its own `BOARD_DATA`
  and a scratch git repo), a Claude run ends with the fixture's limit notice. The board moves the thread to Codex,
  and a real Codex run continues the same message and finishes the task. Output:
  `moved from claude to codex: usage limit`, `answer.txt: 42`, `failovers counted: {'claude>codex': 1}`, `PASS`.

What the spike found:

1. **Codex's default model on this PC is refused.** `~/.codex/config.toml` and `board-settings.json` name
   `gpt-6-astra`, which this ChatGPT account doesn't get (`model_not_found`, `model_not_in_accessible_catalog`, with
   codex 0.163 and the app's 0.174-alpha). A failover to Codex with that setting fails at once, so the spike pins
   `gpt-6-luna`. This is why the `model` kind exists, and the failover should test the target engine's model first
   (one cheap call per engine per hour, cached in `accounts`).
2. **Codex can't commit in its sandbox** (`.git/index.lock`: permission denied). This is why the board makes the WIP
   commit itself.
3. Files that Codex's sandbox wrote were unreadable to the board's own user. The cause: Codex runs its commands as a
   sandbox user (`windows.sandbox = "elevated"`), so the file belongs to that user, and Python's temporary folders
   name only `OWNER RIGHTS`, not the board's user. Before a Codex run, `agents.owner_access` now gives the folder the
   board user's inheritable access when it has none. A normal project folder already names the user and is left
   as it is.

## Status

Built, and off until `continuity.enabled` is set (`board-settings.example.json` has the full block, with the
defaults decided: order claude, codex, pi for work threads, `wait_minutes` 45, `return` "stay", Pi caps of 5 USD
per thread and 20 USD per day):

| step | built | where |
|---|---|---|
| 1 detection | per-engine signatures for limit, quota, sign-in and refused model (18 fixtures); Codex's own error events in the log tail, including the API error inside them; board-wide `accounts` (out until the reset, cleared by a run that works); `data/logs/unclassified-endings.jsonl` | `continuity.classify`, `from_log`, `mark_out`, `is_out`, `clear`, `note_unclassified` |
| 2 hand-over | the portable transcript `data/transcripts/<thread>.jsonl` (one engine-neutral line per run); the next run reads why it moved, the goal, the folder, your messages, and the last 8 turns, once | `record_turn`, `history`, `handover_note`, `runs.opening` |
| 3 WIP commit | committed by the board on the thread's own branch, never on main, master, staging or a release branch | `wip_commit` |
| 4 cloud | every cloud message says to push at every report (`cloud.PUSH_RULE`); a cloud run at the limit moves between eligible subscription clouds, with a hand-over naming its pushed branch; never onto Pi or this PC | `failover` (`from_cloud`) |
| 5 board's own runs | the orchestrator, reviews (not closed by the move) and probes (no hand-back) move by their own orders; the decision engine walks its `decider` order | `kind_of`, `decider_chain`, `decider.FALLBACKS` |
| 6 back again | `return`: back to the first engine at the next message after its reset, resuming its old conversation, told what happened meanwhile; the orchestrator always goes back | `return_due` (a board watch) |
| 6 visibility | the row shows "moved from X to Y: reason"; the stats page counts moves per engine pair; the orchestrator hears once per engine going out | `static/board.js`, `stats.window`, `mark_out` |
| 7 cost caps | a paid engine (Pi, Antigravity) over its cap per thread or per day is skipped | `over_cap`, `spent` |
| pre-check, Pi decider, reviews | before a move, an engine whose model is unavailable is skipped (Codex: the account's model list, `~/.codex/models_cache.json`; Pi: a sign-in to the model's provider), with no model call; Pi with DeepSeek answers decisions read-only (`pi -p --mode json`, tools read, grep, find, ls) after Codex and Claude in the `decider` order; a review runs on another engine than the one whose work it reviews | `model_unavailable`, `decider.run_engine_pi`, `continuity.review_engine` |

Checked by `tests/test_continuity.py`, `tests/continuity_on_state_copy.py` (a copy of the live state:
25 open threads each hit the limit; all moved, all shown on their rows and counted, and the 19 local ones went back
after the reset), and `tests/real_failover_once.py` (a real Codex run continues a thread Claude's limit cut off,
and the board reads the file Codex wrote).

`tests/continuity_e2e.py` runs it all on second boards (own port and data folder, one fresh board per scenario)
with a stand-in Claude CLI (`tests/fixtures/continuity/fake_claude.py`) that prints the lines Claude Code prints at
the limit: a local thread moves to Pi (a real, cheap run), gets the hand-over note and finishes there, comes back
after the reset and its next message runs on Claude with the note; a cloud thread does the same, at the start and in
the middle of a session (a simulated cloud session behind the real cloud runner, whose pushed branch the hand-over
names); and the board is restarted through its own menu path while a local and a cloud run go. No Claude account is
used. Its limits: Windows only (netstat, taskkill, PowerShell), it builds the stand-in `claude.exe` from pip's private
console launcher (`pip._vendor.distlib`), it runs real Pi (a few cents, about 15 minutes), so it is no part of CI. It
removes its temp folder and every process started from it when it ends (`E2E_KEEP=1` keeps the folder).

Two things keep that check repeatable: it waits for what it needs (a run's third tick in its log before the account
runs out or the board restarts, never a fixed sleep), and the cloud session's branch is real (a bare repository that
the hand-over's `git fetch` reaches), so Pi's first step is the same every time. Pi is a model, so its own answer can still
differ run to run; the rows check files and the board's records, not its wording. What runs on every push
(`tests/test_continuity_runner_process.py`) is the cloud runner as a real process against the stand-in CLI: at the
message and in the middle of a session it ends with the limit notice, and the board reads it as the account's limit. A
restart with runs going is guarded in CI only by the unit tests (`tests/test_continue_after_restart.py`); the real
processes of it run in the end-to-end check.

## Known limits

Command approvals use the same configured read-only decision-engine fallback as course decisions. A confirmed,
unexpired usage limit skips that primary account immediately; after the reset it is tried again. Each fallback
parses the command's `STEP` reply, preserves actual denials and user-only permission cards, and fails closed if no
configured engine can answer. `tests/test_step_failover.py` covers the running-command path, bounded fallback,
permission guards, reset expiry, late answers and cost accounting. This behavior is code, not a prompt change.

- **Fixture-only paths.** Antigravity's notices come from the agy CLI's wording in its engine's runner, and the
  cloud path from Claude's notice as the cloud runner writes it. Neither has a sample from an account that really
  ran out, because one only appears when that happens. The fixtures cover both. A real sample replaces a fixture
  when one turns up in `data/logs/unclassified-endings.jsonl` or a run's log.
- **Summaries.** The note writer stays on Claude Haiku without a fallback. When Claude is out, a summary can be
  missing until the reset; decisions and runs still move on.
- **Transcript.** It holds the messages and answers, not each tool call. The hand-over points to the earlier
  engine's own log for those.
- **Sign-in failures.** A thread that moved because of a sign-in failure only notifies the orchestrator; signing
  in again is the user's.

## Quota readings and Red handover

With continuity enabled, the Board reads Claude stream events and Codex session files, app-server snapshots and updates. Idle refresh uses Codex app-server and Antigravity’s usage command. An idle Claude account can only be read by a real Claude turn, a one-line Haiku reply that counts against the subscription, so it is checked only in three cases: once a Yellow or Red window’s reported reset has passed; every \`continuity.reset_probe_minutes\` from 15 minutes before to 90 minutes after a reset in \`continuity.reset_schedule\` while a stale Claude reading is Yellow or Red (a Green or missing reading is left alone, and a reported reset alone waits until it has passed); and, with \`continuity.prefer_expiring_quota\`, once per \`continuity.probe_minutes\` while its stale readings would show spare allowance about to reset once refreshed. A failed Claude check also waits \`continuity.probe_minutes\`. Set \`continuity.probe_claude\` to false to turn these checks off. Set \`continuity.quota_probes\` to false to disable active quota reads. This is separate from the recovery calls controlled by \`continuity.probe_minutes\`. Set \`continuity.probe_openrouter\` to true only when Pi runs on the OpenRouter key in \`OPENROUTER_API_KEY\`. That opt-in reads the key budget over HTTPS. Local cost estimates do not determine subscription usage.

The page route \`GET /api/quota\` exposes per-account windows, UTC resets, sample age information, source, confidence and probe failures. A missing reading means unknown. \`nextExpectedReset\` is the earliest reported or calendar reset; a reset reported for a usage window of a calendar entry’s length replaces that entry’s estimate. \`fullResetHours\` is when every window and every calendar entry has reset, so a five-hour window read alone never stands in for a weekly entry, and \`unusedPct\` and \`burnSoon\` need a fresh reading of every window that still counts. A calendar names the accounts claude, codex, antigravity or pi, with weekly windows or rolling windows of at least two hours. A rolling window without an anchor follows the reported reset of the usage window of the same length (five_hour or 300m for five hours) and gives no estimate while none is reported. The settings page refuses a calendar with a mistake; from a hand-edited file the board uses the valid windows, and \`resetScheduleProblem\` here and the orchestrator’s notes name the rest. \`pctPerHour\` is the change in percentage points per hour between fresh observations of the same reset window. \`estMinutesToRed\` uses that rate only when positive. A stale sample cannot initiate Red handover. Away from resets, Codex, Antigravity and OpenRouter usage is read at most every \`continuity.probe_minutes\` (30 to 60 minutes; 45 when it is 0, which only turns off recovery calls) and only while no fresh reading exists. Two kinds of account are instead refreshed about two minutes before their readings become stale: an account with a running thread that is Yellow or Red, or that only probes can read (Antigravity, OpenRouter) and is within 15 points of Yellow, so that a Red handover can start, and, with \`continuity.prefer_expiring_quota\`, a Green account whose windows all reset within \`continuity.burn_before_reset_hours\`. From 15 minutes before to 90 minutes after a reset, usage is read every \`continuity.reset_probe_minutes\`. Between reads, a stale Yellow or Red reading of any account, Claude’s included, keeps its level for routing and in this view until its reported reset, or for 81 minutes when it reported none, because usage cannot fall before a reset. A Red handover still needs a fresh reading; there a stale Claude reading counts as Yellow at most. Failed Codex, Antigravity and OpenRouter refreshes wait one, five and then fifteen minutes between attempts, and at most \`continuity.reset_probe_minutes\` after the last attempt once a reset window opens.

Cloud launches stay on available cloud subscriptions. Explicit environment and skill selections stay with their provider. A Red transfer requires the finished message in SQLite and the synced transcript for this run. Read-only threads stay in place. Local dirty work requires an owned branch, policy clearance and a successful commit with hooks. Cloud work requires the exact pushed revision and this turn’s handover trailer. A failed check keeps the original session.

## Supervisor reserve and build-pool cycling

For 24/7 operation one low-burn subscription can supervise while build work cycles through the others. Both parts are off by default.

`continuity.supervisor_reserve_pct` (0 = off, for example 70) protects the supervisor engine: `continuity.supervisor_engine`, or the engine the orchestrator runs on when that is empty. A name that is no engine turns the reserve off. Once one of its usage windows reaches the reserve, new work threads go to the other engines of the work order and no review goes to it, not even when it is the only reviewer left: a review then does not start, and the request says so. Hand-overs, failovers, re-homes, returns after a failover and cloud overflow skip it too, even when every other engine is out. The board checks this before every work or review turn starts, whoever sent the turn: the board's own, a message or option of the user, send now, a message that resumes an idle thread, and a thread somebody put on the supervisor by hand, also when the supervisor is not in the work order. Such a turn starts on the greenest other engine of the work order that takes new work, a Red one too while pool cycling is off (the review order for a review, which also keeps off the reviewed account while another reviewer can take it). The thread moves there with a hand-over note: a local thread's work stays in its folder for the next engine, and a cloud session first pushes its work in one turn, which goes ahead of every other queued message of the thread, the user's included; the turn starts on the other provider once origin holds that commit. When no other engine can take it, the turn does not start, also with pool cycling off: the thread waits as a board rest (`parked.on` `quota-reset`, `parked.reserve` true) and starts by itself once another engine can take it or the supervisor resets. A turn already running finishes where it is. The user's "/compact" and a cloud session's hand-over push do no build work, so they are not held. The orchestrator's and the decision engine's own routing never look at the reserve. It gives way only on the account's `burnSoon` (as `GET /api/quota` shows it): the account is Green, every window that still counts has a fresh reading, and every window and every entry of the reset calendar resets within `burn_before_reset_hours`, and at least a quarter of the most used one is unused. Work on a short window spends the weekly window too, so a short window resetting soon never lifts the reserve while a weekly window resets later, and a stale reading only bounds the usage from below, so it never lifts it. With `continuity.supervisor_allow_work_fallback` set to true, the supervisor also takes work and reviews as a last resort, when no other build engine is below Red.

`continuity.pool_cycling` (false by default) parks work while the build pool is spent. The build pool is every engine of `order.work` this PC or the cloud can run; a reserved supervisor without the fallback counts as spent. When every one of them is Red or out, the board's own next run of a work thread does not start. The thread waits as a board rest, not a question for the user. Its `parked.on` is `quota-reset` and `parked.until` is the pool's soonest expected reset: an outage's recorded end, the reported reset of the windows that hold an engine at Red, or the reset calendar's estimate. The pool rule never parks reviews, probes, the orchestrator or threads on an engine outside `order.work`; a work or review turn the supervisor reserve holds waits all the same (see above). A message the user writes to a parked thread starts it anyway, and so does an option the user clicks; the user's send now, Run all or play key starts that message once past the spent pool, parked or not, and lifts a park. A thread on the supervisor past its reserve is the exception: its turn would spend the reserve, so the user's message and clicks wait with the park too. A thread has one park, on its oldest held message: a later board message waits behind it, and after the wake each one checks the pool again when its turn comes. Anything else that clears the park (another run starting on the thread) gives no pass past the spent pool.

While pool cycling is on, a Red reading that has gone stale still counts until its reported reset, or until the next calendar reset after the reading was taken. Usage only drops at a reset, so parked work does not wake just because a reading aged. Every round of the board's loop, and right after a quota probe or an engine comeback, the board checks the parked threads. Once a build engine is back below Red, each one starts on the best engine of the work order. "Best" means the greenest; the thread keeps its own engine when that is just as green, and with `prefer_expiring_quota` the board picks the Green one that resets soonest. A thread somebody moved to another engine while it was parked stays there. A hand-over picks its successor by the same rule, so an engine whose stale Red reading still holds is skipped there too. A cloud thread that never started gets a fresh session on the best provider. A cloud session goes on where it is while its provider takes build work (Green or Yellow); on a provider that is Red or kept for supervision, the session first pushes its work in one turn there, and the parked message starts on the best provider once origin holds that commit. If the commit is not on origin yet when that turn ends, the thread stays on its session and the parked message keeps waiting; every round checks origin again, and the thread moves once the commit is there. After 30 minutes without it, or when the turn's answer cannot prove a push at all, the thread keeps its session, so nothing the session did is left behind, and its parked build work stays parked: it does not run on a provider that is Red or kept for supervision. The board asks the session for another push 30 minutes after it stopped waiting; that push gets the same 30-minute wait, and if it fails too, a third push comes 60 minutes after that. After three pushes it asks no more, the orchestrator gets one line, and the parked message waits until that provider takes build work again (its reset, or its reserve lifted); then it runs on the session. A push turn that breaks off, one a restart cuts off, or a hand-over cancelled at its end counts as one of the three; one cancelled because somebody put the thread on hold does not, and the push is asked for again once the hold ends. A push turn somebody stops or deletes on purpose ends the hand-over: no other push is asked, the stop's question stays on the row, and the parked message waits for its provider. If the user writes while a push is on its way off the supervisor past its reserve, their message waits too and runs where the thread moves; once the reserve no longer holds (its `burnSoon` window, or the reserve turned off), the next wake starts the waiting thread. If the user writes while a push is on its way off a Red provider, their message runs on the session and the parked message stays held; that push then moves nothing, because it would miss what their turn does, and the session is asked for a new push without counting a try. If the park was taken off while the push was on its way, a failed or cancelled push parks the message again. If the policy refuses the push itself, the park stays as well, the orchestrator hears it once, and every round asks the policy again; a thread that never leaves its session (read-only, or with an adopted pull request) gets no push turn and waits for its provider. While any such park is kept, a round in which provider checks fail neither starts the message on the kept provider nor moves the thread without its session. When the owner takes that provider off the work order, the parked message waits for it to take build work again and the orchestrator hears it once; then it starts on the session. A held thread's parked message waits for the hold to end instead of being retried by the queue sweep. The orchestrator reads what a kept park waits for in the thread's park note. Only `continuity.supervisor_allow_work_fallback` lets parked work run on the kept supervisor instead. A provider that is out cannot run that turn: the thread moves at once, on its last confirmed branch. Normal slot limits still apply. The queue sweep leaves a parked thread to its wake, also when another message of the thread went on meanwhile, and a park is kept in the board's store, so it survives a restart. The orchestrator gets one line, for example `codex reset (Green): woke 2 parked work threads, nothing for the user to do; on codex: T12, T14`. A thread none of whose engines can run here any more waits for its rest's timer; once that timer is gone, the pool rule no longer applies to it, as at a first start, and it starts where it is, unless that turn would run on the supervisor past its reserve: then it waits until another engine can take it or the supervisor resets. If the wake is missed, the rest's own timer at the reset runs the wake itself: every parked thread starts the same way, and the orchestrator still gets one line. Turning pool cycling off releases parked threads on the next round, on the engine they are on; a thread on the supervisor past its reserve moves to an engine that takes new work (a Red one too) or keeps waiting, and the orchestrator gets one line for the round. A session kept on the supervisor past its reserve gets its further pushes on the usual schedule, also when the supervisor is not in the work order.

`GET /api/quota` also reports `poolCycling`, `buildPool` (each build engine's level), `poolExhausted`, `parkedWorkCount`, `nextBuildReset` (`engine`, `at`, `source`, `hoursToReset`) and `supervisor` (`engine`, `reservePct`, `usedPct`, `reserved`, `allowWorkFallback`).
