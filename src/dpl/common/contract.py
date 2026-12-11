"""dpl.common.contract — pure staging-contract pieces (T-002 B-007b).

Path math (runs_dir, landing_dir), dedup/sort spec parsers, run-id
derivation. PURE: no IO, no state, no config interpretation (BR R-003).
The staging layout contract lives here so trf/dwh consume it via
dpl.common — never from stg internals (DD-002).
Moved verbatim from dpl/lib/common.py at T-002 B-007b dissolution;
no logic edits. See Tracker/items/T-002/b007-dissolution-table.md.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

# Multi-value cell separator (spec D3.2) — the sort/dedup spec parsers
# and the registry CSV readers share this format constant.
CELL_SEPARATOR = "|"


def runs_dir(runs_root: str | Path, load_date: date, folder: str) -> Path:
    """Manifest archive path: <runs_root>/<date>/<folder> (mirrors landing)."""
    return Path(runs_root) / load_date.isoformat() / folder


# ------------------------------------------------------------------- dedup
def parse_dedup_spec(spec: Any) -> dict:
    """Parse a dedup_columns value into a structured mode description.

    Supported forms (from config.yaml):
        None / omitted            -> {"mode": "none"}
        "none" / "NONE" (scalar)  -> {"mode": "none"}
        "all"  / "ALL"  (scalar)  -> {"mode": "all"}
        [a, b]                    -> {"mode": "include", "columns": [a, b]}
        [-a, -b]                  -> {"mode": "exclude", "columns": [a, b]}

    Rules:
      - Column names are NOT validated here (they can only be checked against
        the actual result set at write time - that's the writer's job).
      - Exclude mode is all-or-nothing: EVERY entry must start with '-'.
        Mixing positive and negative entries raises ValueError.
      - Scalar keywords are case-insensitive and normalize to lowercase.
      - A scalar that isn't a recognized keyword raises ValueError (catches
        typos like "al", "everything", "*").

    Returns a dict with:
        mode: "none" | "all" | "include" | "exclude"
        columns: normalized (lowercased, '-' stripped) list - empty for
                 "none"/"all"
    """
    if spec is None:
        return {"mode": "none", "columns": []}

    # --- scalar keyword ---
    if isinstance(spec, str):
        keyword = spec.strip().lower()
        if keyword == "none":
            return {"mode": "none", "columns": []}
        if keyword == "all":
            return {"mode": "all", "columns": []}
        raise ValueError(
            f"dedup_columns: unrecognized value '{spec}'. Use 'none', 'all', "
            f"a list of column names, or a list of '-column' exclusions."
        )

    # --- list form ---
    if isinstance(spec, list):
        if not spec:
            return {"mode": "none", "columns": []}

        entries = [str(c).strip() for c in spec]
        if any(not c for c in entries):
            raise ValueError("dedup_columns: empty entry in column list")

        negatives = [c for c in entries if c.startswith("-")]
        positives = [c for c in entries if not c.startswith("-")]

        if negatives and positives:
            raise ValueError(
                "dedup_columns: cannot mix positive and negative entries. "
                f"Got {positives} and {negatives}. Use all plain columns "
                "or all '-column' exclusions."
            )

        if negatives:
            columns = [c[1:].strip() for c in negatives]
            if any(not c for c in columns):
                raise ValueError(
                    "dedup_columns: exclusion entry with no column name (bare '-')"
                )
            return {"mode": "exclude", "columns": [c.lower() for c in columns]}

        return {"mode": "include", "columns": [c.lower() for c in positives]}

    raise ValueError(
        f"dedup_columns must be a keyword ('none'/'all') or a list of "
        f"column names, got {type(spec).__name__}"
    )


# ------------------------------------------------------------------- sort
def parse_sort_spec(cell: str | None) -> list[tuple[str, str]]:
    """Parse a sort_order cell into [(column, 'asc'|'desc'), ...].

    Grammar (comma-free, '|' separated):
        updated_at           -> [("updated_at", "asc")]
        updated_at-          -> [("updated_at", "desc")]   trailing '-'
        updated_at+          -> [("updated_at", "asc")]    '+' = optional sugar
        updated_at-|id       -> [("updated_at", "desc"), ("id", "asc")]
        ''                   -> []                        no sort

    Rules:
      - Position = precedence (first token = primary sort key)
      - Columns are lowercased; trailing sign stripped
      - Malformed tokens raise ValueError: '--', '+-', bare '-', empty
      - Note: '-' on a sort token is TRAILING (desc); a LEADING '-' on a
        dedup token means exclusion - never mix the conventions.
    """
    if not cell or not cell.strip():
        return []

    result: list[tuple[str, str]] = []
    for token in cell.split(CELL_SEPARATOR):
        tok = token.strip()
        if not tok:
            raise ValueError(
                f"sort_order: empty token in '{cell}' "
                f"(consecutive '|' or stray whitespace)"
            )

        direction = "asc"
        if tok.endswith("-"):
            direction = "desc"
            tok = tok[:-1].strip()
        elif tok.endswith("+"):
            tok = tok[:-1].strip()

        if not tok:
            raise ValueError(
                f"sort_order: bare direction sign in '{token}' (no column name)"
            )
        if tok.endswith(("-", "+")):
            # catches 'col--' and 'col-+' after the first strip
            raise ValueError(
                f"sort_order: malformed token '{token}' (multiple trailing signs)"
            )

        result.append((tok.lower(), direction))
    return result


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
