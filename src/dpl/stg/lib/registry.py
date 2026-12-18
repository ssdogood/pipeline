"""dpl.stg.lib.registry — schema-master/table-rules/pending ledger
cluster and extraction-config validators (T-002 B-007b).

Registry CSV loaders, undocumented-columns ledger, folder/collision
validation. Extraction-domain: stg owns the schema master (D3.2).
Moved verbatim from dpl/lib/common.py at T-002 B-007b dissolution;
no logic edits. See Tracker/items/T-002/b007-dissolution-table.md.
"""

from __future__ import annotations

import csv
import os
from datetime import date
from pathlib import Path

import yaml
from schema import SchemaError

from dpl.common.contract import CELL_SEPARATOR, parse_dedup_spec, parse_sort_spec
from dpl.env.loader import CONFIG_DIR
from dpl.logging import get_run_logger

log = get_run_logger()


def _valid_folder_segment(folder: str) -> str:
    """Validate that `folder` is a safe single path segment."""
    if not isinstance(folder, str):
        raise SchemaError("folder must be a string")
    if not folder or folder.strip() == "":
        raise SchemaError("folder cannot be empty")
    if "/" in folder or "\\" in folder:
        raise SchemaError("folder cannot contain path separators (/ or \\)")
    if ".." in folder or folder.startswith(".") or folder.endswith("."):
        raise SchemaError("folder cannot contain '..' or start/end with '.'")
    if folder.lower().startswith(("http://", "https://", "ftp://")):
        raise SchemaError("folder cannot be a URL")
    return folder


# --------------------------------------------------- settings knob registry
# PT-040 Phase 2: the strict registry-based schema. Every legal knob is
# declared in dpl/common/knob_registry.py; unknown keys at ANY level refuse
# loudly naming the file, section and key - the old design rule
# "unknown keys are tolerated" (silently ignored typos) is DEAD by
# design decision 2026-11-20.


VALID_COMPRESSIONS = frozenset(["zstd", "snappy"])

RETIRED_TABLE_KEYS = ("dedup_columns",)

# Terminal statuses that count as failure for manifest/exit-code purposes.
FAILURE_STATUSES = frozenset({"failed"})

# ------------------------------------------------------------------- schema helpers


SCHEMA_MASTER_COLUMNS = [
    "folder",
    "connection_name",
    "schema",
    "table_name",
    "column_seq",
    "column_name",
    "dtype",
    "description",
    "policy_flags",
]
TABLE_RULES_COLUMNS = ["folder", "table_name", "dedup_columns", "sort_order"]

PENDING_FILE = CONFIG_DIR / "_pending.yaml"


def _read_registry_csv(
    path: str | Path, expected_header: list[str], required: bool
) -> list[tuple[int, list[str]]] | None:
    """Read a registry CSV into (lineno, cells) tuples.

    - '#' as the FIRST non-blank character of a line marks a comment (D3.2)
    - blank lines ignored
    - header must match expected_header exactly (case-insensitive)
    - wrong-width rows raise with line number - no silent truncation
    """
    p = Path(path)
    if not p.exists():
        if required:
            raise FileNotFoundError(
                f"Registry file not found: {p} (expected header: {expected_header})"
            )
        return None

    rows: list[tuple[int, list[str]]] = []
    header_seen = False
    with p.open(newline="", encoding="utf-8") as fh:
        for lineno, raw in enumerate(csv.reader(fh), 1):
            cells = [c.strip() for c in raw]
            if not any(cells) or cells[0].startswith("#"):
                continue
            if not header_seen:
                if [c.lower() for c in cells] != expected_header:
                    raise ValueError(
                        f"{p}:{lineno}: header must be {expected_header}, got {cells}"
                    )
                header_seen = True
                continue
            if len(cells) != len(expected_header):
                raise ValueError(
                    f"{p}:{lineno}: expected {len(expected_header)} cells, "
                    f"got {len(cells)}: {cells} "
                    f"(hint: does a value contain a comma? cell values must be comma-free - use '.' inside dtype notation, "
                    f"e.g. Decimal(12.2) not Decimal(12,2), and '|' between multi-values)"
                )
            rows.append((lineno, cells))
    if not header_seen:
        raise ValueError(f"{p}: no header row found")
    return rows


def _parse_flags(cell: str) -> dict:
    """Parse 'k=v|k2|k3=v3' policy_flags into a dict."""
    if not cell:
        return {}
    flags: dict = {}
    for part in cell.split(CELL_SEPARATOR):
        if "=" in part:
            k, v = part.split("=", 1)
            flags[k.strip().lower()] = v.strip()
        elif part:
            flags[part.lower()] = True
    return flags


