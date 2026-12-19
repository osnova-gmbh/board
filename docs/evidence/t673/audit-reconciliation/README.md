# Complete audit reconciliation

The complete retained artifacts were recovered through the audit Page's authenticated file reader, including both pages of the 1,469,034-byte function ledger. Their SHA-256 values match the final `mxvn32g3` artifacts listed in report 5765. All 170 file rows, 3,336 function rows (R=1,292/E=37/F=2,007) and all 170 plan priorities are mapped. T719's folder-test correction is included. Historical mutation and execution revisions remain unchanged.

`summary.json` compares every audit entry with the captured working tree and lists later test modules separately. The output is deliberately a work queue. A deleted/renamed test requires explicit replacement mapping; an unchanged body may use a changed fixture; changed source is not proof of real coverage. No completion count or new R/E classification is inferred from this structural comparison. Actual matched retirements and mutation receipts are recorded in the sibling evidence directories and parent ledger.

For exact function rows, recover the four input files from the Page's **Consolidated refresh — Decision mxvn32g3** section and run from the repository root:

```sh
python -B docs/evidence/t673/audit-reconciliation/reconcile.py \
  --inputs /path/to/verified/artifacts --output /path/to/report
```

The script verifies input hashes and counts, reads audited source with `git show`, compares named AST bodies, and writes the full function work queue plus a compact module summary. It never imports test suites or evaluates audit text as code. Raw input artifacts are retained outside the source tree rather than duplicating the full audit in this PR.

Source: https://chatgpt.com/space/page_a2ddbe8257708191bf5a47a7bd0d7d3c
