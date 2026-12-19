"""dpl.common.contract — pure staging-contract pieces (T-002 B-007b).

Path math (runs_dir, landing_dir), run-id derivation. PURE: no IO, no
state, no config interpretation (BR R-003). The staging layout contract
lives here so trf/dwh consume it via dpl.common — never from stg
internals (DD-002). The dedup/sort spec parsers lived here until
T-011 B-007 (owner override 2026-12-19: stg stores AS-IS — no dedup,
no sort, no table_rules); with their last consumers gone they were
removed (DD-006: "if dead after removal, it goes").
Moved verbatim from dpl/lib/common.py at T-002 B-007b dissolution;
no logic edits. See Tracker/items/T-002/b007-dissolution-table.md.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

# Multi-value cell separator (spec D3.2) — the registry CSV readers
# share this format constant.
CELL_SEPARATOR = "|"


def runs_dir(runs_root: str | Path, load_date: date, folder: str) -> Path:
    """Manifest archive path: <runs_root>/<date>/<folder> (mirrors landing)."""
    return Path(runs_root) / load_date.isoformat() / folder


# ------------------------------------------------- CSV registries (M1)
def landing_dir(landing_root: str | Path, load_date: date, source: str) -> Path:
    """Build landing path: <root>/<date>/<source>."""
    return Path(landing_root) / load_date.isoformat() / source


def make_run_id(prefix: str = "run_", ts_format: str = "%Y%m%d_%H%M%S") -> str:
    """Timestamp-derived run identifier: filesystem-safe, sortable, UTC.

    Shared by the extractor's CLI (manual runs -> 'manual_...' prefix)
    and the wrapper (wrapper.yaml prefix/format). The same value
    prefixes log lines, manifest filenames, and SQLite rows.

    C1-HEALTH-012: the timestamp renders in UTC (gmtime), matching the
    persistence-plane timestamp doctrine (history_db require_utc_z,
    wrapper _utc_now_iso, timefmt). Local-time ids would collide in a
    DST fall-back hour (INSERT OR REPLACE overwriting history) and skew
    cross-machine comparison. ts_format stays a pure format string.
    """
    import time

    return f"{prefix}{time.strftime(ts_format, time.gmtime())}"