def _check_master_row(path, lineno, cells):
    (folder, conn, schema, table, seq, column, dtype, *_rest) = cells
    if not (folder and conn and schema and table and column and dtype):
        raise ValueError(f"{path}:{lineno}: table-level identity cells cannot be empty")
    try:
        int(seq)
    except (TypeError, ValueError):
        raise ValueError(f"{path}:{lineno}: column_seq must be an integer")


def _insert_master_row(
    master,
    path,
    lineno,
    folder,
    conn,
    schema,
    table,
    seq,
    column,
    dtype,
    description,
    flags,
):
    key = f"{folder}.{table}".lower()
    entry = master.setdefault(
        key,
        {
            "columns": {},
            "descriptions": {},
            "flags": {},
            "connection": conn,
            "schema": schema,
        },
    )
    col = column.lower()
    if col in entry["columns"]:
        raise ValueError(f"{path}:{lineno}: duplicate column '{col}' for '{key}'")
    entry["columns"][col] = dtype.lower()
    entry["descriptions"][col] = description or None
    entry["flags"][col] = _parse_flags(flags)


def load_schema_master(
    auto_path: str | Path, ad_path: str | Path | None = None
) -> dict:
    """Load and merge auto (generated) + ad (hand-maintained) master CSVs.

    auto_path is required. ad_path optional (absent -> no AD tables).
    STRICT RULE: a table key may exist in ONE file only. Duplication
    raises - it means two owners for one table.

    Returns: { "<folder>.<table>" -> {"columns": {...},
               "descriptions": {...}, "flags": {...},
               "connection": str, "schema": str} }
    """
    master = {}
    # -- auto file --
    rows = _read_registry_csv(auto_path, SCHEMA_MASTER_COLUMNS, required=True)
    assert rows is not None

    for lineno, cells in rows:
        (folder, conn, schema, table, seq, column, dtype, description, flags) = cells
        _check_master_row(auto_path, lineno, cells)
        _insert_master_row(
            master,
            auto_path,
            lineno,
            folder,
            conn,
            schema,
            table,
            seq,
            column,
            dtype,
            description,
            flags,
        )

    # -- ad file: merge with disjointness check --
    if ad_path is not None:
        ad_rows = _read_registry_csv(ad_path, SCHEMA_MASTER_COLUMNS, required=False)
        if ad_rows is not None:
            for lineno, cells in ad_rows:
                (
                    folder,
                    conn,
                    schema,
                    table,
                    seq,
                    column,
                    dtype,
                    description,
                    flags,
                ) = cells
                _check_master_row(ad_path, lineno, cells)
                key = f"{folder}.{table}".lower()
                if key in master:
                    raise ValueError(
                        f"table '{key}' exists in BOTH {auto_path} and "
                        f"{ad_path} - remove it from one of them"
                    )
                _insert_master_row(
                    master,
                    ad_path,
                    lineno,
                    folder,
                    conn,
                    schema,
                    table,
                    seq,
                    column,
                    dtype,
                    description,
                    flags,
                )
    return master


def load_table_rules(path: str | Path) -> dict | None:
    """Load the curated table rules CSV. OPTIONAL (D3).

    Missing file -> None (caller degrades visibly: no dedup/sort).
    Malformed -> raises. Dedup cells reuse parse_dedup_spec grammar;
    multi-value cells split on '|'.

    Returns: { "<folder>.<table>" (lowercased) ->
                 {"dedup": parsed_spec | None,
                  "sort_cols": [col, ...],
                  "raw_dedup": str} }
    """
    rows = _read_registry_csv(path, TABLE_RULES_COLUMNS, required=False)
    if rows is None:
        return None

    rules: dict = {}
    for lineno, (folder, table, dedup_cell, sort_cell) in rows:
        key = f"{folder}.{table}".lower()
        if key in rules:
            raise ValueError(f"{path}:{lineno}: duplicate rules entry for '{key}'")

        dedup_parsed = None
        if dedup_cell:
            spec = dedup_cell  # default: single token ('all'/'none')
            if CELL_SEPARATOR in dedup_cell:
                spec = [c for c in dedup_cell.split(CELL_SEPARATOR)]
            elif dedup_cell.strip().lower() in ("all", "none"):
                spec = dedup_cell.strip()
            else:
                spec = [dedup_cell.strip()]
            dedup_parsed = parse_dedup_spec(spec)  # raises on typos

        sort_spec = parse_sort_spec(sort_cell)

        rules[key] = {
            "dedup": dedup_parsed,
            "sort_spec": sort_spec,
            "sort_cols": [c for c, _d in sort_spec],
            "raw_dedup": dedup_cell,
        }

    return rules


