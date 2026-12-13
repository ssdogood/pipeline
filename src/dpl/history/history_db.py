# dpl/history/history_db.py
"""
SQLite history database - the ONLY database-touching module (ARCH-D1).

Doctrine (approved 2026-11-10): the string 'sqlite3' may appear in exactly
ONE source file in the entire pipeline - this one. Every other consumer
obtains connections, DDL, and error types from here, and never imports
sqlite3 itself. Callers elsewhere get exception types via the exported
aliases:

    from dpl.history.history_db import DbError, IntegrityError

Ownership split:
  - THIS module: connections (WAL + busy_timeout), DDL constants, the
    email_sends write gate, the db-path rules, and the v2 legacy
    migration (PT-001, approved 2026-11-17).
  - wrapper/update_history.py: manifest-ingestion SQL and its CLI -
    but its connections come from open_db() here.

Table creation is NOT done on first open. Schema lifecycle is explicit:
run the install-time script once per machine/deploy:

    python -m dpl.ops.one_time.init_history_db [--db PATH]

which applies the idempotent DDL, performs the one-time legacy rename
(pre-v2 test databases: runs -> runs_legacy, table_runs ->
table_runs_legacy, old rows left untouched), and switches the database
to WAL journal mode. Attempting to write to an uninitialized database
fails loudly with that instruction.

Schema v2.1 (PT-014 Commit 2, 2026-11-19):
  - table_runs  : + pause_start, pause_end, pause_reason, days_elapsed
                  (all nullable; NULL for every non-paused row and for
                  re-ingested pre-PT-014 manifests - files stay the
                  record of record either way).
  - folder_runs : + tables_paused (mirrors the envelope count).
  - v2.2 (PT-032/015): folder_runs + tables_not_scheduled, as_of,
    anchor_date; table_runs + table_type, coverage_kind/from/to.
  - v2.2 (B7): folder_runs + missed_days (JSON miss report).
  - v2.3 (PT-048): table_runs + encryption_key, verification_passed
    (stg parquet encryption; envelope root key denormalized per row,
    NULL for re-ingested pre-PT-048 manifests).
  Applied by init_db() as additive ALTER TABLE, in place and lossless -
  unlike the v1 rename, old rows simply keep their NULLs.

Schema v2 (PT-001):
  - runs          : UNCHANGED shape - the wrapper's run-level row
                    (running stub at start, final status/exit_code).
  - folder_runs   : NEW - one row per (run_id, folder), i.e. exactly
                    one manifest file. Summary counts mirror the
                    envelope's top-level tables_* counts; status
                    mirrors the envelope, so a paused folder
                    (PT-014 stub manifest) records 'paused'.
  - table_runs    : + attempts INTEGER (nullable - pre-0.3.0
                    manifests have none). status is free text, so a
                    table-level 'paused' (PT-014) needs no change here.
  - email_sends   : unchanged.

Concurrency: designed assuming concurrent writers (decision log OQ-2).
open_db() sets WAL journal mode and a busy_timeout on EVERY connection,
so interleaved writers queue briefly instead of failing.

Canonical time (FR-20): created_at must be ISO-8601 UTC with 'Z',
enforced at this module's write gate via dpl.common.timefmt.require_utc_z.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from dpl.common.timefmt import now_utc_z, require_utc_z
from dpl.env.loader import load_settings
from dpl.logging import get_run_logger

__func_msg__ = {
    "name": "history db",
    "invocation": "",
    "category": "operations",
    "purpose": (
        "SQLite run-history database (the only DB-touching module):\n"
        "   1. per-run envelopes and per-table rows,\n"
        "   2. pause fields and tables_paused mirror,\n"
        "   3. consumers get connections, DDL and error types from here -\n"
        "      sqlite3 appears in no other source file (ARCH-D1 doctrine)"
    ),
}

log = get_run_logger("dpl.history")

# ---------------------------------------------------------------------------
# Public error aliases - so no other file ever needs 'import sqlite3'
# ---------------------------------------------------------------------------

#: base class of all sqlite failures (use in except clauses)
DbError = sqlite3.Error
#: uniqueness/constraint violations (e.g. duplicate send_id)
IntegrityError = sqlite3.IntegrityError
#: open_db's return type - so callers can annotate without importing sqlite3
HistoryConnection = sqlite3.Connection

_BUSY_TIMEOUT_MS = 5000

# Environment overrides for path resolution (documented in module header
# and the user manual): explicit db path beats env var beats settings.
ENV_DB = "DPL_HISTORY_DB"
ENV_SETTINGS = "DPL_SETTINGS"
# PT-040 4b: legacy hardcoded default RETIRED - the settings path is
# the ACTIVE ENV FOLDER's when nothing overrides it.
DEFAULT_SETTINGS_FILE = None

# ---------------------------------------------------------------------------
# DDL v2 - the single source of truth for the schema.
# Idempotent: CREATE IF NOT EXISTS, safe on fresh and deployed DBs alike.
# The one-time LEGACY RENAME happens in init_db(), NOT here.
# ---------------------------------------------------------------------------

DDL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    profile     TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,                -- max across the run's folder manifests
    status      TEXT NOT NULL,       -- success | partial_failure | failed | running
    exit_code   INTEGER              -- wrapper-level
);
CREATE TABLE IF NOT EXISTS folder_runs (
    run_id           TEXT NOT NULL REFERENCES runs(run_id),
    folder           TEXT NOT NULL,
    load_date        TEXT,
    status           TEXT NOT NULL,   -- mirrors envelope status (incl. 'paused' from PT-014 stubs)
    tables_total     INTEGER,         -- mirrors envelope top-level counts; exact COUNT fallback
    tables_extracted INTEGER,
    tables_skipped   INTEGER,
    tables_failed    INTEGER,
    tables_paused    INTEGER,        -- v2.1 (PT-014): mirrors envelope count
    tables_not_scheduled INTEGER,    -- v2.2 (PT-032): schedule-skip mirror
    as_of            TEXT,           -- v2.2 (PT-015): declared lag (T-0|T-1|T-2)
    anchor_date      TEXT,           -- v2.2 (PT-015): computed anchor (run-N)
    missed_days      TEXT,           -- v2.2 (PT-032 B7): JSON miss report
    exit_code        INTEGER,        -- from envelope wrapper.exit_code (pre-0.3.0: NULL)
    finished_at      TEXT,
    PRIMARY KEY (run_id, folder)
);
CREATE TABLE IF NOT EXISTS table_runs (
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    folder       TEXT NOT NULL,
    table_name   TEXT NOT NULL,
    connection   TEXT,
    schema       TEXT,
    status       TEXT NOT NULL,
    rows_read    INTEGER,
    rows_written INTEGER,
    duration_sec REAL,
    output_path  TEXT,
    error        TEXT,
    attempts     INTEGER,
    pause_start  TEXT,               -- v2.1 (PT-014): manifest pause fields
    pause_end    TEXT,               -- (NULL when the table was not paused)
    pause_reason TEXT,
    days_elapsed INTEGER,
    table_type   TEXT,               -- v2.2 (PT-015): master | transaction
    coverage_kind TEXT,              -- v2.2 (PT-015): snapshot-as-of | window
    coverage_from TEXT,              -- v2.2 (PT-015): NULL for snapshots
    coverage_to   TEXT,              -- v2.2 (PT-015): the anchor for this row
    encryption_key   TEXT,           -- v2.3 (PT-048): envelope root key, denorm per row
    verification_passed INTEGER,     -- v2.3 (PT-048): 0/1 outcome; NULL when nothing published
    stage            TEXT NOT NULL DEFAULT 'stg',  -- v2.5 (T-006 B-005): stg | trf | dwh closed vocabulary (T-001 adds the trf/dwh writers)
PRIMARY KEY (run_id, folder, table_name)
);
CREATE TABLE IF NOT EXISTS email_sends (
    send_id         TEXT PRIMARY KEY,
    caller          TEXT NOT NULL,
    created_at      TEXT NOT NULL,  -- ISO-8601 UTC with Z (enforced at gate)
    mode            TEXT NOT NULL,  -- live | dry
    outcome         TEXT NOT NULL,  -- pending | sent | parked | drained | failed | failed_permanent | dry_run | skipped_disabled
    error_class     TEXT NOT NULL,  -- none | transient_exhausted | ...
    attempts_used   INTEGER NOT NULL,
    recipient_count INTEGER NOT NULL,
    subject         TEXT,
    error_summary   TEXT,           -- masked; NULL when outcome != failed
    run_id          TEXT,
    finished_at     TEXT            -- NULL until terminal; ISO-8601 UTC with Z
);
CREATE TABLE IF NOT EXISTS email_attempts (
    attempt_id    TEXT PRIMARY KEY,  -- uuid hex; one row per SMTP attempt
    send_id       TEXT NOT NULL,     -- owning send (email_sends.send_id)
    attempted_at  TEXT NOT NULL,     -- ISO-8601 UTC with Z (enforced at gate)
    stage        TEXT NOT NULL,     -- send | drain
    error_class   TEXT NOT NULL,     -- none on success
    error_summary TEXT              -- masked; NULL on success
);
CREATE TABLE IF NOT EXISTS exports (
    export_id    TEXT PRIMARY KEY,   -- uuid hex; one row per export
    created_at   TEXT NOT NULL,      -- ISO-8601 UTC with Z (exact timestamp)
    run_id       TEXT,               -- pipeline run context ('-' when none)
    host         TEXT,               -- machine that ran the export
    actor        TEXT,               -- OS user who ran it
    source       TEXT,               -- dataset name (layer.connection.table)
    destination  TEXT NOT NULL,      -- export destination dir
    format       TEXT NOT NULL,      -- parquet (registry key; future: more)
    rows         INTEGER NOT NULL,  -- rows exported
    columns      INTEGER NOT NULL,  -- columns exported
    file_count   INTEGER NOT NULL,  -- parts published
    total_bytes  INTEGER NOT NULL,  -- summed part sizes
    payload_sha256 TEXT NOT NULL,  -- tamper-evidence fingerprint
    mail_outcome TEXT NOT NULL,     -- pending -> sent | parked | failed
    mail_send_id TEXT,              -- email_sends.send_id link (set at update)
    drained_at   TEXT               -- ISO-8601 UTC with Z; NULL until drained
);
"""

