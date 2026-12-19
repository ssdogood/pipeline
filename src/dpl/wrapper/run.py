# dpl/wrapper/run.py
"""Wrapper entry point: python -m dpl.wrapper.run [--profile NAME] [--tables a,b] [--connection NAME]

Runs from project root only (relative config paths, like every other
module). No args -> profile 'inc'.

WHICH PIPES RUN is configured, never discovered-from-disk:
    <env-folder>/run.yaml lists the pipes (yaml stems in
    <env-folder>/stg/)
    that the wrapper executes, in that order. Unregistered yamls in the
    extractor folder are ignored (and logged as such). A registered name
    whose yaml is missing, a name registered twice, or a yaml whose
    connection type has no connector in the registry (stg/lib/connector_routes.py) aborts at
    Tier 1 with a named error and exit 3 - never a silent skip.

    Add a pipe:    drop the yaml, add one line to <env-folder>/run.yaml.
    Add a connector: lib connector + extractor module + ONE entry in
        stg/lib/connector_routes.py. This file never changes.

Exit codes (cron contract):
    0 - success
    1 - extraction failures (history recorded fine)
    2 - SQLite/history failure (data may have landed; repair with
        `python -m dpl.wrapper.update_history`)
    3 - config error (nothing ran)

Precedence when several things fail: 3 > 2 > 1. History failure wins
over extraction failure because recovering history awareness matters
more than re-alerting on an extraction failure the manifests already
record in detail.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from dpl.budget import gate as budget_policy_gate
from dpl.budget import policy as budget_policy
from dpl.common.contract import make_run_id, runs_dir
from dpl.common.schedule import validate_ignore_schedule_pairing
from dpl.env.environment import format_banner, resolve_environment
from dpl.env.loader import load_config, load_settings

# CR-006 (T-002 B-013c): driver off this module - error types come from
# the history seam now. Raw SQL through the seam is CR-007 (deferred,
# owner ruling 2026-12-03).
from dpl.history.history_db import DbError
from dpl.logging import get_run_logger, setup_logging
from dpl.secrets.layout import validate_secrets_layout
from dpl.stg.facade import (
    CONNECTORS,
    build_plan,
    duckdb_memory_worst_case_warning,
    format_plan,
    jobs_from_plan,
    load_schema_master,
    prune_old_landing,
    prune_old_runs,
    prune_run_folder,
    reconcile_pending,
    run_jobs,
    validate_dpl_table_ids,
    validate_global_extraction,
    validate_pipe_connections,
)
from dpl.wrapper.profiles import load_wrapper_config, resolve_profile
from dpl.wrapper.update_history import (
    open_db,
    update_history,
    validate_db_path,
)

__func_msg__ = {
    "name": "run",
    "invocation": "dpl run",
    "category": "operations",
    "purpose": (
        "Wrapper entry point - orchestrates the full pipeline per profile:\n"
        "   1. pipes come from config/run.yaml, never discovered from disk,\n"
        "   2. add a pipe = drop a yaml + one line in run.yaml; this file never changes,\n"
        "   3. profiles (inc/full), per-run table/connection selectors,\n"
        "   4. exit codes are the cron contract: \n"
        "       0 ok; \n"
        "       1 extraction failure;\n"
        "       2 history failure (repairable via dpl update-history); \n"
        "       3 config error"
    ),
}

EXIT_OK = 0
EXIT_EXTRACT = 1
EXIT_HISTORY = 2
EXIT_CONFIG = 3

# PT-040 4c: all per-run config files live INSIDE the active environment
# folder (config/<env>/...). resolve_environment() is the single authority
# for which folder that is; these constants are only the legacy defaults
# kept for --settings override backwards compatibility, and the wrappers
# resolve the folder-relative paths at runtime (see main()).
# PT-040 4f: the laptop-era constant is retired - kept as a name only,
# assigned None, so any accidental reference fails immediately rather
# than pointing at a path that no longer exists.
LEGACY_SETTINGS_PATH = None  # retired: settings live in the env folder
EXTRACTOR_DIR = Path("config/development/extractors")  # default; resolved at runtime
RUN_REGISTRY = Path("config/development/run.yaml")  # default; resolved at runtime
WRAPCFG_PATH = "config/development/wrapper.yaml"  # default; resolved at runtime


# ----------------------------------------------------------- run registry ---
@dataclass
class Pipe:
    """One registered extraction pipe, fully self-describing."""

    name: str  # yaml stem, e.g. 'oracle_to_stg' - from run.yaml
    path: str  # the extractor yaml (relative path)
    source_type: str  # the ONE shared type across all its connections
    master: str  # schema_master_<name>.csv (naming convention)
    connector: dict  # CONNECTORS[source_type] entry
    connections: dict  # parsed connections: mapping (name -> cfg) - PT-034 dispatch
    # T-006 B-002: the pipe yaml's raw tables list, shape-checked by
    # _route_pipe; the DPL TABLE ID contract is validated stage-side
    # (validate_dpl_table_ids) - the wrapper stays dumb (T6-13).
    tables: list = field(default_factory=list)


def _load_run_registry(path: Path = RUN_REGISTRY) -> list[str]:
    """Parse the env folder's run.yaml; raise ValueError with named causes."""
    if not path.is_file():
        raise ValueError(
            f"run registry not found: {path}. Create it listing the "
            f"pipes (yaml stems in {EXTRACTOR_DIR}) that the wrapper "
            f"should execute, e.g.\npipes:\n  - oracle_to_stg"
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc

    pipes = (raw or {}).get("pipes")
    if not isinstance(pipes, list) or not pipes:
        raise ValueError(
            f"{path}: must contain a non-empty 'pipes:' list of yaml "
            f"stems, e.g.\npipes:\n  - oracle_to_stg"
        )
    seen: set[str] = set()
    for entry in pipes:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(
                f"{path}: every pipes: entry must be a yaml stem string; got {entry!r}"
            )
        if entry in seen:
            raise ValueError(f"{path}: pipe '{entry}' registered twice")
        seen.add(entry)
    return pipes


def _route_pipe(name: str, extractor_dir: Path) -> Pipe:
    """Validate ONE registered pipe against disk + connector registry.
    Raises ValueError naming the pipe and the exact problem."""
    yml = extractor_dir / f"{name}.yaml"
    if not yml.is_file():
        raise ValueError(
            f"run.yaml registers pipe '{name}' but {yml} does not exist "
            f"- remove the registration or restore the file"
        )

    try:
        raw = yaml.safe_load(yml.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{yml}: invalid YAML: {exc}") from exc
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("connections"), dict)
        or not raw["connections"]
    ):
        raise ValueError(
            f"{yml}: no connections: block - a pipe yaml must declare at "
            f"least one connection"
        )

    # T-006 B-002: shape-check the tables block (the DPL TABLE ID
    # CONTRACT itself is validated stage-side - validate_dpl_table_ids;
    # the wrapper stays dumb, T6-13). Absent/null tables = nothing to
    # validate; a non-list is a named refusal.
    tables_raw = raw.get("tables")
    if tables_raw is None:
        tables_raw = []
    if not isinstance(tables_raw, list):
        raise ValueError(
            f"{yml}: 'tables' must be a list - got {type(tables_raw).__name__}"
        )

    types = {
        str(conn.get("type")).lower()
        for conn in raw["connections"].values()
        if isinstance(conn, dict) and conn.get("type")
    }
    if not types:
        raise ValueError(
            f"{yml}: connections declare no 'type' - cannot route this "
            f"pipe to a connector"
        )
    if len(types) > 1:
        raise ValueError(
            f"{yml}: mixed source types {sorted(types)} - one extractor "
            f"yaml serves exactly one connector type; split the file"
        )

    stype = types.pop()
    connector = CONNECTORS.get(stype)
    if connector is None:
        raise ValueError(
            f"{yml}: unknown source type '{stype}' - no connector "
            f"registered in dpl.stg.lib.connector_routes (known types: "
            f"{sorted(CONNECTORS)})"
        )

    return Pipe(
        name=name,
        path=str(yml),
        source_type=stype,
        # T-010 B-005 (J-085): the contracted CSV home is stg/extractors/
        master=str(extractor_dir / "extractors" / f"schema_master_{name}.csv"),
        connector=connector,
        connections=raw["connections"],
        tables=tables_raw,
    )