def _reject_retired_keys(cfg: dict) -> None:
    """Config keys that moved elsewhere (e.g. dedup -> table_rules_oracle_to_stg.csv)
    must fail loudly if they reappear - silent ignore is drift."""
    offenders = [
        (i, k)
        for i, t in enumerate(cfg.get("tables", []))
        for k in RETIRED_TABLE_KEYS
        if k in t
    ]
    if offenders:
        detail = ", ".join(f"tables[{i}].{k}" for i, k in offenders)
        raise ValueError(
            f"retired config key(s) present: {detail}. "
            f"These now live in the env folder's stg/extractors/table_rules_oracle_to_stg.csv - remove them "
            f"from config yaml."
        )


def refuse_legacy_registry_csvs(env_folder: Path) -> None:
    """T-010 B-005 (J-085): migration safety for the CSV home move.

    Owner ruling 2026-12-17/18 (IMPL-005): ``stg/extractors/`` IS the
    contracted home for the registry CSVs (schema_master_*, table_rules_*);
    the runtime resolvers already read from there. A CSV found at the
    LEGACY location (the ``stg/`` root) means a stale copy from before
    the move - it refuses LOUDLY, naming the file and the contracted
    home (house pattern: the drift becomes visible, never silent).

    Args:
        env_folder: the ACTIVE environment folder (e.g. config/development).

    Raises:
        ValueError: naming every legacy CSV found and the contracted home.
    """
    stg = Path(env_folder) / "stg"
    if not stg.is_dir():
        return
    legacy = sorted(
        p.name
        for p in stg.iterdir()
        if p.is_file()
        and p.suffix == ".csv"
        and (p.name.startswith("schema_master_") or p.name.startswith("table_rules_"))
    )
    if legacy:
        raise ValueError(
            "legacy registry CSV location: "
            + ", ".join(legacy)
            + f" found in {stg} - the contract places the registry CSVs in "
            f"{stg / 'extractors'}; move them there (the runtime and the "
            f"generator read from there)"
        )


def validate_rules_references(schema_master: dict, rules: dict | None) -> None:
    """Every rules column (dedup keys, sort columns) must exist in the master.

    Strict fail (D4) - typo'd rules stop the run BEFORE any connection opens.
    A rules entry for a table absent from the master also raises: that pair
    is unresolvable, not merely stale.
    """
    if not rules:
        return
    problems = []
    for key, rule in rules.items():
        entry = schema_master.get(key)
        if entry is None:
            problems.append(f"table_rules entry '{key}' not in schema master")
            continue
        available = set(entry["columns"])
        mode = rule["dedup"]["mode"] if rule["dedup"] else "none"
        if mode in ("include", "exclude"):
            missing = [c for c in rule["dedup"]["columns"] if c not in available]
            if missing:
                problems.append(f"{key}: dedup column(s) {missing} not in master")
        for c, _direction in rule["sort_spec"]:
            if c not in available:
                problems.append(f"{key}: sort column '{c}' not in master")

    if problems:
        raise ValueError(
            "table_rules references unknown columns:\n  - " + "\n  - ".join(problems)
        )


def validate_master_vs_config(cfg: dict, schema_master: dict, source_type: str) -> None:
    """Master-CSV table-level fields must match config.yaml. Strict fail.

    Only checks tables whose connection type is `source_type` - the master
    CSV is per-extractor (each extractor validates its own subset).
    A config-side rename (connection/schema) without master regeneration
    is drift the pipeline must refuse to paper over.
    """
    problems = []
    for t in cfg["tables"]:
        conn = cfg["connections"].get(t["connection"], {})
        if conn.get("type") != source_type:
            continue
        key = f"{conn['folder']}.{t['name']}".lower()
        entry = schema_master.get(key)
        if entry is None:
            problems.append(
                f"configured table '{key}' absent from master CSV "
                f"- run: python -m dpl.stg.lib.generate_schemas --force"
            )
            continue
        if entry["connection"].lower() != t["connection"].lower():
            problems.append(
                f"{key}: connection is '{t['connection']}' in "
                f"config but '{entry['connection']}' in master"
            )
        if entry["schema"].lower() != t["schema"].lower():
            problems.append(
                f"{key}: schema is '{t['schema']}' in config "
                f"but '{entry['schema']}' in master"
            )
    if problems:
        raise ValueError(
            "master CSV inconsistent with config.yaml:\n  - " + "\n  - ".join(problems)
        )


# ---------------------------------------------------- pending ledger (D5)


