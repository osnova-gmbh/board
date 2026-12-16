# Order ah67nlxv — focused privacy observation

Fixture verdict remains **PASS** at `8648b55e9f0f6d21e169110f0edd00c2127112dd`; E1 remains closed. Privacy assessment: **CONCERNS**, with SHOULD FIX P1 below. Broader native suite/browser counts remain **INCOMPLETE** from independently inspectable raw evidence. These are separate assessments.

## Observation and command

At 2026-12-16T04:52:21Z, fetched `gh pr view 724 --json body,headRefOid,state,updatedAt` directly into a Python process and counted literal Windows user-profile roots without printing identifying values. The current public body contains **14 literal local user-profile-root occurrences**, with no sanitization/redaction disclosure detected. PR is now MERGED, retaining the exact reviewed head. Metadata and counts are retained in `inspection.json`. No identifying values are included in this report.

The occurrences are in native evidence commands, generated fixture homes and truncated negative-assertion output. They are unnecessary to establish the fixture behavior. This is profile-path disclosure, not evidence that credentials were exposed. The source of the observation is the current public PR body, not a local runtime test.

## Independent finding for ORCH relay

**SHOULD FIX P1 — public evidence privacy (owner T799):** "The current public PR #724 body contains 14 literal local user-profile-root occurrences in its native transcript. Replace public identifying path prefixes with consistent sanitized placeholders and disclose the transformation. Preserve original logs and their hashes privately; preserve measured values as original-capture measurements, rather than recalculating lengths from shortened display paths. Verify the resulting public body contains no literal identifying roots."

A suitable disclosure is: "Paths in these excerpts are sanitized. Numeric lengths and source hashes refer to the original native capture, retained privately; sanitized display paths are not inputs for recomputing command lengths." Keep the exact reviewed commit, platform/Python version, command structure, `board-testrun` nesting, long-with-spaces suffix, complete-argv equality assertion, UTF-16 formula with terminating NUL, numeric outputs and inline-rejection assertion visible. The placeholder changes only the displayed profile prefix. It must not be presented as a fresh raw byte-identical transcript or as a new hash of the redacted excerpt.

This replacement would preserve the relevant behavioral evidence and the existing PASS assessment. **Privacy remediation is not yet verified:** at inspection the literal roots remained. T799 owns remediation and landing; no duplicate order was sent to its active decision if3bj7gb. ORCH should relay this finding after that existing decision answers, and then request only a targeted public-body readback if completion is claimed. No new review or replacement task is needed.

## Review artifact handling and limits

The earlier review retained the supplied body verbatim in `review/T805/native-evidence/pr.json`; that also carried the identifying roots. The original snapshot and its original hash have now been retained privately outside Git with restricted file permissions. The current tracked snapshot replaces only profile roots with `<USER_PROFILE>` and explicitly discloses this transformation. Its original evidence hashes and lengths refer to the original capture. No identifying values are reproduced in this report.

Earlier pushed Git objects still contain the original snapshot. Sanitizing the current file does not erase Git history. This historical-copy limitation is reported to ORCH/T799 for the existing privacy remediation; no force push, history rewrite, credential action or remote deletion was attempted. Private local retention is task-local and is not a promise of permanent archival storage.

No application/test/prompt source, PR body, live Board setting or original implementation was modified. No runtime tests were run for this privacy observation. The established cloud endpoint had already refused both prior sends; per the current order, no endpoint/config/cookie discovery or duplicate send was repeated. This written finding is addressed to ORCH for relay when if3bj7gb answers.