def load_registered_pipes(
    registry_path: Path = RUN_REGISTRY, extractor_dir: Path = EXTRACTOR_DIR
) -> list[Pipe]:
    """THE pipe list: exactly the run.yaml registrations, in order.

    Raises ValueError on any registry/routing problem (caller converts
    to exit 3). Registered-but-unmatched yamls in the extractor dir are
    logged as unregistered visibility notes, never errors - dropping an
    experimental yaml in the folder must never break the run.
    """
    registered = _load_run_registry(registry_path)
    pipes = [_route_pipe(n, extractor_dir) for n in registered]

    # visibility (not validation): yamls present but intentionally not run
    on_disk = {p.stem for p in extractor_dir.glob("*.yaml")}
    unregistered = sorted(on_disk - set(registered))
    if unregistered:
        log = get_run_logger("dpl.wrapper")
        log.info(
            "unregistered yaml(s) present, ignored: %s "
            "(register in the env folder's run.yaml to run them)",
            ", ".join(unregistered),
        )
    return pipes


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _notify(event: str, run_id: str, data: dict[str, object]) -> None:
    """Fire one email event. NEVER affects the run's exit code (FR-17).

    Failure isolation runs both ways: a broken email stack must not
    damage a data run. The late import keeps a damaged install from
    killing the wrapper at import time; the broad except guards even
    a misbehaving facade.
    """
    nlog = get_run_logger("dpl.wrapper", run_id=run_id)
    try:
        from dpl.email import send_email

        r = send_email(caller=event, run_id=run_id, data=data)
        nlog.info("email %s: %s (%s)", event, r.outcome, r.send_id)
    except Exception as exc:  # noqa: BLE001 - email is never fatal
        nlog.error("email event %s could not fire: %s", event, exc)


# --------------------------------------------- merged scheduler (C2) ------
#
# Option B (design v3): ONE scheduler for all pipes. The wrapper merges
# every pipe's folder jobs into a single plan and executes them through
# folder_runner. These two pure functions are the merge; both are
# covered by tests/unit/test_wrapper_merge.py.


def _namespaced_connections(
    pipe_conns: list[tuple[str, dict[str, dict]]],
    folders_with_work: set[str] | None = None,
) -> dict[str, dict]:
    """Merge per-pipe validated connections into ONE plan namespace.

    Keys become '<pipe>::<connection>' so equal connection names in
    different pipes can never collide silently (the old dry-run merged
    by bare name - an Oracle and an MSSQL connection both named
    'ora_db' would have overwritten each other). folders_with_work is
    the union of every pipe's ctx['by_folder'] - folders that actually
    have tables after any --tables filter; an idle folder must never
    enter the scheduler.
    """
    merged: dict[str, dict] = {}
    for pipe_name, conns in pipe_conns:
        for cname, summary in conns.items():
            if (
                folders_with_work is not None
                and summary["folder"] not in folders_with_work
            ):
                continue
            merged[f"{pipe_name}::{cname}"] = summary
    return merged


def _folder_owners(
    ready: list[tuple[Any, Any, dict, dict]],
) -> dict[str, tuple[Any, Any, dict]]:
    """Map every prepared folder to its owning (pipe, cfg, ctx).

    Folder names are globally unique across pipes (build_plan raises
    on duplicates), so this is a strict 1:1 routing table from the
    scheduler's folder jobs back to the pipe that extracts them.
    """
    return {
        summary["folder"]: (pipe, cfg, ctx)
        for pipe, cfg, conns, ctx in ready
        for summary in conns.values()
    }


def _validate_connection_name(pipes: list[Pipe], name: str) -> str | None:
    """PT-039: --connection must name a connection declared on at
    least one REGISTERED pipe. Returns None when valid; a loud
    one-line error naming the remedy otherwise (caller converts to
    exit 3). Pure - unit-tested in test_prepare_selection.py."""
    holders = [p.name for p in pipes if name in (p.connections or {})]
    if not holders:
        return (
            f"connection '{name}' is not declared on any "
            f"registered pipe (checked: "
            f"{', '.join(p.name for p in pipes) or 'none'}) - fix "
            f"the name or register its pipe in the env folder's run.yaml"
        )
    return None


