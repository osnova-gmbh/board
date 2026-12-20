# Historical source recovery (decision y7yupjdh)

**Result:** the original T896 user task, its subsequent Screens-order/error request, and T896's own retained reports were **not recovered** from the accessible repository history or GitHub discussions. Secondary sources were recovered and compared below; they do not establish the unknown original wording. Every identifiable local behavior in those secondary sources is already covered. No additional missing local check was found, so no completed live tests were repeated in this audit.

## Search boundary and exact evidence

Audit baseline: `dfbab0a3b83dc35085c7ecff3918bf98433b24bd` (staging at search start), non-shallow repository. All **727 advertised origin heads / 714 distinct tip commits** were fetched and searched, plus their reachable history. This does not cover unadvertised/unreachable objects, untracked PC files, private provider session logs, or owner runtime data. No owner pages/routes were called, no owner state was read or edited, and no owner process or permission was changed. Git fetch updates repository objects/remote refs only; it does not check out the searched branches.

The [machine-readable search transcript](historical-source-search/searches.json) retains exact argument arrays (including `config.GIT_SAFE` for Git), exit codes, stdout/stderr, advertised heads and fetched refs. [Branch-tip outcomes](historical-source-search/branch-tip-hits.json) retain the regex/path templates and every non-T943 hit; missing tip/pattern pairs mean grep returned no match (exit 1). The [search driver](historical-source-search/search_historical_sources.py.txt) is retained for reproduction. Commands below omit the common safe Git options only for readability; the transcript is authoritative.

| Search | Exact substantive command/template | Observed result |
|---|---|---|
| Refs and completeness | `git ls-remote --heads origin`; `git for-each-ref --format='%(refname)\t%(objectname)' refs/remotes/origin`; `git rev-parse --is-shallow-repository` | 727 advertised/fetched refs, 714 distinct tips; `false` (not shallow). Source branches `t896-thread-view`, `t896-screens-order`, `t896-keep-view-bottom`, `t896-mobile-hash-panel` and every named T943 report branch are included. |
| Each distinct tip: identifiers | `git grep -l -I -i -E 'T896|t896-thread-view|t896-screens-order' <sha> -- . ':!docs/verification/t943/**'` | No hits outside T943's own evidence folder. That folder is searched separately through its retained report revisions below, rather than treating this thread's repeated limitation text as primary evidence. |
| Each tip: unlabelled prose candidates | `git grep -l -I -i -E 'chosen (thread |panel )?view|newest message|screens.{0,30}(order|scroll)|chat.{0,30}bottom' <sha> -- '*.md' '*.txt' '*.jsonl' ':!docs/verification/t943/**'` | Two hits, both inspected: `090d59d8d6d38a56640c1ea75e7db20139522202:docs/specs/detachable-orchestrator.md` (different recovery feature), and `6c7612a43319403d91e4faaaa42cfdc44b4b171b:review/T800/782357e/browser-origin/README.md` (T800 browser diagnostics). Neither contains the T896 task/addition. |
| Commit descriptions | `git log --all -i --format='%H %s' --grep=T896` | Four descriptions: #794 merge `2f39bea8`, #833 merge `7631e349`, source-branch integration `9baf4c3a`, #1063 merge `e7d5eaf0`. Descriptions identify implementation work, not the original task message. |
| Identifier-bearing historical content | `git log --all --format='%H %s' --name-only -i -G 'T896|t896-thread-view|t896-screens-order' -- . ':!docs/verification/t943/**'` | No output. |
| Historical prose candidates | Same `git log --all --format='%H %s' --name-only -i -G` with the prose regex above and paths `*.md`, `*.txt`, `*.jsonl`, excluding T943 evidence | Only the two unrelated documents above: introduction commits `090d59d8` and `c5564fae`. |
| Transcript / named task paths in history | `git log --all --format='%H %s' --name-only -- 'data/transcripts/T896.jsonl' '*T896*' '*t896*'` | No output. No such tracked historical path was recovered. |
| Retained report path history | `git log --all --format='%H %s' --name-only -- '*REPORT*' '*requirements*' '*RECONCILIATION*'` | T943 reports/reconciliation, unrelated privacy-v5 report, CI dependency file. No T896 primary report. Full output retained. |
| GitHub issue search | `gh search issues T896 --repo osnova-gmbh/board --limit 100 --json number,title,url` | `[]`. Board T896 is not established to be a GitHub issue. |
| GitHub PR search | `gh search prs T896 --repo osnova-gmbh/board --merged --limit 100 --json number,title,url` | Nine results: #794, #833, #1063; T943 evidence PRs #1086/#1100/#1114/#1145/#1175; unrelated queue-diagnosis #865, whose only relevant entry names #833's branch/merge status. |
| PR bodies and discussions | `gh pr view <794|833|1063|865> --json number,title,body,url,headRefOid,mergeCommit,comments` | Snapshots retained. #794/#833 discussions contain merge commands and merger-bot notices, not original requirements. #1063 is a test-only follow-up with environment diagnostics, not the original task. |

