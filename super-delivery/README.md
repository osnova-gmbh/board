# Super delivery · B

Revision 3e89084675e11cf0cba0ae849bbd16039edabc69. Isolated Board data, local HTTP, Chromium, full Super. The ORB test delays outgoing requests for inspection, discards the stopped one and releases the final pair to the actual handler. No synthetic replies.

[Desktop recording](1440x900.webm) · [Phone recording](390x844.webm) · [Screenshots](comparison.png)

Each column follows open, send, queue, stop, answer and idle. The delivery strip stays directly above the input, outside saved history. At 390 px the Stop explanation wraps and reduces visible history, while the control stays accessible. The completion note is brief. The stopped turn is unconfirmed because work already received can finish. No ORCH subtitle dependency.

Run tests/browser/test_super_orb_ui.py with Playwright recording enabled. Both sizes passed cancellation, recovery and ordered queue drain.