def _stg_folders_in_scope(
    pipes: list, only_connection: str | None, only_tables: list[str] | None
) -> list[str]:
    """PT-048 B3 + J-040 fix: FOLDER names that will extract tonight.

    Writers resolve day keys by the connection's FOLDER (ParquetWriter
    source=folder), so provision must be keyed by folder - never by
    pipe.name. The J-040 office failure (2026-11-29): keys were created
    for the yaml stem 'ad_to_stg' while the writer asked for folder
    'ad-bmoman' -> every extraction failed 'no staging key'.

    Scoping rules (PT-039 intersection semantics):
      - --connection X -> the folder of THAT connection (any pipe)
      - --tables a,b   -> folders owning at least one selected table
      - neither        -> every declared folder
    Dormant/table-less connections get no day key (design 3: no growth).

    Reads each pipe's extractor yaml (validated shape). A pipe whose
    config fails validation raises ValueError - the caller's
    except-ValueError converts it to exit 3.
    """
    if only_connection is not None:
        for pipe in pipes:
            cfg = load_config(pipe.path, pipe.connector["schema"])
            if cfg is None:
                raise ValueError(
                    f"stg-key scope: pipe config failed validation: {pipe.path}"
                )
            conn = (cfg.get("connections") or {}).get(only_connection)
            if conn is not None:
                return [conn["folder"]]
        return []
    folders: list[str] = []
    for pipe in pipes:
        cfg = load_config(pipe.path, pipe.connector["schema"])
        if cfg is None:
            raise ValueError(
                f"stg-key scope: pipe config failed validation: {pipe.path}"
            )
        conns = cfg.get("connections") or {}
        for tbl in cfg.get("tables") or []:
            if only_tables is not None and tbl.get("name") not in only_tables:
                continue
            folder = (conns.get(tbl.get("connection")) or {}).get("folder")
            if folder is not None and folder not in folders:
                folders.append(folder)
    return folders


def _ensure_staging_readme(landing_root: Path) -> None:
    """PT-048 B3: the staging-root README invariant (design 7.1).

    EVERY run checks; creates when absent, never touches an existing
    copy (operator customizations survive forever). Sits at the root
    beside the date folders - non-date-named, so _prune_date_dirs
    protects it (locked by existing test).
    """
    readme = landing_root / "README.md"
    if readme.is_file():
        return
    landing_root.mkdir(parents=True, exist_ok=True)
    readme.write_text(_STG_README_TEXT, encoding="utf-8")
    logging.getLogger("dpl.wrapper").info("staging README created at %s", readme)


_STG_README_TEXT = """\
# STAGING AREA - READ BEFORE DELETING OR MOVING ANYTHING

The folders in this area (named YYYY-MM-DD) hold up to 10 days of
extracted data kept for worst-case redo. They are cleaned AUTOMATICALLY
by the nightly run's housekeeping - you never need to delete them.

Each day-folder's parquet files are encrypted with a key that is kept
in step with the folder itself:

  - When housekeeping removes a day-folder, its key is deleted in the
    same pass.
  - The next nightly run deletes the key of ANY folder it cannot find
    on disk - including one that was moved or deleted by hand.

DO NOT hand-delete a date-folder unless absolutely necessary.

DO NOT move data out of this area and back later - the day after the
folder is missing, its key is gone and the moved-back data becomes
PERMANENTLY unreadable. Recovery would be a full re-extract from the
source systems. If you need a copy elsewhere: COPY it - never MOVE.

IF A FOLDER IS MISSING BY ACCIDENT: act immediately. Its key survives
only until the next nightly run completes - stopping tonight's run
preserves the recovery window. Tell the pipeline operator at once.

Non-date files at this root (like this README) are never pruned.
"""


def log_observed_peak(expected: int | None = None) -> None:
    """T-008 B-005 (R-008/AC-006; Vivas T-008-TEST-004): the run record's
    THIRD element - the OBSERVED peak concurrent-session count.

    Called from main()'s exit funnel (the T-007 try/finally), so every
    exit path records it. Per-process semantics are the honest ones: each
    process logs its OWN peak; machine-wide is the sum across co-running
    processes (OG/RB say so). Logged only when the process actually held
    a session (peak > 0) - a config-refused run has nothing to report.

    T-011 B-003 (R-003; owner ruling RV-002): when ``expected`` is given -
    the run's structural ceiling, computed by the caller from the SINGLE
    SOURCE (``dpl.budget.policy.structural_demand``) - the line gains
    tripwire semantics: an observed peak ABOVE expected is a provable
    regression and logs a named WARNING; at-or-below is compliant (ceiling
    semantics: a lower observed peak means less concurrency was used -
    healthy, never a violation). ``expected=None`` keeps the pre-T-011
    behaviour exactly.

    Public (no underscore) deliberately: the smoke suite drives it
    directly (same pattern as warn_memory_worst_case).
    """
    try:
        peak = budget_policy_gate.observed_peak(budget_policy.house_scratch_root())
    except Exception:  # noqa: BLE001 - the run record must never mask an exit code
        peak = 0
    if peak > 0:
        get_run_logger("dpl.wrapper").info(
            "DuckDB memory bound (T-008): observed peak concurrent DuckDB sessions: %d",
            peak,
        )
    if expected is not None and peak > expected:
        get_run_logger("dpl.wrapper").warning(
            "SESSION INVARIANT TRIPWIRE (T-011 R-003): observed peak concurrent "
            "DuckDB sessions (%d) exceeds the structural maximum (%d) - provable "
            "regression: something holds more sessions per table than the current "
            "discipline allows; the invariant is source-side sessions never exceed "
            "connections x table_concurrency",
            peak,
            expected,
        )


def _guard_startup_capacity(plan: dict[str, Any]) -> None:
    """T-011 R-002 (owner ruling 2026-12-19, RV-001): fail-fast refusal
    when the session cap is below the structural demand.

    NUMBER-AGNOSTIC by ruling: the guard compares LIVE values at startup
    for any (cap, demand) - cap >= demand passes (headroom or exact, neither
    special-cased), cap < demand raises ValueError naming cap, demand, and
    the remedy. Demand comes from the SINGLE SOURCE
    (dpl.budget.policy.structural_demand), so the T-001 discipline flip
    moves the guard with it. Nothing persists between runs (DD-002).
    """
    budget_policy.validate_startup_capacity(
        budget_policy.get_policy(), int(plan["worst_case_sessions"])
    )


