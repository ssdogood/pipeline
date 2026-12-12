"""Install-time schema initialization for the dpl history database.

One-time-per-machine (and safe to re-run anytime) schema step, per the
approved architecture design (FR-18): table creation does NOT happen on
first open; it happens here, idempotently:

    python -m dpl.ops.one_time.init_history_db [--db PATH] [--settings FILE]

  - Fresh machine: creates runs, table_runs, folder_runs, email_sends
    + WAL mode.
  - Deployed database: adds any missing tables (email_sends) without
    touching existing rows, and switches to WAL.

Exit codes align with the wrapper contract:
  0 = ok | 2 = db/system failure | 3 = config error
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dpl.history.history_db import DbError, init_db, resolve_db_path


def main(argv: list[str] | None = None) -> int:
    # T-002 B-010: unified ops stream — non-run activity logs
    # to logs/ops/ops.log in addition to console/errors.
    from dpl.logging import attach_ops_stream

    attach_ops_stream()

    parser = argparse.ArgumentParser(
        prog="python -m dpl.ops.one_time.init_history_db",
        description="Create/upgrade the dpl history DB schema "
        "(idempotent; safe on fresh and deployed databases)",
    )
    parser.add_argument(
        "--db", help="DB path (default: settings-derived; $DPL_HISTORY_DB overrides)"
    )
    parser.add_argument(
        "--settings",
        default=None,
        help="settings file for deriving the DB path "
        "(default: $DPL_SETTINGS or the conventional default)",
    )
    args = parser.parse_args(argv)

    try:
        db_path = (
            Path(args.db) if args.db else resolve_db_path(settings_file=args.settings)
        )
        summary = init_db(db_path)
    except ValueError as exc:  # settings/config problem
        print(f"history init: config error: {exc}", file=sys.stderr)
        return 3
    except (DbError, OSError) as exc:  # storage problem
        print(f"history init failed: {exc}", file=sys.stderr)
        return 2

    print(f"history db ready: {db_path}")
    print(f"  journal mode: {summary['journal_mode']}")
    if summary.get("migrated"):
        print(
            "  legacy v1 tables renamed: runs -> runs_legacy, "
            "table_runs -> runs_legacy (kept, not migrated; "
            "re-ingest with update_history to repopulate v2)"
        )
    if summary.get("upgraded_v2_1"):
        print(
            "  v2 -> v2.1: pause columns added in place "
            "(table_runs: pause_start, pause_end, pause_reason, "
            "days_elapsed; folder_runs: tables_paused)"
        )
    if summary.get("upgraded_v2_2"):
        print(
            "  v2.1 -> v2.2: schedule/as-of columns added in place "
            "(table_runs: table_type, coverage_kind, coverage_from, "
            "coverage_to; folder_runs: tables_not_scheduled, as_of, "
            "anchor_date, missed_days)"
        )
    if summary.get("upgraded_v2_3"):
        print(
            "  v2.2 -> v2.3: encryption columns added in place "
            "(table_runs: encryption_key, verification_passed)"
        )
    print(f"  tables ensured: {', '.join(summary['tables'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