#: exact key set accepted by record_export / update_export_status
EXPORT_ROW_KEYS: tuple[str, ...] = (
    "export_id",
    "created_at",
    "run_id",
    "host",
    "actor",
    "source",
    "destination",
    "format",
    "rows",
    "columns",
    "file_count",
    "total_bytes",
    "payload_sha256",
    "mail_outcome",
    "mail_send_id",
    "drained_at",
)

#: exact key set accepted by record_email_send - no extras, no omissions
EMAIL_SEND_ROW_KEYS: tuple[str, ...] = (
    "send_id",
    "caller",
    "created_at",
    "mode",
    "outcome",
    "error_class",
    "attempts_used",
    "recipient_count",
    "subject",
    "error_summary",
    "run_id",
    "finished_at",
)

#: exact key set accepted by record_email_attempt - no extras, no omissions
ATTEMPT_ROW_KEYS: tuple[str, ...] = (
    "attempt_id",
    "send_id",
    "attempted_at",
    "stage",
    "error_class",
    "error_summary",
)

_LEGACY_TABLES = ("runs", "table_runs")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names of a table via PRAGMA (migration checks)."""
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


# ---------------------------------------------------------------------------
# Connections (the ONLY sqlite3.connect calls in the pipeline)
# ---------------------------------------------------------------------------


def _auto_upgrade_additive(conn: sqlite3.Connection) -> None:
    """PT-048 Fix 3 (2026-11-29): self-healing additive upgrades.

    open_db() never creates schema (fresh-DB doctrine unchanged), but an
    EXISTING database opened by any caller must never be silently older
    than the code writing to it - the office v2.2 DB failed its first
    PT-048 ingest exactly that way ('no column named encryption_key').
    Cheap marker check, then the individually-idempotent additive
    migrations run in order and commit. v1 rename stays an init_db-only
    ceremony (deliberate, needs re-ingest). No-op cost on current DBs:
    one PRAGMA table_info per open.
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "table_runs" not in tables:
        return  # fresh DB: schema stays init_db's job
    if "verification_passed" in _table_columns(conn, "table_runs"):
        pass  # v2.3 shape present - fall through to the v2.4 check below
    else:
        _migrate_v2_1(conn)
        _migrate_v2_2(conn)
        _migrate_v2_3(conn)
    _migrate_v2_4(conn)  # v2.4 (B-010): exports audit table, additive
    _migrate_v2_5(conn)  # v2.5 (T-006 B-005): table_runs.stage column, additive
    conn.commit()


