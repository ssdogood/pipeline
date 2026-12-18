# dpl/stg/extractors/ad_to_stg.py
"""Active Directory extractor - glue between ldap_connect, writer, and manifests.

Usage:
    python -m dpl.stg.extractors.ad_to_stg                    # run all, skip if exists
    python -m dpl.stg.extractors.ad_to_stg --force           # run all, ignore skips
    python -m dpl.stg.extractors.ad_to_stg --tables subd_users
    python -m dpl.stg.extractors.ad_to_stg --force --tables subd_users,subd_groups

Manifests: written by extract_all() to settings.paths.runs_root as <runs_root>/<date>/<folder>/_manifest_<run_id>.json (archive location).
Envelope carries run-level fields (run_id, profile, times, status,
pending_tables) so history can be rebuilt from files alone. Contract mirrors dpl.stg.extractors.oracle_to_stg exactly.

Declared schema (M3/M5):
    The master CSV (config/<env>/stg/extractors/schema_master_ad_to_stg.csv)
    is the SINGLE source of truth for column names, order and dtypes. It is
    loaded once per run, cross-checked against the config YAML, and drives
    both the LDAP attribute request list and the constructed DataFrame dtypes.

MV child tables:
    Columns flagged 'mv=child' in the master's policy_flags are requested
    from LDAP but NOT written to the parent parquet. Each becomes its own
    child table '<parent>_<attr>' with columns (objectguid, value), one
    row per multi-value element. Parent and children are fed from the SAME
    paged search - one LDAP pass, both always consistent.

    Child marker identities (T-010 B-002, J-083):
    The AD pipe yaml may declare, per table,
    child_ids: {<child_table_name>: <dpl_table_child_id>} - the SINGLE
    declared source of .ready marker identities for child tables (parent
    identity: dpl_table_id). Absent child_ids = no child markers declared
    (truthful absence, never reconstructed). Validation at prepare:
    values share the parent identity namespace (grammar + cross-pipe
    uniqueness, validate_dpl_table_ids); the KEY set must equal the
    parent's STRUCTURALLY derived child set (its own mv=child flags),
    checked here by _validate_child_ids.

AD-specific conventions (differ from Oracle deliberately):
    - values are CASE-PRESERVED (SMTP prefixes, DNs, display names);
    transforms are empty - the writer never uppercases AD data.
    - column names are lowercase; LDAP returns attribute keys in server
    casing (sAMAccountName, objectGUID), mapped case-insensitively.
    - LDAP omits empty attributes from entries entirely; absent
    attributes are filled with None so the declared schema holds.

Logging: dpl.logging - "dpl.ad_to_stg". Every per-table line carries run_id= and table= context, so one table's story can be isolated with grep.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from dpl import secrets as pass_mgr
from dpl.common import asof, schedule
from dpl.common.contract import landing_dir, make_run_id, runs_dir
from dpl.common.pause import (
    PAUSED,
    describe,
    lifted_by_override,
    manifest_fields,
    state_for,
    validate_pause_declarations,
)
from dpl.connectors.ldap_connect import LDAP_CONFIG_SCHEMA, connect, iter_paged
from dpl.connectors.session_pool import run_folder_tables
from dpl.env.environment import resolve_environment
from dpl.env.loader import load_config, load_settings
from dpl.logging import get_run_logger, setup_logging
from dpl.secrets.layout import validate_secrets_layout
from dpl.stg.lib import missed_days
from dpl.stg.lib.handoff import emit_table_marker
from dpl.stg.lib.layout import write_manifest
from dpl.stg.lib.registry import (
    FAILURE_STATUSES,
    load_schema_master,
    load_table_rules,
    refuse_legacy_registry_csvs,
    table_collision_check,
    validate_config_folders,
    validate_master_vs_config,
    validate_rules_references,
)
from dpl.stg.lib.write_parquet import ParquetWriter, classify_session_error

__func_msg__ = {
    "name": "ad extractor",
    "invocation": "(internal module, not a command)",
    "category": "extraction",
    "purpose": ("Extract Active Directory/LDAP entries → staging layer"),
}

log = get_run_logger("dpl.ad_to_stg")

CONFIG_FILE = "<env-folder>/stg/ad_to_stg.yaml"
SETTINGS_FILE = "<env-folder>/settings.yaml"

# PT-040 4f: registry paths resolved from the ACTIVE env folder at
# call time (the constants remain as documentation hints only).
MASTER_AUTO = "<env-folder>/stg/schema_master_ad_to_stg.csv"
RULES_CSV = "<env-folder>/stg/table_rules_ad_to_stg.csv"


def _master_auto() -> str:
    return str(
        resolve_environment().folder
        / "stg"
        / "extractors"
        / "schema_master_ad_to_stg.csv"
    )


def _rules_csv() -> str:
    return str(
        resolve_environment().folder
        / "stg"
        / "extractors"
        / "table_rules_ad_to_stg.csv"
    )


# Which connection *type* this extractor handles - selection is by type, # never by connection name (same rule as oracle_to_stg).
SOURCE_TYPE = "ldap"

# Entries buffered in plain dicts before one DataFrame is built and # appended - keeps DuckDB insert count sane while staying memory-bounded # (buffers flush long before page accumulation matters).
ENTRY_FLUSH = 500

# Child-table frame schema: (join key, value) - always these two columns.
CHILD_SCHEMA: dict[str, type[pl.DataType]] = {"objectguid": pl.Utf8, "value": pl.Utf8}

_PL_DTYPES = {
    "utf8": pl.Utf8,
    "int64": pl.Int64,
    "float64": pl.Float64,
    "boolean": pl.Boolean,
    "date": pl.Date,
}


def _resolve_dtype(dt: str) -> type[pl.DataType]:
    """Master CSV dtype string -> Polars DataType (unknown -> Utf8)."""
    return _PL_DTYPES.get(dt.strip().lower(), pl.Utf8)


def _cell(v: Any) -> str | None:
    """Normalize one attribute value for a Utf8 column.

    None stays None; lists (unexpected on a parent single-value column)
    are pipe-joined rather than crashing; everything else str()'d.
    """
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        return "|".join(str(x) for x in v if x is not None)
    return str(v)


def _flag_is_mv_child(fl: Any) -> bool:
    """True when one column's parsed policy_flags marks it mv=child.

    The loader parses policy_flags into nested structures, so accept the
    shapes it plausibly produces rather than assuming one: {'mv':'child'},
    {'mv=child': True}, 'mv=child', or a list of any of those.
    """
    if not fl:
        return False
    if isinstance(fl, str):
        return "mv=child" in fl.lower().replace(" ", "")
    if isinstance(fl, dict):
        for k, v in fl.items():
            kl = str(k).lower().replace("_", " ").replace("=", " ")
            if "mv" in kl and "child" in kl:
                return True
            if kl.strip() == "mv" and str(v).lower() == "child":
                return True
        return False
    if isinstance(fl, (list, tuple, set)):
        return any(_flag_is_mv_child(x) for x in fl)
    return False


def _mv_columns_for(entry: dict) -> list[str]:
    """Column names flagged mv=child in a master entry's flags dict."""
    flags = entry.get("flags") or {}
    if not isinstance(flags, dict):
        return []
    return [col for col, fl in flags.items() if _flag_is_mv_child(fl)]


