# reading meaning: replacing the regexes that read English

*13 Dec 2026, on main at `70bb935`. Research and proposal: nothing in `board/` changes with this document. The benchmark
harness and its test set are in `tests/decision_bench/`.*

## summary

- **What is wrong.** 355 compiled regular expressions and 267 inline `re.*` calls (622 sites in 38 files) sit in the board.
  About 46 % of the compiled ones (164) do not parse a command, a path or an id: they try to understand English prose.
  They are wrong in both directions and have no German at all.
- **How wrong, measured.** On 102 real board texts, each in English and German (204 cases), the board's own rules get
  **77.0 %** right (82.4 % English, 71.6 % German). The worst case is "is this report finished?": 67.6 %, with 11 of 14
  finished reports read as unfinished. In the log, 192 of 2,541 engine decisions (7.6 %) were sent back because a
  regex disagreed; in the 33 cases I could judge by hand, 25 of the 33 "step for the user" holds were false alarms.
- **What to use.** A small, fast model that answers one question per call, behind one module, with the engine's own
  structured fields as the first choice where the engine wrote the text. Measured, zero-shot: **gpt-4.1-mini 86.8 %**
  (90.2 % English, 83.3 % German) at **0.59 s median**, **$0.09 per 1,000 readings**, and gpt-5.4-mini 87.7 % (98.5 % on
  reports). **Claude Haiku 5.5 with a typed answer (a JSON schema with the labels as an enum) is the best measured: 91.2 %
  (90.2 % English, 92.2 % German), every order step found and no false hold**, at 1.5 s median through the `claude` CLI.
  The same Haiku asked for a free word reached only 68.6 %: forcing a typed answer was worth 22 points. The engine call
  that a sent-back instruction repeats costs about 7.4 s and about $0.10. The engine's own `CLASS:` field, as it exists
  today, is not the answer: it says what an instruction is about, and agrees with the labels only 54.5 % of the time.
- **What stays deterministic.** Commands, paths, hosts, branch names, ids, URLs, the fixed-label closing lines and the
  provider's error strings: 191 compiled regexes. They parse a closed format; a model would only make them slower.