def open_db(db_path: Path) -> sqlite3.Connection:
    """Open the history DB with safe-concurrency pragmas. Caller closes.

    Sets WAL journal mode (readers never block the writer; deploy-persistent
    once set) and busy_timeout on every connection (interleaved writers
    queue briefly instead of raising 'database is locked').

    Does NOT create tables on a fresh database - schema is applied only by
    dpl.ops.one_time.init_history_db, and a write against a missing table fails
    with an instructive error. An EXISTING database, however, is
    self-healing: additive upgrades (v2.1/v2.2/v2.3) run automatically
    when its shape is older than the code (PT-048 Fix 3) - lossless,
    in place, rows keep their NULLs.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=_BUSY_TIMEOUT_MS / 1000.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    _auto_upgrade_additive(conn)
    return conn


def _migrate_legacy(conn: sqlite3.Connection, existing: set[str]) -> bool:
    """One-time v1 -> v2 rename (PT-001 ruling 2026-11-17).

    Trigger: an existing 'table_runs' WITHOUT the 'attempts' column
    (the exact marker of a v1 schema). Action: rename both v1 tables to
    <name>_legacy and leave every old row untouched; the fresh DDL then
    creates the v2 tables and update_history re-ingests from manifest
    files (files remain the record of record).

    Refuses loudly (RuntimeError, nothing renamed) if any *_legacy name
    is already taken, so a half-migrated database can never silently
    lose data. Returns True if a rename happened.
    """
    if "table_runs" not in existing:
        return False
    if "attempts" in _table_columns(conn, "table_runs"):
        return False  # already v2: idempotent re-run

    clashes = [
        f"{t}_legacy"
        for t in _LEGACY_TABLES
        if t in existing and f"{t}_legacy" in existing
    ]
    if clashes:
        raise RuntimeError(
            f"history migration blocked: {clashes} already exist - "
            f"move or remove them before re-running init"
        )
    for table in _LEGACY_TABLES:
        if table in existing:
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
            log.info(
                "history v1 '%s' renamed to '%s' (kept, not migrated)",
                table,
                f"{table}_legacy",
            )
    return True


def _migrate_v2_1(conn: sqlite3.Connection) -> bool:
    """Additive v2 -> v2.1 upgrade (PT-014 Commit 2, 2026-11-19).

    Runs in init_db() AFTER the DDL: CREATE IF NOT EXISTS never adds
    columns to an existing table, so a deployed v2 database gets its
    pause columns here. Lossless and in place - plain ALTER TABLE
    ... ADD COLUMN; existing rows keep their NULLs (the contrast with
    the v1 rename is deliberate: that migration preserved rows by
    renaming, this one preserves them by not touching them).

    Marker: 'table_runs' exists but lacks 'pause_reason'. Every added
    column is individually idempotent (checked, skipped when present),
    so a half-upgraded database re-runs to completion and a v2.1
    database is a clean no-op. Returns True when any column was added.
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "table_runs" not in tables:
        return False  # fresh DB: the v2.1 DDL already has them
    if "pause_reason" in _table_columns(
        conn, "table_runs"
    ) and "tables_paused" in _table_columns(conn, "folder_runs"):
        return False  # already v2.1: idempotent re-run

    additions: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
        (
            "table_runs",
            (
                ("pause_start", "TEXT"),
                ("pause_end", "TEXT"),
                ("pause_reason", "TEXT"),
                ("days_elapsed", "INTEGER"),
            ),
        ),
        ("folder_runs", (("tables_paused", "INTEGER"),)),
    )
    added = False
    for table, cols in additions:
        if table not in tables:
            continue  # nothing to alter (DDL creates v2.1 shape)
        present = _table_columns(conn, table)
        for col, decl in cols:
            if col not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                log.info("history v2.1: %s gained column %s", table, col)
                added = True
    return added


