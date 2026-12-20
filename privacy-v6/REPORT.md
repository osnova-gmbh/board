# Passive privacy helper correction, version 6

This is a new derived package. Keep it together with its authenticated manifest;
keep `privacy-v5` and every earlier package and receipt unchanged. These are **code
changes only**. No prompts, prompt templates, installed native executables,
launch/request sources, wire records, historical verdicts or source ledgers were
changed or executed.

Version 6 corrects two findings from the independent review of version 5 and
keeps everything else byte-identical in behavior:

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

Not changed, and not claimed: roots glued to a word character, dot-segment and
other path-equivalent spellings, Git Bash/WSL/percent-encoded/UNC spellings, and
`tool_call_update` content, which is not a chunk stream. These remain documented
limitations for a later explicit decision.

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

The original independent review file named in the task could not be re-hashed
because its source worktree no longer exists. No claim rests on it. The version 5
review of this work is recorded in `derivation.json`; an independent review of
version 6 is pending and is not claimed here.

`../privacy-v6-tests/verify_v6.py` is the retained passive harness. It needs the
retained historical inputs beside the package, so run it on a disposable copy of
them. It reproduces the frozen version 5 failures with the real version 5 helpers,
then checks the corrected helpers over every split boundary, three chunk kinds,
distinct annotations, negative controls and byte preservation, plus all version 5
checks, in normal and optimized Python.