def warn_memory_worst_case(
    settings: dict[str, Any], plan: dict[str, Any], seen: set[str] | None = None
) -> None:
    """T-008 B-005 (re-homed from C1-PERF-001): the memory AGGREGATE view.

    Two operator-readable lines, both deduped through `seen` on the real
    path (Reviewer G1-LOG-001: the real path builds a plan per profile
    step, so this is called once per step; the dry-run path passes no set):

      1. the APPLIED BOUND (R-008, INFO): budget %, machine RAM, derived
         per-session limit, session cap, spill ceiling - the T-008 policy
         made live, so the bound is measured, not assumed;
      2. the C1-PERF-001 aggregate warning (WARNING, preserved): the
         EFFECTIVE per-session limit (T-008 derived, no longer the retired
         memory_limit knob) x the plan's worst_case_sessions vs ~50% of
         system RAM.

    The `settings` argument is kept for call-signature compatibility; the
    effective limit comes from the memoised policy (dpl.budget.get_policy),
    which resolves the ACTIVE environment - the same settings the wrapper
    loaded.

    Public (no underscore) deliberately: the smoke suite drives it
    directly (pyright strict reportPrivateUsage).
    """
    log = get_run_logger("dpl.wrapper")
    policy = budget_policy.get_policy()
    bound_line = (
        "DuckDB memory bound (T-008): budget "
        f"{policy.budget_percent}% of {policy.total_ram_bytes / 1024**3:.1f} GiB"
        f" = {policy.budget_bytes / 1024**3:.1f} GiB; per-session"
        f" {policy.per_session_bytes / 1024**3:.2f} GiB"
        f" (cap {policy.max_sessions}); spill"
        f" {policy.spill_per_session_bytes / 1024**3:.1f} GiB/session"
    )
    if seen is None:
        log.info("%s", bound_line)
    elif bound_line not in seen:
        seen.add(bound_line)
        log.info("%s", bound_line)

    # T-008 capacity rule (J-076; Vivas DOC-005), T-011 B-001 (R-004):
    # the demand formula now comes from the SINGLE SOURCE —
    # dpl.budget.policy.structural_demand (the discipline constant lives
    # there once; T-001 flips it to 1 under owner doctrine). Today the
    # stg streaming path holds TWO sessions per table in flight (source +
    # destination), while the plan's worst_case_sessions counts TABLES.
    # Printed beside the cap, and LOUD when demand exceeds it: the stall
    # configuration (hold-and-wait) made visible at runtime.
    worst = int(plan["worst_case_sessions"])
    demand = budget_policy.structural_demand(worst)
    capacity_line = (
        "DuckDB capacity rule (T-008/J-076): stg streaming demand ≈ "
        f"{budget_policy.DISCIPLINE_SESSIONS_PER_TABLE} × "
        f"worst_case_sessions ({worst}) = {demand}; session cap: "
        f"{policy.max_sessions}"
    )
    if demand > policy.max_sessions:
        capacity_line += (
            f" — DEMAND EXCEEDS CAP: hold-and-wait stall risk; raise "
            f"duckdb.max_sessions to ≥ {demand} (or lower parallelism)"
        )
    if seen is None:
        log.info("%s", capacity_line)
    elif capacity_line not in seen:
        seen.add(capacity_line)
        log.info("%s", capacity_line)

    warning = duckdb_memory_worst_case_warning(
        budget_policy.format_memory_bytes(policy.per_session_bytes),
        plan["worst_case_sessions"],
    )
    if warning and (seen is None or warning not in seen):
        if seen is not None:
            seen.add(warning)
        log.warning("%s", warning)