def _validate_child_ids(cfg: dict, schema_master: dict) -> None:
    """T-010 B-002 (J-083, DD-002): the STRUCTURAL child_ids contract.

    Per AD-pipe table, a declared `child_ids` mapping's KEY set must
    equal the parent's expected child set derived STRUCTURALLY from the
    master's own mv=child policy flags (expected child table name =
    <parent_table_name>_<flagged_attr>, the house convention the master
    follows). Lexical prefix scanning is banned: a parent whose name is a
    prefix of a sibling's (`users` + `users_groups`) would misfire there;
    flags cannot. Absent `child_ids` = no child markers declared -
    absence is truthful, never reconstructed (DD-002 rule 4). Value
    grammar/uniqueness belongs to the one namespace validator
    (extraction_config.validate_dpl_table_ids), not here.

    Raises:
        ValueError: naming the table and the offending keys when a
            declaration is malformed or diverges from the master's flags.
    """
    problems: list[str] = []
    for t in cfg["tables"]:
        conn_cfg = cfg["connections"].get(t["connection"], {})
        if conn_cfg.get("type") != SOURCE_TYPE:
            continue
        declared = t.get("child_ids")
        if declared is None:
            continue  # absence = no child markers declared (rule 4)
        if not isinstance(declared, dict):
            problems.append(
                f"table '{t['name']}': 'child_ids' must be a mapping "
                f"{{<child_table_name>: <dpl_table_child_id>}}, got "
                f"{declared!r}"
            )
            continue
        key = f"{conn_cfg['folder']}.{t['name']}".lower()
        entry = schema_master.get(key)
        mv_attrs = _mv_columns_for(entry) if isinstance(entry, dict) else []
        expected = {f"{t['name'].lower()}_{attr}".lower() for attr in mv_attrs}
        got = {str(k).lower() for k in declared}
        missing = sorted(expected - got)
        extra = sorted(got - expected)
        if missing or extra:
            detail: list[str] = []
            if missing:
                parent = t["name"].lower()
                missing_attrs = sorted(
                    attr for attr in mv_attrs if f"{parent}_{attr}".lower() in missing
                )
                detail.append(f"missing keys for mv=child attributes {missing_attrs}")
            if extra:
                detail.append(f"orphan keys not backed by any mv=child flag: {extra}")
            problems.append(
                f"table '{t['name']}': child_ids diverges from the master's "
                f"mv=child flags - {'; '.join(detail)}"
            )
    if problems:
        raise ValueError(
            "child_ids declarations inconsistent with the master's "
            "mv=child flags:\n  - " + "\n  - ".join(problems)
        )


def _check_exists(
    settings: dict,
    cfg: dict,
    load_date: date,
    conn_name: str,
    table_name: str,
    child_names: list[str],
) -> Path | None:
    """Return the destination dir if parent AND every child is published.

    Children ride with the parent: a partial parent-without-children state
    does NOT count as done, so a retry repairs the missing half.
    """
    folder = cfg["connections"][conn_name]["folder"]
    dest_dir = landing_dir(settings["paths"]["landing_root"], load_date, folder)
    for name in [table_name] + child_names:
        table_dir = dest_dir / name.lower()
        if not any(table_dir.glob(f"{name.lower()}-*.parquet")):
            return None
    return dest_dir


def _build_stats(
    table_cfg: dict[str, Any],  # T-006 B-003: aligned with the oracle
    # extractor's convention (G1-TEST-002: bare dict resolves to
    # dict[Unknown, Unknown] under pyright strict)
    load_date: date,
    status: str,
    rows_read: int = 0,
    rows_written: int = 0,
    duration_sec: float = 0.0,
    error: str | None = None,
    output_path: str | None = None,
    children: dict[str, int] | None = None,
    anchor_date: date | None = None,
    verification_passed: bool | None = None,
    compression: str | None = None,
) -> dict[str, Any]:
    """Assemble a manifest-ready stats entry for one table.

    PT-015 (B5): with the folder's anchor_date, the entry carries the
    table's as-of story: declared type + coverage statement from
    asof.coverage_statement. MIRROR of oracle (R4). Recorded for
    EVERY status - including not_scheduled/paused/skipped - so the
    manifest states what the batch WOULD have covered. Additive:
    absent only when no anchor is passed.

    DD-007 (T-003 B-006): compression forwarded from the writer's
    stats per published table - additive like verification_passed
    (MIRROR of oracle, R4): absent when nothing was published.
    """
    stats: dict[str, Any] = {
        "connection": table_cfg["connection"],
        "schema": table_cfg["schema"],
        "name": table_cfg["name"],
        "load_date": load_date.isoformat(),
        "status": status,
        "rows_read": rows_read,
        "rows_written": rows_written,
        "duration_sec": round(duration_sec, 2),
        "output_path": output_path,
        "error": error,
    }
    if children:
        stats["child_tables"] = children
        stats["child_rows_written"] = sum(children.values())
    # PT-048 (R-14): MIRROR of oracle's stamp. Absence is MEANINGFUL -
    # absent when nothing was published; present (true|false) only
    # when every writer in this table's unit (parent + children)
    # actually published and verified.
    if verification_passed is not None:
        stats["verification_passed"] = verification_passed
    if compression is not None:
        stats["compression"] = compression
    if anchor_date is not None:
        table_type = asof.validate_table_type(
            table_cfg.get("type"),
            f"[{table_cfg['connection']}] table {table_cfg['name']}",
        )
        stats["type"] = table_type
        window = 1
        if table_type == "transaction":
            window = asof.validate_window_days(
                table_cfg.get("window_days"),
                f"[{table_cfg['connection']}] table {table_cfg['name']}",
            )
        cov = asof.coverage_statement(table_type, anchor_date, window)
        cov_from = cov["from"]
        cov_to = cov["to"]
        stats["coverage_kind"] = cov["kind"]
        stats["coverage_from"] = (
            cov_from.isoformat() if isinstance(cov_from, date) else None
        )
        stats["coverage_to"] = cov_to.isoformat() if isinstance(cov_to, date) else None
    return stats


