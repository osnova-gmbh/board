# Deferred conditions and structured outcomes

The existing JSON shapes for `start_when` and `/api/threads/wait` (`until`) remain valid. The existing selector is normalized before the Pydantic v2 discriminated adapter runs (including on Pydantic 2.0/2.1). Conditions use their existing selector (`thread`, `pr`, `run`, `at`, or `user_message`); state files need no migration. Legacy false-like `is` values (`null`, `false`, zero, an empty string/list/object) keep their default meaning: `done` for a thread and `merged` for a PR. Truthy invalid states remain validation errors. Existing scheduler metadata is preserved by the scheduler, while API validation ignores old clients' extra annotations.

Set `"timezone": "Europe/Berlin"` in `board-settings.json` to interpret wall times on a remote board. An empty or absent setting uses host local time. Legacy numeric ISO dates such as `{"at": 20260101}` are stringified as before and interpreted as wall dates, not epoch timestamps; invalid numeric dates remain invalid. Each time condition may override it:

```json
{"at": "2026-07-12T09:00", "tz": "Europe/Berlin"}
```

This stores `at` as `2026-07-12T07:00:00Z` and retains `tz` for display. ISO offsets (`2026-07-12T09:00+01:00`) specify an instant directly and retain their offset for display, including `tz: "Z"` for a `Z` suffix and `tz: "+00:00"` for a zero offset; explicit offsets take precedence over a named zone for interpreting the instant. Unknown zones and nonexistent spring-forward wall times are rejected. Ambiguous fall-back wall times use the first occurrence; specify an offset for the second.

A thread can report a result on one line:

```text
OUTCOME: {"kind":"build","label":"A","pr":"owner/repo#12","verdict":"pass","artifacts":["report.json"],"data":{"count":2}}
```

Or use `OUTCOME: kind=build label="branch A" verdict=pass`. Quote JSON arrays/objects as a single shell-style value in key/value syntax, e.g. `artifacts='["report.json"]'`. A bare value (`OUTCOME: A`) is a label. The latest OUTCOME line in the latest report is used; malformed output cannot satisfy a predicate. Ordinary reports without OUTCOME remain valid.

```json
{
  "start_when": [{"thread": "T05", "outcome": {
    "all_of": [{"kind": "build"}, {"any_of": [{"label": "A"}, {"label": "C"}]}, {"not": {"verdict": "fail"}}]
  }}],
  "otherwise": "discard"
}
```

Field matches are combined with AND; `data` matches the specified top-level keys, and `artifacts` matches the complete ordered list. `outcome: "A"` abbreviates `outcome: {"label":"A"}`. Rows include the outcome predicate so alternatives remain distinguishable. The ordinary thread state requirement (`is`, default `done`) must also hold. Reviews and probes that close themselves count as done, including when resolving a mismatched outcome into a block or discard. A branch with `otherwise: "discard"` is discarded when the upstream thread is accepted as done with a different or missing result. While upstream work is unfinished, both branches keep waiting. Waits on existing threads use the same predicates and report impossible results through their existing wake behavior.