def _migrate_v2_2(conn: sqlite3.Connection) -> bool:
    """Additive v2.1 -> v2.2 upgrade (PT-032/015, 2026-11-25).

    Same doctrine as _migrate_v2_1: CREATE IF NOT EXISTS never adds
    columns, so a deployed v2.1 database gains its schedule/as-of
    columns here. Lossless and in place - plain ALTER TABLE ADD
    COLUMN; existing rows keep their NULLs. Marker: 'table_runs'
    exists but lacks 'coverage_kind'. Every column is individually
    idempotent (checked, skipped when present), so a half-upgraded
    database re-runs to completion and a v2.2 database is a no-op.
    Returns True when any column was added.
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "table_runs" not in tables:
        return False  # fresh DB: the v2.2 DDL already has them
    if "coverage_kind" in _table_columns(
        conn, "table_runs"
    ) and "missed_days" in _table_columns(conn, "folder_runs"):
        return False  # already v2.2: idempotent re-run

    additions: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
        (
            "table_runs",
            (
                ("table_type", "TEXT"),
                ("coverage_kind", "TEXT"),
                ("coverage_from", "TEXT"),
                ("coverage_to", "TEXT"),
            ),
        ),
        (
            "folder_runs",
            (
                ("tables_not_scheduled", "INTEGER"),
                ("as_of", "TEXT"),
                ("anchor_date", "TEXT"),
                ("missed_days", "TEXT"),
            ),
        ),
    )
    added = False
    for table, cols in additions:
        if table not in tables:
            continue  # nothing to alter (DDL creates v2.2 shape)
        present = _table_columns(conn, table)
        for col, decl in cols:
            if col not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                log.info("history v2.2: %s gained column %s", table, col)
                added = True
    return added


def _migrate_v2_3(conn: sqlite3.Connection) -> bool:
    """Additive v2.2 -> v2.3 upgrade (PT-048, 2026-11-27).

    Same doctrine as _migrate_v2_1/_migrate_v2_2: CREATE IF NOT EXISTS
    never adds columns, so a deployed v2.2 database gains its
    encryption columns here. Lossless and in place - plain ALTER TABLE
    ADD COLUMN; existing rows keep their NULLs. Marker: 'table_runs'
    exists but lacks 'verification_passed'. Every column is
    individually idempotent (checked, skipped when present), so a
    half-upgraded database re-runs to completion and a v2.3 database
    is a no-op. Returns True when any column was added.

    Columns land on table_runs only: the envelope's root-level
    encryption_key denormalizes into each table row (folder is 1:1
    with the key), and verification_passed is per-table by nature
    (the manifest's per-table outcome, mirrored verbatim).
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "table_runs" not in tables:
        return False  # fresh DB: the v2.3 DDL already has them
    if "verification_passed" in _table_columns(conn, "table_runs"):
        return False  # already v2.3: idempotent re-run

    additions: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
        (
            "table_runs",
            (
                ("encryption_key", "TEXT"),
                ("verification_passed", "INTEGER"),
            ),
        ),
    )
    added = False
    for table, cols in additions:
        if table not in tables:
            continue  # nothing to alter (DDL creates v2.3 shape)
        present = _table_columns(conn, table)
        for col, decl in cols:
            if col not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                log.info("history v2.3: %s gained column %s", table, col)
                added = True
    return added


def _migrate_v2_4(conn: sqlite3.Connection) -> bool:
    """Additive v2.3 -> v2.4 upgrade (T-003 B-010, 2026-12-07).

    New TABLE (exports), not new columns: the export audit record (DD-012
    third audit layer) - one row per data export, written pending-first
    BEFORE the email attempt and updated to terminal after it, drained_at
    stamped by the email drain hook. Lossless and additive: a deployed
    v2.3 database simply gains the table; a v2.4 database is a no-op
    (CREATE IF NOT EXISTS is idempotent). Marker: 'exports' absent from
    the deployed DB's table set. Returns True when the table was added.
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "exports" in tables:
        return False  # already v2.4: idempotent re-run
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exports (
            export_id    TEXT PRIMARY KEY,
            created_at   TEXT NOT NULL,
            run_id       TEXT,
            host         TEXT,
            actor        TEXT,
            source       TEXT,
            destination  TEXT NOT NULL,
            format       TEXT NOT NULL,
            rows         INTEGER NOT NULL,
            columns      INTEGER NOT NULL,
            file_count   INTEGER NOT NULL,
            total_bytes  INTEGER NOT NULL,
            payload_sha256 TEXT NOT NULL,
            mail_outcome TEXT NOT NULL,
            mail_send_id TEXT,
            drained_at   TEXT
        )
        """
    )
    log.info("history v2.4: exports table added")
    return True