Fetch preparation used `git fetch --no-tags origin 'refs/heads/*:refs/remotes/origin/*'`; no prune, worktree checkout, owner access or force-push. An initial unsupported `gh search prs --state merged` attempt was corrected to the successful `--merged` command above; a guessed `board/transcripts.py` path did not exist, so the real transcript-path definition was located in `board/continuity.py`. Neither unsuccessful lookup is treated as absence evidence.

## Exact recovered secondary sources

- **V (#794):** [PR snapshot](historical-source-search/pr-794.json), merge `2f39bea8dbc772efd011758699ee3a034ee504b2`; original `tests/browser/test_ui_e2e.py:1731–1828`, `test_thread_view_and_latest_message`. [Verbatim span](historical-source-search/2f39bea8-test_thread_view_and_latest_message.txt).
- **S (#833):** [PR snapshot](historical-source-search/pr-833.json), merge `7631e3499b78241aea23dcba6ecd3fea15c096e3`; original `tests/browser/test_ui_e2e.py:2099–2173`, `test_screens_table_order_actions_and_errors`. [Verbatim span](historical-source-search/7631e349-test_screens_table_order_actions_and_errors.txt).
- **K (#1063):** [PR snapshot](historical-source-search/pr-1063.json), source commit `c106082f453e9f5a71a5158ae940adfc4748a798`, merge `e7d5eaf02ffe4955b3c3d01b055483aa58217149`; `tests/browser/test_ui_e2e.py:1897–2001`. [Verbatim span](historical-source-search/c106082f-test_thread_view_and_latest_message.txt).
- [Span metadata and SHA-256](historical-source-search/source-test-spans.json). These are executable test/specification evidence, not recovered primary user instructions. The older V fixture groups a held thread under waiting; the newer retained fixture uses the later paused tab. The required varied-thread navigation is covered without claiming the historical tab taxonomy never changed.

Retained reports read in full through `git show <revision>:<path>` (contents retained in searches.json):

| Revision | Exact report path(s) | What it establishes |
|---|---|---|
| `e9524424fa8b0d37fc8d5b52188e821de3852105` | `docs/verification/t943/REPORT.md` | Original isolated local acceptance report; not T896's task or own report. |
| `cfd3de4e5a6abdf323c6d135bf7e11e2f6f12026` | `docs/verification/t943/REPORT.md` | Owner revision attributed to ORCH, with owner runtime verification unproven. |
| `4517daf86aec38b1819eb0908a710a0823b55c5b` | `docs/verification/t943/REPORT.md`, `docs/verification/t943/RECONCILIATION.md` | Additional live SSE/keyboard/genuine-409 evidence and prior source-search limitation. |
| `19e376c547c98a3639da19f4cc3d4b7c1d35d055` | Same two paths | Retains the done-check harness finding and later successful fixture re-proof, not primary T896 wording. |

## Requirement → acceptance comparison

Evidence roots (all under `docs/verification/t943/`): **E3a** `artifacts-staging-c7087122/`, **E3b** `artifacts-live-c7087122/`, both revision `c7087122156b1d901738d7a981b2fabbda9a96ef`; **E4** `artifacts-layout-groups-a3f5b614/`, revision `a3f5b614540abe144ab1450cb509d890bfab85a5` on product baseline `1da43b13b0341666f3ec66adc96a2dd57cf7e21a`. Their manifests and per-combination results.json files are retained. Combinations are 1440/390 × light/dark. [Acceptance matrix](ACCEPTANCE-MATRIX.md) A5–A16 and E4 contain the complete step names and image/video references; this table compares every recovered behavioral requirement.

| Recovered requirement | Exact source | Matrix and retained behavioral evidence |
|---|---|---|
| Selected view and reload target survive varied thread switches | V body/test; K body/test adds Enter and hash switches | A5; E3a steps for both modes across six thread types, hashes and reload on three hashes; E3b keyboard Enter steps. |
| Explicit snoozed thread uses its existing answer card; returning to card resets scroll; newest answer shown | V body/test | A5/A8; E3a six-kind Screens switching, `screens: newest answer at top of T1 card, reload keeps it`, card scroll/reopen assertions and `screens-newest-top.png`. |
| 65-message chat opens at bottom through initial history, switching, reload and live updates | V body/test | A6; E3a bottom/history/reload/status-SSE steps; E3b second client sends through the real UI and A sees the appended user message plus actual provider-process reply without reload while staying at bottom. |
| Scrolling upward reveals older messages without losing reading position | V body/test | A7; E3a cursor paging and ±1 px reading position through real SSE; E3b append while A reads upward. |
| Follow bottom through late layout changes | V body (not a separate assertion in its original test) | E4: genuine delayed upload HTTP 200/decoded PNG growth, gap 0 at bottom; same text anchor within 1 px relative to the pane while reading upward. Exact numeric and pane-reflow limits in LIMITATIONS-AUDIT.md. |
| Screens matches filtered/grouped/pinned table order | S body/test | A9; E3a pinned order and Done filter; E4 ungrouped→grouped order, real pin/unpin, folded/unfolded Done filter, exact table/card equality. |
| Keep selected card through SSE reorder | S body/test | A10; E3a active T5 preserved when T1 is pinned; E4 active T5 preserved when grouped T4 is pinned/unpinned. |
| Advance by following thread IDs after successful actions; no delayed smooth-scroll redirect | S body/test | A11; E3a real accepts T5→T4→T3, delayed-advance/unpin window retains T3; E4 grouped successor T5→T1, then documented last-card fallback to T3, with pre-action orders recorded. |
| Report failed row/card actions on existing status line, visible on phones; keep card/button usable | S body/test | A12; E3a injected HTTP 409 is explicitly UI-only, plus genuine killed-server transport failure on row/card accept; E3b genuine backend 409 `it's still running` on row AND card reopen in every combination. |
| Real backend/disk, isolated server, full screenshots/videos and exact runtime | Supplied original T943 task, retained in ORIGINAL-TASK.md; V/S tests use real server for successful actions/SSE | A3/A13–A16; E3a restart_check proves T5/T4 done and T3 need on a fresh process using the same isolated disk data. E3 results 29/29 + E3b 13/13 per combination; E4 four pytest cases pass (12 recorded rows each), 32 screenshots and 8 full recordings directly inspected at the disclosed 2 fps sampling rate. |
| Post-merge owner Board trial | V body calls this pending; supplied original T943 task explicitly allows unproven outcome under restrictions | A/B split and RECONCILIATION.md Addendum 4: separate T896 owner acceptance **unproven**. Local cloud evidence and repository ancestry are not owner-runtime evidence. This does not create an outstanding T943 trial. |

No new requirement was recovered that lacks retained local evidence. PR #1063's nine unrelated historical VM test failures and #865's queue diagnosis do not add local acceptance gates to T943. No new live acceptance run was necessary for this source-only audit.

## Exact missing primary source and conclusion

The missing source is a **read-only, provenance-bearing export of (1) T896's original user view/scroll task, (2) its later Screens-order/error request, and (3) T896's own retained reports**, including message order/timestamps and attachments referenced as requirements. A restatement of the PR bodies or this thread's copied T943 task is not that source.

Repository source `board/continuity.py:695` at audit baseline defines the possible Board transcript carrier as configured `BOARD_DATA/transcripts/T896.jsonl`; `.gitignore:3` ignores `data/`, and the history path search above found no tracked T896 transcript. This identifies a possible export location without asserting that such a file exists or reading owner data. Equivalent original-message exports with provenance would suffice. No owner route, state access, process action or permission change is requested to obtain it.

**Historical source gap:** precisely documented, not recovered. Requirements existing only in those unseen primary sources cannot be assessed or claimed verified. **Identified local acceptance behavior:** complete against the supplied T943 scope and all recovered V/S/K secondary requirements; no additional missing check identified. **Owner-instance trial:** remains separately unproven, as the original instruction expressly permits. T896 is not claimed fully accepted.

## PC artifact access check (decision h77miw4f)

The requested physical-PC search in `C:/ai/_experiments/board`, its existing Windows worktrees and untracked transcript exports **could not be executed from this session**. No assertion is made that those PC artifacts are absent. The selected executor is the Linux cloud environment, not the owner's Windows computer. Its status reports provider `cloud`, phase `running`, and no configured portals; available computer controls also describe the cloud Linux desktop. No configured PC filesystem connection is exposed in this session.

Read-only checks performed:

| Command / lookup | Actual result and boundary |
|---|---|
| `cloud_environment.environment_status({})` | Selected environment `ccarenv_b64_Y2NhcmVudl9iYzg4ZTM2MzMxNzQ4MTkxYjhhZWI5ZjA5NWRiOTY0Nw`; provider `cloud`, connected/running, `portals: []`. Portals describe this cloud machine, not a connection to the PC. |
| `pwd`; `uname -s` | `/workspace/osnova-gmbh/board/.worktrees/t943-resume`; `Linux`. |
| `git worktree list --porcelain` | Only `/workspace/osnova-gmbh/board` at `cd27a76c223ea3328a0fbc2d256f3a2fd45f551e` and its `.worktrees/t943-resume` at `ac2290a1061e10991f21b067f24fcb4f6dacd2c0` before this documentation update. This inventory is of the cloud repository, not the Windows PC. |
| `findmnt -rn -o TARGET,FSTYPE` | The inspected mount inventory contains the cloud overlay and system/runtime mounts; no Windows drive mount was identified. No mounted contents or credentials were read. |
| `ls -ld /mnt /media /mnt/c /c /mnt/c/ai/_experiments/board /c/ai/_experiments/board` | `/mnt` and `/media` exist; `/mnt/c`, `/c` and both candidate Windows-repository mappings return `No such file or directory`. These are Linux mapping probes, not execution of a Windows-path search. |
| `ls -la /mnt /media` | Both directories contain only `.` and `..`. |
| `rg --files --hidden -g '!.git/**' -g '!.venv/**' -g '!data/**' -g '!uat-artifacts/**' -g '!node_modules/**' -g '*T896*' -g '*t896*' -g '*transcript*' -g '*export*'` in the designated cloud worktree | Exit 1, no matching candidate filenames in the permitted cloud search scope. Git ignore rules remain active. Shared data and isolated runtime directories are excluded. This does not search ignored PC exports or prove their absence. |
| Same filename query in `/workspace/osnova-gmbh/board`, additionally excluding `!.worktrees/**` | Exit 1, no matching candidate filenames in that cloud worktree. |

**Access requirement for the requested PC search:** a configured read-only connection to the named PC repository/worktree/export locations, or a read-only export of the exact primary artifacts identified above (original T896 user task, Screens-order/error addition and relevant retained reports, with source paths, message order/timestamps and referenced attachments). A copied export can be inspected without access to the live Board. No credentials from the PC, unrestricted Board routes, shared-state edits, process actions or permission changes are requested or authorized by this finding.

No new source was recovered and no uncovered local behavior was identified, so no additional live acceptance check was run. Existing isolated local acceptance remains complete for identified requirements. **The requested PC-source search is access-blocked; this is distinct from the expressly permitted unproven T896 owner-instance behavioral trial.** No owner route, state, process or permission was touched.