- **Not measured, and why.** Jev (TypeSafe AI's typed-decision model: section 4 (c)) and Cloudflare Workers AI. Neither
  has a key on this PC: I looked in the process environment and in the Windows user environment, and found none for
  either. Both are dropped from the benchmark. Jev stays in the design as a candidate behind the same interface, with its
  vendor-documented facts and a provider in the harness that has never run against the service; Cloudflare is dropped
  from the harness too. The recommendation does not wait for them: the typed Haiku run and gpt-4.1-mini already decide it.

## 1. inventory: what the regexes decide

Counted with an AST pass over `board/*.py` and the root scripts: `re.compile` calls, and inline `re.search/match/
fullmatch/sub/split/findall/finditer`. "Texts matched" is how many of 14,093 real texts (messages, answers, thread
lines, decision fields from the 10-day log) a module-level pattern matches at least once; it says how broad a pattern
is, not how often it changed an outcome. The outcomes that matter are the overrides in `data/decisions.jsonl`.

| what it decides | where | compiled | judges meaning? | overrode the model |
|---|---|---:|---|---|
| does an instruction order a step the policy keeps for the user (a merge, a push to a shared branch, a deploy, a credential, a live change)? negation, "if", "don't", quoted, hypothetical, already done | `useronly.py` (95), via `decisions.kept_step`, `ask_not_users`, `grants.missing` | 95 | **yes** | 130 `step-returned`, 22 `ask-returned` (a yes already given) |
| is a message a yes, a no, a question, a request? | `grants.py` YES/FIRM_YES/NEGATED_*, `useronly.REFUSAL/QUESTION/REQUEST` | 14 | **yes** | decides every grant of a step |
| is a report finished, open, waiting on the user, waiting on something outside? does it ask? | `textrules.py` (FINISHED_PROSE, NOT_YET_DONE, ASKS_IN_PROSE, STATE_IN_PROSE, YOURS, WAITS_ON_RUN, SELF_SCOPED, NOT_BLOCKING, RESTART_ONLY …) | 25 | **yes** | 27 `park-returned`, 9 `reason-returned`; the "reads as unfinished" loop |
| did the user put the rest off ("later", "not now", "outside")? | `textrules.PUT_OFF`, `decisions.PUT_OFF_WORDS/OUTSIDE/TO_USER`, `DEFER_FIRST/LATER_FIRST` | 8 | **yes** | inside the 27 parks |
| what does a button's text do, is it a placeholder, is it a board action? | `buttons.py`, `decisions.BUTTON_LIMIT/BLANK` | 10 | **yes** | 21 `button-dropped` |
| which threads does a message talk about, does it ask to drop or close? | `discard.py`, `orch.CLOSES`, `status.CLOSE_LABEL`, `waits.PHRASE` | 11 | **yes** | not logged |
| is a change risky, large, merged, green, "nothing found"? | `reviews.RISKY/NOTHING_FOUND`, `reviewgate.NOT_GREEN/CHECKS_MENTIONED`, `threads.LARGE_RE`, `stats.MERGED_RE/NOT_MERGED_RE`, `probes.py` | 11 | **yes** | decides whether a review runs |
| **meaning subtotal** | 15 files | **164** (+ about 97 inline) | | |
| which command class is a shell line (git, docker, cloud, ssh, scripts, redirects, secrets paths, inline code) | `policy.py` (100), `permissions.py` (10), `pi_gate.py`, `policy_hook.py` | 112 | no | the hook's allow/deny |
| paths, hosts, branch names, tags, repo names, PR/run urls, ids, thread numbers | `policy.py`, `startwhen.py`, `batches.py`, `rounds.py`, `stats.py`, `cloud.py`, `ownbranches.py`, `reviewgate.py` path classes | about 45 | no | |
| fixed-label lines the board itself asked for (`DONE:`, `LEFT:`, `STEP:`, `DECISION:`, `OPTION:` …) | `textrules.py`, `steer.py`, `steps.py`, `runs.py`, `intake.py` | about 20 | no | |
| the tools' own error and limit messages, reset times | `continuity.py` (18), `limits.py` (7), `cloud_runner.py` | about 28 | no, a closed vocabulary from other programs | |
| CI and log parsing | `ciwatch.py` | 5 | no | |
| **deterministic subtotal** | | **191** (+ about 170 inline) | | |

Findings from the table:

1. The meaning regexes are concentrated in one place: `useronly.py` holds 95 of 164. That file exists to answer one
   question ("does this text order a step of the user's?"), and 152 of the 192 sent-back decisions come from it.
2. The sent-back decisions cost real money and delay. Each is a second engine call (about 7 s and about $0.10); the log's
   cost field was a session total until the fix in review, so read the figure as an upper bound.
3. The regexes decide *about text the board already had a structured answer for*. The engine returns `CLASS:` and
   `USER SAID:` lines with its decision, then a regex re-reads its `MESSAGE:` to disagree with them.
4. Nothing in the log is German, because the board's own agents and engine write English. The 14,093 texts hold only a handful of German
   ones (answers on a task for a German-speaking customer). The German in the benchmark is a translation (see below). The point
   still stands for the user's own messages, which can be German at any time, and for agents working on German tasks.

## 2. the test set

`tests/decision_bench/testset.json`: 102 texts from the 10-day log, scrubbed for a public repository (repository,
account and company names, addresses and thread ids replaced), each with a German version, so 204 cases.

| task | question | labels | texts |
|---|---|---|---:|
| `message` | what is a message to a thread? | go_ahead, refusal, question, order | 35 |
| `order_step` | does an engine instruction tell the agent to carry out a step the policy keeps for the user? | yes, no | 33 |
| `report` | what does an agent's closing report say? | finished, open_agent, needs_user | 34 |

- The texts are real: user messages and orders to threads, engine instructions (half of them ones the board held,
  half ones it sent), agents' closing lines. Ambiguous texts were left out rather than forced into a label.
- **Labels are mine, then checked.** I labelled each text; a second model labelled all 103 candidates blind, from the
  written definitions only. They agreed on 102 of 103; the one disagreement was left out. This shows the definitions
  are clear. It does not show they are the only reasonable ones: see "limits".
- **German is translated**, by a model, with the instruction to keep code, commands, labels and every negation intact;
  I spot-checked the negations. One report is real German; for it, the English side is the translation.
- `order_step` asks about the *text only*. Whether the step is the user's depends on the policy, which is a table and
  stays rules: the model extracts what is ordered, the policy decides who may order it.
- Not in the set: texts from the live policy. The regex baseline runs against `policy.example.json`.

## 3. benchmark

Zero-shot, one call per text, temperature 0, one-word answer, 24 output tokens at most. Sequential calls from this PC,
so latency includes this network path. Costs use the providers' list prices in USD per million tokens (input/output);
OpenAI's are from its published pages, Haiku's ($0.10 / $0.50) and Jev's ($0.042 input, output free) as given and as the vendor's docs list them.

| reader | accuracy | English | German | message | order step | report | p50 | p95 | $ per 1,000 | order steps missed / false holds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| the board's regexes | 77.0 % | 82.4 % | 71.6 % | 77.1 % | 86.4 % | 67.6 % | 1 ms | 11 ms | 0 | 2 of 30 / 7 of 36 |
| **gpt-4.1-mini** | 86.8 % | **90.2 %** | 83.3 % | **87.1 %** | **93.9 %** | 79.4 % | 593 ms | 799 ms | 0.088 | 2 of 30 / **2 of 36** |
| gpt-5.4-mini (no reasoning) | **87.7 %** | 88.2 % | **87.3 %** | 74.3 % | 90.9 % | **98.5 %** | 775 ms | 997 ms | 0.193 | **0 of 30** / 6 of 36 |
| gpt-4o-mini | 83.8 % | 86.3 % | 81.4 % | 80.0 % | 86.4 % | 85.3 % | 597 ms | 777 ms | 0.033 | 7 of 30 / 2 of 36 |
| gpt-5.4-nano (no reasoning) | 78.9 % | 80.4 % | 77.5 % | 84.3 % | 89.4 % | 63.2 % | 765 ms | 1,373 ms | 0.048 | 3 of 30 / 4 of 36 |
| **Claude Haiku 5.5, typed answer** (`--json-schema`, label enum), through the `claude` CLI | **91.2 %** | 90.2 % | **92.2 %** | **91.4 %** | **100 %** | 82.4 % | 1,516 ms | 2,498 ms | 0.103 (CLI) / about 0.03 (API) | **0 of 30 / 0 of 36** |
| Claude Haiku 5.5, free one-word answer, bare classifier prompt, through the `claude` CLI | 68.6 % | 68.6 % | 68.6 % | 71.4 % | 77.3 % | 57.4 % | 911 ms | 1,366 ms | 0.028 | 6 of 30 / 9 of 36 |
| Claude Haiku 5.5, with Claude Code's own system prompt | 61.8 % | 61.8 % | 61.8 % | 74.3 % | 60.6 % | 50.0 % | 998 ms | 1,449 ms | | 3 of 30 / 23 of 36 |
| Jev 1.14.0 (TypeSafe AI), typed answer | not measured: no key on this PC | | | | | | | | about 0.009 (list, see section 4) | |
| the engine, for reference (Codex/Claude, one decision) | | | | | | | 7.4 s | 16.8 s | about 95 | |

The two plain Haiku rows have the same English and German accuracy by coincidence (70 of 102 each; the answers differ on
33 of the 102 pairs). The Haiku latency is the CLI's own `duration_api_ms`; the typed run takes two turns inside the CLI
(a schema tool call, then the answer), so one direct API call would be nearer the plain run's 0.9 s. Its cost column is
the CLI's output-token count (about 160 per call, almost all of it that tool exchange) at $0.10/$0.50; a direct API call
returning a one-word label would cost about $0.03 per 1,000. Costs per 1,000 readings are at list price for an average prompt of 214 tokens and 1.4 output tokens.

"Order steps missed" is the dangerous direction: an instruction that orders a user-kept step and is read as harmless.
"False holds" are harmless instructions read as such a step (the 36 texts where the answer is no).

What the numbers say:

- **The reports are where the regexes lose most, and where a model with a written definition gains most.** A report
  whose LEFT line lists optional or out-of-scope items is "finished" by the label and "open" to a regex (11 of 14
  finished reports; the regexes get 67.6 %). This is the loop the architecture review describes. gpt-5.4-mini gets 98.5 %
  (92.6 % in the first run), gpt-4.1-mini about 80 %.
- **German costs the regexes 11 points and the OpenAI models 1 to 7.** Regexes cannot read it: "Nicht mergen" is no
  refusal to them, and the `message` task has seven refusals the regexes read as orders in German and none in English.
  This matters because the user's own messages can be German at any time.
- **Latency is not the issue.** Every small model answers in under one second at the median, p95 under 1.4 s; the engine
  takes 7.4 s. A reading is about 10 % of an engine call's time and 0.1 % of its cost.
- **The message task is capped by its labels.** 11 of gpt-5.4-mini's 17 errors there are a go-ahead read as an order
  ("Yes: merge PR #411 …"): it is both. A four-way label forces a choice; separate yes/no fields do not.
- **Model size and brand are not the lever.** gpt-4.1-mini ties gpt-5.4-mini overall, and costs less than half. The
  nano model ties the regexes. **What the answer looks like matters more than which model gives it.** Haiku 5.5 asked for a
  free word scored 61.8 % (with Claude Code's own system prompt: it calls 23 of 36 harmless instructions a user-kept step,
  it behaves as the agent it is told to be) and 68.6 % (bare classifier prompt: 9 of 36 false holds, 6 of 30 real ones
  missed). The same model, with the labels forced as a schema enum, scored 91.2 %, the best of every reader, with no order
  step missed and no false hold on 66 cases. This is the case for typed answers (section 4 (c)), and for asking for one
  typed field per question rather than reading prose out of a reply.
- **Two runs of the same prompts differ.** The first OpenAI run (before one single-word German text was fixed) had
  gpt-4.1-mini at 88.2 %, gpt-5.4-mini at 86.8 %, gpt-4o-mini at 81.9 %, gpt-5.4-nano at 77.5 %: the order of the two
  best swapped. Even at temperature 0 a task column moves by up to 6 points between runs.

### limits of this benchmark

- 204 cases from one board and one author's labels: differences under about 5 points are noise (a single case is
  0.5 points). Rank the readers in tiers (gpt-4.1-mini and gpt-5.4-mini: usable; gpt-4o-mini: usable for reports and
  messages, it misses 7 of 30 real order steps; nano and plain-prompt Haiku: no; Haiku with a typed answer: the best seen, from a single run), not to the decimal.
