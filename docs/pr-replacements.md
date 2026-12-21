# Intentional pull request replacements

This changes completion **code**, not prompts. The closed-PR check in
`board/decisions.py` consults `board/pr_replacements.py`, whose contract is:

> Only an explicitly assigned closure, reciprocal GitHub links and an identical merged head qualify.

A recorded instruction from the user, orchestrator or authenticated supervisor
must name the repository and explicitly request opening a PR with a specified
head and base, then closing the original with a comment pointing to the new PR.
For example:

```text
Repository example/service.
Open a PR with head `staging` and base `main`.
If the new PR's checks are green, close #17 with a comment pointing to the new PR.
```

Reports, generated retries, quoted examples and outside-text fences cannot grant
that intent. Conflicting source/target instructions or an instruction to merge
the original leave it blocked.

Board then reads GitHub through its normal cached, read-only `gh pr view` path.
The original must be closed without a merge and have exactly one explicit
“Superseded by” / “Replaced by” reference in its comments. The replacement body
must reciprocate with “Replaces” and the original reference. Both PRs must belong
to the same repository without a fork, target the requested base and have the
same full head SHA. The replacement must use the requested head branch, have
green checks, a merge timestamp and a full merge commit. Existing tracked head
and merge-commit bindings must agree. Both PRs' checks must be green. Missing or
ambiguous evidence fails closed. Other referenced PRs are checked normally.
Explicit PR merge instructions in the trusted task are also checked when a
replacement is allowed, even if the completion report leaves those PRs out.

The exception does not waive remaining work, pending messages, review/probe
requirements or live-verification proof. The sanitized historical replay in
`tests/fixtures/pr_replacement/assignment.json` clears the replacement check but
still lacks the phrasing recognized by the separate live-proof check. A new
completion report can state the actual performed read-only verification plainly
(“Verified live via read-only GitHub requests”), with the observed repository,
head, target, merge commit and check results. This is not permission to invent
evidence or perform a deployment.

After the updated code is loaded through the normal update process, the next
ordinary completion decision uses it. The existing “decide again” action
(`POST /api/redecide`, body `{"threads":["T1210"]}`) also reevaluates a waiting
report. It follows current policy and may continue or accept work; it is **not**
a read-only diagnostic. Do not invoke it when acceptance is prohibited.

For a read-only diagnosis without restarting Board or accepting a thread, run
the public `decisions.unmerged_or_red_pr` and
`decisions.auto_accept_guard_violation` functions on an isolated copy of the
assignment/report and tracked PR binding. `tests/test_pr_replacements.py`
demonstrates that path with disposable SQLite and Git, a real HTTP Board and
sanitized GitHub CLI replay. No production state or settings are changed.
