# Separately derived privacy-v6 handoff

Keep `privacy-v6/` as the new passive helper package, `privacy-bootstrap-v6/` as its
trusted entry point, `privacy-v6-tests/` as behavioral evidence, and this folder as
the external verification receipt. None replaces `privacy-v5` or any frozen
historical package; all of them stay unchanged beside it.

Package manifest: `privacy-v6/manifest.privacy-v6.json`

SHA256: `82a997bb8eb0d56006f7fb6e7744afecb7177ca061539c3f851121796de4557f`

Run the separately authenticated bootstrap with this explicit trusted digest:

```powershell
python -B -I privacy-bootstrap-v6/run.py --expected-sha256 82a997bb8eb0d56006f7fb6e7744afecb7177ca061539c3f851121796de4557f
```

Version 6 corrects findings from the independent reviews of version 5 and of its own
builds. Typed path fields no longer swallow an inline annotation (trailing periods
stay outside the marker), an exact known home reaches the byte and digest paths, split
roots are joined and corrected across agent message, agent thought and user message
chunks (fixture roots too), non-text content blocks are not malformed, an id-less
chunk run is joined only while no completed turn or other session update stands
between its chunks (a run interrupted only by a non-turn row still joins), chunk rows
are found in every nested list of a document and grouped across it, and receipt counts
are observed. Metadata digests keep their historical message-only scope and now
canonicalize a corrected split root, so it round-trips through the privacy ledger.
A directory name followed by a path separator is replaced whole and all foreign
directory names share one marker.

The recorded run used a disposable copy of the retained inputs with the version 5
and version 6 folders beside them. Normal and optimized runs passed: 168 frozen
files matched before and after, the real version 5 helpers reproduced
4 typed-annotation collisions and 54 missed non-message chunk splits, the corrected helpers
handled 198 two-way and 900 three-way chunk-kind boundaries, 3 interleaved,
87 missing-id, 18 non-text-block, 5 nested-container, 114 fixture, 3 turn-boundary
and 6 canonical-round-trip boundaries (4 nested leaks reproduced with the earlier
helpers), 10 metadata records / 656 events validated, and 47 corrected artifacts
stayed byte identical. The harness needs the retained inputs
beside it, so it cannot run from the pull request tree alone.

Code changed; prompts and native protocol sources did not. Use the new bootstrap,
not earlier entry points. Not changed and not claimed: word-glued roots, dot-segment
and other path-equivalent spellings, Git Bash/WSL/percent-encoded/UNC spellings and
`tool_call_update` content. The original task review files were authenticated by
hash (commit `8830a3c00ff0426f392936faa1cc61b412d0230c`): the supplement `review.json` is `c9e78e880d878d85d22984724d5bab0037f4f957d29b9dc2caa61ee89b7ecdd8`
and `report.md` is `005c95fa54bbdadd5adfb0014784148f01c946c6610ec02f8745cb2bc56b2890`; their contents are not copied here.
Independent security review: T1542 reviewed head `2b7d2bc2`; both must-fix findings
(id-less runs crossing a completed ACP turn, and corrected thought/user split roots
colliding with the canonical metadata ledger) are corrected here with regressions, and
its should-fix parent-directory race is documented below. The version 5 review and
every earlier verdict remain intact. No native launch, wire request, model prompt,
sandbox trial or protocol behavior change occurred. This Windows account cannot create
symbolic links (error 1314); the file and directory symlink probe in
`tests/test_privacy_v6_containment.py` runs in the Ubuntu test shards and was also
observed passing on Linux in a throwaway container without network.

Not closed: the bootstrap path containment is checked before and after an open but
does not pin intermediate directory handles, so a concurrent local writer during
verification is not fully excluded on a platform without handle-relative open; run the
bootstrap only against an immutable package directory.