def _declared_schema_for(
    schema_master: dict, folder: str, table_name: str
) -> tuple[dict[str, type[pl.DataType]], list[str]]:
    """Resolve the master's dtypes + MV columns for one table.

    Returns (declared_dtypes, mv_child_columns) - the latter drawn from
    policy_flags, NOT dtype.
    Raises ValueError when the table is absent from the master.
    """
    key = f"{folder}.{table_name}".lower()
    entry = schema_master.get(key)
    if entry is None:
        raise ValueError(
            f"table '{key}' not in schema master - edit {MASTER_AUTO} and add the table"
        )
    declared = {col: _resolve_dtype(dt) for col, dt in entry["columns"].items()}
    return declared, _mv_columns_for(entry)


def _rules_for(rules: dict | None, folder: str, table_name: str) -> dict:
    """Rules entry for one table; empty entry when absent (silent degrade)."""
    if rules is None:
        return {"dedup": None, "sort_spec": []}
    return rules.get(
        f"{folder}.{table_name}".lower(),
        {"dedup": None, "sort_spec": []},
    )


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _task_for(
    cfg: dict,
    settings: dict,
    table_cfg: dict,
    load_date: date,
    force: bool,
    schema_master: dict | None,
    rules: dict | None,
    run_id: str,
    pos: int | None = None,
    total: int | None = None,
    paused_override: bool = False,
    anchor_date: date | None = None,
):
    """Build the per-table task for the folder worker (B1).

    The returned callable takes the LIVE folder-session connection and
    performs exactly ONE attempt: fresh writer, fresh generator (the
    write_parquet retry contract). On any failure it RAISES - the
    worker's health gate classifies (session vs data), resets the
    session only when transport broke, and retries per the connection's
    configured knobs. Skip-check runs first and needs no connection.

    PT-014: paused_override is the --paused-table flag, threaded from
    the wrapper; False on every cron nightly. All pause intelligence
    lives in dpl.common.pause (lifted_by_override) - this extractor only
    consumes its verdicts.
    """
    table_name = table_cfg["name"]
    search_base = table_cfg["search_base"]
    search_filter = table_cfg["filter"]
    conn_name = table_cfg["connection"]
    folder = cfg["connections"][conn_name]["folder"]
    page_size = cfg["connections"][conn_name].get("page_size", 500)

    tlog = get_run_logger("dpl.ad_to_stg", run_id=run_id, table=table_name)

    # PT-014: resolve pause state for this table. All intelligence
    # lives in dpl.common.pause: folder-level block dominates table-level;
    # --paused-table lifts a table-level pause for THIS run only and
    # can never lift a folder-level one.
    paused_state, pause_norm, _was_lifted = lifted_by_override(
        table_cfg, cfg["connections"].get(conn_name), paused_override
    )
    pause_line = describe(paused_state, pause_norm) if pause_norm is not None else ""
    pause_fields = {}
    if paused_state == PAUSED:
        # pyrefly narrowing: PAUSED implies a governing block exists
        assert pause_norm is not None
        pause_fields = manifest_fields(pause_norm)

    def attempt(conn):
        """One attempt on the open session. Returns stats; raises on failure."""
        start = time.time()

        if pos is not None:
            # PT-029: per-table start line restored at its new home -
            # counter is the table's fixed config position; mirrors
            # oracle_to_stg's attempt() exactly.
            tlog.info("[%s %d/%d] extracting...", folder, pos, total)

        # PT-014: pause check runs FIRST - before the declared-schema
        # resolution, the skip-check, and the force branch. Needs no
        # connection. Pause outranks profile-force; only --paused-table
        # lifts it, and only for this manual run (the wrapper's flag
        # rides the same 'paused_override' path, absent for cron).
        if paused_state == PAUSED:
            tlog.info("%s", pause_line)
            paused_stats = _build_stats(
                table_cfg, load_date, "paused", anchor_date=anchor_date
            )
            paused_stats.update(pause_fields)
            return paused_stats

        # --- declared schema: the master CSV is the authority (M3/M5) ---
        # ValueError here is data-class: no retry, table fails - same
        # net behavior as the old no-retry early return.
        if schema_master is None:
            raise ValueError("schema master not supplied")
        declared, mv_columns = _declared_schema_for(schema_master, folder, table_name)

        parent_cols = [c for c in declared if c not in mv_columns]
        ldap_attributes = list(declared.keys())

        child_names = {mv: f"{table_name.lower()}_{mv}" for mv in mv_columns}

        if not force:
            existing_dir = _check_exists(
                settings,
                cfg,
                load_date,
                conn_name,
                table_name,
                list(child_names.values()),
            )
            if existing_dir:
                tlog.info("skipping (%s exists)", existing_dir)
                return _build_stats(
                    table_cfg, load_date, "skipped", anchor_date=anchor_date
                )

        rule = _rules_for(rules, folder, table_name)
        dedup_parsed = rule.get("dedup")
        sort_spec = rule.get("sort_spec") or []

        # PT-048 B2: verification failure of the parent OR any child
        # writer purges that writer's parts (writer-owned) and raises;
        # the whole-table retry unit is this extraction (parent +
        # children re-extract together via the existing gate). Children
        # of a failed verification retry with the parent - AD pulls once
        # from LDAP and splits; children cannot re-extract alone.
        with ExitStack() as stack:
            pw = stack.enter_context(
                ParquetWriter(
                    settings,
                    source=folder,
                    table=table_name.lower(),
                    load_date=load_date,
                    transforms={},  # AD: case-preserved, no cleanse
                    dedup_columns=dedup_parsed,
                    sort_spec=sort_spec,
                    run_id=run_id,
                )
            )
            # child writers: own rules row, own dedup/sort
            cws: dict[str, Any] = {}
            for mv, cname in child_names.items():
                crule = _rules_for(rules, folder, cname)
                cws[mv] = stack.enter_context(
                    ParquetWriter(
                        settings,
                        source=folder,
                        table=cname,
                        load_date=load_date,
                        transforms={},
                        dedup_columns=crule.get("dedup"),
                        sort_spec=crule.get("sort_spec") or [],
                        run_id=run_id,
                    )
                )

            parent_buf: list[dict[str, Any]] = []
            child_bufs: dict[str, list[dict[str, Any]]] = {mv: [] for mv in mv_columns}

            def _flush() -> None:
                if parent_buf:
                    pw.append(
                        pl.from_dicts(
                            parent_buf, schema={c: declared[c] for c in parent_cols}
                        )
                    )
                    parent_buf.clear()
                for mv, buf in child_bufs.items():
                    if buf:
                        cws[mv].append(pl.from_dicts(buf, schema=CHILD_SCHEMA))
                        buf.clear()

            for entry in iter_paged(
                conn, search_base, search_filter, ldap_attributes, page_size=page_size
            ):
                # case-insensitive: server casing -> master lowercase
                low = {k.lower(): v for k, v in (entry or {}).items()}
                guid = _cell(low.get("objectguid"))

                parent_buf.append({c: _cell(low.get(c)) for c in parent_cols})
                for mv in mv_columns:
                    vals = low.get(mv)
                    if vals is None or guid is None:
                        continue
                    if not isinstance(vals, (list, tuple)):
                        vals = [vals]
                    for v in vals:
                        if v is not None:
                            child_bufs[mv].append({"objectguid": guid, "value": str(v)})
                if len(parent_buf) >= ENTRY_FLUSH:
                    _flush()

            _flush()

            parent_stats = pw.close()
            # PT-048: retain each child's full close stats - the table's
            # verification outcome is the CONJUNCTION over the whole
            # extraction unit (parent + every child). A child that
            # published nothing contributes vacuous True (absence
            # semantics); any False poisons the whole entry, matching
            # the whole-table retry unit.
            child_closes = {mv: cws[mv].close() for mv in mv_columns}
            child_stats = {
                child_names[mv]: child_closes[mv].get("rows_written", 0)
                for mv in mv_columns
            }
            all_verified = all(
                d.get("verification_passed", True)
                for d in (parent_stats, *child_closes.values())
            )

            tlog.info(
                "completed (%d rows, %d child rows, %.1fs)",
                parent_stats.get("rows_written", 0),
                sum(child_stats.values()) if child_stats else 0,
                time.time() - start,
            )
            return _build_stats(
                table_cfg,
                load_date,
                "extracted",
                rows_read=parent_stats.get("rows_read", 0),
                rows_written=parent_stats.get("rows_written", 0),
                duration_sec=time.time() - start,
                output_path=parent_stats.get("output_dir"),
                children=child_stats,
                anchor_date=anchor_date,
                verification_passed=all_verified,
                compression=parent_stats.get("compression"),
            )

    return attempt


