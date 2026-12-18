# Handoff Markers Operator Guide

*Delivered: 2026-12-13 — full operating detail lives in the item's OG and
RB documents in the notes tree*

## What changed

Every extracted table now produces a positive completion signal: a
zero-byte `.ready` marker file, one per table, named
`<connection>.<dpl-table-id>.<timestamp>.ready`. Downstream stages use
these signals to know exactly which tables are ready — no guessing, no
re-scanning. Markers are ephemeral live-coordination signals: they exist
only while a run is active and are removed at run close. After close, the
history database and the manifests are the sources of truth — never the
marker files.

From the operator's seat, exactly ONE new obligation arrives: **every
table in every pipe markup must carry an explicit `dpl_table_id`**.
Everything else is internal machinery: no new settings, no new flags, and
no operator action on the marker files. The nightly extraction itself
requires no new operator action.

The LDAP pipe adds one OPTIONAL declaration: **`child_ids`** — multi-value
(MV) child tables (`<parent>_<attribute>`) are published artifacts of their
parent's extraction and now carry their own `.ready` markers. The mapping
`child_ids: {<child_table_name>: <dpl_table_child_id>}` is the ONE place
child marker identities are declared; absent it, child tables emit no
markers (truthful absence). Validation refuses loudly on a malformed or
incomplete declaration (see below).

## The new operator obligation: dpl_table_id

Every table entry of every pipe yaml gains a `dpl_table_id`. The rules,
enforced at startup:

- **Grammar:** lowercase-first snake_case — `^[a-z][a-z0-9_]*$`, max
  64 chars. A leading underscore is refused (the house reserves it for
  private names); digits are allowed after the first character.
- **Uniqueness:** unique across ALL registered pipes of the environment
  — one namespace, shared.
- **Refusal:** missing / malformed / duplicated → a named error naming
  the pipe, the table position, and the offending value; exit 3, before
  any extraction. A named refusal, never a guess.

### child_ids — the LDAP pipe's optional child declaration

Multi-value columns flagged `mv=child` in the schema master are extracted
into child tables named `<parent>_<attribute>`. To give those child tables
their own marker identities, declare them on the parent's table entry:

```yaml
tables:
  - name: subd_users
    dpl_table_id: subd_users
    child_ids:
      subd_users_memberof: subd_users_memberof   # <child_table_name>: <child_id>
```

Rules, all enforced at startup with a named refusal:

- values join the SAME identity namespace as `dpl_table_id` (grammar +
  uniqueness across all registered pipes);
- the key set must match the master's `mv=child`-flagged attributes for
  that table — a missing or orphan entry refuses, naming the attribute;
- absent `child_ids` = no child markers (truthful, never reconstructed).

```yaml
tables:
  - name: EMPLOYEES
    dpl_table_id: employees      # stable identity — survives renames
    schema: STG
    connection: ora_db
    query: SELECT ...
```

Naming guidance: the ID is the table's stable identity for the lifetime
of the pipeline — pick a name that means the dataset, not the physical
table. It survives renames and the staging-name ≠ warehouse-name
divergence; physical names resolve only at stage boundaries.

## Marker lifecycle (what the pipeline does)

- **During a run:** one marker per successfully extracted table appears
  under `logs/handoff/<run_id>/stg-trf/`, and the run log carries one
  line per marker:
  `[<folder>] <TABLE>: ready marker (conn=<connection> dpl_table_id=<id>) -> <path>`
- **Truthful absence:** failed, paused, skipped, and not-scheduled
  tables emit NOTHING. The absence of a marker line is not a failure
  signal — it is the record of the table's state.
- **At close:** the run's handoff folder is removed on EVERY normal exit
  path (success, partial failure, failure). Cleanup is not evidence of
  table success: it runs whatever the exit code.
- **Crash debris:** a killed process performs no cleanup at all —
  tolerated until the deferred maintenance sweep (see Known Issues).
- **History:** the staging leg's table-level history rows are stamped
  `stage='stg'` (closed vocabulary `{stg, trf, dwh}`). Warehouse-stage
  rows arrive with the later module. The migration is additive and
  self-healing on open — no operator action. The history DB upgrades to
  v2.5 automatically on first open after delivery (one log line:
  `history v2.5: table_runs gained column stage`).

## Day-to-day signals

- **Exit code contract unchanged:** 0 success / 1 extraction failures /
  2 history failure / 3 config refusal.
- **During a run:** `logs/handoff/<run_id>/stg-trf/` appears with one
  zero-byte marker per extracted table.
- **After a healthy night:** the run's handoff folder is gone; the run
  log's marker lines equal the extracted-table set.
- **History:** `PRAGMA table_info(table_runs)` includes `stage`; the
  staging leg's rows read `'stg'`.

## Troubleshooting

### Symptom: exit 3 at startup — `DPL TABLE ID validation failed`
- **Likely cause:** a table entry lacks `dpl_table_id`, or it violates
  the grammar (uppercase, leading underscore or digit, over 64 chars,
  or a trailing newline smuggled in by a YAML block scalar), or an ID is
  declared twice across pipes.
- **Fix:** the named error tells you the pipe, the table position, and
  the offending value. Edit the pipe yaml; rerun.

### Symptom: markers appear during the run and disappear afterwards
- **Cause:** none — that is the design. Markers are live-coordination
  signals; after close, the history DB + manifests are the sources of
  truth.

### Symptom: handoff folders from old runs accumulate
- **Likely cause:** killed processes perform no cleanup (crash debris —
  tolerated until the deferred maintenance sweep; orphaned folders are
  its signal).
- **Fix:** confirm no run is active, then the orphaned folders may be
  deleted — they carry no truth after close. Never delete the folder of
  an ACTIVE run.

### Symptom: traceback at the end of a run; the intended exit code is lost
- **Likely cause:** the wrapper.yaml run_id prefix contains a path
  separator — the run identity must be a single path segment.
- **Fix:** prefix alphanumeric/underscore only.

## Known Issues

- The warehouse-stage **consumer** of the markers is not built yet: the
  signals are emitted correctly and await their consumer. Nothing
  breaks; nothing consumes them yet.
- **Crash debris** (killed processes) is tolerated until the deferred
  maintenance sweep; it never fabricates truth (the history DB +
  manifests remain the sources of truth).
- The **run_id prefix is unvalidated operator config**: a prefix bearing
  `/` is invalid (see Troubleshooting). Keep it a single path segment.

## Escalation

Stop and call the owner, via the normal channel, when: startup refusals
persist after markup corrections; handoff debris grows while runs
complete cleanly; history migration errors repeat; exit-2 repairs are
needed repeatedly. Gather first: run log excerpt for the failing window
(`logs/runs/<run_id>/`), timestamps, the exact named-refusal message
text, affected pipe/table, last known-good nightly date. **Never include
secret values** in the escalation bundle.