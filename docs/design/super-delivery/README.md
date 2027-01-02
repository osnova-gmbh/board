# Super delivery · B · Composer selected

[Interactive simulation](index.html) · [Side by side](compare.svg)

- [A · Transcript](A.svg) keeps pending turns in reading order. Scrolling back hides progress.
- [B · Composer](B.svg) keeps delivery beside Stop while reading earlier messages. It uses some phone chat height.
- [C · Header](C.svg) keeps the queue at the top. It separates feedback from the phone keyboard.

Simulate a delayed request, queue with Enter, stop waiting or simulate a reply. Stopping clears unsent requests. The current action may still finish.

## Evidence

On staging 8801a417, sendSuper clears the input before awaiting the POST and renders the returned chat only after acceptance. The recorded desktop Stop frame shows an empty composer and no held or queued turn. The phone stopped frame has no explanation. showNote writes into the ORCH subtitle outside the Super pane, hidden in full Super. The ORB test holds a POST and verifies queue cancellation and recovery. Preserve that behavior and keep local pending text distinct from confirmed history.

The README risk check failed identically on ad99d6be and ae82dc5b at test_review_gate.py line 113 (authority missing). Both files were identical.

The orchestrator selected B. Show pending text, queue count and Stop feedback next to the Super input at both widths. Keep unconfirmed turns separate from saved history.