def prepare_run(
    cfg: dict[str, Any],  # T-006 B-003: bare-dict alignment (G1-TEST-002)
    settings: dict[str, Any],  # T-006 B-003: bare-dict alignment
    only_tables: list[str] | None = None,
    run_id: str = "-",
    paused_override: bool = False,
    only_connection: str | None = None,
    ignore_schedule: bool = False,
) -> dict[str, Any]:
    """Run head carved out of extract_all (Phase 4 C1).

    Mirrors oracle_to_stg.prepare_run: guards, vault init, master and
    rules load/validation, table selection, folder grouping - the
    everything-before-any-bind step. The wrapper (C2) calls this
    once per pipe, then schedules folders via extract_folder.

    Returns the run context (started_at, by_folder, schema_master,
    rules) - same keys as the Oracle extractor, by contract.
    """
    rlog = get_run_logger("dpl.ad_to_stg", run_id=run_id)

    started_at = _utc_now_iso()

    # --- guards: fail loudly before opening anything ---
    validate_config_folders(cfg)
    table_collision_check(cfg)
    validate_secrets_layout()

    # Vault init (PT-040 4a): the vault config comes from the ACTIVE
    # environment folder; idempotent, so sharing a process with the
    # Oracle extractor is fine. B-011d: pass_mgr.yaml lives in the
    # env folder's secrets/ home (C-03a) - the pre-B-011 flat path
    # fed init() the wrong parent-parent and silently wrecked the
    # wrapper's correct init on extraction machines (CR-014).
    pass_mgr.init(resolve_environment().folder / "secrets" / "pass_mgr.yaml")

    # --- master CSV: load once, cross-check against config, then it rules ---
    # T-010 B-005 (J-085): migration safety - a registry CSV at the
    # LEGACY stg/ root refuses loudly, naming the file + contracted home.
    refuse_legacy_registry_csvs(resolve_environment().folder)

    schema_master = load_schema_master(_master_auto())
    validate_master_vs_config(cfg, schema_master, SOURCE_TYPE)
    # T-010 B-002 (J-083): the structural child_ids contract - declared
    # keys must equal the parents' mv=child-flag-derived child set.
    _validate_child_ids(cfg, schema_master)
    rules = load_table_rules(_rules_csv())
    validate_rules_references(schema_master, rules)

    rlog.info("schema master loaded: %d table(s)", len(schema_master))

    # PT-014: every declared pause block, both levels, loudly
    # validated here FIRST (named errors; the yaml-load schema already
    # refused structural garbage - this adds the owner's name).
    validate_pause_declarations(cfg)

    # PT-032 (B1): schedule lives at CONNECTION level only. A
    # table-level schedule: is refused loudly (REQ-032-9) - feeds
    # with different cadences belong in separate connection
    # entries. Connection blocks themselves are validated when the
    # due-today decider runs (B3); here we guard the placement.
    for t in cfg["tables"]:
        if "schedule" in t:
            raise ValueError(
                f"table '{t['name']}' (connection "
                f"'{t['connection']}') declares a table-level "
                f"'schedule' - schedule is a connection-level key "
                f"(REQ-032-9); feeds with different cadences belong "
                f"in separate connection entries"
            )

    # PT-015 (B2): as_of + type/window_days validation. Universal
    # contract (operator ruling 2026-11-25: dev/test break-once is
    # DELIBERATE - production ships clean): every table declares
    # type; transaction tables declare window_days (= the width the
    # QUERY pulls); as_of is connection-level only (table-level is
    # refused). Absent as_of at connection level = T-0 + loud warning
    # per run (REQ-015-3) - the warning fires here, once per
    # connection per run, before extraction starts.
    for conn_name, conn_cfg in cfg["connections"].items():
        if conn_cfg.get("type") != SOURCE_TYPE:
            continue
        if "as_of" in conn_cfg:
            tctx = f"pipe ad connection '{conn_name}'"
            asof.validate_as_of(conn_cfg["as_of"], tctx)
        else:
            rlog.warning(
                "connection '%s' declares no 'as_of' - assuming T-0 "
                "(live snapshot as of extraction); write 'as_of: T-0' "
                "in the yaml to silence this warning",
                conn_name,
            )
        # PT-032 (B3): every declared schedule block is grammar-
        # validated HERE, at startup, due or not - a malformed
        # schedule must refuse the run loudly, never silently
        # disable a connection's cadence.
        if "schedule" in conn_cfg:
            schedule.validate_schedule_block(
                conn_cfg["schedule"], f"pipe ad connection '{conn_name}'"
            )
    for t in cfg["tables"]:
        conn_name = t["connection"]
        conn_cfg = cfg["connections"].get(conn_name)
        if conn_cfg is None or conn_cfg.get("type") != SOURCE_TYPE:
            continue
        tctx = f"pipe ad connection '{conn_name}' table '{t['name']}'"
        if "as_of" in t:
            raise ValueError(
                f"{tctx}: 'as_of' at table level is refused - as_of "
                f"is a CONNECTION-level key (REQ-015-10); a "
                f"connection's feeds share one lag (if a genuine "
                f"mixed-lag case appears, table-level as_of becomes "
                f"a DESIGNED extension)"
            )
        if "type" not in t:
            raise ValueError(
                f"{tctx}: table 'type' is REQUIRED (master | "
                f"transaction) - the taxonomy has no safe default; "
                f"the manifest coverage record depends on it"
            )
        table_type = asof.validate_table_type(t["type"], tctx)
        if table_type == "transaction":
            if "window_days" not in t:
                raise ValueError(
                    f"{tctx}: 'window_days' is REQUIRED for "
                    f"transaction tables - it declares the width "
                    f"the QUERY pulls and drives the manifest "
                    f"coverage statement (REQ-015-7)"
                )
            asof.validate_window_days(t["window_days"], tctx)
        elif "window_days" in t:
            raise ValueError(
                f"{tctx}: 'window_days' on a master table is "
                f"nonsensical - a snapshot has no pull window; "
                f"remove the key"
            )

    # PT-014: --tables naming paused tables without --paused-table
    # refuses THOSE tables loudly (the operator remedy is in the
    # message); unnamed tables proceed untouched. PT-036 fix
    # (2026-11-20): with --paused-table given the refusal must NOT
    # fire - the operator already chose the remedy the message
    # prescribes; the lift verdict itself (including folder-level
    # never-liftable) belongs to the attempt layer.
    if only_tables and not paused_override:
        refused = []
        for t in cfg["tables"]:
            if t["name"] not in only_tables:
                continue
            conn_cfg = cfg["connections"].get(t["connection"])
            state, _ = state_for(t, conn_cfg)
            if state == PAUSED:
                refused.append(t["name"])
        if refused:
            rlog.error(
                "paused table(s) %s requested without --paused-table - "
                "to extract a paused table, rerun with "
                "--paused-table (or remove its pause tag)",
                ", ".join(refused),
            )
            only_tables = [n for n in only_tables if n not in set(refused)]

    tables = [
        t
        for t in cfg["tables"]
        if cfg["connections"].get(t["connection"], {}).get("type") == SOURCE_TYPE
    ]

    # PT-039 (2026-11-20): --connection scoping, threaded from the
    # wrapper. Locked design: (a) INTERSECTION with --tables - a named
    # table NOT on the connection is refused loudly (typo) and
    # excluded; (b) a connection carrying a LIVE folder-level pause,
    # named without --paused-table, is refused loudly (same remedy
    # line as the --tables rule); (c) a refused connection means ZERO
    # jobs - the 2026-11-18 collapse rule, never the whole pipe. A
    # connection name this pipe simply doesn't have contributes
    # nothing quietly (the wrapper validated it against ALL pipes).
    if only_connection is not None:
        conn_cfg = cfg["connections"].get(only_connection)
        if conn_cfg is None:
            tables = []
        else:
            refused_conn = False
            if not paused_override:
                state, _ = state_for(None, conn_cfg)
                if state == PAUSED:
                    rlog.error(
                        "connection '%s' is paused and requested "
                        "without --paused-table - to extract it, rerun "
                        "with --paused-table (or remove its pause tag)",
                        only_connection,
                    )
                    refused_conn = True
            if refused_conn:
                tables = []
            else:
                if only_tables:
                    members = {
                        t["name"]
                        for t in cfg["tables"]
                        if t["connection"] == only_connection
                    }
                    outsiders = [n for n in only_tables if n not in members]
                    if outsiders:
                        rlog.error(
                            "table(s) %s are not on connection '%s' - "
                            "check the name(s) (typo?) or drop "
                            "--connection",
                            ", ".join(outsiders),
                            only_connection,
                        )
                        only_tables = [n for n in only_tables if n in members]
                tables = [t for t in tables if t["connection"] == only_connection]

    if only_tables is not None and not only_tables:
        # PT-014 live-run finding (2026-11-18): refusal can empty the
        # selection. An empty selection means "extract NOTHING", never
        # "extract everything" - the type-filter list is the fallback
        # for NO selection, not for a collapsed one.
        tables = []
    elif only_tables:
        wanted = set(only_tables)
        tables = [t for t in tables if t["name"] in wanted]

    # group by folder, preserving config order within each group
    by_folder: dict[str, list[dict[str, Any]]] = {}
    for t in tables:
        folder = cfg["connections"][t["connection"]]["folder"]
        by_folder.setdefault(folder, []).append(t)

    return {
        "started_at": started_at,
        "by_folder": by_folder,
        "schema_master": schema_master,
        "rules": rules,
        "paused_override": paused_override,
        "ignore_schedule": ignore_schedule,
    }


