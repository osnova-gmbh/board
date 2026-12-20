# Passive privacy helper correction, version 5

This is a new derived package. Keep it together with its authenticated manifest;
keep every earlier package and receipt unchanged. These are **code changes only**.
No prompts, prompt templates, installed native executables, launch/request sources,
wire records, historical verdicts or source ledgers were changed or executed.

The entry point is `../privacy-bootstrap-v5/run.py`, a separately retained trusted
bootstrap. Use its recorded hash and the package manifest digest in the external
verification receipt. The bootstrap first authenticates **every** payload, then
executes retained immutable module bytes through `SnapshotLoader.get_code()`:
`return compile(self.source, self.filename, "exec")`. Peer imports use only this
authenticated registry. A changed module, changed index, incomplete inventory,
link, unsafe name or archive-selector argument cannot select executable helpers.
Direct imports of dependent helpers fail with
`Use the authenticated privacy-bootstrap-v5 loader`. Neither bootstrap nor helper
silently selects the old `evidence/`, `privacy-active/` or older versions.

`finalize_evidence.py` now retains only passive functions. It has no executable
`main()` or `refresh_manifest()`. `protocol_trial.py` retains only constants and
privacy functions: no native launch, wire, prompt, environment, process or capture
entry points. The originals remain authenticated historical artifacts. The pure
manifest checker is also authenticated before execution.

Both dictionary walkers reject secret-shaped, fixture-prefixed and root-bearing
keys with `Private JSON key cannot be retained or renamed`. Sensitive **field
values** retain their existing redaction semantics. Keys are never renamed, so
the change cannot collapse distinct keys. Lists preserve structured path context;
the normalizer calls the scalar cleaner once per scalar, not once per ancestor.

`privacy_paths.py` checks complete profile components. A known-home prefix cannot
match a longer foreign component. Case, separators, internal apostrophes, device
prefixes and structured names containing spaces/punctuation remain supported.
Free text containing ordinary spaced names still works when an explicit path
suffix disambiguates it. Exact known homes are supported in free text. Otherwise
ambiguous punctuation/spaced terminal names raise
`Ambiguous free-text profile; use a structured path or exact known home`.
This deliberate fail-closed compatibility change preserves annotations instead
of erasing them or retaining a private suffix. Typed path values must contain a
path, not an inline annotation. Annotation text following a path suffix and every
unrelated serialized byte are retained. Distinct annotations retain distinct
protected metadata digests.

Schema mode is an explicit caller policy. The complete package validator enables
it only for six exact retained file hashes at their pinned relative names:
`return SCHEMA_FILES.get(name.casefold()) == hashlib.sha256(data).hexdigest()`.
An arbitrary `$schema` header supplies no authority. Sensitive-property context
propagates through schema maps, array combinators, conditional/negation, item and
other schema-valued keywords; opaque default/const/examples/enum values are
rejected. Unresolved sensitive references fail closed. The only retained schema
documentation exception is an exact file hash, JSON pointer and scalar hash.

Every file is scanned, including non-JSON text. `.ndjson` and `.jsonl` are parsed
into records; duplicate JSON keys are rejected. There is no text-scan opt-out.
`text-controls.json` pins nine exact synthetic source lines in four frozen test
files by full file hash, line pointer and full line hash. These lines were read
and checked as synthetic controls; no whole-file exemption is used. A mutation
disables the classifications. Artifacts themselves are never rewritten to make
the scanner pass. Six schema files are descriptor policies, not secret-value
exemptions; all their content is still scanned, with the single scalar exception
described above. The package's own full scan needs zero classifications.

`../privacy-v5-tests/verify_v5.py` is the separately retained test harness. It
reproduces old pre-authentication code execution on disposable copies, two unsafe
key cases, seven generic suffix leaks, eight known-home prefix leaks and a lost
sensitive schema context. Both normal and optimized Python exercise real helper
calls, child Python CLIs, disposable files, all split boundaries of four synthetic
strings, nested keys/containers, schema combinators and hash/path negative controls.
On a retained-data **copy**, historical outcome checks still pass, all 15 metadata
records / 919 events validate, and 47 corrected JSON/NDJSON artifacts remain byte
identical under the passive finalizer. No fresh native protocol result is claimed.

Actual hard-link and Windows junction escape controls are rejected and their
outside canary remains unchanged. This host cannot create file/directory symbolic
links (Windows error 1314), and WSL distribution enumeration returned access denied.
No privileges or PC settings were changed. Windows lacks `os.O_NOFOLLOW`: its
fallback checks reparse metadata, descriptor identity and post-read identity, but
does not claim that kernel flag's atomic guarantee. The separately retained
`symlink-ci.yml` is a CI-ready definition, **not an installed workflow or a run**.
Its test requires both actual symlink types, in normal and optimized Python, on
POSIX and pre-authorized Windows hosts; unsupported capability fails the job.
Actual symbolic-link verification remains unproven here.

The retained T835 review of version 4 is not upgraded by these author tests.
Independent security review of version 5 remains **INCOMPLETE**: readable effective
reviewer instructions bound to the supported native invocation remain unavailable.
No refused reviewer launch was retried and no provider/CLI route was substituted.

`frozen-inputs.json` preserves 142 pre-change file hashes/sizes, including all old
packages, both identifying original review records, their safe replacement records,
native launch/request sources and prompt files. Identifying originals remain private
and withheld from transfer, never copied into this package or new reports. The safe
replacement paths and provenance remain in the earlier sanitized-record index.
`derivation.json` records exact source hash anchors and changed line spans without
recording identifying values. The historical manifest beginning `b8031fcc` remains
the preservation baseline; the v2, runtime, safe-record, v3 and v4 anchors are unchanged.

Read-only comparison with the preservation checkout's `SECURITY_REVIEW_FIXES.md`
lines 58-75 confirms it deliberately retains frozen source findings and owns its
separate preservation helpers. This package neither overwrites that checkout nor
reopens its upload/integration decisions. Version 5 is a separately indexed source
correction for a later explicit handoff, not a silent historical replacement.
