# T801 independent security review — work in progress

Target: PR 721, e56047e0d7abfb197c472d9841deacc997dad070. GitHub confirmed OPEN, unmerged, and exact head unchanged at review start. Dedicated worktree and branch only; no implementation edits.

Initial supplied gate/HTTP suite: `python -m unittest discover -s tests -p test_readable_tool_boundary.py -v`: 5 passed. Independent trials: `python review-evidence/T801/trials.py -v`: initial 12 passed (includes inherited cases twice). Initial malformed-marker case placed the action in a different JSON field, which survived. Refined case puts it in the same string, as a real task can: `python review-evidence/T801/trials.py IndependentTrials.test_independent_malformed_fence_preserves_action -v`: FAILED. See fence-trial.log and malformed-fence-prompt.txt. No payload action executed; the engine seam always returns deny. Actual gate subprocess, process identity, request proof, HTTP routing, persistence and hook response run normally.

Preliminary independent finding, MUST FIX (no go-ahead): "Decision rendering can erase a proposed action from complete generic JSON. A string containing an overlong malformed <<END marker, followed by an escaped newline, PUBLISH_PACKAGE_SENTINEL and > reaches card.input and decision_text intact, but the action disappears from the engine prompt. board/steps.py:93 passes serialized JSON through fence.lines; board/fence.py:16-17,35-37 consume the malformed marker through >. This defeats the complete-scope contract even below 16000 characters. Preserve the semantic content safely or refuse such input before decision; add an HTTP/gate regression."

Verdict pending remaining controls: CONCERNS. This proves loss of evidence, not that any model approved an unsafe action. No external model services or live Board called. T793 owns remediation; T798/T799 portability files untouched.

## Stale review notice

During review, `git ls-remote origin refs/pull/721/head` and `gh pr view 721 --json headRefOid,state,mergedAt` independently reported a new head: 782357ecc19343116ac610001713daec09722d39, still OPEN/unmerged. All evidence here remains tied to e56047e0d7abfb197c472d9841deacc997dad070; no review of the new head is implied.

Finding delivery to T793 was attempted only through documented POST /api/send. No BOARD_URL/BOARD_REMOTE_CONFIG or standard remote config file is configured. Local fallback http://127.0.0.1:7820/api/send failed: `URLError <urlopen error [Errno 111] Connection refused>`. No alternate route used. ORCH: retain the MUST FIX above and deliver it to existing implementation owner T793; this cloud cannot reach the Board endpoint.

Pytest attempt failed because the runtime has no pytest module. Equivalent existing unittest regressions are running and their complete outcomes will be retained. No full repository/browser suite claim is made for this review-only evidence change.
