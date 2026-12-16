# T667: outstanding Board-to-Trunk trial — preparation only

## Decision and versions

**NO-GO for production execution or promotion.** The new local negative controls fail on the tested green candidate. This packet authorizes no checkout, restart, settings change, ownership import, new PR, queue comment or merge.

| Item | Exact observed value | Meaning |
|---|---|---|
| Original T667 application baseline (audit branch adds documentation only) | `2d40869cea1bee0606f0e92dcc0e4b8621a1b533` | Historical PR #574 source; clean application worktree |
| Merged T667 revision | `e6e5f1e90833f21e45e73c28c75a0f7f8f815a6a` | PR #574 is closed/merged; cannot be a new positive queue trial |
| Its verified successor main | `f7368bc4cc7d360909e1b995178f3cec613404e9` | Run 49641333808 passed lint, browser, Linux and Windows; contains the merge |
| Current published main at this audit's fetch | `97b02cc04b2d0c516694d2337ea9fbe1fd721dff` | Repository observation, **not** the installed Board's loaded revision |
| Pinned proposed verification candidate | `5ba20146f38a75bef2ad784c692b7bce148aec25` | Most recent green main selected at audit start; run 49690394088 has nine successful jobs; local negative gates fail, so not approved for deployment |
| Actual local trial server code | `5ba20146f38a75bef2ad784c692b7bce148aec25` | `/api/update` and local Git resolution corroborate this |
| Actual installed PC Board process | **UNKNOWN / NOT OBSERVED** | Cloud has no configured Board URL, remote config or local Board listener. Do not substitute any repository SHA for this value |
| Corrected production candidate | **NOT SELECTED** | Must resolve the local failures and pass the same negative controls before production approval |

## What the local evidence establishes

Run `python -u /tmp/t667-local-evidence-xffgfmhv/reproduce-v2.py` in the preserved fixture layout. The application functions and handlers are unmodified. Inputs are supplied at the real proposed-decision and metadata boundaries, not returned by a simulated model. Metadata HTTP responses are explicitly local fixtures derived from actual Git commits and remote-ref reflogs; they are not GitHub production responses.

- **BRANCH-001 / high:** a bare remote's first ref reflog record proves `fix/t66721-existing` existed before the cloud thread. Only its changed commit and PR metadata are newer. `verify_cloud` accepts it and writes ownership/audit evidence. The fresh-ref positive control is accepted. Explicit `cloudToolEvents=false` recheck reproduces both outcomes.
- **PROOF-001 / high:** with default guarded auto-accept OFF, a silent report with no execution proof is admitted as `complete` and remains in `need`.
- **PROOF-002 / high:** with guarded auto-accept ON, a completely proof-free report is correctly continued, but `All tests passed.` is treated as proof. Its only actual new test uses `MagicMock`; no service request occurred beforehand. The thread is admitted and closed as `done`.
- **Positive live control / pass:** a real loopback GET returns HTTP 200 and `feature=cloud-gate`; its truthful proof report is accepted.
- Real Board HTTP state, authoritative `board.db` rows, state compatibility cache and decisions were retained. Fresh-process HTTP reload preserved admission decisions/completion flags. The queued continued thread changed `working` to `need` on reload; this is recorded rather than hidden.
- The first harness stopped on an outdated `state.json.messages` assumption; the first reload harness assumed identical status. Both failures are preserved. Corrected harnesses read SQLite and retain observed status transitions. Their process success means reproductions completed, **not** that failed acceptance requirements passed.
- No external model call, production write or real queue request was made by these local checks. A real local service held the worker slot, so the normal capacity controller retained follow-ups without starting a model.

## Saved network denial and canceled request

The existing real HTTP/model attempt accepted `POST /api/redecide` with HTTP 200, then the authenticated Codex CLI received proxy `403 Domain forbidden` from both its original WebSocket request and automatic HTTPS fallback at `chatgpt.com`. The saved stdout contains ten 403 entries. We only read that evidence in this audit; we did not retry either endpoint or use another route/provider.

The prior request to add only `chatgpt.com` while preserving `package_managers` was aborted by the user. The authoritative cancellation result is retained in the conversation; no applied-change receipt or request ID was returned. The saved prior report records that cancellation. Environment status readback still shows revision 1, enforced restricted mode and no custom allowed hosts. The Codex network grant is a separate prerequisite for the full model-driven completion trial; it is not a substitute for production Board access and is not required merely to inventory Board or inspect queue evidence. Native active-turn recovery is not part of this trial.

