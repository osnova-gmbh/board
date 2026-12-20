# Separately derived privacy-v6 handoff

Keep `privacy-v6/` as the new passive helper package, `privacy-bootstrap-v6/` as its
trusted entry point, `privacy-v6-tests/` as behavioral evidence, and this folder as
the external verification receipt. None replaces `privacy-v5` or any frozen
historical package; all of them stay unchanged beside it.

Package manifest: `privacy-v6/manifest.privacy-v6.json`

SHA256: `98485ddd09988f17f46618146b26676d3d3a281f5bf53635a446a3c52ec6e11a`

Run the separately authenticated bootstrap with this explicit trusted digest:

```powershell
python -B -I privacy-bootstrap-v6/run.py --expected-sha256 98485ddd09988f17f46618146b26676d3d3a281f5bf53635a446a3c52ec6e11a
```

Version 6 corrects findings from the independent reviews of version 5 and of its own
builds. Typed path fields no longer swallow an inline annotation (trailing periods
stay outside the marker), an exact known home reaches the byte and digest paths, split
roots are joined and corrected across agent message, agent thought and user message
chunks (fixture roots too), non-text content blocks are not malformed, every id-less
chunk of one stream is joined even when other rows interrupt it (fail closed), and
receipt counts are observed. Metadata digests keep their historical message-only scope.
A directory name followed by a path separator is replaced whole and all foreign
directory names share one marker.

The recorded run used a disposable copy of the retained inputs with the version 5
and version 6 folders beside them. Normal and optimized runs passed: 168 frozen
files matched before and after, the real version 5 helpers reproduced
4 typed-annotation collisions and 54 missed non-message chunk splits, the corrected helpers
handled 198 two-way and 900 three-way chunk-kind boundaries, 3 interleaved,
87 missing-id, 18 non-text-block and 114 fixture boundaries, 10 metadata records /
656 events validated, and 47 corrected artifacts stayed byte identical. The harness needs the retained inputs
beside it, so it cannot run from the pull request tree alone.

Code changed; prompts and native protocol sources did not. Use the new bootstrap,
not earlier entry points. Not changed and not claimed: word-glued roots, dot-segment
and other path-equivalent spellings, Git Bash/WSL/percent-encoded/UNC spellings and
`tool_call_update` content. The original task review file could not be re-hashed
because its source worktree no longer exists. Independent security review of this
build is pending; the version 5 review and every earlier verdict remain intact. No
native launch, wire request, model prompt, sandbox trial or protocol behavior change
occurred. This Windows account cannot create symbolic links (error 1314); actual file
and directory symlink probes run in the Ubuntu test shards through
`tests/test_privacy_v6_containment.py`.