def extract_folder(
    ctx: dict[str, Any],
    cfg: dict[str, Any],  # T-006 B-003: bare-dict alignment (G1-TEST-002)
    settings: dict[str, Any],  # T-006 B-003: bare-dict alignment
    load_date: date,
    folder: str,
    force: bool = False,
    run_id: str = "-",
    profile: str = "manual",
) -> dict[str, Any]:
    """Extract ONE folder's tables; return its envelope (Phase 4 C1).

    The former folder-loop body, unchanged: one long-lived LDAP
    session (B1 worker), per-connection knobs, envelope with summary
    counts, manifest write. No keepalive (AD ruling: reconnect on
    failure is handled by the health gate, not pooling semantics).
    Table failures are recorded, never raised; a folder name not in
    ctx['by_folder'] raises KeyError (the caller records it).
    """
    rlog = get_run_logger("dpl.ad_to_stg", run_id=run_id)
    folder_tables = ctx["by_folder"][folder]
    runs_root = settings["paths"]["runs_root"]

    # folder:connection is 1:1, so all tables share ONE connection.
    conn_name = folder_tables[0]["connection"]
    conn_cfg = cfg["connections"][conn_name]

    # PT-032 (B3): due-today decider - MIRROR of oracle (R4
    # discipline). Today = the run's ONE calendar date (load_date);
    # absent schedule = due every day. Non-due connection yields ZERO
    # jobs; skip is RECORDED (not_scheduled; pause wins the status
    # word), manifest still written, no session opened.
    # PT-032 (B4): --ignore-schedule (Option B - always a deliberate,
    # named act) bypasses the decider for this run; forcing a
    # NON-DUE connection is stamped loudly in the log and envelope.
    conn_due = schedule.is_due_connection(conn_cfg, load_date)
    due = conn_due or bool(ctx.get("ignore_schedule"))
    # PT-015 (B5): anchor computed ONCE per folder - the folder's one
    # clock for coverage statements. MIRROR of oracle (R4).
    as_of_declared = (
        conn_cfg["as_of"] if isinstance(conn_cfg.get("as_of"), str) else "T-0"
    )
    lag = asof.AS_OF_LAGS[as_of_declared]
    anchor_date = asof.anchor(load_date, lag)
    # PT-032 (B7): missed-day detection - scheduled connections only,
    # BOTH paths record it (an override run extracts but never silences
    # the report - design 3.4). Detection failure is never fatal:
    # extraction outranks the miss report (never-raise seam). MIRROR
    # of oracle (R4).
    miss_report: dict[str, object] | None = None
    if conn_cfg.get("schedule") is not None:
        try:
            lasts = missed_days.fetch_last_success(
                Path(settings["paths"]["landing_root"]) / "_history" / "dpl_history.db"
            )
            miss_report = missed_days.missed_days_for_connection(
                conn_cfg["schedule"], lasts.get(folder), load_date
            )
        except Exception as exc:  # noqa: BLE001 - reporting never fatal
            rlog.warning("[%s] missed-day detection failed: %s", folder, exc)
    if not due:
        rlog.info(
            "[%s] not scheduled today (%s) - %d table(s) skipped "
            "with record, no session opened",
            folder,
            load_date.isoformat(),
            len(folder_tables),
        )
        results = []
        for t in folder_tables:
            state, _ = state_for(t, conn_cfg)
            status = "paused" if state == PAUSED else "not_scheduled"
            results.append(_build_stats(t, load_date, status, anchor_date=anchor_date))
        return _finish_envelope(
            ctx,
            folder,
            results,
            load_date,
            run_id,
            profile,
            runs_root,
            rlog,
            as_of_declared=as_of_declared,
            anchor_date=anchor_date,
            miss_report=miss_report,
        )
    overridden = bool(ctx.get("ignore_schedule")) and not conn_due
    if overridden:
        rlog.warning(
            "[%s] NOT scheduled for %s - extracting anyway "
            "(--ignore-schedule; deliberate off-schedule pull)",
            folder,
            load_date.isoformat(),
        )

    table_conc = conn_cfg.get("table_concurrency", 1)
    retries = conn_cfg.get("retries", 2)
    backoff = conn_cfg.get("retry_backoff_seconds", 5)

    # AD ruling: plain connect, NO keepalive/expiry.
    def factory(_cn=conn_name):
        return connect(cfg, _cn)

    rlog.info(
        "[%s] extracting %d table(s) (lanes=%d, retries=%d)",
        folder,
        len(folder_tables),
        table_conc,
        retries,
    )

    total_tables = len(folder_tables)
    tasks = [
        (
            t["name"],
            _task_for(
                cfg,
                settings,
                t,
                load_date,
                force,
                ctx["schema_master"],
                ctx["rules"],
                run_id,
                pos=pos,
                total=total_tables,
                paused_override=ctx.get("paused_override", False),
            ),
        )
        for pos, t in enumerate(folder_tables, start=1)
    ]

    # T-010 B-001 (J-082): THE marker moment moves into the lane - the
    # callback below fires inside run_folder_tables the instant a table's
    # publish verifies, so .ready markers are observable per-table DURING
    # the run (T-006 BR R-001), never batched at connection-end.
    _by_name = {t["name"]: t for t in folder_tables}

    def _marker_on_done(name: str, result: dict[str, Any]) -> None:
        if result.get("status") == "extracted":
            t = _by_name[name]
            parent_id = t.get("dpl_table_id")
            marker = emit_table_marker(run_id, conn_name, parent_id)
            rlog.info(
                "[%s] %s: ready marker (conn=%s dpl_table_id=%s) -> %s",
                folder,
                name,
                conn_name,
                parent_id,
                marker,
            )
            # T-010 B-002 (J-083): child marker identities are
            # operator-DECLARED in the pipe yaml (child_ids) - the ONE
            # identity source (owner ruling 2026-12-18). Absent
            # child_ids = no child markers (truthful, never reconstructed).
            # Value grammar/uniqueness is owned by the one-namespace
            # validator (extraction_config.validate_dpl_table_ids, wrapper
            # Tier-1); marker_filename stays the emission-time backstop.
            # Truthful absence holds: children are marked exactly when the
            # parent's unit published (a failed/paused parent emits none).
            child_ids = t.get("child_ids") or {}
            for child_id in child_ids.values():
                child_marker = emit_table_marker(run_id, conn_name, child_id)
                rlog.info(
                    "[%s] %s: child ready marker (conn=%s child=%s parent=%s) -> %s",
                    folder,
                    name,
                    conn_name,
                    child_id,
                    parent_id,
                    child_marker,
                )

    outcomes = run_folder_tables(
        folder,
        tasks,
        factory,
        table_concurrency=table_conc,
        retries=retries,
        backoff_seconds=backoff,
        classify=classify_session_error,
        on_table_done=_marker_on_done,
    )

    results: list[dict[str, Any]] = []
    for t, oc in zip(folder_tables, outcomes):
        if oc["status"] == "ok":
            stats = oc["result"]
        else:
            stats = _build_stats(
                t,
                load_date,
                "failed",
                error=oc["error"],
                anchor_date=anchor_date,
                # C1-HEALTH-006 remainder (Gate-1): the dead substring
                # check is gone - T-003 changed the writer's message, so
                # "post-publish verification failed" is produced by NOTHING
                # and the check could never match. Verification failure =
                # nothing published = NULL (the legal DB value for "nothing
                # published"); retry classification is TYPE-based now
                # (classify_session_error via StorageVerificationError).
                verification_passed=None,
            )
        stats["attempts"] = oc["attempts"]
        results.append(stats)

        # T-010 B-001 (J-082): the marker moment is NO LONGER here - it
        # moved into the lane (the _marker_on_done callback above), so a
        # marker exists the instant its table publishes, mid-run. Failed /
        # paused / skipped / not-scheduled tables still emit NOTHING
        # (truthful absence, T-006 R-001); the callback filters on the
        # same truth word.
        if stats["status"] in FAILURE_STATUSES:
            rlog.warning(
                "[%s] %s failed after %d attempt(s) - continuing",
                folder,
                t["name"],
                stats["attempts"],
            )

    folder_failed = any(t["status"] in FAILURE_STATUSES for t in results)

    return _finish_envelope(
        ctx,
        folder,
        results,
        load_date,
        run_id,
        profile,
        runs_root,
        rlog,
        folder_failed,
        overridden,
        as_of_declared,
        anchor_date,
        miss_report,
    )


