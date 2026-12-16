# Decision jnjxgnnf — native evidence assessment

**PASS** for the requested command-budget fixture review at exact implementation head `8648b55e9f0f6d21e169110f0edd00c2127112dd`. Previous SHOULD FIX E1 is closed by newly accessible native author-run transcript and reproduction sources in PR #724's body. No outstanding MUST FIX or SHOULD FIX implementation finding. This is no go-ahead, publishing or merge authorization. Previous INCOMPLETE reports remain historical records, superseded for E1 by this assessment.

## Inspected evidence and provenance

`gh pr view 724 --json body,headRefOid,state,mergedAt` returned OPEN/unmerged and the exact head; captured in `pr.json`. The new section is headed "Retained native Windows transcript for the reviewed head". It records UTC `2026-12-16T04:38:37.791028+00:00`, `Head: 8648b55e9f0f6d21e169110f0edd00c2127112dd`, `Tracked working tree: clean`, Windows 10, `sys.platform: win32; os.name: nt`, and CPython 3.11.16 MSC AMD64.

I inspected both published harness sources rather than relying on their success captions. `capture_native_evidence.py` asserts native platform and exact git HEAD, checks `git status --porcelain --untracked-files=no`, hashes the test and probe, launches four explicit commands and asserts each exit code. The untracked `.scratch` probes are expected; no tracked application/test/prompt edits are used. The probe itself independently checks platform and head, imports the exact-head test by file path, and wraps the real builder to record values without trimming corrected arguments.

Own local verification (stdlib hashlib, not native execution): extracted published probe LF bytes hash to `77b6268e75bcae07668c15b315e2a3dd32811b279933bad0f72da036bbde074d`, exactly matching the transcript. Exact-head `tests/test_settings.py` converted from Linux LF to Windows CRLF hashes to `3e358fab18f219ed1999d5d82ca0d93dd119f32895fa4825fdc4d9a483a38863`, also exactly matching. Results retained in `verification.txt`. The line-ending difference explains the raw Linux hash difference; the test text is the reviewed text.

This is inspectable author-run evidence with consistent source hashes and revision checks, not independent reviewer access to the native host, tamper-proof attestation or GitHub Windows execution. That practical provenance limit is explicit. No evidence requires silently treating the earlier Linux child as Windows proof.

## Native behavior established by source plus transcript

| Contract | Inspected source and observed native result |
| --- | --- |
| Shared suite nesting | Probe `if '--shared-temp' in sys.argv: ... import run_tmp` executes before test import. Output reports `shared_temp: true` and actual fixture paths nested under `...Temp\\board-testrun-z7u71612\\b-5a7rb_7v`. Separate targeted pytest command imports `run_tmp` before `pytest.main`. |
| Short/long fixtures | Shared short estimate 11843 (<12000), long 15748; long path includes `long checkout ` plus 90 x characters. Prompt lengths 70683/70893; `hook_count: 6`, prompt exists, ORCHESTRATOR true for both. Standalone corrected estimate 10972/14877. |
| Windows quoting and full child argv | Exact-head `tests/test_settings.py:135-144` calls `subprocess.list2cmdline(args)` then, on win32, runs a real Python child with `*args`, `check=True`, and `self.assertEqual(json.loads(result.stdout), args)`. Probe's non-inline wrapper returns the entire unmodified `args` and invokes that exact test method directly. Native transcript says `CORRECTED SHORT/LONG PASSED including real Windows argv round-trip` after the method returns, for standalone and shared runs. Any child failure or inequality would propagate and prevent this success. Raw argv/stdout is not dumped, but equality is evidenced by execution of the hash-matched test, not a sampled-argument check. |
| UTF-16 including NUL | Both test and measurement use `len(subprocess.list2cmdline(args).encode('utf-16-le')) // 2 + 1`; the test enforces `<= 32767`. Shared values 12307/16214; standalone 11436/15343. These include terminating NUL. No supplementary-character fixture is introduced; correctness of the formula is directly inspectable. |
| Negative inline control | Wrapper replaces the full prompt-file pair with `['--append-system-prompt', content]`, preserving full generated text. Shared transcript: `INLINE SERIALIZED UTF16 WITH NUL: 83915`, then `EXPECTED INLINE REGRESSION FAILURE: '--append-system-prompt' unexpectedly found ...`. Standalone inline length 83021 and same expected failure. The harness catches AssertionError broadly, but the retained message identifies the intended forbidden-option assertion. The negative control fails before attempting an oversized Windows child: it proves regression detection, not a native CreateProcess length-error experiment. |
| Native test invocation | `python -m pytest tests/test_settings.py -q -p no:cacheprovider`: 13 passed, 1 skipped, 2 subtests passed. The explicitly shared-root eight-file relevant suite: 214 passed, 6 skipped, 132 subtests passed. Each command exit code 0. Targeted command lists are retained in the source and transcript. |

The complete child round-trip and required shared-root/negative cases now have inspectable native evidence. Numeric standalone differences from the older PR summary are consistent with a different temporary interpreter path: current measurements are 42 units larger while prompt lengths are unchanged; shared counts match the earlier summary. I do not substitute the older numbers for this fresh capture.

## Scope and remaining limitations

Earlier independent Linux real-file/real-builder trials, runtime-copy and full-prompt checks, six matcher checks and POSIX child equality remain in `../trial.py` and outputs. No runtime tests were rerun in this follow-up; only evidence/hash verification and GitHub status inspection were performed locally. New Windows counts are inspected T799 results, never my own native trials.

`gh pr checks 724 --watch` completed in the foreground: successful Linux/lint/compatibility checks, Windows and UI gate skipped. The configured Windows smoke selection still omits this test. Therefore **Windows CI execution remains unproved/skipped**, even though native author-run execution is now evidenced. No CI configuration change is requested by this review.

The fresh retained transcript does not independently establish the older broad 3831-test run or the 36-browser-test claim. Those broad claims remain **INCOMPLETE/unverified** from raw evidence; they do not block this narrowly scoped fixture verdict. T798 owns unrelated file-link/symlink failures; T803 owns browser-profile failures. No application, test implementation, prompt source or live settings were modified.

## Relay

No endpoint or credential discovery repeated. Attempted established `http://127.0.0.1:7820/api/send` with quoted review disposition to T799 and notification to ORCH. Both returned `URLError <urlopen error [Errno 111] Connection refused>`, no acknowledgement. Exact payloads/errors in `relay.txt`. No alternate route used.

ORCH: please relay to T799: "T805 independent review PASS at 8648b55e9f0f6d21e169110f0edd00c2127112dd; E1 closed by inspected hash-consistent native evidence for shared run_tmp, full child argv equality, UTF-16 plus NUL and inline rejection. No outstanding MUST FIX/SHOULD FIX; no go-ahead. Windows CI remains skipped; broad native/browser counts remain independently unverified."
