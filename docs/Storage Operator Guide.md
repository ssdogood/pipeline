# Storage Layer Operator Guide

*Delivered: 2026-12-08 (T-003 — full operating detail lives in
`Tracker/items/T-003/OG.md` and `RB.md` in the notes tree)*

## What the storage layer changed

All parquet reading and writing for the pipeline now flows through one
service, `dpl.storage`. For the nightly staging run this is internal
mechanics — the same folders, the same settings knobs, the same
manifests — but the write choreography underneath got stricter:

- **Verified-data-or-nothing.** Every table is written to a private
  scratch folder, read back and verified in a fresh session (row
  counts + a column hash, with the day key), and only then moved into
  landing. A failed write purges its parts and leaves landing clean.
  A crashed process leaves the destination untouched or fully valid —
  a half-written dataset never exists on disk.
- **Multi-part datasets stay deterministic.** Parts are split by a
  measured bytes-per-row estimate against `writer.max_file_mb`
  (default 512 MB, parts target ~90%), and part contents are fully
  reproducible for identical input thanks to a hidden arrival-order
  tiebreak the writer stages and never publishes.
- **Memory is capped everywhere — by a budget, not a knob.** Since
  T-008 the aggregate DuckDB memory bound is policy-driven:
  `duckdb.budget_percent` (default 40, ceiling 60) of machine RAM is
  divided by `duckdb.max_sessions` (default 8) to derive every session's
  limit; `duckdb.spill_per_session` (default 8GB) caps each session's
  spill. The retired `duckdb.memory_limit` key is refused loudly if
  present. Previously the verification engine defaulted to 80% of system
  RAM — that class of surprise is gone: the aggregate is bounded by
  construction.
- **Named refusals, no mysteries.** Missing key, unwritable
  destination, malformed spec, verification failure — each surfaces
  as a named refusal with an actionable message. Nothing is
  swallowed, nothing silently downgraded.

## The new operator capability: gated export

`dpl.storage.export_dataset(...)` produces a **password-protected
parquet export** of a landing dataset:

- **Default-deny gate.** Exports are refused unless
  `storage.export_enabled: true` AND
  `storage.export_notify_recipients: [...]` are set in settings.yaml.
  There is deliberately no suppression key.
- **One-time key on the console.** After a successful publish and
  verification, the writer prints the export password **exactly
  once** — after that it exists nowhere: not in logs, not in the
  audit email, not in the database. Note it down immediately and
  relay it to the analyst by a trusted channel. A lost key means
  redoing the export; the old file stays unopenable forever.
- **Audited three ways, decoupled from mail health.** Every export
  writes a pending-first row into the history DB `exports` table
  (source, destination, rows, bytes, SHA-256 fingerprint of the
  published parts, mail outcome), attempts exactly one audit email
  to the configured recipients, and logs start/finish lines. If
  SMTP is down the export still succeeds — the email parks and
  drains later, updating the row.

Quick driver (full version + failure scenarios in the Runbook):

```python
from dpl.storage import export_dataset, resolve_export_gate

gate = resolve_export_gate()  # reads settings.yaml of the env
stats = export_dataset(
    "<TABLE>",
    connection="<CONN>",
    landing_root="data/staging",
    dest_dir="<EXPORT_FOLDER>",
    scratch_root="data/scratch",
    gate=gate,
)
```

## Reading staging data

Consumers read through `dpl.storage.ParquetReader`: convenience mode
(`location` + day key → full frame, multi-part reassembly in part
order) or query mode (a single guarded `SELECT`/`WITH` over published
locations — write verbs, multi-statements and unknown key labels are
refused by name before anything runs). Encrypted datasets refuse to
read without their key; plaintext refuses with one — never a silent
fallback in either direction.

## Day-to-day signals

| Signal | Healthy value |
| --- | --- |
| Per-table log line | `... published: N rows read, M rows written, P part(s), <K> MB, verified` |
| `data/scratch/sw_*` folders | swept after every good night (crash leftovers older than a day are safe to delete) |
| `exports` table (history DB) | `mail_outcome` = sent / transient parked; `pending` older than a day = investigate SMTP |
| Nightly memory | steady under the T-008 budget (per-session limit logged at run start) |
