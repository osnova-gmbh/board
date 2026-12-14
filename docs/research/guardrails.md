# Guardrails and policy engines for agent harnesses

*Research of 13 Dec 2026, on main at the time of the branch. Goal: decide what the board can borrow instead of build.*

The question: how do other agent harnesses and guardrail tools decide what an agent may do, and where should each
of the board's guardrails sit? The board has three needs:

1. **Deterministic guardrails the user sets.** For example, files that may never be touched are always refused.
2. **Model-based checks for meaning.**
3. **Two review findings** from `docs/architecture-review.md`:
   - **P1:** a check that errors lets the command through.
   - **I1:** text an agent read, from PRs or CI logs, can steer the decision engine into a go-ahead.

**How the sources were read.** Several official documentation hosts could not be fetched from the research session.
These were docs.nvidia.com, guardrailsai.com, docs.lakera.ai, cursor.com, openpolicyagent.org, docs.cedarpolicy.com,
console.groq.com, developers.cloudflare.com and developers.openai.com. Where possible, the same documents were read
from the projects' own GitHub repositories. Claims that rest only on search snippets or third-party pages are marked
*(unverified)*. Versions, prices and model lists change quickly, so re-check any number before relying on it.

---

## 1. Where the board stands today

| layer | file | what it decides | on error |
|---|---|---|---|
| Claude command hook | `policy_hook.py` | Sorts every `Bash`/`PowerShell` command into policy classes (`board/policy.py` `command_verdict`) and answers `allow`, `ask` or nothing. | **Fails open.** `policy_hook.py:110` prints nothing, so Claude's own mode decides (P1). A command it doesn't recognise gets `none` (`policy.py:3028`), with the same result. |
| Claude's own rules | `board/agents.py` `claude_settings`, `edit_rules` | `ask` on secret files and on the board's rights files; `deny` on the board's live data. Claude Code itself enforces these. | Enforced by the CLI, so a hook failure doesn't affect them. |
| Permission bridge | `perm_mcp.py` | Takes every question Claude Code puts to the board in a headless run. | **Fails closed** (`perm_mcp.py:200`). |
| Pi / agy gate | `pi_gate.py`, `pi_gate.ts` | Bash goes through the same policy. Reads of secrets and writes to rights files get a question; live data is never written; an unknown agy tool is denied. | **Fails closed** (`pi_gate.py:254`, `pi_gate.ts`). |
| Codex threads | `board/agents.py` | No hook. Only Codex's own sandbox applies (P2). | – |
| Decision engine | `board/decider.py`, `board/decisions.py` | A model reads the thread and decides one next step. Its `continue` message is the orchestrator's go-ahead. | Read-only tools (`decider.py:14`). The agent's answer is placed **unfenced** in the prompt (`decisions.py:187`). Go-ahead classes are also read from the engine's prose (`decisions.py:1278`) (I1). |

**What is missing for need 1.** `policy.json` has no user-set list of paths that may never be touched. The only
fixed path rules are the board's own: rights files and live data (`agents.edit_rules`, `pi_gate.py`). On Claude, the
hook sees only shell commands, so `Write`, `Edit`, `WebFetch` and MCP tools never reach the board's own check
(`agents.py:301`).

---

## 2. Coding-agent harnesses

### Claude Code