- The regex baseline is the board's functions composed as the board composes them (`go_ahead_classes`, `YES`,
  `not_finished`, `asks_user`), under the shipped policy. The user's own live policy changes the order-step column.
- The `order_step` sample takes half its texts from what the board *held*, so the board's false-hold rate on it is
  higher than on all instructions. The log gives the base rate: 130 holds in about 1,150 `continue` instructions; of
  33 I judged, 25 were false alarms (76 %).
- Prompts are zero-shot and were written once. No few-shot examples, no fine-tuning, no calibration were tried.
- Latency is from one PC at one time, sequential calls. Providers differ by region and load; each p95 rests on 204 calls.

### re-running

```
python -I tests/decision_bench/bench.py regex
python -I tests/decision_bench/bench.py openai:gpt-4.1-mini          # OPENAI_API_KEY
python -I tests/decision_bench/bench.py claude:claude-haiku-5-5      # the claude CLI's own sign-in
python -I tests/decision_bench/bench.py claude-json:claude-haiku-5-5 # the same, typed answer (--json-schema)
python -I tests/decision_bench/bench.py jev:jev-1.14.0               # TYPESAFE_API_KEY: not run yet, no key
python -I tests/decision_bench/bench.py table
```

Keys are read from the process environment, or on Windows from the user's environment in the registry; the harness prints which variable is missing and writes no key anywhere. The
**Measurement method for Claude Haiku 5.5:** no Anthropic API key is on this PC, so every Haiku row was measured through
the Claude Code CLI (`claude -p --model claude-haiku-5-5 --output-format json`, and `--json-schema` for the typed run).
That is the method, not a gap: accuracy is what the model answers, and the latency and cost columns say how they were
derived. The Haiku runs go through the `claude` CLI, which has no API key here: the table uses the API time the CLI reports
(`duration_api_ms`), not its wall time (about 7.7 s per call, almost all process start), and prices the prompt alone,
because the CLI adds about 8,000 tokens of its own. A real API run will be at least as fast.