## Read-only production inventory — the next concrete question

**Question for the Board owner/operator:** Can an authorized operator on the actual Board host provide the following redacted read-only inventory for T667? No credentials should be sent to this cloud session.

1. In the existing authenticated Board page, export the result of this read-only browser-console expression to an owner-only file named `readback.json`:

```javascript
JSON.stringify({
  update: await (await fetch('/api/update')).json(),
  policy: await (await fetch('/api/policy')).json()
}, null, 2)
```

2. On that same Board host, use the actual checkout and actual data paths. The read-only helper is supplied in this packet and was validated against the isolated real HTTP/SQLite fixture:

```text
python -I operator_inventory.py --repo <ACTUAL_BOARD_CHECKOUT> --data <ACTUAL_BOARD_DATA> --readback <OWNER_ONLY_READBACK_JSON> --settings <ACTUAL_SETTINGS_FILE> --thread T667 --context production-operator --out <OWNER_ONLY_INVENTORY_JSON>
```

The helper resolves the live `/api/update.running` prefix to its full commit, reports the checkout/dirty state separately, reads only the selected thread from SQLite or legacy JSON, and exports only relevant policy/settings fields. It imports no Board application code, reads no token/cookie/relay key, and performs no network, dispatch or mutation. Review the report before sharing. Obtain the actual service's `BOARD_MERGE_QUEUE` and `BOARD_TRUNK_DIRECT` values separately from its service configuration; values from an unrelated terminal are insufficient.

**Missing now:** a reachable configured production Board URL plus authorized read access, or a Board-side operator who can perform those reads. No such URL/config is present in this cloud, and cloud localhost:7820 refuses connections. Repository GitHub access works and is not the missing capability. Current production loaded SHA, data path, effective queue mode, selected-thread timestamps and runtime overrides therefore remain unknown.

## Exact future production action — bounded and conditional

Do not execute this section while a local negative gate fails or the production inventory/candidate is incomplete.

1. Identify a corrected, reviewed, green full candidate SHA. Verify the installed full running SHA and clean checkout. If already running the approved code, no restart is needed. Otherwise obtain separate maintenance/restart approval, record the old full SHA and startup command, and use an isolated checkout/worktree; preserve the operator's current checkout and other work. Require a quiescent maintenance window rather than stopping unrelated threads.
2. Select one **open, legitimate cloud-thread PR** with an exact 40-character head, the repo's default base, same-repository head and safe name. Capture the real owning thread's `created`, engine/provider and `cloudToolEvents=false`; prove the ref was actually created after it and check conflicting ownership. No eligible open T667 PR existed at audit time. PR #574 is merged and is not reusable. If a purpose-built documentation-only canary is required, owner approval to create that single PR is an additional prerequisite; no canary was created here.
3. Confirm the installed Board's existing repo rule allows `admin-merge` for `osnova-gmbh/board` in the selected thread's actual repository. Confirm effective mode is **ordinary `trunk`**, including environment overrides and per-repo `trunk_direct` settings. No direct/bypass mode or policy broadening is included in this trial. Confirm Board's configured `gh` identity can read PR/repo/user data and write the target PR comment; the Trunk App must manage this repo/default branch. Tokens stay on the Board host.
4. Allow the real owning cloud run to finish with one line of the normal protocol:

```text
MERGE REQUEST: osnova-gmbh/board#<CANARY_PR_NUMBER> <EXACT_GREEN_HEAD_SHA>
```

The supported production entry is the genuine answered message processed by `cloudmerge.handle(tid, msg)`. Do not manually inject run events, edit ownership files, call the verifier to seed trust, or post the Trunk comment by hand. Expected implementation trace:

```text
cloud run's answered message
  -> cloudmerge.handle / request / refusal
  -> ownbranches.verify_cloud
  -> durable own-branches/<tid>.json + cloud-branch-attributed decision
  -> policy.pr_check for the exact head
  -> mergequeue.land(mode="trunk")
  -> gh pr comment <PR> -R osnova-gmbh/board --body "/trunk merge"
  -> durable trunk-queue-receipts.json + cloud-merge-queued decision
  -> tracked trunkQueue state + normal queued reply to that thread
```