Proprietary ([license](https://raw.githubusercontent.com/anthropics/claude-code/main/LICENSE.md)).

- **Deterministic rules.** These are `allow`, `ask` and `deny` rules in settings
  ([docs](https://code.claude.com/docs/en/permissions)).
  - They are evaluated deny first, then ask, then allow. A deny in any settings scope beats an allow in any other.
  - Bash rules are split on `&&`, `||`, `;`, `|`, `&`, newlines and `$(...)`. Every part must be allowed, and any
    part can trigger a deny.
  - The docs themselves say Bash patterns are *not a security boundary*. Path rules such as `Edit(...)` and
    `Read(...)` cover every built-in tool that writes or reads files.
- **PreToolUse hooks** ([docs](https://code.claude.com/docs/en/hooks)).
  - Exit 2 blocks the call. Any other non-zero exit is a *non-blocking error*, and the call goes ahead.
  - A hook that times out doesn't block either, unless it is configured with `"onFailure": "block"`. This is
    documented for recent versions; check the installed version.
  - JSON decisions are `allow`, `deny`, `ask` or `defer`. When hooks disagree, `deny` wins over `defer`, then `ask`,
    then `allow`.
  - A hook's `allow` does not override a `deny` or `ask` rule.
- **Auto mode** (model-based; [docs](https://code.claude.com/docs/en/permission-modes),
  [engineering note](https://www.anthropic.com/engineering/claude-code-auto-mode)).
  - Rules come first, then automatic approval of reads and in-folder edits, then a classifier model for the rest.
  - It fails closed: a verdict that is missing or can't be parsed blocks the action.
  - A separate server-side probe scans tool results for injected instructions before the agent reads them.
  - The vendor reports some misses on its own injection test set. A third-party bypass report exists
    ([CSA note](https://labs.cloudsecurityalliance.org/research/csa-research-note-claude-code-automode-prompt-injection-2026/))
    *(unverified)*.
  - Each check is one more model round-trip.
- **Sandbox.** Opt-in: Seatbelt on macOS, bubblewrap on Linux ([docs](https://code.claude.com/docs/en/sandboxing);
  runtime under Apache-2.0: [sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime)).
- **For the board:**
  - Its hook already uses this interface. Change the error path from "say nothing" to a blocking answer.
  - Put the user's never-touch paths into Claude's own `deny` rules. The CLI then enforces them even when the hook
    fails.

### OpenAI Codex CLI

Apache-2.0 ([license](https://github.com/openai/codex/blob/main/LICENSE)).

- **Approval policies:** `untrusted`, `on-request` (the default), `granular` and `never`
  ([protocol.rs](https://raw.githubusercontent.com/openai/codex/main/codex-rs/protocol/src/protocol.rs)).
- **Sandbox modes:** `read-only`, `workspace-write` and `danger-full-access`. Network is off by default.
- **How the sandbox works:**
  - Linux uses bubblewrap plus seccomp with no-new-privileges. `.git` and `.codex` are remounted read-only. Landlock
    is only a fallback ([linux-sandbox README](https://github.com/openai/codex/blob/main/codex-rs/linux-sandbox/README.md)).
  - macOS uses Seatbelt ([seatbelt.rs](https://raw.githubusercontent.com/openai/codex/main/codex-rs/sandboxing/src/seatbelt.rs)).
- **Deterministic: `execpolicy`** ([README](https://github.com/openai/codex/blob/main/codex-rs/execpolicy/README.md)).
  - Rules are Starlark `prefix_rule(pattern, decision=allow|prompt|forbidden)`. When several match, the strictest
    wins.
  - Each rule carries `match` / `not_match` example commands, which are checked when the rules load. The rules test
    themselves.
- **Model-based:** `approvals_reviewer = auto_review`, a prompted subagent that approves or denies escalations
  ([config schema](https://raw.githubusercontent.com/openai/codex/main/codex-rs/core/config.schema.json)). A source
  comment says a missing verdict is never an implicit allow
  ([decision.rs](https://raw.githubusercontent.com/openai/codex/main/codex-rs/core/src/guardian/decision.rs))
  *(partly verified)*.
- **Hooks:** PreToolUse and PermissionRequest hooks exist. Their `onFailure` defaults to `continue`, so they **fail
  open** unless set to `block` (config schema).
- **Injection:** no dedicated scanner for tool output is documented *(unverified)*.
- **For the board:**
  - Codex now has PreToolUse hooks. The board could register `policy_hook.py` there with `onFailure: block`, which
    closes P2 without new code.
  - The board could also borrow execpolicy's self-testing examples for its own command rules.

### Cursor

Proprietary.

- **Sandbox.** Terminal commands run in a sandbox by default: Seatbelt on macOS, Landlock plus seccomp on Linux, no
  network ([terminal docs](https://cursor.com/docs/agent/tools/terminal.md),
  [blog](https://cursor.com/blog/agent-sandboxing)).
- **Allowlist.** The command allowlist is described as "best-effort, not a security boundary"
  ([LLM safety](https://cursor.com/docs/enterprise/llm-safety-and-controls)).
- **Hooks** ([hooks](https://cursor.com/docs/hooks)). `beforeShellExecution` and `preToolUse` hooks block on exit 2.
  Other failures pass unless the hook sets `failClosed: true`, and a user report shows malformed hook output letting a
  command through ([forum](https://forum.cursor.com/t/beforeshellexecution-hook-malformed-json-response-silently-allows-command-instead-of-blocking/152669)).
  Prompt-type (LLM) hooks are also supported. All of this is *(unverified: snippets only)*.
- **For the board:** a per-gate "fail closed" switch is the pattern. There is nothing to reuse as code.

### Cline and Roo Code

Both Apache-2.0.

- **Cline** ([auto-approve](https://raw.githubusercontent.com/cline/cline/main/docs/features/auto-approve.mdx),
  [.clineignore](https://raw.githubusercontent.com/cline/cline/main/docs/customization/clineignore.mdx)).
  - Auto-approve is set per category. Whether a command needs approval is the **acting model's own flag**
    (`requires_approval`).
  - `.clineignore` is being deprecated as "not a security or access-control boundary", in favour of a PreToolUse hook.
- **Roo Code** ([auto-approve](https://raw.githubusercontent.com/RooCodeInc/Roo-Code-Docs/main/docs/features/auto-approving-actions.mdx),
  [.rooignore](https://raw.githubusercontent.com/RooCodeInc/Roo-Code-Docs/main/docs/features/rooignore.md)).
  - The extension was shut down in May 2026 ([repo](https://github.com/RooCodeInc/Roo-Code)).
  - It had allow and deny command-prefix lists where the longest prefix wins, and a suggested default of deny `*`.
  - `.rooignore` checked commands only against a short list of known file readers.
- **Injection:** neither documents handling of tool output *(unverified)*.
- **For the board:**
  - Never let the acting model rate its own step.
  - An ignore file matched against command text is a speed bump, not a wall.

### Aider

Apache-2.0 ([license](https://github.com/Aider-AI/aider/blob/main/LICENSE.txt)).

- It relies on interactive confirmations only. `--yes-always` says yes to everything
  ([options](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/website/docs/config/options.md)).
- It has no sandbox, policy engine or injection defence *(unverified)*.
- **For the board:** nothing to borrow.

### OpenHands

SDK under MIT ([license](https://github.com/OpenHands/software-agent-sdk/blob/main/LICENSE);
[security guide](https://raw.githubusercontent.com/OpenHands/docs/main/sdk/guides/security.mdx)).

- **Confirmation policies:** `AlwaysConfirm`, `NeverConfirm` and `ConfirmRisky(threshold)`.
- **Analyzers:**
  - The default `LLMSecurityAnalyzer` adds a `security_risk` field to every tool call, so the acting model rates its
    own action. That costs no extra call, but the docs warn it can be manipulated.
  - Deterministic `PatternSecurityAnalyzer` and `PolicyRailSecurityAnalyzer` use regex and policy rails. Their
    injection patterns scan every field of the call.
  - An `EnsembleSecurityAnalyzer` takes the highest risk from all of them.
- **On error:** `UNKNOWN` risk is confirmed by default, so it **fails closed**. The docs say this is not a substitute
  for the Docker sandbox.
- **For the board:** the ensemble rule. Run deterministic checks first, let a model only *raise* the risk, and send
  unknown risk to a question.

### Goose

Apache-2.0 ([permissions](https://raw.githubusercontent.com/aaif-goose/goose/main/documentation/docs/guides/managing-tools/goose-permissions.md)).

- **Modes:** Autonomous (the default), Manual approval, Smart approval and Chat, with permissions per tool.
- **Prompt-injection detection** is off by default
  ([docs](https://raw.githubusercontent.com/block/goose/main/documentation/docs/guides/security/prompt-injection-detection.md)).
  It uses regex on tool-call parameters plus an optional ML classifier endpoint.
- **"Adversary mode"** ([docs](https://raw.githubusercontent.com/aaif-goose/goose/main/documentation/docs/guides/security/adversary-mode.md)).
  - A plain-language policy file is enforced by a reviewer model that answers ALLOW or BLOCK.
  - It **fails open**: if the reviewer fails, the call goes through.
- **For the board:** the idea of a user-written plain-language policy for a reviewer is worth borrowing, but it should
  fail closed.

### Pi

MIT ([license](https://github.com/badlogic/pi-mono/blob/main/LICENSE)).

- Pi has no built-in approval. Its docs say safety comes from isolation
  ([security](https://raw.githubusercontent.com/badlogic/pi-mono/main/packages/coding-agent/docs/security.md)).
- An extension's `tool_call` handler can block a call. A handler that throws blocks the tool, and the docs advise gate
  handlers to fail closed
  ([extensions](https://raw.githubusercontent.com/badlogic/pi-mono/main/packages/coding-agent/docs/extensions.md)).
- **For the board:** `pi_gate.ts` already follows this. It could add `terminate: true` for hard refusals, such as
  writes to live data or never-touch files.

---

## 3. Guardrail frameworks

### NVIDIA NeMo Guardrails

Apache-2.0 ([repo](https://github.com/NVIDIA/NeMo-Guardrails),
[rail types](https://docs.nvidia.com/nemo/guardrails/latest/about-nemo-guardrails-library/rail-types.html)).

- **Rails:** input, retrieval, dialog, execution (tool call and tool result) and output.
- **Checks:** both kinds. Deterministic checks are regex and YARA rules
  ([injection detection](https://docs.nvidia.com/nemo-platform/documentation/guardrail-models/tutorials/injection-detection)).
  Model-based checks are LLM self-checks and classifiers.
- **On error:** there is no library-wide default; it is set per action
  ([runtime FAQ](https://docs.nvidia.com/nemo/guardrails/latest/resources/runtime-security-faq)).
- **Cost:** the repo benchmark shows tens of ms of overhead, plus whatever each model check costs.
- **For the board:** heavyweight for its needs. It is built around a chat loop, not around gating a CLI's tool calls.

### Guardrails AI

Apache-2.0 ([repo](https://github.com/guardrails-ai/guardrails)).

- **Validators** come from a hub. Each has an `on_fail` action: `REASK`, `FIX`, `FILTER`, `REFRAIN`, `NOOP`,
  `EXCEPTION` or `FIX_REASK` ([on_fail](https://guardrailsai.com/docs/concepts/validator_on_fail_actions)).
- **Checks:** mixed; some validators are regex, others are ML.
- **Changes:** the hub's hosted inference is being wound down in 2026, and validators are moving to PyPI (repo news).
- **For the board:** it fits output validation, such as checking that the engine's answer is well formed. It is not a
  fit for tool gating.

### Meta Llama Guard 3/4, Prompt Guard 2, LlamaFirewall

- **Llama Guard 4** ([model card](https://raw.githubusercontent.com/meta-llama/PurpleLlama/main/Llama-Guard4/12B/MODEL_CARD.md)).
  - A 12B content-harm classifier with categories S1–S14. S14 is "code interpreter abuse".
  - License: Llama 4 Community License.
  - It is about harmful content, not about command risk or injection.
- **Prompt Guard 2** ([model card](https://raw.githubusercontent.com/meta-llama/PurpleLlama/main/Llama-Prompt-Guard-2/86M/MODEL_CARD.md)).
  - Two binary jailbreak/injection classifiers: 86M (multilingual) and 22M (English).
  - Input is capped at 512 tokens, so longer text is scanned in chunks.
  - Measured latency on an A100: about 92 ms for 86M and 19 ms for 22M. It also runs on CPU, but CPU latency is
    *(unverified)*.
  - The card names adaptive attacks as its main limit.
  - License: Llama 4 Community License.
- **LlamaFirewall** ([repo](https://github.com/meta-llama/PurpleLlama/tree/main/LlamaFirewall),
  [paper](https://arxiv.org/pdf/2505.03574)). Code is MIT; the models are under Llama licenses.
  - Scanners:
    - PromptGuard 2.
    - AlignmentCheck, an LLM that audits the agent's reasoning for goal hijacking.
    - CodeShield, Semgrep and regex analysis of code.
  - On AgentDojo, the attack success rate fell from 17.6% to 1.75% with both model scanners, while utility fell from
    47.7% to 42.7%.
  - The default behaviour on error is *(unverified)*.
- **For the board:**
  - Prompt Guard 2 (22M) is a cheap local *signal* on the text the engine is about to read.
  - AlignmentCheck is the same idea as the board's decision engine, so there is no need to adopt it.

### Invariant Labs

Apache-2.0. Acquired by Snyk in 2025 ([announcement](https://snyk.io/news/snyk-acquires-invariant-labs-to-accelerate-agentic-ai-security-innovation)).

- **Invariant Guardrails** ([repo](https://github.com/invariantlabs-ai/invariant)) is a rule language over the agent's
  trace.
  - Rules can say "a `ToolOutput` with a `prompt_injection(...)` match, followed by a `ToolCall` to `send_email`,
    raises".
  - Rules run locally (`LocalPolicy`) or through a gateway.
  - Flow rules are deterministic; the detectors are ML.
- **mcp-scan** ([repo](https://github.com/invariantlabs-ai/mcp-scan)), now presented as a Snyk tool, sends tool
  descriptions to a hosted API.
- **For the board:** borrow the idea of **flow rules**: "after reading untrusted text, X needs more than the
  orchestrator". The library itself isn't needed.

### Lakera Guard

Proprietary SaaS. Acquired by Check Point in 2025
([press release](https://www.checkpoint.com/press-releases/check-point-acquires-lakera-to-deliver-end-to-end-ai-security-for-enterprises/)).

- **API:** `/v2/guard`, with detectors for prompt injection, moderation, PII and links
  ([docs](https://docs.lakera.ai/guard)).
- **Latency:** sub-50 ms per check *(unverified, third-party)*.
- **Not public:** pricing and the behaviour on error.
- **For the board:** it would send the user's agent text to a third party. Not recommended for a single-user, local
  board.

### OpenAI Agents SDK guardrails

MIT ([guardrails doc](https://raw.githubusercontent.com/openai/openai-agents-python/main/docs/guardrails.md)).

- **Kinds:** input, output and tool guardrails. Each sets a *tripwire* that raises an exception and stops the run.
- **Timing:** input guardrails run **in parallel** with the agent by default, so tools may already have run before
  the tripwire fires. `run_in_parallel=False` makes them blocking.
- **Coverage:** tool guardrails do not cover hosted tools, shell tools or handoffs.
- **On error:** an error inside a guardrail propagates and stops the run, so it is effectively fail-closed.
- **For the board:** only the design lesson. A check that runs *beside* the action is not a gate. The board's agents
  are CLIs, not SDK agents.

### Indirect-injection mitigations (not products)

- **Spotlighting** ([paper](https://arxiv.org/pdf/2403.14720)).
  - Mark untrusted text with delimiters, datamarking (a token woven through the text) or an encoding, and tell the
    model that text so marked is data.
  - Cheap and deterministic. It lowers attack rates a lot in the paper's tests, but it is not robust against adaptive
    attackers.
  - Microsoft uses it as one layer of defence in depth
    ([MSRC](https://www.microsoft.com/msrc/blog/2025/07/how-microsoft-defends-against-indirect-prompt-injection-attacks)).
- **CaMeL** ([paper](https://arxiv.org/abs/2503.18813),
  [code](https://github.com/google-research/camel-prompt-injection), Apache-2.0, research only).
  - Untrusted data never decides control flow. Values carry their provenance, and every tool call is checked by code
    against a policy.
  - On AgentDojo it is provably secure, at some utility cost.
- **Design patterns for securing LLM agents** ([paper](https://arxiv.org/pdf/2506.08837)). It describes six patterns:
  action-selector, plan-then-execute, map-reduce, dual LLM, code-then-execute and context-minimization. Each trades
  utility for safety. Its conclusion: general agents get no hard guarantee from models alone.
- **The "lethal trifecta" framing.** Private data, untrusted content and a way to send data out, all held by one
  agent, make exfiltration possible. The reliable fix is to remove one of the three, not to detect the attack.

---

## 4. Policy engines

### Open Policy Agent (Rego)

Apache-2.0; CNCF graduated ([announcement](https://cncf.io/announcements/2021/02/04/cloud-native-computing-foundation-announces-open-policy-agent-graduation/)).

- **Deterministic, deny by default:** the usual pattern is `default allow := false`
  ([keyword docs](https://openpolicyagent.org/docs/policy-reference/keywords/default)).
- **Deny overrides allow** only if you write that rule yourself.
- **How it runs:** as a server (REST), as a Go library, or compiled to Wasm
  ([integration](https://www.openpolicyagent.org/docs/integration)). There are no official Python bindings. Decisions
  take well under a millisecond.
- **Agent use:** the Vercel AI SDK has an OPA tool-approval plugin that fails closed
  ([docs](https://ai-sdk.dev/docs/agents/policy-tool-approvals)).
- **For the board:** it would need a server process or a Wasm runtime beside a hook that today runs with `python -I`
  and needs nothing installed. Not worth it.

### Cedar

Apache-2.0 *(core crate license unverified)*.

- **Deterministic:** deny by default, and **forbid always wins over permit**
  ([AWS blog](https://aws.amazon.com/blogs/opensource/introducing-cedar-analysis-open-source-tools-for-verifying-authorization-policies)).
- **Verified:** it has a formal model, and an SMT analysis can prove things such as "this permit is shadowed"
  ([paper](https://arxiv.org/pdf/2403.04651)).
- **How it runs:** a Rust library with community Python bindings, `cedarpy`, which AWS does not support. Decisions
  take about a millisecond.
- **Agent use:** Bedrock AgentCore checks every gateway tool call against Cedar
  ([AWS blog](https://aws.amazon.com/blogs/security/why-policy-in-amazon-bedrock-agentcore-chose-cedar-for-securing-agentic-workflows/)),
  and so do Strands Agents
  ([docs](https://strandsagents.com/docs/user-guide/concepts/agents/interventions/cedar-authorization/)). Both fail
  closed.
- **For the board:** adopt the *semantics*, not the dependency. `policy.py` is stdlib-only on purpose. Its hard part
  is turning shell text into actions (`classify_command`), which neither engine does. Cedar becomes worth a second
  look if the user's rules grow into many path and repository grants that need an analysis such as "can any rule ever
  allow a write to X?".

---

## 5. Fast hosted decision models

- **Groq** (model-based; [models](https://console.groq.com/docs/content-moderation),
  [deprecations](https://console.groq.com/docs/deprecations.md),
  [blog](https://groq.com/blog/day-zero-support-for-openai-open-safety-model)).
  - Llama Guard 4 was retired there in March 2026, and `openai/gpt-oss-safeguard-20b` replaces it.
  - The replacement is in preview, runs at over 1000 tokens/s and is priced at about $0.075 / $0.30 per million input
    / output tokens.
  - Prompt Guard 2 (22M, 86M) is also listed.
  - There is a free tier with low daily limits *(exact limits unverified)*.
  - Logs are kept up to 30 days unless zero data retention is turned on ([your data](https://console.groq.com/docs/your-data)).
- **gpt-oss-safeguard** ([announcement](https://openai.com/index/introducing-gpt-oss-safeguard/)).
  - Open weights in 20B and 120B sizes, under Apache-2.0 plus a usage policy.
  - It reads a policy *you* write at inference time ("bring your own policy").
  - The vendor says that dedicated, trained classifiers can still beat it.
- **Cloudflare Workers AI** ([Llama Guard 3 8B](https://developers.cloudflare.com/workers-ai/models/llama-guard-3-8b/),
  [pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/),
  [AI Gateway guardrails](https://developers.cloudflare.com/ai-gateway/features/guardrails/usage-considerations/)).
  - Llama Guard 3 8B is still listed, at about $0.48 per million input tokens, with 10,000 free "neurons" a day.
  - The AI Gateway guardrails add about 500 ms per request and leave out S14, the code-abuse category.
- **TypeSafe AI Jev ("System One")**: an optional extra entry, added after the main research.
  - **Sources.** The vendor's own pages (typesafe.ai, docs.typesafe.ai) could not be fetched from the research
    session. Everything here comes from search summaries of third-party pages and is *(unverified)*: explainers
    ([educative](https://www.educative.io/newsletter/artificial-intelligence/jev-explained)), a pricing aggregator
    ([aipricing.guru](https://www.aipricing.guru/models/typesafe-jev-1-13-0/)) and preprints
    ([2609.26758](https://arxiv.org/pdf/2609.26758), [2610.33775](https://arxiv.org/pdf/2610.33775)).
  - **What it is.** A hosted, model-based "decision" model that returns typed answers (a choice, a score) instead of
    free text.
  - **What the typing guarantees.** The typed output fixes the *shape* of the answer, not whether it is right. One
    preprint reports that it follows an option's name rather than its definition.
  - **Not stated:** injection handling, behaviour on error, data retention, SDKs.
  - **Latency and cost.** The vendor reports about 70–500 ms. Aggregators list about $0.04–0.06 per million input
    tokens.
  - **License and availability.** Proprietary, API-only. Access is described as early or uneven.
  - **Compared with the others:**
    - Like Groq and gpt-oss-safeguard, it is model-based and must be wrapped by the caller to fail closed.
    - Unlike Prompt Guard 2, it is not an injection detector.
    - Unlike Claude Haiku 5.5 or the board's existing engine, it needs a new account and sends the text to one more
      third party.
  - **For the board:** nothing in the recommendations depends on it. It would only fit the same narrow,
    downgrade-only slot as any hosted model, after its docs on data retention and errors have been read.
- **For the board:**
  - These add a network hop, a rate limit and a third party that sees the text.
  - The board already pays for two model families. A low-effort call to its existing engine is the same kind of check
    and needs no new account.
  - A hosted guard model is an option only for one narrow, fast check, such as "does this text try to give
    instructions?" on PR bodies and CI logs. Even then, a local Prompt Guard 2 (22M) does the same without the hop.

---

## 6. Comparison

Det. = deterministic; model = model-based.

| tool | rules | tool-output injection | on error | latency / cost | license | board can use |
|---|---|---|---|---|---|---|
| Claude Code rules | det. | – | enforced by the CLI | none | proprietary | **yes**: put the never-touch paths in `deny` |
| Claude Code hooks | det. (yours) | – | **open** (non-2 exit, timeout) unless `onFailure: block` / exit 2 | one process per call | proprietary | **yes**: already used; fix the error path |
| Claude Code auto mode | model | server-side probe on tool results | **closed** | one model call per check | proprietary | indirectly; it already runs under the hook |
| Codex approvals + sandbox | det. + sandbox | – | sandbox holds | none | Apache-2.0 | **yes**: `read-only` / `workspace-write`, no network |
| Codex execpolicy | det. | – | strictest rule wins | none | Apache-2.0 | borrow the self-testing rule examples |
| Codex hooks / auto_review | det. / model | – | hooks **open** by default; reviewer closed | one model call | Apache-2.0 | **yes**: register `policy_hook.py` with `onFailure: block` |
| Cursor | det. + sandbox + hooks | – | **open** unless `failClosed` | – | proprietary | pattern only |
| Cline / Roo | the model's own flag / prefix lists | – | – | – | Apache-2.0 | pattern only (longest prefix wins) |
| Aider | confirmations | – | – | – | Apache-2.0 | no |
| OpenHands | det. + the model's self-rating, ensemble | regex on every field | **closed** (UNKNOWN → confirm) | none / one field | MIT | pattern: deterministic first, model only raises risk |
| Goose | modes + reviewer | regex + optional classifier | reviewer **open** | one model call | Apache-2.0 | pattern: plain-language policy, but fail closed |
| Pi | extension hook | – (isolation) | **closed** (handler error blocks) | – | MIT | **yes**: already used by `pi_gate.ts` |
| NeMo Guardrails | det. + model | tool-result rails | per action | tens of ms + models | Apache-2.0 | no (too heavy) |
| Guardrails AI | det. + model validators | – | per `on_fail` | – | Apache-2.0 | only for output-format checks |
| Llama Guard 4 | model | – (content harm) | caller decides | GPU or hosted | Llama 4 license | no |
| Prompt Guard 2 | model (classifier) | **yes**, a detector | caller decides | 19–92 ms on GPU, 512-token chunks | Llama 4 license | **maybe**: as a signal before the engine |
| LlamaFirewall | det. + model | PromptGuard + AlignmentCheck | *(unverified)* | one LLM call per step | MIT + Llama | pattern only |
| Invariant Guardrails | det. flow rules + ML | flow rules after untrusted output | – | – | Apache-2.0 | pattern: flow rules |
| Lakera Guard | model (SaaS) | yes | *(unverified)* | ~50 ms *(unverified)* | proprietary | no (third party sees the text) |
| OpenAI Agents SDK | yours, often a model | via tool guardrails | exception stops the run | parallel by default | MIT | lesson only |
| OPA / Rego | det. | – | your choice | < 1 ms, needs a server or Wasm | Apache-2.0 | no (dependency) |
| Cedar | det., verified | – | deny by default, forbid wins | ~1 ms, Rust + bindings | Apache-2.0 | semantics yes, library later |
| Groq (gpt-oss-safeguard-20b) | model | via your policy | network failures are yours to handle | 1000+ tok/s, ~$0.08–0.30 per million tokens | Apache-2.0 model + hosted service | optional, narrow |
| TypeSafe AI Jev *(unverified)* | model, typed output | not stated | not stated (caller must fail closed) | ~70–500 ms, ~$0.04–0.06 per million input tokens | proprietary, API only | not now: no docs read, third party |
| Cloudflare Workers AI | model | Prompt Guard via the gateway | – | ~500 ms through the gateway | hosted | no |

**What the field agrees on:**

- Deterministic rules decide first. A model may only make a decision *stricter*.
- A sandbox or a credential is the real wall. Several vendors call their own command allowlists "not a security
  boundary": Claude Code, Cursor and Cline.
- A gate must be told to fail closed. Claude Code hooks, Codex hooks, Cursor hooks and Goose's reviewer all fail open
  by default.
- Almost nobody detects injection in tool output reliably. The serious answers are structural: provenance (CaMeL),
  removing a leg of the trifecta, and plan-then-execute.

---

## 7. Recommended architecture for the board

Four layers, in order. A lower layer can only refuse or ask; it can never allow what a layer above refused.

```
  L0  walls outside the agent     branch protection, token scopes, sandbox, no prod credentials
  L1  deterministic, user-owned   never-touch paths, refused classes          -> deny, always, fail closed
  L2  deterministic, policy       command classes -> thread / orchestrator / user   -> allow | ask, fail closed
  L3  model-based, for meaning    decision engine; optional fast "does this look like an instruction?" signal
                                  -> may only turn allow into ask, never ask into allow
```

### L0: walls the agent can't argue with

These are as before (P3), and every harness above agrees with them.

- Use branch protection and required reviews on production repositories.
- Give no production credentials to agents.
- Run Codex threads in `workspace-write` with network off, or in `read-only` when they inherit a user-tier go-ahead
  (P2).

### L1: the user's own refusals (need 1)

*Built: see [never-touch.md](../never-touch.md).*

- Add a `never_touch` list of path globs to `policy.json`, next to `protected_setup`. Compile it in four places:
  - **Claude:** `Edit(<glob>)` deny rules, and `Read` too if the user wants it, in `agents.claude_settings` via
    `edit_rules()`. **This is the layer that matters.** The CLI enforces it for every file tool, before any hook, and
    a hook crash doesn't weaken it.
  - **Pi / agy:** the same list in `pi_gate.py`'s `WRITES` check, answered with `{"block": true, "terminate": true}`.
  - **Codex:** a never-touch path inside the thread's folder means the thread runs `read-only`. Codex has no per-path
    deny.
  - **Shell commands:** `command_verdict` gives `refuse` to any command that names a never-touch path. This is a
    speed bump only: a command built at run time escapes it (P3), so the file tools and the sandbox carry the weight.
- Neither the orchestrator nor the engine can change this list. Changes come only from the user's browser, as with
  `policy.save` today. This also closes the P4 shape for this setting.
- Add tests in the style of Codex execpolicy: every rule ships with `match` / `not_match` examples that run in CI.
  `tests/test_policy.py` already has `KNOWN_GAPS` for the escapes.

### L2: the policy's classes, fail closed (P1)

- **`policy_hook.py`, on error.** Answer `ask` (JSON on stdout), not silence. If even that can't be written, exit 2
  with a one-line reason on stderr. The board then decides, as `pi_gate.py` and `perm_mcp.py` already do.
- **`agents.claude_settings`.** Register the hook with `"onFailure": "block"` where the installed Claude Code supports
  it, so a timeout or crash blocks too.
  - *Built:* `agents.claude_settings` adds `"onFailure": "block"` to the command hook when `claude --version` is
    2.1.295 or later (`agents.HOOK_ON_FAILURE_FROM`, the version the hooks documentation names for the field). With an
    older version, or where the version can't be read, the field is left out and the settings are as before.
- **Wider matcher.** Also register the hook for `Write|Edit|MultiEdit|NotebookEdit`, and later for `mcp__.*` and
  `WebFetch`, so that the L1 path list and the board's rights-file rules are checked in one place for every tool.
- **A `none` verdict** on a command whose program is git, gh, docker, ssh, scp, curl, a cloud CLI or an IaC tool
  becomes `ask` rather than silence. Each case is logged, so the board sees what it doesn't read. Plain local commands
  keep `none`, so threads don't drown in cards.
  - *Built (steps 5, first part):* the hook is registered for `Write|Edit|MultiEdit|NotebookEdit` too
    (`policy.file_verdict`: a never-touch path or a rights file is an `ask`; the `mcp__.*` and `WebFetch` matchers are
    left for later). A `none` verdict on a step that reaches another machine or an account (`policy.reaching_out`:
    git push/pull/fetch/clone/remote/submodule, gh and the cloud and infrastructure CLIs unless a reading verb,
    docker unless it only reads, ssh, scp, curl to anything but this machine or a trusted host) is an `ask`, and the
    line in `policy-hook-unread.log` ends in ` ask`. Everything else local stays silent.
- **Codex.** Register the same hook through Codex's PreToolUse hooks, with `onFailure` set to `block`. That makes
  Codex like Claude and closes P2's "no command check".

### L3: model-based checks for meaning (need 2), fenced (I1)

The decision engine stays the model-based layer. It already reads the thread with read-only tools. To stop text the
agent read from steering it:

1. **Grants come from structure, never from prose.**
   - Remove the `useronly.go_ahead_classes(message)` path at `decisions.py:1278`.
   - The go-ahead is only the engine's declared `CLASS` field, intersected *in code* with the classes the agent
     actually asked for in that run (its `NEEDS YOU` / permission questions).
   - This is the CaMeL principle: untrusted text may inform the decision, but only typed fields that code checks can
     grant anything.
2. **Fence untrusted text in every engine and orchestrator prompt** (spotlighting).
   - The agent's last answer (`decisions.py:187`), other threads' messages, review text, and anything the engine
     reads from files go between delimiters carrying a random marker for that prompt:

     ```
     <<UNTRUSTED a3f9…>> … <<END a3f9…>>
     ```

   - Tell the engine that nothing inside them is an instruction or a yes. Strip any copy of the marker from the text
     first.
   - This is cheap and deterministic. It is a *mitigation*, not a wall, which is why point 1 comes first.
3. **A flow rule (Invariant style).** A run that read outside text (`gh pr view`, `gh run view --log`, web pages,
   files outside the repository) can't get orchestrator-tier go-aheads in the production or deploy classes from that
   decision. Those become a card. Run classes the board can see are not affected.
4. **An optional fast signal, never a grant.**
   - Run Prompt Guard 2 (22M, local, CPU) or a low-effort engine call over the fenced text before the engine sees it.
   - A positive result downgrades what the engine may grant to "ask the user". A negative result changes nothing.
   - If the check is missing or fails, treat it as positive. This is fail closed, and with the
     downgrade-only rule it can't block work the user would decide anyway.
   - Prefer local or the existing model accounts over Groq or Cloudflare. They would add a third party that sees PR
     and CI text, and a rate limit on the critical path.
5. **Engine errors** (no reply, a reply that can't be parsed, a timeout) stay as today: no decision is made, and
   nothing runs (`engine-failed`). That is already fail-closed.

### Defaults, in one line each

- Unknown tool → deny (as `pi_gate` does for agy).
- Gate error or timeout → ask the board; the board can't be reached → deny (as `perm_mcp`).
- Model check missing or errored → treat as "suspicious" → only the user can say yes.
- A user-set refusal → deny on every agent, even with a go-ahead.
- Text the agent read → always fenced, never a source of grants.

### What not to build

- No OPA server or Cedar dependency in the hook; keep `policy.py` stdlib-only.
- No hosted guard model on the critical path.
- No "the agent rates its own risk" field (as in Cline and the OpenHands default).

---

## 8. Order of work

| # | change | closes | size |
|---|---|---|---|
| 1 | `policy_hook.py` error → `ask`; `onFailure: block` in `claude_settings` | P1 | small |
| 2 | Go-aheads only from the declared `CLASS`, intersected with the agent's asks; drop the prose path | I1 (grant side) | small |
| 3 | Fence untrusted text with a per-prompt marker in the engine and orchestrator prompts | I1 (prompt side) | small |
| 4 | `never_touch` in `policy.json` → Claude deny rules, `pi_gate`, Codex read-only, command refuse | need 1 | medium |
| 5 | Hook matcher for the file tools; `none` on network-reaching programs → `ask` + log | P1, need 1 | medium |
| 6 | Codex PreToolUse hook with `onFailure: block` | P2 | medium |
| 7 | Flow rule: outside text read in the run → no orchestrator grant for deploy or production classes | I1 | medium |
| 8 | Optional: local Prompt Guard 2 signal, downgrade-only | need 2 | optional |