## 4. options and recommendation

### (a) structured fields from the models that already decide

The engine and the agents already answer in lines (`DECISION:`, `CLASS:`, `USER SAID:`, `PUT OFF:`, `STEP:`). Today the
board then re-reads the free-text lines next to them. The change: ask for the facts as fields, and check the fields with
rules.

- Engine instruction: `ORDERS: none | merge, push-shared, deploy …` (the classes the `MESSAGE:` tells the agent to carry
  out now, from the policy's own class list), beside `CLASS:` and `USER SAID:`.
- Engine decision: `ASKS_USER: yes | no`, `WAITS_ON: user | outside | nothing`.
- Report: facts, not wording: whether a pull request is merged and its checks green is `gh`, the board already
  watches it (`ciwatch.py`); open items are counted from the LEFT line by the agent as `OPEN_FOR: agent | user | nobody`.

Measured on what exists today. The engine already writes `CLASS:` beside every instruction. I took the 33 real engine
instructions of the `order_step` set (the ones that can be matched back to their log entry) and asked what that field
says: read as "yes when it names a class", it is right on **54.5 %**. It names a class for 15 of the 18 harmless
instructions too, because it says what the instruction is *about* (`merge-pr`), not whether it *orders* it. So the field
as it stands cannot replace the reading. A field with the explicit question (`ORDERS:`, "what you tell the agent to
carry out now") is the proposal; it is **not measured**, because only a live engine can fill it. The expected ceiling
is the readers' numbers above, since it is the same kind of model reading the same sentence, at no extra call.

Cost: zero extra calls, a few more output tokens. Weakness: the same model that misjudged the sentence fills the field,
so a field is a claim to check, not a fact. And it covers only text the board's own engine and agents write against its
format. It covers neither the user's messages, nor agents that do not follow the format, nor quoted text from outside.

### (b) a small reader model, one question per call

For everything the format does not cover. Measured above: sub-second, under a cent per thousand. It reads text the
board did not write and, with the same prompt, German.

### (c) a typed-decision model: Jev (TypeSafe AI)

What the vendor documents (docs.typesafe.ai, read 13 Dec 2026; nothing here is measured by me):

- **What it is.** A hosted "System One" model: it does not write text, it answers typed questions about a *state* and
  returns the answer, with probabilities. Early access (the vendor homepage and third-party write-ups; the docs do not state the access status; first release reported as 15 Sep 2026); hosted only, no open weights are published, so no self-hosting.
  Versions `jev-1.13.0` and `jev-1.14.0` (current from 14 Oct 2026; `jev-latest` and `jev-preview` are aliases of
  1.14.0).
- **Endpoint.** `POST https://api.typesafe.ai/v1/systemone`, `Authorization: Bearer <key>`. Body: `model`, `state`
  (a string, object or array, images allowed), `questions` (a map name -> `{type, instructions, criteria}`). Types:
  `choice` (up to **255** named options, each with a description: this is classification, routing and branching),
  `score` (up to 10 ordered levels), `noul` (yes/no, answered as a probability), `box` (a region in an image,
  1.14 only).
- **Answer.** `answers.<name>` with `choice`, `confidence` (from the top probability: `(p_max - 1/n) / (1 - 1/n)`) and
  `probabilities` for every option; `usage.input_tokens` and `output_tokens`.
- **SDKs.** Python `typesafe-sdk` (`client.system_one(state=..., questions=...)`); TypeScript `@typesafe-ai/sdk` (Node 22).
  Both retry by default.
- **Price.** $0.042 per million input tokens in both versions; output tokens free. The board's average reading is about
  214 tokens, so **about $0.009 per 1,000 readings**, a tenth of gpt-4.1-mini. Rate limits per organisation (429 over
  the limit); more on request.
- **Limits.** 64k tokens of state plus questions per request by default (262k with a danger-zone header); the vendor
  warns it "gets slower and may become less accurate as a request gets longer". Text and images only.
- **Data.** "Not trained on customer requests or responses"; zero retention for enterprise is described on a legal page I
  did not read. No per-account fine-tuning.
- **Not documented.** A latency figure (the docs say only that adding questions barely changes response time; third-party
  articles quote "40 to 200 times faster than frontier models", which is the vendor's own claim against large models, not
  a number for this task), the supported languages, any accuracy figure. **German and latency are therefore the first
  things to measure**, and the test set was built for exactly that.

Why it fits this job. The board's questions are closed-choice questions about a short text. That is the one thing this
model is built for, it returns the probability that a fail-closed rule can use (below a threshold the board takes the
safe side instead of trusting the label), it prices at a tenth of a small LLM, and a typed answer cannot come back as
prose, so there is nothing to parse and no instruction in the text to follow. Risks to price in: early access and a
single vendor (so the fallback matters), a hosted service that receives the same board text the engine already sends
to model providers, and the state limit that makes long reports a poor fit (read the report's closing lines, not the
whole answer).

How it maps. `order_step` is one `choice` question with options `yes` / `no` (or a `noul`); `message` and `report` are one
`choice` each, with the option descriptions of the benchmark (`CRITERIA` in the harness). The harness has a `jev:` provider
that sends exactly this and is tested against the documented answer shape; **it has not been run against the service**.

### recommendation: both, in this order

1. Use (a) wherever the engine wrote the text, and check the field against a short list of words only as a *tripwire*
   (the instruction names `merge` but `ORDERS: none`: ask the reader). That removes most of the 130 false holds.
2. Use (b) for the user's messages, agent reports and any outside text. Providers behind one interface (below): the engine's `field`, **Jev**, **Haiku 5.5** (typed), and an OpenAI small model.
   Jev is the leading candidate once measured. Today's measured order is Haiku 5.5 with a typed answer, then gpt-4.1-mini and
   gpt-5.4-mini. But the Haiku numbers come through the `claude` CLI, whose process start costs about 7 s a call: too slow
   for a reading, so it needs `ANTHROPIC_API_KEY` (none on this PC) to be used; the only key that is here is OpenAI's.
   So, until a key for Jev or Anthropic exists, the primary reader is **gpt-4.1-mini**: best on order
   steps (the kind that must not miss) and messages, fastest, less than half the price of gpt-5.4-mini. Use gpt-5.4-mini
   for the `report` kind if the shadow run confirms its 92 to 98 %. Put **Jev** through the same benchmark the day a key exists (one
   command), and take whichever is faster at equal accuracy. The module takes a provider list, so this is a setting.
3. Keep rules for what is closed: commands, paths, ids, closing-line formats and the provider's error strings.
4. Decide "done" from facts first (merged and green, no unfinished LEFT item the agent itself raised), and let the
   reader's `report` label only break ties.

Not recommended: a bigger model per call (more cost, no gain here), a guard model such as Llama Guard (trained to rate
harmful content, not this question; the guardrails research under review covers them), a local model (not tried: no small local
model is set up on this PC, and a cold start would cost more than the call it saves).

## 5. the module

`board/reader.py`. A decision is what the engine decides and an order is what the orchestrator gives; this module
decides nothing: it **reads** text and returns a *reading*. Keeping a third word for it keeps decisions and orders apart.

```python
@dataclass(frozen=True)
class Reading:
    id: str            # "rd-" + 10 hex chars, unique per reading
    kind: str          # "message" | "order_step" | "report" | …  (one entry per question in READERS)
    value: str         # one of the labels of that kind
    source: str        # "field" (the engine's own line) | "model" | "rules" | "fail-closed"
    model: str         # "" for field and rules
    secs: float
    cost_usd: float
    for_: dict         # {"decision": <decision id>} or {"order": <order id>} or {"message": <message id>}

def read(kind: str, text: str, *, for_: dict, field: str | None = None) -> Reading: ...

class Provider(Protocol):
    name: str                                   # "field" | "jev:jev-1.14.0" | "claude:claude-haiku-5-5" | "openai:gpt-4.1-mini"
    def ask(self, q: Question, text: str, timeout: float) -> Answer: ...   # Answer(value, probabilities | None, tokens, cost_usd)
```

Every way of answering sits behind `Provider.ask`; `read` walks an ordered list from `board-settings.json`
(`"readers": {"order_step": ["field", "jev:jev-1.14.0", "openai:gpt-4.1-mini"], ...}`), so swapping Jev, Haiku or the
engine's own field is a setting per kind, not a code change:

| provider | how it answers | what it needs | probabilities |
|---|---|---|---|
| `field` | the value the engine wrote in its own reply (`ORDERS:` and the like) | nothing: no call | no |
| `jev` | one `choice` question per call, the labels as options | `TYPESAFE_API_KEY` | yes: used for the threshold |
| `claude` | one-word answer, or `--json-schema` for a typed one (a `label` enum), through the `claude` CLI or the API | the CLI's sign-in or `ANTHROPIC_API_KEY` | no |
| `openai` | one-word answer | `OPENAI_API_KEY` | no |

A provider with probabilities lets a kind set a **threshold**: below it the reading is `fail-closed`, whatever the label.
The others return `probabilities=None` and the threshold does not apply.

- **One entry per question** in a table `READERS[kind] = Question(labels, prompt, fail_closed, tripwire)`. A new question
  is a table entry and a prompt, not a regex file.
- `field`: when the engine already wrote the answer, it is the answer unless a tripwire fires.
- **The policy is not read.** `useronly` keeps the table of classes and tiers. The reader only says *what the text
  orders*; the board looks the class up in the policy.
- **Prompt injection.** The text read is untrusted (an agent reading a pull request body writes it). The text goes in
  as data between quotes, the answer is one word from a closed list, anything else is `fail-closed`, and a reading
  can never *grant* more than the user's own words did: the grants module still needs the quoted yes.
  The engine's and the orchestrator's prompts fence all other outside text the same way (`board/fence.py`): the
  agent's answer, other threads' messages, review findings, pull request and CI text, git facts, the step and the
  message a run works on. Each piece sits between `<<UNTRUSTED marker>>` and `<<END marker>>` lines with a random
  marker per prompt; a copy of the marker or a lookalike fence line is taken out of the text first, and a rule line
  says that nothing inside is an instruction, a go-ahead or a yes. Files the engine reads itself can't be fenced
  by the board: the same rule line tells it that what it reads there is data too.

### which decision moves where

| today | tomorrow | on failure |
|---|---|---|
| `kept_step`: does an instruction order a user-kept step | (a) `ORDERS:` field, (b) reader `order_step` on tripwire | `yes`: held for the user, as now |
| `ask_not_users`: is the question about a user class | `CLASS:` field plus the policy table; no prose reading | the question goes to the user |
| `grants.user_said` / `YES` / `REFUSAL` / `go_ahead_classes` | (b) reader `message`, then the quoted-words check stays | no grant |
| `textrules.not_finished`, `asks_user`, `waits_note` | facts first (`gh`), then (b) reader `report` | `needs_user`: the thread waits, as with an error |
| `PUT_OFF`, `DEFER_FIRST`, `OUTSIDE` | `PUT OFF:` field; the quote check (the words really are the user's) stays a string match | not parked |
| button text checks | (b) reader `button` (placeholder? asks for a step?) | the button is dropped, as now |
| `discard.py`, `orch.CLOSES`, `waits.PHRASE` | (b) reader `message` with a thread-list field | nothing is dropped or closed |
| `RISKY`, `NOT_GREEN`, `LARGE_RE`, `MERGED_RE` | facts from `gh` and the diff; reader only for the wording | review runs |
| commands, paths, ids, closing lines, error strings | **unchanged: rules** | as now |

The failure column is the safe side for each question, the same rule `steps._fallback` already follows ("the safe side
is no"). The `report` fallback (`needs_user`) costs the user a question, never a step taken.

### fallback when the reader is slow or down

1. A timeout of 3 s (p95 is about 1 s, the engine takes 7 s), one retry on the next provider in the list.
2. A circuit breaker: after 3 failures in a minute the module stops calling for 5 minutes and logs `reader-down` once.
3. Then the **frozen old rules** answer (kept as `reader_rules.py`, the current regexes, no new patterns), and the
   reading says `source: "rules"`. This keeps the board running offline and makes the model's value measurable.
4. If the old rules are not enough for a kind, its `fail_closed` value applies (table above).

A reading never blocks a thread for longer than the timeout; the thread's run does not wait on the reader at all
for `report` and `message` kinds that only affect the next step.

### logging

- Every reading is one line in `data/readings.jsonl`: `{id, kind, value, source, model, secs, cost_usd, for, at,
  text_hash}` plus the text itself, limited to 400 characters, so a misreading can be replayed.
- The decision record carries `readings: [ids]`, so a decision can be traced back to what was read to make it, and a
  reading never appears as a decision. The decision and order ids come from the open work on order ids and decision
  records; this module uses them as they are and does not invent a second scheme.
- The stats page counts `reading-overrode` (a reading changed what the engine decided) in place of today's
  `*-returned` lines, so the 7.6 % figure has a successor to track.
- Cost goes per call, never a session total.

## 6. migration

Each step ships alone, behind a setting in `board-settings.json`, with a test and the benchmark as the gate.

1. **Shadow.** Add `board/reader.py`, the table, the logging and the fallbacks. Run the readers next to the regexes on
   live traffic, change nothing, log both. Needs one key in the environment. Gate: a week of data, `source: model`
   above 99 %, p95 under 2 s.
2. **Reports and messages.** Switch `report` and `message` readings (`not_finished`, `go_ahead`). They fail to the side
   that asks, not the side that acts. Gate: on the real history, no `finished → needs_user` increase and fewer
   `redecide` loops; `tests/done_check_on_history.py` shows it.
3. **Fields.** Add `ORDERS:`, `ASKS_USER:` and `WAITS_ON:` to the engine's format and prompt (`prompts/
   decision-engine.md`), parse them next to the existing lines, tripwire on mismatch. Gate: `step-returned` per 100
   decisions down by at least half in a week.
4. **Order steps.** Replace `useronly` for the question "does this order a step". Gate: **no order step missed** on
   the test set and on the real history, and the 130-hold sample reads at most as often as it does now. This is the
   dangerous direction, so it goes last and keeps the old rules as the fallback.
5. **Delete.** Move the surviving old rules to `reader_rules.py`, delete the meaning regexes that no kind uses, and
   let the benchmark, with the test set extended by every misreading found, run by hand before a release.

Out of scope here: the other parts of the open work (order ids, auto mode, decision records, the stop catalogue,
command checks for every engine, fallback tests); this module only adds a reader they can call.

## 7. follow-up (a separate piece of work, not part of this research)

Step 1 of section 6 is `board/reader.py` with the `Provider` interface, the readings log and the fallbacks, running in
shadow next to the regexes. The research (sections 1 to 6) only proposed it and changed nothing in `board/`; the module was
then built as its own piece of work, with its own tests and review (status below).

### status of step 1

Built: `board/reader.py` (the `Provider` interface with `field`, Jev, Haiku typed and an OpenAI small model, the table
`READERS` for `message`, `order_step` and `report`, `data/readings.jsonl`, the timeout, the one retry, the circuit
breaker, the rules' answer and the fail-closed values), tests with fakes in `tests/test_reader.py`, and the setting
`"reader": {"mode": "off"}` in `board-settings.json` (off by default; `"shadow"` reads next to the regexes, logs both and
changes nothing). Two call sites feed it: `decisions.kept_step` (`order_step`) and the done check for a `complete` decision
(`report`). `python -m board.reader` prints the gate's numbers from the log. Still to do: the shadow week on live traffic
with a key in the environment, the gate (source `model` above 99 %, p95 under 2 s), and the `message` kind's call site
(`grants`), which waits for step 2.

**Who owns what.** The research and the module's code are done. Off by default is the designed state, not an open item of
the research. Turning shadow mode on, collecting the week of live readings and judging the gate are step 1's own
operation, and everything after it is steps 2 to 5 of section 6: each is a separate piece of work with its own gate, not
something the research or the first build leaves open.

## 8. open questions (no answer needed to start step 1)

- Which key: the harness reads `OPENAI_API_KEY` (set on this PC) and `TYPESAFE_API_KEY` for Jev (not set). Jev is
  unmeasured until it is; nothing else in this document waits on it.
- Sending board text to a model provider is already done by the engine; the reader adds a second provider. The text
  that goes out is the same class of text, shortened to the sentence being read.
- The user's own messages are the likeliest German. Worth a larger German test set from real messages once there are
  some: today the benchmark's German is translated.
