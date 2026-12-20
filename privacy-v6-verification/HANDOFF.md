# Separately derived privacy-v6 handoff

Keep `privacy-v6/` as the new passive helper package, `privacy-bootstrap-v6/` as its
trusted entry point, `privacy-v6-tests/` as behavioral evidence, and this folder as
the external verification receipt. None replaces `privacy-v5` or any frozen
historical package; all of them stay unchanged beside it.

Package manifest: `privacy-v6/manifest.privacy-v6.json`

SHA256: `2df19114686bc52486a2fee88f811bfcd28c8c5f3697ee1c4674ecb1464dbae2`

Run the separately authenticated bootstrap with this explicit trusted digest:

```powershell
python -B -I privacy-bootstrap-v6/run.py --expected-sha256 2df19114686bc52486a2fee88f811bfcd28c8c5f3697ee1c4674ecb1464dbae2
```

Version 6 corrects two findings from the independent review of version 5. Typed
path fields no longer swallow an inline annotation: a full profile component is kept
only with a path suffix, an exact known home or a compact name, otherwise the value
is rejected so distinct annotations cannot collapse to one digest. Split roots are
now joined and corrected across agent message, agent thought and user message
chunks, keyed per kind, with row count, sequence, message identity, CRLF and
idempotence preserved; metadata digests keep their historical message-only scope.

The recorded run used a disposable copy of the retained inputs with the version 5
and version 6 folders beside them. Normal and optimized runs passed: 168 frozen
files matched before and after, the real version 5 helpers reproduced
4 typed-annotation collisions and 54 missed non-message chunk splits, the corrected helpers
handled 198 chunk-kind split boundaries, 15 metadata records / 919 events validated, and
47 corrected artifacts stayed byte identical. The harness needs the retained inputs
beside it, so it cannot run from the pull request tree alone.

Code changed; prompts and native protocol sources did not. Use the new bootstrap,
not earlier entry points. Not changed and not claimed: word-glued roots, dot-segment
and other path-equivalent spellings, Git Bash/WSL/percent-encoded/UNC spellings and
`tool_call_update` content. The original task review file could not be re-hashed
because its source worktree no longer exists. Independent security review of version
6 is pending; the version 5 review and every earlier verdict remain intact. No
native launch, wire request, model prompt, sandbox trial or protocol behavior change
occurred. Symbolic-link escapes remain unverified on this account (error 1314).
