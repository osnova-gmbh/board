# Separately derived privacy-v6 handoff

Keep `privacy-v6/` as the new passive helper package, `privacy-bootstrap-v6/` as its
trusted entry point, `privacy-v6-tests/` as behavioral evidence, and this folder as
the external verification receipt. None replaces `privacy-v5` or any frozen
historical package; all of them stay unchanged beside it.

Package manifest: `privacy-v6/manifest.privacy-v6.json`

SHA256: `629755063fc6be8680d19a210d5eedd1c2115971e44deb9da7001b5dd6dec737`

Run the separately authenticated bootstrap with this explicit trusted digest:

```powershell
python -B -I privacy-bootstrap-v6/run.py --expected-sha256 629755063fc6be8680d19a210d5eedd1c2115971e44deb9da7001b5dd6dec737
```

Version 6 corrects findings from the independent reviews of version 5 and of its own
builds. Typed path fields no longer swallow an inline annotation (trailing periods
stay outside the marker), an exact known home reaches the byte and digest paths, split
roots are joined and corrected across agent message, agent thought and user message
chunks (fixture roots too), non-text content blocks are not malformed, every id-less
chunk of one stream is joined even when other rows interrupt it (fail closed), chunk
rows are found in every nested list of a document and grouped across it, and receipt
counts are observed. Metadata digests keep their historical message-only scope.
A directory name followed by a path separator is replaced whole and all foreign
directory names share one marker.

The recorded run used a disposable copy of the retained inputs with the version 5
and version 6 folders beside them. Normal and optimized runs passed: 168 frozen
files matched before and after, the real version 5 helpers reproduced
4 typed-annotation collisions and 54 missed non-message chunk splits, the corrected helpers
handled 198 two-way and 900 three-way chunk-kind boundaries, 3 interleaved,
87 missing-id, 18 non-text-block, 5 nested-container and 114 fixture boundaries (4 nested leaks reproduced
with the earlier helpers), 10 metadata records /
656 events validated, and 47 corrected artifacts stayed byte identical. The harness needs the retained inputs
beside it, so it cannot run from the pull request tree alone.

Code changed; prompts and native protocol sources did not. Use the new bootstrap,
not earlier entry points. Not changed and not claimed: word-glued roots, dot-segment
and other path-equivalent spellings, Git Bash/WSL/percent-encoded/UNC spellings and
`tool_call_update` content. The original task review files were authenticated by
hash (commit `8830a3c00ff0426f392936faa1cc61b412d0230c`): the supplement `review.json` is `c9e78e880d878d85d22984724d5bab0037f4f957d29b9dc2caa61ee89b7ecdd8`
and `report.md` is `005c95fa54bbdadd5adfb0014784148f01c946c6610ec02f8745cb2bc56b2890`; their contents are not copied here.
Independent security review of this build is pending; the version 5 review and every
earlier verdict remain intact. No native launch, wire request, model prompt, sandbox
trial or protocol behavior change occurred. This Windows account cannot create
symbolic links (error 1314); the file and directory symlink probe in
`tests/test_privacy_v6_containment.py` runs in the Ubuntu test shards and was also
observed passing on Linux in a throwaway container without network.