The command shown is the expected **Board-issued** command, not an instruction for this cloud agent or an operator to bypass the admission path.

5. Retain the genuine cloud reply/request ID, run metadata, before/after ownership JSON and SHA attribution, decision entries for the same tid/repo/PR/head, queue receipt, Trunk/GitHub comment author and ID, queued reply and tracking state. Replaying a second genuine request for the same head must acknowledge the existing queue request without posting a second command. Unsafe head/fork/base/owner/ref-age cases must be refused without posting any queue command.
6. Wait in the foreground for Trunk. After merge, read the PR merge SHA through REST, then the main push run for it. If superseded, verify ancestry and follow a successful successor containing the merge. Save all actual results and failures; no fallback direct merge.

**Pass criterion:** the installed Board independently attributes real cloud provenance and posts exactly one ordinary Trunk request for the verified head, its normal reply reaches the thread, negative controls refuse, and the queue/main verification succeeds. The existing member-issued #574 `/trunk merge --direct` is useful live queue evidence but does not satisfy this automatic-path criterion.

## Rollback register and procedure

Before any approved mutation, the actual operator must fill these anchors; unknown values are hard stops:

- Actual loaded full SHA; clean/dirty checkout and branch; startup command/service definition; active-thread inventory.
- Owner-only timestamped backup path with file hashes, **outside Git**. Preserve actual settings, policy, selected thread/ownership state, decision journals, queue receipts and tracking state. The candidate uses authoritative `board.db`: use SQLite's backup API for a consistent backup (or stop Board before a full data-directory copy); copying only state.json is not a rollback. Include existing WAL/legacy migration considerations and verify the backup can be read.
- Original effective queue settings and both runtime override values. Preserve all unrelated repo mappings. No global setting change is implicit.

Abort before queueing on any changed head, unverified ref birth, missing rule, unavailable app permission, unexpected bypass mode, duplicate command or data-save failure. Stop only the trial dispatch. Restore any approved scoped settings change and, if a version change was authorized, restart the previous pinned code with its paired pretrial data snapshot after confirming no unrelated writes would be lost. Validate `/api/update`, selected thread state, ownership and queues through HTTP/disk readback.

After a canary is queued but unmerged, the operator with explicit canary-close authority may abort it with:

```text
gh pr close <CANARY_PR_NUMBER> -R osnova-gmbh/board
```

Then verify through GitHub and Trunk that it is closed/unmerged and removed from the queue. Closing can race a merge: re-read `merged` and `merge_commit_sha`. A merged PR cannot be undone by restoring Board data. If it already merged, preserve evidence and use a separately owner-approved, normally tested revert PR for that canary's change; no main reset/force-push and no direct merge. Do not blindly restore a full state snapshot over later unrelated work; stop and obtain a reconciled recovery plan instead.

## Ownership, order and permission boundaries

1. **Local defects:** repository owner assigns fixes for BRANCH-001 and PROOF-001/002; rerun these specific real negative controls against the corrected SHA. This audit makes no application edits.
2. **Inventory:** actual Board operator owns PC runtime/data read access and supplies the redacted version/policy/thread report. This can proceed independently of Codex backend access.
3. **Production canary:** only after gates pass, a designated Board operator owns the maintenance window, any scoped runtime/settings change, selected PR close permission and rollback. Serialize this single canary; no parallel waves or unrelated dispatch.
4. **Model-driven completion:** separately requires approved `chatgpt.com` connectivity in the chosen environment. The canceled request remains canceled. No alternative route or credential transfer is proposed.

No production deployment/queue approval is requested on unknown running-version facts or this failing candidate. The concrete immediate request is the read-only inventory above. A final mutation approval packet must replace all PR/head/version/backup placeholders with actual captured values.

## Interrupted-run continuation

The same six controls were replayed on unchanged current main `97b02cc04b2d0c516694d2337ea9fbe1fd721dff`; three failures persist. See `CURRENT_MAIN_REPLAY.md`. This does not select or approve a corrected production candidate. Original prompt instructions and explicit-admission code guards remain distinct from the missing strict-ref and silent-proof enforcement demonstrated here.
