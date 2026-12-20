# Separately derived privacy-v5 handoff

Keep `privacy-v5/` as the new passive helper package, `privacy-bootstrap-v5/` as its
trusted entry point, `privacy-v5-tests/` as behavioral evidence, and this folder as
the external verification receipt. None replaces a frozen historical package.

Package manifest: `privacy-v5/manifest.privacy-v5.json`

SHA256: `dc188504f02206f61874596fc423681ea9f0957e287ff054743d105844e30da2`

Run the separately authenticated bootstrap with this explicit trusted digest:

```powershell
python -B -I privacy-bootstrap-v5/run.py --expected-sha256 dc188504f02206f61874596fc423681ea9f0957e287ff054743d105844e30da2
```

The recorded complete scan passed with zero classifications for all eleven package
files. Both normal and optimized real-file/child-process regressions passed, with
28 inherited schema cases, 104 chunk split boundaries, five pre-execution module
tamper rejections and a post-authentication mutation control. On retained-data
copies, 15 metadata records / 919 events and all historical outcomes validate;
47 corrected JSON/NDJSON files remain byte identical through the passive finalizer.
All 142 frozen files still match. Source changes and exact pre/post hash and line
pointers are in `privacy-v5/derivation.json`; the report explains compatibility.

Code changed; prompts and native protocol sources did not. Use the new bootstrap,
not the frozen historical entry points. Ambiguous free text now fails closed;
structured names and exact known homes preserve complete profile components.
No arbitrary schema header grants an exemption. Nine synthetic source lines and
one schema documentation scalar in the retained corpus have exact pinned controls.
The external harness has ten additional exact synthetic source-line controls,
recorded by file/line hashes in `synthetic-control-index.json`; they contain only
invented test values. Every other new record passes the complete text scan.

Actual hard-link and junction escapes were rejected. Symbolic links remain
unverified on this account (Windows error 1314); the required-capability test
correctly fails. The CI-ready definition has not been installed or run. Windows
has no `os.O_NOFOLLOW`; no stronger atomic guarantee is claimed.

Version 5 independent security review remains **INCOMPLETE**. The version 4 review
and every prior verdict remain intact. No native reviewer retry, alternate route,
native/model trial, push or upload occurred. Identifying originals remain private
and withheld; the earlier safe replacement index remains the transfer reference.
No integration, preservation or upload decision is reopened by this handoff.
