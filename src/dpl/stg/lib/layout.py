"""dpl.stg.lib.layout — staging-tree IO housekeeping (T-002 B-007b).

Manifests, scratch cleanup, landing/manifest-archive pruning. The
prune exemption for runs/ and history/ subdirs is LOCKED by test
(test_prune_protects_non_date_dirs) — never relax.
Moved verbatim from dpl/lib/common.py at T-002 B-007b dissolution;
no logic edits. See Tracker/items/T-002/b007-dissolution-table.md.
"""

from __future__ import annotations

import json
import shutil
from datetime import date, timedelta
from pathlib import Path

from dpl.lib.logger import get_run_logger  # moves to dpl.logging at B-010

log = get_run_logger()


def write_manifest(directory: Path, name: str, payload: dict) -> None:
    """Write a JSON manifest into the directory. Creates dir if needed."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"_manifest_{name}.json").write_text(json.dumps(payload, indent=2))


def clean_scratch(root: Path) -> None:
    """Remove all *.parquet files from scratch (transient files)."""
    root.mkdir(parents=True, exist_ok=True)
    for f in root.glob("*.parquet"):
        f.unlink()


def _prune_date_dirs(root: Path, days: int, what: str) -> None:
    """Remove YYYY-MM-DD-named subdirectories older than `days`.

    NON-date subdirectories are DELIBERATELY EXEMPT: runs/ and history/
    (manifest archive, SQLite) live under the staging root alongside the
    landing date-dirs. Their survival depends on failing the date-name
        check below - locked by tests/unit/test_common.py::test_prune_protects_non_date_dirs.
    Never relax this to 'delete everything older than cutoff'.
    """
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    for d in sorted(root.iterdir()):
        if d.is_dir() and d.name[:4].isdigit() and d.name < cutoff:
            log.info("pruning %s: %s", what, d)
            shutil.rmtree(d)


def prune_old_landing(root: Path, days: int) -> None:
    """Remove landing date-dirs older than `days` (YYYY-MM-DD named)."""
    root.mkdir(parents=True, exist_ok=True)
    _prune_date_dirs(root, days, "landing")


def prune_old_runs(root: Path, days: int) -> None:
    """Remove manifest-archive date-dirs older than `days`.

    Wrapper housekeeping calls this with wrapper.yaml's
    retention.manifest_days (default 90) - also the update_history
    backfill window: files outside it don't exist, so the filesystem
    bounds the scan.
    """
    root.mkdir(parents=True, exist_ok=True)
    _prune_date_dirs(root, days, "manifest archive")