def _migrate_v2_5(conn: sqlite3.Connection) -> bool:
    """Additive v2.4 -> v2.5 upgrade (T-006 B-005, 2026-12-12).

    Same doctrine as _migrate_v2_1/_v2_2/_v2_3: CREATE IF NOT EXISTS
    never adds columns, so a deployed v2.4 database gains its stage
    column here. Lossless and in place - plain ALTER TABLE ADD COLUMN
    with a non-NULL default (a metadata change in SQLite: no table
    rebuild, PK untouched); the pre-existing rows take the default
    'stg' - they ARE the stg leg's rows (R-006/R-007). Marker: 'stage'
    absent from table_runs. Idempotent: a v2.5 database is a no-op.
    Returns True when the column was added.

    The closed vocabulary {stg, trf, dwh} is documented in the DDL
    comment (the house pattern for schema vocabularies - runs.status,
    email_attempts.stage); the trf/dwh writers arrive with T-001 and
    stamp their own stage through this gatekeeper.
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "table_runs" not in tables:
        return False  # fresh DB: the v2.5 DDL already has the column
    if "stage" in _table_columns(conn, "table_runs"):
        return False  # already v2.5: idempotent re-run
    conn.execute("ALTER TABLE table_runs ADD COLUMN stage TEXT NOT NULL DEFAULT 'stg'")
    log.info("history v2.5: table_runs gained column stage")
    return True


def init_db(db_path: Path) -> dict[str, Any]:
    """Apply the idempotent DDL, run the one-time legacy rename, set WAL.

    Install-time step. Safe on a fresh machine, on a v1 test database
    (renames the old tables aside), and on an already-v2 database (no-op).
    Returns {"tables": [...], "journal_mode": "wal", "migrated": bool,
    "upgraded_v2_1": bool, "upgraded_v2_2": bool, "upgraded_v2_3": bool,
    "upgraded_v2_5": bool}.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        existing = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        migrated = _migrate_legacy(conn, existing)
        conn.executescript(DDL)
        # v2.1/v2.2 upgrades AFTER the DDL (see _migrate_v2_* docstrings)
        upgraded = _migrate_v2_1(conn)
        upgraded_v2_2 = _migrate_v2_2(conn)
        upgraded_v2_3 = _migrate_v2_3(conn)
        upgraded_v2_5 = _migrate_v2_5(
            conn
        )  # column-level: DDL covers fresh DBs, deployed ones need the migration
        conn.commit()
        journal = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        return {
            "tables": tables,
            "journal_mode": journal,
            "migrated": migrated,
            "upgraded_v2_1": upgraded,
            "upgraded_v2_2": upgraded_v2_2,
            "upgraded_v2_3": upgraded_v2_3,
            "upgraded_v2_5": upgraded_v2_5,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DB path rules (moved verbatim from wrapper/update_history.py)
# ---------------------------------------------------------------------------


def default_db_path(settings: dict[str, Any]) -> Path:
    """Default: <landing_root>/_history/dpl_history.db."""
    return Path(settings["paths"]["landing_root"]) / "_history" / "dpl_history.db"


def validate_db_path(db_path: Path, settings: dict[str, Any]) -> None:
    """Reject a DB living inside a landing DATA directory."""
    db_path = Path(db_path).resolve()
    landing = Path(settings["paths"]["landing_root"]).resolve()
    try:
        rel = db_path.relative_to(landing)
    except ValueError:
        return  # outside landing entirely: fine
    if rel.parts and rel.parts[0][:4].isdigit():
        raise ValueError(
            f"history db path must not live inside a landing data "
            f"directory: {db_path} (under {landing / rel.parts[0]})"
        )


def resolve_db_path(
    db_path: Path | str | None = None, *, settings_file: str | None = None
) -> Path:
    """Resolve which DB file to use. Precedence (loud about every step):
    1. explicit db_path argument (tests, wrapper overrides)
    2. $DPL_HISTORY_DB environment variable
    3. settings-derived path, validated.
    """
    if db_path is not None:
        return Path(db_path)
    env_db = os.environ.get(ENV_DB)
    if env_db:
        return Path(env_db)
    settings_file = settings_file or os.environ.get(ENV_SETTINGS)
    if settings_file is None:
        # PT-040 4b: no override -> the ACTIVE environment folder.
        from dpl.env.environment import resolve_environment

        settings_file = str(resolve_environment().folder / "settings.yaml")
    settings: dict[str, Any] | None = load_settings(settings_file)  # type: ignore[no-any-return]
    if settings is None:
        raise ValueError(
            f"cannot resolve history db path: settings file "
            f"{settings_file!r} failed to load; pass db_path=, set "
            f"${ENV_DB}, or fix the settings file"
        )
    path = default_db_path(settings)
    validate_db_path(path, settings)
    return path


# ---------------------------------------------------------------------------
# The email history write gate (FR-18)
# ---------------------------------------------------------------------------


def fetch_last_success_by_folder(db_path: Path) -> dict[str, date]:
    """Tolerant READ-ONLY scan: {folder: last SUCCESSFUL load_date}.

    ARCH-D1 seam (T-002 B-013 / CR-001): the ONLY sanctioned way for
    callers to learn last-success dates. Missed-days detection uses it;
    no other module may import sqlite3 for this. Behavior contract is
    missed_days' legacy one, preserved verbatim: NEVER raises - a
    missing DB, a missing table (fresh machine, init not yet run), or
    a locked file means detection has no baseline; the caller applies
    first-run grace. Extraction must never depend on history being
    present; only the miss REPORT does. One scan per call: folder_runs
    holds one row per manifest per day, but rows are NEVER deleted -
    retention decision (owner, 2026-12-12): no purge for now; an
    archive-table plan (1-year hot window, monthly push at 12 months,
    5-year retention) is deferred for design (J-064), so this scan grows
    with the history. Do not call it "bounded" until an archive lands.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        raw = conn.execute(
            "SELECT folder, load_date FROM folder_runs WHERE status = 'success'"
        ).fetchall()
    except sqlite3.Error:
        return {}  # no DB / no table yet: first-run grace
    finally:
        conn.close()

    out: dict[str, date] = {}
    for folder_raw, loaded_raw in raw:
        if not isinstance(loaded_raw, str):
            continue  # NULL or non-string load_date: no baseline for this folder
        try:
            out[str(folder_raw)] = date.fromisoformat(loaded_raw)
        except ValueError:
            continue  # malformed row: skip rather than poison detection
    return out


def record_email_send(
    row: dict[str, Any], *, db_path: Path | str | None = None
) -> None:
    """Persist ONE resolved email send as a single email_sends row.

    Contract: row keys must be EXACTLY EMAIL_SEND_ROW_KEYS; created_at
    (and finished_at, when present) must be canonical UTC-'Z' - enforced
    BEFORE any file is touched; one row per resolved send, plain INSERT -
    a duplicate send_id raises IntegrityError rather than overwriting.
    The EMAIL SERVICE must treat every failure here as non-fatal to the
    send result (FR-17) - that policy lives in the email service, not here.
    """
    missing = [k for k in EMAIL_SEND_ROW_KEYS if k not in row]
    unknown = [k for k in row if k not in EMAIL_SEND_ROW_KEYS]
    if missing or unknown:
        raise ValueError(
            f"email_sends row must contain exactly {EMAIL_SEND_ROW_KEYS}; "
            f"missing: {missing}, unknown: {unknown}"
        )
    require_utc_z(row["created_at"])
    if row["finished_at"] is not None:
        require_utc_z(row["finished_at"])

    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        conn.execute(
            f"INSERT INTO email_sends ({', '.join(EMAIL_SEND_ROW_KEYS)}) "
            f"VALUES ({', '.join('?' * len(EMAIL_SEND_ROW_KEYS))})",
            tuple(row[k] for k in EMAIL_SEND_ROW_KEYS),
        )
        conn.commit()
        log.debug(
            "email_sends row written: send_id=%s caller=%s outcome=%s",
            row["send_id"],
            row["caller"],
            row["outcome"],
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise RuntimeError(
                f"history schema is not installed in {path}; run "
                f"'python -m dpl.ops.one_time.init_history_db' once, then retry"
            ) from exc
        raise
    finally:
        conn.close()


# --------------------------------------------------------------------------
# B-010 additions: the exports audit table (DD-012 third audit layer).
#
# One row per DATA EXPORT. Lifecycle mirrors the email pending-first
# pattern (owner a-e ruling, 2026-12-07): the row is INSERTED with
# mail_outcome='pending' BEFORE the audit email is attempted, then
# UPDATEd to terminal (sent | parked | failed) once the email service
# returns its SendResult; drained_at is stamped later by the drain hook
# when a parked audit email finally drains. This module owns the SQL
# and the key-set gates; the export runner owns the never-raise policy.
# --------------------------------------------------------------------------


def record_export(row: dict[str, Any], *, db_path: Path | str | None = None) -> None:
    """Insert one exports audit row (pending-first lifecycle step one).

    Accepts exactly EXPORT_ROW_KEYS; created_at must be canonical
    UTC-'Z'; mail_outcome must be 'pending' (the terminal update comes
    via update_export_status); mail_send_id and drained_at must be None
    (nothing attempted yet). A duplicate export_id raises
    IntegrityError rather than overwriting. The export runner treats
    every failure here as NON-FATAL to the export itself (the record is
    the audit trail, but a broken history DB must not kill a verified
    publish - same isolation-wall doctrine as the email service).
    """
    _require_exact_keys(row, EXPORT_ROW_KEYS, "exports row")
    if row["mail_outcome"] != "pending":
        raise ValueError(
            f"record_export requires mail_outcome='pending', got {row['mail_outcome']!r}"
        )
    if row["mail_send_id"] is not None:
        raise ValueError("a pending exports row must carry mail_send_id=None")
    if row["drained_at"] is not None:
        raise ValueError("a pending exports row must carry drained_at=None")
    require_utc_z(row["created_at"])

    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        conn.execute(
            f"INSERT INTO exports ({', '.join(EXPORT_ROW_KEYS)}) "
            f"VALUES ({', '.join('?' * len(EXPORT_ROW_KEYS))})",
            tuple(row[k] for k in EXPORT_ROW_KEYS),
        )
        conn.commit()
        log.debug(
            "exports row written: export_id=%s destination=%s outcome=pending",
            row["export_id"],
            row["destination"],
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise RuntimeError(
                f"history schema is not installed in {path}; run "
                f"'python -m dpl.ops.one_time.init_history_db' once, then retry"
            ) from exc
        raise
    finally:
        conn.close()


def update_export_status(
    export_id: str,
    mail_outcome: str,
    *,
    mail_send_id: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    """Resolve one exports row to its terminal mail_outcome.

    Lifecycle step two: the email attempt has resolved (sent, parked or
    failed) and its send_id is now known. Returns False when no row
    matched (an update for a nonexistent export never crashes a
    caller). drained_at is NOT touched here - only the drain hook sets
    it (mark_export_drained).
    """
    legal = {"sent", "parked", "failed"}
    if mail_outcome not in legal:
        raise ValueError(
            f"mail_outcome must be one of {sorted(legal)}, got {mail_outcome!r}"
        )
    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        cur = conn.execute(
            "UPDATE exports SET mail_outcome=?, mail_send_id=? WHERE export_id=?",
            (mail_outcome, mail_send_id, export_id),
        )
        conn.commit()
        updated = cur.rowcount > 0
        if updated:
            log.debug(
                "exports row %s -> mail_outcome=%s (send_id=%s)",
                export_id,
                mail_outcome,
                mail_send_id,
            )
        return updated
    finally:
        conn.close()


def mark_export_drained(
    mail_send_id: str, *, db_path: Path | str | None = None
) -> bool:
    """Drain-hook callback: stamp drained_at on the row linked to send_id.

    Called by the email service's drain hook when a PARKED audit email
    finally re-delivers: the exports row that cites this send_id gains
    its drained_at timestamp (canonical UTC-'Z'). Returns False when no
    row cites the send_id (non-audit emails are simply not export rows).
    """
    stamp = now_utc_z()  # canonical UTC-'Z' by construction (timefmt)
    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        cur = conn.execute(
            "UPDATE exports SET drained_at=? WHERE mail_send_id=? AND drained_at IS NULL",
            (stamp, mail_send_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# --------------------------------------------------------------------------
# B-008 additions: pending-row lifecycle, per-attempt audit, drain count.
#
# Ownership doctrine unchanged: this module owns the SQL; the EMAIL
# SERVICE owns the never-raise policy (every failure from these calls
# is swallowed by the isolation wall in the caller). Timestamps are
# enforced canonical UTC-Z exactly like record_email_send.
# --------------------------------------------------------------------------


def _require_exact_keys(row: dict[str, Any], keys: tuple[str, ...], what: str) -> None:
    """Shared key-set gate: exactly the expected keys, nothing more."""
    missing: list[Any] = [k for k in keys if k not in row]
    unknown: list[Any] = [k for k in row if k not in keys]
    if missing or unknown:
        raise ValueError(
            f"{what} must contain exactly {keys}; "
            f"missing: {missing}, unknown: {unknown}"
        )


def record_email_pending(
    row: dict[str, Any], *, db_path: Path | str | None = None
) -> None:
    """Insert one PENDING email_sends row before any socket exists.

    B-008 lifecycle step one (owner ruling): the row exists from the
    moment a live send begins, so a crash mid-send leaves a visible
    pending row (crash forensics). Terminal resolution happens via
    update_email_send_status(). Accepts exactly EMAIL_SEND_ROW_KEYS;
    outcome must be 'pending'; attempts_used must be 0 (nothing has
    been tried yet). Same failure rules as record_email_send: the
    email service swallows everything this raises.
    """
    _require_exact_keys(row, EMAIL_SEND_ROW_KEYS, "pending email_sends row")
    if row["outcome"] != "pending":
        raise ValueError(
            f"record_email_pending requires outcome='pending', got {row['outcome']!r}"
        )
    if row["attempts_used"] != 0:
        raise ValueError(
            f"a pending row must carry attempts_used=0, got {row['attempts_used']!r}"
        )
    require_utc_z(row["created_at"])
    if row["finished_at"] is not None:
        raise ValueError("a pending row must carry finished_at=None")

    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        conn.execute(
            f"INSERT INTO email_sends ({', '.join(EMAIL_SEND_ROW_KEYS)}) "
            f"VALUES ({', '.join('?' * len(EMAIL_SEND_ROW_KEYS))})",
            tuple(row[k] for k in EMAIL_SEND_ROW_KEYS),
        )
        conn.commit()
        log.debug(
            "email_sends PENDING row written: send_id=%s caller=%s",
            row["send_id"],
            row["caller"],
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise RuntimeError(
                f"history schema is not installed in {path}; run "
                f"'python -m dpl.ops.one_time.init_history_db' once, then retry"
            ) from exc
        raise
    finally:
        conn.close()


TERMINAL_EMAIL_OUTCOMES: tuple[str, ...] = (
    "sent",
    "parked",
    "drained",
    "failed",
    "failed_permanent",
    "dry_run",
    "skipped_disabled",
)


def update_email_send_status(
    send_id: str,
    *,
    outcome: str,
    error_class: str,
    attempts_used: int,
    error_summary: str | None,
    finished_at: str,
    db_path: Path | str | None = None,
) -> bool:
    """Move one email_sends row from 'pending' to its terminal outcome.

    B-008 lifecycle step two: exactly-one-update semantics. Updates the
    existing pending row by primary key; outcome must be one of
    TERMINAL_EMAIL_OUTCOMES; finished_at required canonical UTC-Z (a
    terminal row without a resolution time would break retry-cost
    queries). error_class may be 'none' (success paths). Returns True
    when a pending row was updated. Returns False when no pending row
    matched (direct callers that never wrote one - the transport then
    falls back to the legacy terminal INSERT; nothing is fabricated).
    """
    if outcome not in TERMINAL_EMAIL_OUTCOMES:
        raise ValueError(
            f"update_email_send_status: outcome {outcome!r} is not terminal; "
            f"expected one of {TERMINAL_EMAIL_OUTCOMES}"
        )
    if outcome in ("failed", "failed_permanent", "parked") and not error_summary:
        raise ValueError(f"outcome {outcome!r} requires a non-empty error_summary")
    require_utc_z(finished_at)

    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        cur = conn.execute(
            "UPDATE email_sends SET outcome=?, error_class=?, attempts_used=?, "
            "error_summary=?, finished_at=? WHERE send_id=? AND outcome='pending'",
            (outcome, error_class, attempts_used, error_summary, finished_at, send_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            log.debug(
                "email_sends UPDATE matched no pending row: send_id=%s outcome=%s "
                "(legacy caller path - terminal INSERT will follow)",
                send_id,
                outcome,
            )
            return False
        return True
    finally:
        conn.close()


def transition_email_send(
    send_id: str,
    *,
    from_outcome: str,
    to_outcome: str,
    error_class: str,
    error_summary: str | None,
    finished_at: str,
    db_path: Path | str | None = None,
) -> bool:
    """Move one email_sends row between POST-TERMINAL lifecycle states.

    B-008 drain lifecycle: 'parked' -> 'drained' (drain re-send
    succeeded) or 'parked' -> 'failed_permanent' (retry limit hit, or
    a permanent refusal at drain time). Only this exact transition
    set is accepted - never pending (use update_email_send_status),
    never backwards, never terminal -> terminal rewires. Returns True
    when the row moved; False when the source state did not match
    (never fabricated, logged loudly - a mismatch means the park and
    the row disagree and a human should look).
    """
    allowed = {
        ("parked", "drained"),
        ("parked", "failed_permanent"),
    }
    if (from_outcome, to_outcome) not in allowed:
        raise ValueError(
            f"transition_email_send: {from_outcome!r} -> {to_outcome!r} "
            f"is not a legal lifecycle transition; allowed: {sorted(allowed)}"
        )
    require_utc_z(finished_at)
    if to_outcome == "failed_permanent" and not error_summary:
        raise ValueError("failed_permanent requires a non-empty error_summary")

    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        cur = conn.execute(
            "UPDATE email_sends SET outcome=?, error_class=?, error_summary=?, "
            "finished_at=? WHERE send_id=? AND outcome=?",
            (
                to_outcome,
                error_class,
                error_summary,
                finished_at,
                send_id,
                from_outcome,
            ),
        )
        conn.commit()
        if cur.rowcount == 0:
            log.error(
                "email_sends TRANSITION matched no row in state %r: send_id=%s "
                "(row and park disagree - never fabricated)",
                from_outcome,
                send_id,
            )
            return False
        return True
    finally:
        conn.close()


def record_email_attempt(
    row: dict[str, Any], *, db_path: Path | str | None = None
) -> None:
    """Persist one SMTP attempt (B-008 per-attempt audit trail).

    One row per attempt, send or drain stage, success included
    (error_class='none', error_summary=None). The drain retry limit is
    counted from this table (count_drain_attempts) - the audit trail IS
    the retry bookkeeping; no counters live on disk or in filenames.
    """
    _require_exact_keys(row, ATTEMPT_ROW_KEYS, "email_attempts row")
    if row["stage"] not in ("send", "drain"):
        raise ValueError(
            f"email_attempts stage must be 'send' or 'drain', got {row['stage']!r}"
        )
    require_utc_z(row["attempted_at"])

    path = Path(db_path) if db_path else resolve_db_path()
    conn = open_db(path)
    try:
        conn.execute(
            f"INSERT INTO email_attempts ({', '.join(ATTEMPT_ROW_KEYS)}) "
            f"VALUES ({', '.join('?' * len(ATTEMPT_ROW_KEYS))})",
            tuple(row[k] for k in ATTEMPT_ROW_KEYS),
        )
        conn.commit()
        log.debug(
            "email_attempts row written: send_id=%s stage=%s error_class=%s",
            row["send_id"],
            row["stage"],
            row["error_class"],
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise RuntimeError(
                f"history schema is not installed in {path}; run "
                f"'python -m dpl.ops.one_time.init_history_db' once, then retry"
            ) from exc
        raise
    finally:
        conn.close()


def count_drain_attempts(send_id: str, *, db_path: Path | str | None = None) -> int:
    """How many drain-stage attempts this send has logged (B-008).

    The retry-limit decision reads THIS number: parked .eml whose send
    has logged >= park_retry_limit drain attempts moves to the failed/
    folder. Returns -1 when the DB/table is unreadable so callers can
    SKIP the decision this cycle (never guess the count) - the park
    stays, retried next drain.
    """
    path = Path(db_path) if db_path else resolve_db_path()
    try:
        conn = open_db(path)
    except (sqlite3.Error, OSError):
        return -1
    try:
        cur = conn.execute(
            "SELECT COUNT(*) FROM email_attempts WHERE send_id=? AND stage='drain'",
            (send_id,),
        )
        return int(cur.fetchone()[0])
    except sqlite3.Error:
        return -1
    finally:
        conn.close()


__all__ = [
    "DDL",
    "DbError",
    "EMAIL_SEND_ROW_KEYS",
    "IntegrityError",
    "HistoryConnection",
    "init_db",
    "open_db",
    "default_db_path",
    "validate_db_path",
    "resolve_db_path",
    "record_email_send",
    "record_email_pending",
    "update_email_send_status",
    "transition_email_send",
    "record_email_attempt",
    "count_drain_attempts",
    "TERMINAL_EMAIL_OUTCOMES",
    "ATTEMPT_ROW_KEYS",
    "fetch_last_success_by_folder",
]
