# T808 quality findings addressed within T801 — message d2c5kujj

The quoted review was treated as evidence. Actual inspection confirmed all three artifact defects; none was already fixed. All changes here are to T801 review material, not PR 721 implementation.

- Corrected the shell-receipt citation in the historical report from pi_gate.py:436-438 to **pi_gate.py:433-434**, checked against actual source at the assessed head. The receipt predicate and implementation are unchanged.
- trials.py now captures and joins its real asynchronous decision workers before restoring the engine seam and deleting BOARD_DATA, including on the intentional action-loss assertion failure. It writes each new prompt to a unique temporary file, optionally in an existing directory selected by `T801_TRIAL_OUTPUT_DIR`, and prints that path. It no longer overwrites either tracked historical prompt. Original captures and original trial logs remain intact.
- cleanup_trial.py now treats /proc/self/fd as supplemental Linux evidence: a missing inventory returns an explicit unavailable result and records that limitation, while real SQLite, subprocess, worker-join and temporary-data checks still run. The missing-inventory path is exercised through a nonexistent fd root. A closed-database rename-and-restore adds an actual filesystem check. Native Windows sharing behavior remains unverified here; this is a portability guard, not a Windows test claim.
- PR 723 is evidence-only and must remain **unmerged**. Its report, scripts and outcomes are archived on review/approval-input-security-20261216. After this final push/check cycle it will be closed without merging, retaining the branch and artifacts. No landing request is issued.

## Recheck

`uvx ruff check .` and `git diff --check`: passed. An inline Python unittest driver imported the updated trials.py, delayed the actual decision worker's real SQLite snapshot write by one second, and ran both independent probes through the real gate/HTTP path. The size-boundary control passed; exactly the established complete-action preservation assertion failed. Both delayed decision workers finished before temporary-data removal, and neither a worker nor BOARD_DATA survived cleanup. SHA256 of **both tracked malformed-fence-prompt.txt files** matched before/after. New prompt output was printed under /tmp, without touching either capture. See recheck.log for results and hashes.

The driver also ran `python review-evidence/T801/head-782357ec/cleanup_trial.py`: positive real database/worker/subprocess/closed-file checks passed; the missing-join negative control detected and safely drained the writer; actual Linux descriptor inventory passed; the absent-inventory guard returned unavailable as expected. No external model, protected proposed action, original reviewer launch or live Board was used.

## Assessment remains complete

CONCERNS for **782357ecc19343116ac610001713daec09722d39**, with the original e56047e0 head stale/superseded. MUST FIX T801-1 remains the independently evidenced finding, owned by T793; no new SHOULD FIX product finding is introduced by these review-artifact corrections. Board-confirmed delivery, every limitation and existing owner remain recorded in the final head-specific report. T793's subsequent remediation is separate work and was not reviewed here. These artifact fixes do not confer PASS, a go-ahead or merge approval. No implementation change or replacement task was made.
