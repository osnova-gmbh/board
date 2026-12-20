# Passive privacy helper correction, version 6

This is a new derived package. Keep it together with its authenticated manifest;
keep `privacy-v5` and every earlier package and receipt unchanged. These are **code
changes only**. No prompts, prompt templates, installed native executables,
launch/request sources, wire records, historical verdicts or source ledgers were
changed or executed.

Version 6 corrects findings from the independent review of version 5 and of its own
first build, and keeps everything else unchanged in behavior. The first two:

1. **Typed path annotations.** A typed path field (`path`, `cwd`, `home`,
   `codexHome`, `fixture_root`, `argv`) used to replace the whole profile
   component, so two values that differed only by an inline annotation became one
   identical marker with one identical protected digest. A typed value now keeps
   its full component only when a path suffix follows, it is the exact known home,
   or it is a compact name. Anything else raises
   `Ambiguous typed path annotation; keep annotations in a separate field`.
2. **Split roots in every content-chunk stream.** Joined-root detection and
   correction covered only `agent_message_chunk`. It now covers
   `agent_message_chunk`, `agent_thought_chunk` and `user_message_chunk`. Groups are
   keyed by chunk kind, session and message so different streams are never joined.
   Row count, sequence, message identity and CRLF endings are preserved and a second
   pass changes nothing. Metadata digests keep their historical scope (agent message
   text only), so existing protected digests are unchanged.

Follow-up corrections made after the independent review of this package:

3. Trailing periods stay outside the typed marker, so `name.` and `name` remain
   distinguishable (Windows profile names cannot end with a period).
4. An exact known home now reaches byte redaction, chunk correction, metadata
   digests and canonical metadata through an optional `known_home` argument. The
   default keeps the fail-closed behavior.
5. Non-text content blocks (image, audio, resource link, resource) are no longer
   reported as malformed. They carry no text to join; their other strings are still
   scanned row by row. Only a text block must carry a string.
6. Every chunk without a message id is joined with the other id-less chunks of the
   same kind and session, even when other rows interrupt them, so a root or credential
   split around another row is still detected and corrected. A missing id is never
   confused with the literal id `None`. Unrelated id-less messages may join, which
   fails closed.
7. Receipt counts for negative controls, metadata records and events are computed
   from observed data, not written by hand.
8. Fixture-root correction: joined fixture-prefix matches are now also corrected
   inside thought and user chunk text. Version 5 did this only for agent message
   chunks. The 47 retained corrected artifacts remain byte identical.

9. Chunk rows are found in every list of a document, however deeply nested (a list
   inside a dictionary, a list inside a list, sibling keys), and grouped across the
   whole document by kind, session and message id. Version 5 and the first version 6
   build joined only a top-level list, so a root split across chunks in a nested list
   was neither flagged nor corrected. Different sessions in different containers are
   still never joined.

10. An id-less chunk run no longer crosses a completed ACP turn. `session/prompt`,
    `session/cancel`, `session/new`, `session/fork` and every non-joinable session
    update end the run, so two unrelated id-less chunks such as `R:/Use` and a later
    `rs/ordinary-annotation` are never concatenated into a false root. A run
    interrupted only by a non-turn row still joins, so a genuine split around another
    row is still corrected; id-bearing chunks keep their own message identity.
11. `metadata_digest` canonicalizes joined roots and fixtures the same way
    `normalize_message_chunks` rewrites them, so a corrected split root in an agent
    message, agent thought or user message chunk round-trips through
    `canonicalize_user_root_metadata` instead of colliding with the privacy ledger. The
    historical message-only scope is unchanged: agent message text still becomes
    `<AGENT_MESSAGE_TEXT>`, and the digest of already-corrected artifacts is byte-stable.

Symbolic links: actual file and directory symlink escape probes are exercised by
`tests/test_privacy_v6_containment.py` in the Ubuntu test shards. The same test was
also run once on Linux in a throwaway container without network and passed. This
Windows account cannot create links (error 1314), so there that test skips with that
reason.

Documented limits, not claimed as closed: a typed value whose profile component is
followed by a path separator is a directory name, not an annotation. It is replaced
whole, never leaks, and all foreign directory names share one marker by design.
A compact annotation such as `name.alpha` is indistinguishable from a profile name.
Also not covered: roots glued to a word character, dot-segment and other
path-equivalent spellings, Git Bash/WSL/percent-encoded/UNC spellings, and
`tool_call_update` content, which is not a chunk stream.

Documented, not closed: the bootstrap's path containment is checked before and after an
open but does not pin intermediate directory handles, so a concurrent local writer with
write access to the package directory during verification is not fully excluded on a
platform without handle-relative open. Run the bootstrap only against an immutable
package directory (`privacy-bootstrap-v6/run.py:80`, `privacy-v6/manifest_checks.py:53-85`).

The entry point is `../privacy-bootstrap-v6/run.py`, a separately retained trusted
bootstrap authenticated by the digest in `../privacy-v6-verification/HANDOFF.md`.
It authenticates every payload before executing retained immutable module bytes;
peer imports use only that registry, and direct imports fail with
`Use the authenticated privacy-bootstrap-v6 loader`. The helpers keep no launch,
network, prompt, environment, process or capture entry point.

`frozen-inputs.json` pins the earlier 142 files and every file of the four version 5
folders by size and SHA-256. `derivation.json` records exact source hashes and
changed line spans for each corrected file. The historical manifest beginning
`b8031fcc` remains the preservation baseline.

The original independent review files named in the task were authenticated by
hash against a retained evidence branch (commit `8830a3c00ff0426f392936faa1cc61b412d0230c`): the supplement
`review.json` is `c9e78e880d878d85d22984724d5bab0037f4f957d29b9dc2caa61ee89b7ecdd8` and `report.md` is `005c95fa54bbdadd5adfb0014784148f01c946c6610ec02f8745cb2bc56b2890`,
matching the values the task recorded. Their contents are not copied here, and no
claim in this package depends on them. The version 5 review of this work is recorded
in `derivation.json`; an independent review of this build is pending and is not
claimed here.

`../privacy-v6-tests/verify_v6.py` is the retained passive harness. It needs the
retained historical inputs beside the package, so run it on a disposable copy of
them. It reproduces the frozen version 5 failures with the real version 5 helpers,
then checks the corrected helpers over every split boundary, three chunk kinds,
distinct annotations, negative controls and byte preservation, plus all version 5
checks, in normal and optimized Python.