def _finish_envelope(
    ctx: dict,
    folder: str,
    results: list[dict[str, Any]],
    load_date: date,
    run_id: str,
    profile: str,
    runs_root: str,
    rlog: Any,
    folder_failed: bool = False,
    schedule_overridden: bool = False,
    as_of_declared: str | None = None,
    anchor_date: date | None = None,
    miss_report: dict[str, object] | None = None,
) -> dict[str, Any]:
    """Shared envelope tail for extract_folder (normal + not-due paths).

    MIRROR of oracle's _finish_envelope (R4 discipline) - same
    assembly, one vocabulary for history ingest and the comparator.
    B3 adds 'not_scheduled' to the operator counts.
    """
    pending_tables = [t["name"] for t in results if t["status"] in FAILURE_STATUSES]

    envelope = {
        # run-level fields: update_history rebuilds the DB from these
        "run_id": run_id,
        "profile": profile,
        "started_at": ctx["started_at"],
        "finished_at": _utc_now_iso(),
        "status": "partial_failure" if folder_failed else "success",
        "pending_tables": pending_tables,
        # folder-level fields (as before)
        "folder": folder,
        "load_date": load_date.isoformat(),
        # PT-048 (R-14): MIRROR of oracle's envelope stamp (R4
        # discipline) - day key at the root, once per folder; the
        # reader trusts the manifest, never derives. Additive: absent
        # in pre-PT-048 manifests.
        "encryption_key": f"stg.{folder}",
        # PT-015 (B5): the folder's as-of story - declared lag +
        # computed anchor. Additive: absent in pre-B5 manifests.
        "as_of": as_of_declared,
        "anchor_date": (anchor_date.isoformat() if anchor_date is not None else None),
        # PT-032 (B7): the folder's missed-scheduled-day report -
        # additive keys; absent in manifests predating B7. populated for
        # BOTH the normal and not-due paths; override runs report too.
        "missed_days": (miss_report["missed"] if miss_report else []),
        "missed_days_from": miss_report["from"] if miss_report else None,
        "missed_days_truncated": miss_report["truncated"] if miss_report else False,
        "tables": results,
        # operator summary counts (Part B request, 2026-11-14)
        "tables_total": len(results),
        "tables_extracted": sum(1 for r in results if r["status"] == "extracted"),
        "tables_skipped": sum(1 for r in results if r["status"] == "skipped"),
        "tables_paused": sum(1 for r in results if r["status"] == "paused"),
        "tables_failed": sum(1 for r in results if r["status"] in FAILURE_STATUSES),
        # PT-032 (B3): schedule-skip count - same additive-keys doctrine.
        "tables_not_scheduled": sum(
            1 for r in results if r["status"] == "not_scheduled"
        ),
    }

    # PT-032 (B4): stamp the manifest when --ignore-schedule forced
    # THIS folder off-schedule (additive-keys doctrine).
    if schedule_overridden:
        envelope["schedule_overridden"] = True

    manifest_dir = runs_dir(runs_root, load_date, folder)
    write_manifest(manifest_dir, run_id, envelope)
    rlog.info("manifest written: %s/_manifest_%s.json", manifest_dir, run_id)

    return envelope