def _atomic_write_yaml(path: Path, data: dict) -> None:
    """tmp + os.replace - the tree's atomic-write discipline (C1-HEALTH-007;
    same pattern as vault_ops). A crashed write must never leave a torn
    pending ledger behind: every other writer in the tree replaces
    atomically; these two sites were the outliers.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def read_pending(path: str | Path | None = None) -> dict:
    """Read config/_pending.yaml (or an explicit path). Empty if absent."""
    p = Path(path) if path else PENDING_FILE
    if not p.exists():
        return {}
    return yaml.safe_load(p.read_text()) or {}


def update_pending(findings: list[dict], path: str | Path | None = None) -> dict:
    """Record undocumented-column findings; bump counters.

    findings: [{"folder": ..., "table": ..., "column": ...}, ...]
    Entries persist until reconcile_pending clears them (i.e. until the
    column appears in a regenerated master CSV).
    """
    pending = read_pending(path)
    today = date.today().isoformat()
    for f in findings:
        key = f"{f['folder']}.{f['table']}.{f['column']}".lower()
        e = pending.get(key, {"first_seen": today, "occurrences": 0})
        e["last_seen"] = today
        e["occurrences"] += 1
        pending[key] = e
    # C1-HEALTH-007: atomic write (and the conditional-expression-as-
    # statement is gone - an explicit target, one writer).
    _atomic_write_yaml(Path(path) if path else PENDING_FILE, pending)
    return pending


def reconcile_pending(schema_master: dict, path: str | Path | None = None) -> list[str]:
    """Drop ledger entries whose column now exists in the master CSV.

    Returns the resolved keys - the 'you finished something' report.
    Call after every master regeneration.
    """
    pending = read_pending(path)
    resolved = []
    for key in list(pending):
        table_key, _, column = key.rpartition(".")
        entry = schema_master.get(table_key)
        if entry and column in entry["columns"]:
            del pending[key]
            resolved.append(key)
    if resolved or pending:
        _atomic_write_yaml(Path(path) if path else PENDING_FILE, pending)
    return resolved


# -------------------------------------------------------------- validators


def validate_config_folders(cfg: dict) -> None:
    """Validate folders are unique across connections and safe path segments.

    Raises ValueError on first violation so the pipeline doesn't proceed with
    broken config. Mutates cfg['folder_validated'] = True on success.
    """
    # A failed load upstream delivers cfg=None here; refuse cleanly
    # instead of crashing with a TypeError (wrapper incident 2026-11-05).
    if not isinstance(cfg, dict) or not isinstance(cfg.get("connections"), dict):
        raise ValueError(
            "config is missing or invalid (load_config failed upstream) - "
            "fix the config error reported in the log before running"
        )

    folders_seen: dict[str, str] = {}  # folder -> connection_name

    for conn_name, conn_cfg in cfg["connections"].items():
        folder = conn_cfg["folder"]

        # Safe-path-segment check
        _valid_folder_segment(folder)

        # Uniqueness check
        if folder in folders_seen:
            raise ValueError(
                f"Duplicate folder '{folder}' declared for connections "
                f"'{folders_seen[folder]}' and '{conn_name}'. "
                "Each connection must have a unique folder."
            )
        folders_seen[folder] = conn_name

    cfg["folder_validated"] = True


# secrets/ may hold ONLY the vault files and the machine-managed dirs.
# Anything else is treated as a suspected plaintext password file and
# stops the run before any connection is opened (2026-11-05 policy).
# PT-048: the staging key bin (stg_keys-<env>.bin) is machine-managed
# alongside the vaults - accepted by PATTERN, not a frozen name, so the
# validator never needs the environment resolver (no import-time
# coupling, no circular import) and any environment's bin passes.


def table_collision_check(cfg: dict) -> None:
    """Detect tables with same (folder, table_name) → silent overwrite risk.

    Raises ValueError on collision. Caller (extractor) invokes this once at
    startup before opening any connections.
    """
    seen: dict[str, str] = {}  # "(folder,table)" -> "connection.schema.name"

    for table_cfg in cfg["tables"]:
        conn_name = table_cfg["connection"]
        try:
            folder = cfg["connections"][conn_name]["folder"]
        except KeyError:
            raise ValueError(
                f"Connection '{conn_name}' in table '{table_cfg['name']}' not found"
            )

        table_key = f"{folder}:{table_cfg['name'].lower()}"
        if table_key in seen:
            raise ValueError(
                f"Table collision: '{seen[table_key]}' and "
                f"'{conn_name}.{table_cfg['schema']}.{table_cfg['name']}' both "
                f"map to folder '{folder}'/table '{table_cfg['name']}'. "
                "Rename one table or use a different folder for its connection."
            )
        seen[table_key] = f"{conn_name}.{table_cfg['schema']}.{table_cfg['name']}"


# ------------------------------------------------------------------- loaders