def main(argv: list[str] | None = None) -> int:
    # C1-SEC-005 (owner ruling 2026-12-12): enforce the house file-mode
    # rule (dirs 700 / files 600) AT CREATION for everything this process
    # writes - parquet parts, logs, history DB. Process-wide by nature:
    # harmless single-user, protective if a multi-user host ever appears.
    os.umask(0o077)

    parser = argparse.ArgumentParser(
        prog="python -m dpl.wrapper.run",
        description="DPL orchestration wrapper (default profile: inc)",
    )
    parser.add_argument(
        "--profile", default="inc", help="profile name from wrapper.yaml (default: inc)"
    )
    parser.add_argument(
        "--tables",
        default=None,
        help="comma-separated table names - extract ONLY these (default: all tables)",
    )
    parser.add_argument(
        "--paused-table",
        action="store_true",
        help="with --tables naming paused table(s), "
        "lift their TABLE-level pause for this run "
        "(folder-level pauses are never liftable)",
    )
    parser.add_argument(
        "--connection",
        default=None,
        help="run ONLY this connection's tables "
        "(combine with --tables for intersection; "
        "naming a paused connection without "
        "--paused-table is refused)",
    )
    parser.add_argument(
        "--ignore-schedule",
        action="store_true",
        help="with --tables and/or --connection naming the "
        "target, extract it TODAY even though its "
        "schedule says otherwise (deliberate "
        "off-schedule pull; stamped in log and "
        "manifest)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate configs and print the extraction "
        "plan (connections, serial groups, worst-case "
        "sessions); run NOTHING",
    )
    parser.add_argument(
        "--settings",
        default=None,
        help="path to settings yaml "
        "(default: <environment folder>/settings.yaml; "
        "env override DPL_SETTINGS)",
    )
    args = parser.parse_args(argv)

    setup_logging()
    log = get_run_logger("dpl.wrapper")
    load_date = date.today()

    # ------------------------------------------------------------------
    # Tier 1: validate ALL configs before any step runs -> exit 3
    # ------------------------------------------------------------------
    # PT-040 4a: resolve the ACTIVE environment first - Tier 1 config
    # validation includes the environment itself. Refusals (missing
    # selector, invalid vocabulary word, missing env folder) exit 3
    # before anything else loads.
    try:
        env = resolve_environment()
        log.info("%s", format_banner(env))
    except ValueError as e:
        log.error("environment resolution failed - aborting: %s", e)
        return EXIT_CONFIG

    # PT-040 4c: every per-run config derives from the env folder.
    # --settings / DPL_SETTINGS remain explicit operator overrides
    # (documented escape hatch); everything else follows the resolver.
    extractor_dir = env.folder / "stg"
    run_registry = env.folder / "run.yaml"
    wrapcfg_path = str(env.folder / "wrapper.yaml")
    settings_path = (
        args.settings or _settings_path_from_env() or str(env.folder / "settings.yaml")
    )

    wcfg = load_wrapper_config(wrapcfg_path)
    # T-009 B-002 (J-084): the settings loader raises ValueError LOUDLY on
    # a validation refusal (house pattern, PT-040 Phase 2); the ENTRY
    # converts - the refusal is logged as the loader's own message and
    # exits 3, never a raw traceback (owner office run: "looks like the
    # system crashed while it isn't"). Same Tier-1 treatment as every
    # neighbouring config loader below.
    try:
        settings = load_settings(settings_path)
    except ValueError as e:
        log.error("settings config validation failed - aborting: %s", e)
        return EXIT_CONFIG
    if wcfg is None or settings is None:
        log.error("wrapper/settings config validation failed - aborting")
        return EXIT_CONFIG

    try:
        steps = resolve_profile(wcfg, args.profile)
    except KeyError as e:
        log.error("%s", e)
        return EXIT_CONFIG

    try:
        pipes = load_registered_pipes(
            registry_path=run_registry, extractor_dir=extractor_dir
        )
    except ValueError as e:
        log.error("run registry / pipe routing failed - aborting: %s", e)
        return EXIT_CONFIG
    if not pipes:
        log.error("no pipes registered in the env folder's run.yaml")
        return EXIT_CONFIG

    # T-006 B-002 (T6-11/T6-13): the DPL TABLE ID contract - every table
    # of every registered pipe carries a grammar-valid ID, unique across
    # ALL pipes. The wrapper is dumb: it calls the stage-side validator
    # (validate_dpl_table_ids) and propagates the refusal as exit 3 -
    # before ANY step runs (T-001 R-006/R-007 pattern).
    try:
        validate_dpl_table_ids([(p.name, p.tables) for p in pipes])
    except ValueError as e:
        log.error("DPL TABLE ID validation failed - aborting: %s", e)
        return EXIT_CONFIG

    # Global extraction knobs: present-but-invalid is a CONFIG error
    # (exit 3, nothing ran) - validated once here, reused by dry-run
    # and extract. A settings file WITHOUT the block still just warns
    # and runs sequential (safe-upgrade rule, Phase 1).
    try:
        gk = validate_global_extraction(settings)
    except ValueError as e:
        log.error("extraction knobs invalid - aborting: %s", e)
        return EXIT_CONFIG
    # --dry-run: Tier-1 validation + plan printing ONLY. No run_id, no
    # history rows, no vault init, no connections - configuration truth,
    # printed for the operator, then exit. Nothing anywhere is executed.
    if args.dry_run:
        try:
            pipe_conns: list[tuple[str, dict[str, dict]]] = []
            for pipe in pipes:
                cfg = load_config(pipe.path, pipe.connector["schema"])
                if cfg is None:
                    log.error(
                        "dry run: pipe %s config failed validation (%s)",
                        pipe.name,
                        pipe.path,
                    )
                    return EXIT_CONFIG
                pipe_conns.append(
                    (pipe.name, validate_pipe_connections(pipe.name, cfg))
                )
            plan = build_plan(
                gk["max_parallel_connections"],
                _namespaced_connections(pipe_conns),
                load_date,
            )
            # T-011 R-002: the session-invariant guard fires BEFORE anything
            # runs - a cap below structural demand is a CONFIG refusal here
            # (the dry-run block's ValueError handler converts: exit 3).
            _guard_startup_capacity(plan)
            warn_memory_worst_case(settings, plan)
            print(format_plan(plan))
            log.info("dry run: plan valid - nothing was executed")
        except ValueError as e:
            log.error("dry run failed: %s", e)
            return EXIT_CONFIG
        return EXIT_OK

    history_db = Path(settings["paths"]["history_db"])
    try:
        validate_db_path(history_db, settings)
    except ValueError as e:
        log.error("%s", e)
        return EXIT_CONFIG

    # Vault-backed logins (PT-040 4a): the vault config comes from the
    # ACTIVE environment folder - resolved, never named by config.
    # init here so every extractor inherits it (idempotent per process).
    try:
        validate_secrets_layout()
        from dpl import secrets as pass_mgr

        pass_mgr.init(env.folder / "secrets/pass_mgr.yaml")
    except (ValueError, FileNotFoundError) as e:
        log.error("vault unavailable - aborting: %s", e)
        return EXIT_CONFIG

    manifest_days = wcfg["retention"]["manifest_days"]

    # ------------------------------------------------------------------
    # Run identity: ONE run_id for logs, manifests, and DB rows
    # ------------------------------------------------------------------
    rid = wcfg["run_id"]
    run_id = make_run_id(prefix=rid["prefix"], ts_format=rid["ts_format"])
    # T-002 B-010: per-run log folder — master + per-area files under
    # logs/runs/<run_id>/; attached dynamically (run id exists only now).
    from dpl.logging import (
        DEFAULT_RUN_LOG_DAYS,
        attach_run_context,
        prune_old_run_logs,
        teardown_run_context,
    )

    attach_run_context(run_id)
    log = get_run_logger("dpl.wrapper", run_id=run_id)
    # T-011 B-003 (R-003): the tripwire ceiling for this run's observed
    # peak - MAX structural_demand across every plan built in the step loop
    # (the observed peak is a process-wide high-water mark, so the honest
    # ceiling is the max). None until the first plan exists: early-refusal
    # runs keep the pre-T-011 behaviour exactly.
    peak_ceiling: int | None = None
    try:
        only_tables = (
            [t.strip() for t in args.tables.split(",")] if args.tables else None
        )
        only_connection = args.connection
        # PT-014/PT-039: --paused-table modifies a SELECTION (--tables or
        # --connection); alone it would change nothing, so refuse it
        # loudly (exit 3, nothing ran).
        paused_override = bool(args.paused_table)
        if paused_override and not (only_tables or only_connection):
            log.error(
                "--paused-table modifies --tables/--connection "
                "selections only - rerun as: --tables <names> "
                "--paused-table (or --connection <name> "
                "--paused-table)"
            )
            return EXIT_CONFIG
        # PT-032 (B4): --ignore-schedule requires a NAMED target
        # (Option-B ruling) - bare flag would silently broaden the run
        # to every connection.
        ignore_schedule = bool(getattr(args, "ignore_schedule", False))
        _pair_err = validate_ignore_schedule_pairing(
            ignore_schedule, only_tables, only_connection
        )
        if _pair_err is not None:
            log.error("%s", _pair_err)
            return EXIT_CONFIG

        # ------------------------------------------------------------------
        # PT-048 B3: stg key bin binding + day-key provisioning.
        # init() binds the bin to THIS machine's active environment
        # (resolver-driven, R-09); provision() runs ONCE per run, after
        # selection is known but BEFORE any writer can exist - the single
        # writer of the bin by construction (no concurrency at this point).
        # Connections in scope only: --connection/--tables scoping is
        # honored so dormant connections grow no keys (design 3).
        # Absent master key file = loud config error (setup_secrets.sh
        # not run on this machine): exit 3, never a silent plaintext night.
        # ------------------------------------------------------------------
        try:
            from dpl.secrets import stg_keys

            stg_keys.init()
            stg_keys.provision(
                _stg_folders_in_scope(pipes, only_connection, only_tables), load_date
            )
            _ensure_staging_readme(Path(settings["paths"]["landing_root"]))
        except (ValueError, FileNotFoundError) as e:
            log.error("stg key bin unavailable - aborting: %s", e)
            return EXIT_CONFIG

        # PT-039: connection name validated against ALL registered pipes
        # up front - a typo is a config error (exit 3), never a silent
        # zero-table night.
        if only_connection is not None:
            err = _validate_connection_name(pipes, only_connection)
            if err:
                log.error("%s", err)
                return EXIT_CONFIG
        log.info(
            "wrapper start: profile=%s run_id=%s tables=%s connection=%s",
            args.profile,
            run_id,
            only_tables or "all",
            only_connection or "all",
        )

        # Tier-3 event (dormant by default; config-governed)
        _notify(
            "run_started",
            run_id,
            {
                "run_id": run_id,
                "profile": args.profile,
                "tables": ", ".join(only_tables) if only_tables else "all",
            },
        )

        # ------------------------------------------------------------------
        # History: insert the 'running' row so a crash leaves a visible stub
        # ------------------------------------------------------------------
        conn = None
        history_failed = False
        try:
            conn = open_db(history_db)
            conn.execute(
                "INSERT OR REPLACE INTO runs "
                "(run_id, profile, started_at, finished_at, status, exit_code) "
                "VALUES (?,?,?,?,?,NULL)",
                (run_id, args.profile, _utc_now_iso(), None, "running"),
            )
            conn.commit()
        except DbError as exc:
            log.error("history db unreachable: %s - continuing without history", exc)
            conn = None
            history_failed = True

        # ------------------------------------------------------------------
        # Execute steps: record-and-continue semantics
        # ------------------------------------------------------------------
        extract_failed = False
        failed_pipes: list[str] = []
        manifests: dict[str, dict] = {}
        # G1-LOG-001: one warning per DISTINCT memory aggregate per run, not
        # one per profile step (the real path rebuilds the plan each step).
        memory_warnings_seen: set[str] = set()

        for step in steps:
            name = step["name"]
            try:
                if name == "generate_schemas":
                    # PT-034: the wrapper stays dumb. All type/matrix knowledge
                    # lives in dpl.stg.lib.schema_dispatch; we obey its Decision.
                    dispatch = importlib.import_module("dpl.stg.lib.schema_dispatch")
                    for pipe in pipes:
                        decision = dispatch.evaluate(
                            pipe.name,
                            pipe.connector,
                            pipe.connections,
                            pipe.source_type,
                        )
                        log.info("%s", decision.message)
                        if decision.action == "skip":
                            continue
                        if decision.action == "fail":
                            log.error(
                                "generate_schemas(%s): pipe failed dispatch - "
                                "continuing with remaining pipes",
                                pipe.name,
                            )
                            continue
                        gen_mod = importlib.import_module(decision.generator)
                        rc = gen_mod.generate_schemas(
                            config_path=pipe.path,
                            output_path=pipe.master,
                            force=step.get("force", True),
                            dry_run=False,
                            settings_path=settings_path,
                            source_type=pipe.source_type,
                            paused_override=paused_override,
                        )
                        if rc != 0:
                            log.warning(
                                "generate_schemas(%s) returned %s - continuing "
                                "(partial introspection failures; affected "
                                "tables fail loudly at extraction if it "
                                "matters)",
                                pipe.name,
                                rc,
                            )

                elif name == "reconcile_pending":
                    # Merge every registered pipe's master CSV that exists.
                    master: dict = {}
                    for pipe in pipes:
                        if Path(pipe.master).exists():
                            master.update(load_schema_master(pipe.master))
                    resolved = reconcile_pending(master)
                    log.info(
                        "reconciled pending entries: %s",
                        resolved if resolved else "none",
                    )

                elif name == "extract":
                    # Phase 4 C2: ONE merged scheduler for all pipes (Option B).
                    # Preflight every pipe first (no connections opened during
                    # preflight), then run every folder job through folder_runner
                    # with the global cap. Ruling Decision 2: a pipe failing ANY
                    # preflight check is skipped - the healthy pipes still run.
                    ready: list[tuple[Any, Any, dict, dict]] = []
                    ext_by_pipe: dict[str, Any] = {}
                    for pipe in pipes:
                        cfg = load_config(pipe.path, pipe.connector["schema"])
                        if cfg is None:
                            log.error(
                                "pipe %s: config failed validation (%s)",
                                pipe.name,
                                pipe.path,
                            )
                            extract_failed = True
                            failed_pipes.append(pipe.name)
                            continue
                        try:
                            conns = validate_pipe_connections(pipe.name, cfg)
                        except ValueError as e:
                            log.error("pipe %s: %s", pipe.name, e)
                            extract_failed = True
                            failed_pipes.append(pipe.name)
                            continue
                        try:
                            ext_mod = importlib.import_module(
                                pipe.connector["extractor"]
                            )
                            ctx = ext_mod.prepare_run(
                                cfg,
                                settings,
                                only_tables=only_tables,
                                run_id=run_id,
                                paused_override=paused_override,
                                only_connection=only_connection,
                                ignore_schedule=ignore_schedule,
                            )
                        except Exception as exc:  # noqa: BLE001 - pipe boundary: a bad pipe never kills the healthy ones
                            log.error("pipe %s prepare failed: %s", pipe.name, exc)
                            extract_failed = True
                            failed_pipes.append(pipe.name)
                            continue
                        ready.append((pipe, cfg, conns, ctx))
                        ext_by_pipe[pipe.name] = ext_mod

                    if not ready:
                        log.error("extract: no pipe prepared - nothing to run")
                    else:
                        work_folders: set[str] = set()
                        for _p, _c, _conns, ctx in ready:
                            work_folders.update(ctx["by_folder"])

                        plan = build_plan(
                            gk["max_parallel_connections"],
                            _namespaced_connections(
                                [(p.name, c) for p, _pc, c, _px in ready], work_folders
                            ),
                            load_date,
                        )
                        # T-011 R-002: the session-invariant guard fires
                        # BEFORE any folder job runs - a cap below structural
                        # demand refuses the extract step loudly (named values
                        # + remedy), the same place build_plan's own config
                        # refusals surface.
                        _guard_startup_capacity(plan)
                        # T-011 B-003 (R-003): the ceiling follows the SINGLE
                        # SOURCE - structural_demand(plan worst_case_sessions) -
                        # max across profile steps (process-wide high-water).
                        _step_ceiling = budget_policy.structural_demand(
                            int(plan["worst_case_sessions"])
                        )
                        peak_ceiling = (
                            _step_ceiling
                            if peak_ceiling is None
                            else max(peak_ceiling, _step_ceiling)
                        )
                        warn_memory_worst_case(settings, plan, memory_warnings_seen)
                        owners = _folder_owners(ready)

                        _force = step.get("force", False)

                        def make_task(
                            folder, _owners=owners, _ext=ext_by_pipe, _force=_force
                        ):
                            pipe, cfg, ctx = _owners[folder]

                            def task():
                                return _ext[pipe.name].extract_folder(
                                    ctx,
                                    cfg,
                                    settings,
                                    load_date,
                                    folder,
                                    force=_force,
                                    run_id=run_id,
                                    profile=args.profile,
                                )

                            return task

                        log.info(
                            "extract: %d folder job(s), max_parallel=%d "
                            "(worst-case sessions=%d)",
                            plan["tasks"],
                            gk["max_parallel_connections"],
                            plan["worst_case_sessions"],
                        )

                        outcomes = run_jobs(
                            jobs_from_plan(plan, make_task),
                            gk["max_parallel_connections"],
                        )

                        for folder, (status, value) in outcomes.items():
                            if status == "ok":
                                manifests[folder] = value
                            else:
                                # Ruling Decision 1: folder-level
                                # continue-on-failure - the crash is recorded,
                                # siblings already ran; no envelope for this
                                # folder, tomorrow's disk-as-truth re-extracts.
                                log.error(
                                    "folder '%s' failed: %s: %s",
                                    folder,
                                    type(value).__name__,
                                    str(value)[:300],
                                )
                                extract_failed = True
                                pipe_name = owners[folder][0].name
                                if pipe_name not in failed_pipes:
                                    failed_pipes.append(pipe_name)

                elif name == "update_history":
                    ingested, skipped = update_history(
                        settings, history_db, days=manifest_days
                    )
                    log.info("history: %s ingested, %s up to date", ingested, skipped)

                elif name == "housekeeping":
                    prune_old_landing(
                        Path(settings["paths"]["landing_root"]),
                        days=wcfg["retention"]["landing_days"],
                    )
                    # PT-048 B3: paired key deletion + orphan sweep (one
                    # disk-truth pass AFTER the prune, so retention-removed
                    # folders kill their keys in the same step - R-15), then
                    # the day-granular snapshot of the stable overnight
                    # state (R-10). Swept key names are logged, never the
                    # material. A sweep failure is a step failure (logged,
                    # run continues) - orphaned keys are inert, and the
                    # next run's sweep retries the reconciliation.
                    stg_keys.sweep(Path(settings["paths"]["landing_root"]))
                    stg_keys.snapshot()
                    prune_old_runs(
                        Path(settings["paths"]["runs_root"]), days=manifest_days
                    )

                else:
                    # profiles.py validates the vocabulary; unreachable
                    log.error("unknown step '%s' - skipping", name)

            except Exception as exc:  # noqa: BLE001 - step boundary: log failure, continue remaining steps
                log.error("step '%s' failed: %s", name, exc)
                if name == "extract":
                    extract_failed = True
                elif name == "update_history":
                    history_failed = True

        # ------------------------------------------------------------------
        # Exit code (precedence: history failure outranks extraction failure)
        # ------------------------------------------------------------------
        if history_failed:
            exit_code = EXIT_HISTORY
        elif extract_failed:
            exit_code = EXIT_EXTRACT
        else:
            exit_code = EXIT_OK

        # ------------------------------------------------------------------
        # Append wrapper final state to each envelope (design note rev2 §7).
        # Runs AFTER exit_code is known; the residual gap (wrapper dies
        # before this rewrite) is the documented accepted caveat - a manual
        # `python -m dpl.wrapper.update_history` repairs the DB side.
        # ------------------------------------------------------------------
        for folder in manifests:
            try:
                mdir = runs_dir(settings["paths"]["runs_root"], load_date, folder)
                mfile = mdir / f"_manifest_{run_id}.json"
                if mfile.exists():
                    env = json.loads(mfile.read_text(encoding="utf-8"))
                    env["wrapper"] = {
                        "exit_code": exit_code,
                        "run_finished_at": _utc_now_iso(),
                    }
                    mfile.write_text(json.dumps(env, indent=2), encoding="utf-8")
            except OSError as exc:
                log.error(
                    "could not append wrapper state to %s manifest: %s", folder, exc
                )

        # ------------------------------------------------------------------
        # Close out: final state in the DB, then re-ingest manifests so the
        # wrapper fields land in history too.
        # ------------------------------------------------------------------
        if conn is not None:
            try:
                conn.execute(
                    "UPDATE runs SET finished_at=?, status=?, exit_code=? WHERE run_id=?",
                    (
                        _utc_now_iso(),
                        "partial_failure"
                        if extract_failed
                        else ("history_error" if history_failed else "success"),
                        exit_code,
                        run_id,
                    ),
                )
                conn.commit()
            except DbError as exc:
                log.error("final history write failed: %s", exc)
                history_failed = True
                exit_code = EXIT_HISTORY
            finally:
                conn.close()
        # re-ingest AFTER conn.close(): single writer at a time. The upsert
        # CASE in update_history will not demote our final 'runs' row.
        if not history_failed or manifests:
            try:
                update_history(settings, history_db, days=manifest_days)
            except (DbError, OSError, ValueError) as exc:
                log.error(
                    "post-run history ingest failed: %s - repair with "
                    "`python -m dpl.wrapper.update_history`",
                    exc,
                )
                history_failed = True
                exit_code = EXIT_HISTORY

        # ── PT-014 Commit 2: stale-pause digest (once per run) ─────────
        # Pure scan -> payload; fires ONLY when something is stale. Pipe
        # configs are re-read here (cheap, no connections): by this point
        # the extract step has already loudly rejected any config fault,
        # so a scanner failure would mean the yaml changed mid-run - logged
        # and never fatal (FR-17: notifications can't touch the exit code).
        try:
            from dpl.common.pause_digest import digest_payload, stale_pause_entries

            stale_days = (settings.get("pause") or {}).get("stale_days", 14)
            pipe_cfgs: dict[str, dict] = {}
            for p in pipes:
                c = load_config(p.path, p.connector["schema"])
                if c is not None:
                    pipe_cfgs[p.name] = c
            payload = digest_payload(
                stale_pause_entries(pipe_cfgs, stale_days), stale_days
            )
            if payload:
                log.info(
                    "pause digest: %d stale pause(s), threshold %d day(s)",
                    payload["stale_count"],
                    stale_days,
                )
                payload["run_id"] = run_id
                _notify("pause_stale", run_id, payload)
            else:
                log.debug(
                    "pause digest: nothing stale at threshold %d day(s)", stale_days
                )
        except Exception as exc:  # noqa: BLE001 - never fatal
            log.error("pause digest could not be evaluated: %s", exc)

        # ── PT-032 B7: missed-scheduled-day report (once per run) ────
        # Pure aggregate over the run's envelopes -> ONE email when any
        # folder reports missed due-days. Override runs report too (the
        # override extracts, it never silences - design 3.4). Never fatal
        # (FR-17): a broken email stack cannot damage a data run.
        try:
            from dpl.stg.facade import missed_day_payload

            payload = missed_day_payload(manifests)
            if payload:
                log.warning(
                    "schedule report: %s missed scheduled day(s) across %s folder(s)",
                    payload["missed_count"],
                    payload["missed_folders"],
                )
                payload["run_id"] = run_id
                _notify("schedule_missed", run_id, payload)
            else:
                log.debug("schedule report: no missed scheduled days")
        except Exception as exc:  # noqa: BLE001 - never fatal
            log.error("missed-day report could not be evaluated: %s", exc)

        # ── Email events: fire after final state is known, before exit ──
        # Exactly one terminal event per run. Tier protection for
        # run_failed lives in config.py (enabled: false -> load error).
        if exit_code == EXIT_OK:
            _notify(
                "run_completed",
                run_id,
                {
                    "run_id": run_id,
                    "profile": args.profile,
                    "pipes": str(len(pipes)),
                    "status": "success",
                },
            )
        else:
            status = (
                "partial_failure"
                if extract_failed
                else ("history_error" if history_failed else "success")
            )
            _notify(
                "run_failed",
                run_id,
                {
                    "run_id": run_id,
                    "profile": args.profile,
                    "status": status,
                    "exit_code": str(exit_code),
                    "failed_pipes": ", ".join(sorted(set(failed_pipes)))
                    if failed_pipes
                    else "unknown (see log)",
                },
            )

        # ── T-006 B-004 (R-005, T6-05): run-close handoff cleanup ─────
        # EVERY normal exit path (success / partial failure / failure)
        # removes the current run's handoff folder: markers are live
        # coordination signals for the trf side, and after close the
        # history DB + manifests are the sources of truth - ONE generation
        # ever. Cleanup is NOT evidence of table success: it runs whatever
        # the exit code. A killed process performs no cleanup at all - the
        # debris is the deferred ops sweep's signal (T6-05), never a
        # correctness issue. A failed prune only leaves debris: logged,
        # never fatal (same doctrine as the digest blocks above). All of
        # the exit-3 paths above precede extraction (G1-DOC-002), so no
        # marker folder can exist for this process - they never reach here.
        try:
            prune_run_folder(run_id)
            log.info("handoff: run folder pruned at close (run_id=%s)", run_id)
        except OSError as exc:
            log.error("handoff: could not prune run folder at close: %s", exc)

        # ── T-010 B-004 (J-077, owner ruling 2026-12-17): logs/runs/ ──
        # retention. The A-13 layout made the per-run folders the ONLY run
        # history; they are now kept for `retention.run_log_days` days
        # (ABSENT key -> 30; present -> honoured; junk refused at the
        # WRAPPER_SCHEMA gate, exit 3, before any run). Age comes from the
        # configured run_id stamp (mtime fallback); the CURRENT run is
        # exempt. Same debris-not-fatal doctrine as the handoff prune above.
        run_log_days = wcfg["retention"].get("run_log_days", DEFAULT_RUN_LOG_DAYS)
        try:
            pruned = prune_old_run_logs(
                run_log_days,
                keep_run_id=run_id,
                prefix=rid["prefix"],
                ts_format=rid["ts_format"],
            )
            if pruned:
                log.info(
                    "retention: pruned %d run-log folder(s) >= %d day(s) old: %s",
                    len(pruned),
                    run_log_days,
                    ", ".join(pruned),
                )
        except OSError as exc:
            log.error("retention: could not prune old run-log folders: %s", exc)

        log.info(
            "wrapper done: run_id=%s profile=%s exit=%s%s",
            run_id,
            args.profile,
            exit_code,
            " (run `python -m dpl.wrapper.update_history` to repair history)"
            if exit_code == EXIT_HISTORY
            else "",
        )
        return exit_code
    finally:
        # T-007 (J-069; owner ruling T007-BR-001): tidy shutdown on
        # EVERY exit path - normal exits, the early config refusals,
        # KeyboardInterrupt. Teardown removes only this run's handlers.
        # T-008 B-005 (R-008): the observed-peak line rides the same
        # funnel, logged BEFORE teardown so it lands in this run's files.
        # T-011 B-003 (R-003): the ceiling from the single source rides
        # with it - the tripwire fires only when this run's own plans make
        # an above-ceiling peak a provable regression.
        log_observed_peak(expected=peak_ceiling)
        teardown_run_context(run_id)


def _settings_path_from_env() -> str | None:
    """DPL_SETTINGS env override, or None (fall back to the env folder).

    PT-040 4c: the legacy hardcoded default is GONE - when no override
    exists, settings come from the active environment folder."""
    import os

    return os.environ.get("DPL_SETTINGS") or None


if __name__ == "__main__":
    raise SystemExit(main())
