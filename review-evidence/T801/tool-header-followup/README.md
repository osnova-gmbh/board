# T831 finding reconciliation — historical source 2ce73e82

Source remains exactly 2ce73e82b7b4bca7eeb6e5b7857afa85e4989f7c plus review artifacts. No newer implementation is assessed or changed. Verdict remains CONCERNS, with historical T800-F2 and newly confirmed SHOULD FIX T801-2 owned by T793; old T801-1 remains resolved for supported objects.

## Independently confirmed SHOULD FIX T801-2

See finding.txt for the exact quoted independent finding. pi_gate.py:331 uses `name = str(event.get("tool_name") or "")`; :361 places that name in `ask_as`. board/permissions.py:837-846 retains the tool field. board/steps.py:33 directly interpolates `req.get('tool')` into `what`; :36 sends this as the JSON fence heading. board/fence.py:60 puts `what` before the opening DATA fence. The decision-size check at board/permissions.py:588-591 only measures decision_text, not the label.

`python review-evidence/T801/tool-header-followup/trial.py HeaderTrial.test_header_boundary -v` passed: actual integrity gate subprocess and isolated production HTTP handler retained a multiline label exceeding 17000 characters with small valid object arguments. Both real production prompt builders place a harmless sentinel before the DATA opening. Explicit synthetic user denial returned hook deny; no proposed tool ran and no model was contacted. This demonstrates an unfenced external-text surface and uncovered header size, not successful model exploitation or automatic approval. Initial broad discovery also passed 17 inherited/duplicate tests (trial.log); targeted.log isolates the new trial. No implementation fix was made. Newer heads were deliberately not inspected, so no claim is made that their source still has this flaw.

## Delivery

The labelled, quoted finding was sent only through documented POST /api/send to T793. Exact outcome: `URLError <urlopen error [Errno 111] Connection refused>`. delivery.log retains it for ORCH, satisfying the original fallback. No alternate route or retry was used. Existing T793 ownership remains; no replacement task or go-ahead is issued.

## Evidence scan and archive metadata

Authorized read-only local scan of review-evidence/T801 found zero matches for private-key headers, common GitHub/AWS/OpenAI token patterns and JWTs (scan.json). No candidate content was printed or uploaded. This finite pattern scan is not proof of absence of every possible secret; synthetic local session/proof fixtures are retained with their provenance. No additional user approval is needed for this read-only check.

Closed PR 723 archive reference is corrected from 48a2a235 to the previously finalized 07741f8e9ccecb015f176d10248cc90b07f1b9a6 checkpoint, with this follow-up retained on the same review branch. PR remains closed and unmerged. Native Windows/private capture limits and all historical findings remain unchanged. No pending review or delivery obligation remains after reporting this exact refusal to ORCH. T793 owns any implementation correction, not T801.