def extract_all(
    cfg: dict,
    settings: dict,
    load_date: date,
    force: bool = False,
    only_tables: list[str] | None = None,
    run_id: str = "-",
    profile: str = "manual",
    paused_override: bool = False,
    ignore_schedule: bool = False,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Extract all AD tables; return (manifests_by_folder, any_failed).

    Thin shell over prepare_run + extract_folder (Phase 4 C1) - the
    manual CLI path. The wrapper's merged scheduler (C2) calls the
    pieces separately. Signature and behavior unchanged.
    """
    ctx = prepare_run(
        cfg,
        settings,
        only_tables=only_tables,
        run_id=run_id,
        paused_override=paused_override,
        ignore_schedule=ignore_schedule,
    )

    manifests: dict[str, dict[str, Any]] = {}
    for folder in ctx["by_folder"]:
        manifests[folder] = extract_folder(
            ctx,
            cfg,
            settings,
            load_date,
            folder,
            force=force,
            run_id=run_id,
            profile=profile,
        )

    any_failed = any(m["status"] == "partial_failure" for m in manifests.values())
    return manifests, any_failed


def main(run_id: str = "-") -> int:
    parser = argparse.ArgumentParser(description="Active Directory extractor")
    parser.add_argument(
        "--force", action="store_true", help="re-extract even if files exist"
    )
    parser.add_argument("--tables", help="comma-separated table names to extract")
    parser.add_argument(
        "--paused-table",
        action="store_true",
        help="with --tables naming paused table(s), "
        "lift their TABLE-level pause for this run",
    )
    parser.add_argument(
        "--ignore-schedule",
        action="store_true",
        help="with --tables naming the target, extract it "
        "TODAY even though its schedule says otherwise "
        "(deliberate off-schedule pull; stamped in log "
        "and manifest)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="verbose logging")
    from dpl.env.environment import resolve_environment

    _env = resolve_environment()
    parser.add_argument(
        "-c",
        "--config",
        default=str(_env.folder / "stg" / "ad_to_stg.yaml"),
        help="pipe yaml (default: <env-folder>/stg/ad_to_stg.yaml)",
    )
    parser.add_argument(
        "--settings",
        default=str(_env.folder / "settings.yaml"),
        help="settings yaml (default: <env-folder>/settings.yaml)",
    )

    args = parser.parse_args()

    setup_logging()

    if args.verbose:
        log.setLevel(logging.DEBUG)

    try:
        cfg = load_config(args.config, LDAP_CONFIG_SCHEMA)
        if cfg is None:
            raise RuntimeError(f"Failed to load {args.config}")

        settings = load_settings(args.settings)
        if settings is None:
            raise RuntimeError(f"Failed to load {args.settings}")
    except Exception as exc:  # noqa: BLE001 - top-level: any startup failure maps to exit code 1 with a logged cause
        log.critical("config/settings load failed: %s", exc)
        return 1

    only_tables = [t.strip() for t in args.tables.split(",")] if args.tables else None
    paused_override = bool(args.paused_table)
    if paused_override and not only_tables:
        log.error(
            "--paused-table modifies --tables selections only - "
            "rerun as: --tables <names> --paused-table"
        )
        return 3
    # PT-032 (B4): --ignore-schedule requires a NAMED target
    # (Option-B ruling); extractor CLIs have no --connection flag,
    # so here the target must come via --tables.
    ignore_schedule = bool(getattr(args, "ignore_schedule", False))
    _pair_err = schedule.validate_ignore_schedule_pairing(
        ignore_schedule, only_tables, None
    )
    if _pair_err is not None:
        log.error("%s", _pair_err)
        return 3
    load_date = date.today()

    if run_id == "-":
        run_id = make_run_id(prefix="manual_")

    log.info(
        "starting AD extraction (force=%s, tables=%s, run_id=%s)",
        args.force,
        only_tables,
        run_id,
    )

    try:
        manifests, any_failed = extract_all(
            cfg,
            settings,
            load_date,
            force=args.force,
            only_tables=only_tables,
            run_id=run_id,
            profile="manual",
            paused_override=paused_override,
            ignore_schedule=ignore_schedule,
        )
    except (ValueError, KeyError, FileNotFoundError) as exc:
        log.critical("startup validation failed: %s", exc)
        return 1

    # summary
    all_tables = [t for m in manifests.values() for t in m["tables"]]
    extracted = sum(1 for t in all_tables if t["status"] == "extracted")
    skipped = sum(1 for t in all_tables if t["status"] == "skipped")
    paused = sum(1 for t in all_tables if t["status"] == "paused")
    failed = sum(1 for t in all_tables if t["status"] == "failed")

    log.info(
        "extraction complete: %d extracted, %d skipped, %d paused, %d failed",
        extracted,
        skipped,
        paused,
        failed,
    )

    if any_failed:
        log.warning("Some tables failed - see logs for details")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
