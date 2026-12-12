# dpl/stg/lib/extraction_config.py
"""Extraction concurrency knobs: validation, serial groups, run plan.

Phase 1 of the parallel-extraction design (design v3, LOCKED). This module
owns everything configuration-shaped about parallel extraction:

  - global knobs         settings: extraction.max_parallel_connections,
                                   extraction.keepalive_minutes
  - per-connection knobs extractor yaml, per connection:
                         table_concurrency, retries,
                         retry_backoff_seconds, serial_group

The connector config schemas (ORA/LDAP) accept unknown keys by design
(Optional(str): object), so these knobs pass the loaders silently - THIS
module is the sole enforcement point. Every violation raises ValueError
naming the pipe/connection, the key, and the accepted range. Nothing here
executes anything: no connections, no threads, no I/O.

Serial groups: connections sharing a serial_group name must NEVER extract
in parallel (two schemas on one physical box). build_plan() folds them
into chains; folder_runner.py (Phase 3) consumes the plan. Group names are
a GLOBAL namespace across all pipe yamls - a coupling between an Oracle
folder and an MSSQL folder on the same box is expressed across files.

Safe-upgrade rule: a settings file WITHOUT an extraction: block yields
max_parallel_connections=1 - byte-for-byte today's sequential behavior - plus
a loud warning to set the block explicitly. The agreed operating defaults
(max_parallel_connections 4) live in the shipped settings file, never hidden
in code. The connector config schemas accept unknown keys by design,
so `extraction_config` is the sole enforcement point (concurrency 1,
retries 2, backoff 5, group unset); PRESENT-but-invalid values always
fail loudly.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import re
from collections.abc import Sequence

from dpl.common.handoff import (
    DPL_TABLE_ID_MAX_LEN,
    DPL_TABLE_ID_PATTERN,
    is_dpl_table_id,
)
from dpl.logging import get_run_logger

__func_msg__ = {
    "name": "extraction config",
    "invocation": "",
    "category": "extraction",
    "purpose": (
        "Concurrency knobs for parallel extraction - validation, serial groups, run plan:\n"
        "   1. global knobs (max_parallel_connections, keepalive_minutes),\n"
        "   2. per-connection knobs (table_concurrency, retries, backoff, serial_group),\n"
        "   3. builds the validated run plan consumed by the folder scheduler"
    ),
}

log = get_run_logger("dpl.extraction_config")

# Code-level defaults are the SAFE ones; the shipped settings file
# expresses the agreed operating point explicitly (see settings snippet).
# T-004 (DD-003): session-survival knobs join the globals - code
# defaults apply when absent so deployed settings files stay
# byte-identical (A/B legs differ by code only). 0 = unbounded
# sentinel for the recycle threshold; the probe is a corporate-policy
# escape hatch.
GLOBAL_DEFAULTS = {
    "max_parallel_connections": 1,
    "keepalive_minutes": 10,
    "session_idle_recycle_minutes": 5,
    "session_liveness_probe": True,
}
CONN_DEFAULTS = {
    "table_concurrency": 1,
    "retries": 2,
    "retry_backoff_seconds": 5,
}
SERIAL_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _int_ge(value: object, key: str, ctx: str, minimum: int) -> int:
    """Strict positive-int check. Booleans are NOT ints here (True == 1)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{ctx}: '{key}' must be an integer >= {minimum}, got {value!r}"
        )
    if value < minimum:
        raise ValueError(f"{ctx}: '{key}' must be >= {minimum}, got {value!r}")
    return value


def _int_ge_or_sentinel_zero(value: object, key: str, ctx: str) -> int:
    """T-004 (DD-003): int >= 1, with 0 allowed as the unbounded sentinel."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{ctx}: '{key}' must be an integer >= 1 "
            f"(0 = unbounded sentinel), got {value!r}"
        )
    if value == 0:
        return 0
    if value < 1:
        raise ValueError(
            f"{ctx}: '{key}' must be >= 1 (0 = unbounded sentinel), got {value!r}"
        )
    return value


def _strict_bool(value: object, key: str, ctx: str) -> bool:
    """T-004 (DD-003): strict boolean knob - truthy scalars refuse loudly."""
    if not isinstance(value, bool):
        raise ValueError(
            f"{ctx}: '{key}' must be a boolean (true/false), got {value!r}"
        )
    return value


# ----------------------------------------------------------------- global ---
def validate_global_extraction(settings: dict) -> dict:
    """Validate the settings 'extraction:' block; return normalized knobs.

    Missing block -> defaults (sequential mode) + loud warning. Present
    keys must be valid ints or the run aborts (wrapper maps this to
    exit 3, config error).
    """
    block = settings.get("extraction")
    if not isinstance(block, dict):
        log.warning(
            "settings has no 'extraction:' block - running SEQUENTIAL "
            "(max_parallel_connections=%d). To enable connection "
            "parallelism add:",
            GLOBAL_DEFAULTS["max_parallel_connections"],
        )
        log.warning("  extraction:\n    max_parallel_connections: 4")
        return dict(GLOBAL_DEFAULTS)

    ctx = "settings: extraction"
    # PT-041: retired key LOUDLY refused - unknown keys are tolerated
    # by schema design, so a silent rename would silently fall back to
    # the default (1) on every deployed settings file. The refusal
    # names the successor so the operator's fix is one edit.
    if "max_parallel_folders" in block:
        raise ValueError(
            f"{ctx}: 'max_parallel_folders' is retired - rename it to "
            f"'max_parallel_connections' (same meaning; folders are "
            f"1:1 with connections)"
        )
    return {
        "max_parallel_connections": _int_ge(
            block.get(
                "max_parallel_connections", GLOBAL_DEFAULTS["max_parallel_connections"]
            ),
            "max_parallel_connections",
            ctx,
            1,
        ),
        "keepalive_minutes": _int_ge(
            block.get("keepalive_minutes", GLOBAL_DEFAULTS["keepalive_minutes"]),
            "keepalive_minutes",
            ctx,
            1,
        ),
        # T-004 (DD-003): 0 is the UNBOUNDED sentinel - recycle never
        # fires on idle gap (the probe safety net, if enabled, still
        # runs). Every other value must be >= 1.
        "session_idle_recycle_minutes": _int_ge_or_sentinel_zero(
            block.get(
                "session_idle_recycle_minutes",
                GLOBAL_DEFAULTS["session_idle_recycle_minutes"],
            ),
            "session_idle_recycle_minutes",
            ctx,
        ),
        # T-004 (DD-002/DD-003): strict bool; a truthy 1/"true" must
        # not slip through.
        "session_liveness_probe": _strict_bool(
            block.get(
                "session_liveness_probe",
                GLOBAL_DEFAULTS["session_liveness_probe"],
            ),
            "session_liveness_probe",
            ctx,
        ),
    }


# --------------------------------------------- C1-PERF-001: memory ---
_MEMORY_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}


def parse_memory_limit_bytes(text: object) -> int | None:
    """Parse a DuckDB-style memory limit into bytes.

    "10GB" / "512 MB" / "1073741824" -> bytes; DuckDB scopes GB as
    binary (1024^3), so the parser matches. None when the value does
    not parse - callers skip the worst-case check rather than guess.
    """
    if not isinstance(text, str):
        return None
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*", text)
    if not m:
        return None
    number, unit = m.group(1), m.group(2).upper()
    if unit == "":
        return int(float(number))
    mult = _MEMORY_UNITS.get(unit)
    if mult is None:
        return None
    return int(float(number) * mult)


def total_system_memory_bytes() -> int | None:
    """Best-effort total physical memory; None when the platform hides it.

    POSIX: sysconf(SC_PHYS_PAGES) x SC_PAGE_SIZE. Windows: the ctypes
    GlobalMemoryStatusEx path. Anything else (or any failure) -> None,
    and the caller skips the worst-case check instead of guessing.
    """
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        pass
    try:
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        # windll is Windows-only; on POSIX it is absent (getattr keeps the
        # checkers quiet on every platform) and the path returns None.
        windll = getattr(ctypes, "windll", None)
        if windll is not None and windll.kernel32.GlobalMemoryStatusEx(
            ctypes.byref(status)
        ):
            return int(status.ullTotalPhys)
    except (AttributeError, OSError):
        pass
    return None


def duckdb_memory_worst_case_warning(
    memory_limit: object, worst_case_sessions: int
) -> str | None:
    """C1-PERF-001: the AGGREGATE is what infrastructure feels, not the knob.

    DuckDB scopes memory_limit PER CONNECTION (per session), so the
    worst-case aggregate is memory_limit x worst_case_sessions - the
    plan's hard ceiling (max_parallel_connections x table_concurrency,
    printed by --dry-run). Returns the warning text when that product
    exceeds ~50% of total system memory; None when either side is
    unknown (unparseable limit, hidden platform memory) or within
    budget. A warning, never a refusal: the ceiling is the operator's
    to weigh.
    """
    limit = parse_memory_limit_bytes(memory_limit)
    total = total_system_memory_bytes()
    if limit is None or total is None or worst_case_sessions <= 0:
        return None
    product = limit * worst_case_sessions
    if product > total // 2:
        return (
            f"duckdb.memory_limit={limit} x worst_case_sessions="
            f"{worst_case_sessions} = {product / 1024**3:.1f} GiB "
            f"aggregate - over ~50% of the {total / 1024**3:.1f} GiB "
            "system memory. memory_limit is PER CONNECTION: the aggregate, "
            "not the knob, is what infrastructure feels. Lower "
            "memory_limit, max_parallel_connections, or table_concurrency."
        )
    return None


# ------------------------------------------------------------ connections ---
def _table_concurrency(value: object, ctx: str) -> int:
    """table_concurrency must be an int 1 or 2 - a HARD session ceiling.

    Worst-case sessions = max_parallel_connections x table_concurrency,
    capped at 4 x 2 = 8 (the ceiling approved for infrastructure).
    Values above 2 are rejected here, not merely discouraged: the
    ceiling lives in validation, so no config can ever exceed it.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2):
        raise ValueError(
            f"{ctx}: 'table_concurrency' must be 1 or 2 "
            f"(hard session ceiling: max_parallel_connections x 2), got {value!r}"
        )
    return value


def validate_connection(pipe_name: str, conn_name: str, conn_cfg: dict) -> dict:
    """Validate one connection's knobs; return its normalized summary.

    Raises ValueError naming pipe, connection, key and range. Unknown
    extra keys in conn_cfg are ignored here (the connector schemas own
    their keys; this module only reads the parallel-extraction knobs).
    """
    ctx = f"pipe '{pipe_name}' connection '{conn_name}'"
    out: dict = {
        "folder": conn_cfg["folder"],
        "type": conn_cfg["type"],
        "table_concurrency": _table_concurrency(
            conn_cfg.get("table_concurrency", CONN_DEFAULTS["table_concurrency"]), ctx
        ),
        "retries": _int_ge(
            conn_cfg.get("retries", CONN_DEFAULTS["retries"]), "retries", ctx, 0
        ),
        "retry_backoff_seconds": _int_ge(
            conn_cfg.get(
                "retry_backoff_seconds", CONN_DEFAULTS["retry_backoff_seconds"]
            ),
            "retry_backoff_seconds",
            ctx,
            1,
        ),
    }

    if "serial_group" in conn_cfg:
        group = conn_cfg["serial_group"]
        if not isinstance(group, str) or not SERIAL_GROUP_RE.fullmatch(group):
            raise ValueError(
                f"{ctx}: 'serial_group' must match "
                f"^[a-z0-9][a-z0-9_-]*$ (lowercase letters, digits, "
                f"'-', '_', not starting with '-'/'_'), got {group!r}"
            )
        out["serial_group"] = group
    # PT-032 (B8): forward the schedule block (validated upstream by the
    # connector schemas at Tier-1) so the dry-run banner can render the
    # due/not-due set. Absent = due every day (no change to plan math).
    if "schedule" in conn_cfg:
        out["schedule"] = conn_cfg["schedule"]
    return out


def validate_pipe_connections(pipe_name: str, cfg: dict) -> dict[str, dict]:
    """Validate every connection of one pipe; return {name: summary}."""
    return {
        name: validate_connection(pipe_name, name, conn_cfg)
        for name, conn_cfg in cfg["connections"].items()
    }


def validate_dpl_table_ids(
    pipe_tables: Sequence[tuple[str, Sequence[object]]],
) -> None:
    """Validate the DPL TABLE ID contract across ALL registered pipes.

    T-006 B-002 (T6-11/T6-13): every table entry of every registered
    pipe must carry a `dpl_table_id` satisfying the frozen grammar (the
    predicate lives in dpl/common/handoff.py - ONE rule, one home), and
    the IDs must be UNIQUE across all pipes of the environment. This is
    the cross-pipe namespace only the wrapper sees - the same doctrine
    as build_plan's duplicate-folder check.

    Args:
        pipe_tables: one (pipe_name, tables) pair per registered pipe,
            in registration order; `tables` is the pipe yaml's raw
            tables list (may be empty).

    Raises:
        ValueError: naming pipe, table position, and the offending value
            on the first violation (non-mapping entry, missing key,
            grammar failure, duplicate ID). Refusal, never a guess.
    """
    seen: dict[str, str] = {}
    for pipe_name, tables in pipe_tables:
        for i, entry in enumerate(tables):
            ctx = f"pipe '{pipe_name}' tables[{i}]"
            if not isinstance(entry, dict):
                raise ValueError(f"{ctx}: table entry must be a mapping, got {entry!r}")
            name = entry.get("name")
            if isinstance(name, str) and name:
                ctx = f"{ctx} '{name}'"
            if "dpl_table_id" not in entry:
                raise ValueError(
                    f"{ctx}: 'dpl_table_id' is REQUIRED (T-006) - every "
                    f"table carries the stable pipeline identity: "
                    f"lowercase-first snake_case, max "
                    f"{DPL_TABLE_ID_MAX_LEN} chars, unique across ALL "
                    f"registered pipes"
                )
            value = entry["dpl_table_id"]
            if not is_dpl_table_id(value):
                raise ValueError(
                    f"{ctx}: 'dpl_table_id' {value!r} must match "
                    f"{DPL_TABLE_ID_PATTERN.pattern} (max "
                    f"{DPL_TABLE_ID_MAX_LEN} chars) - lowercase-first, "
                    f"then lowercase letters, digits, underscores"
                )
            first = seen.get(value)
            if first is not None:
                raise ValueError(
                    f"'dpl_table_id' {value!r} is declared twice: {first} "
                    f"and {ctx} - IDs must be unique across ALL registered "
                    f"pipes"
                )
            seen[value] = ctx


# ------------------------------------------------------------------- plan ---
def build_plan(
    max_parallel_connections: int, connections: dict[str, dict], plan_date: dt.date
) -> dict:
    """Fold validated connections into the schedulable plan.

    - Duplicate folders across pipes raise: two connections writing one
      folder would interleave parquet publishes. (Per-pipe validation
      already enforces uniqueness inside a pipe; this is the cross-pipe
      check - the namespace only the wrapper sees.)
    - Connections sharing serial_group are reported as ONE chain task.
    - worst_case_sessions = max_parallel_connections x max(table_concurrency):
      the number we can state to infrastructure as the hard ceiling.
    """
    folders: list[str] = []
    for name, c in connections.items():
        if c["folder"] in folders:
            clash = next(
                n
                for n, cc in connections.items()
                if cc["folder"] == c["folder"] and n != name
            )
            raise ValueError(
                f"duplicate folder '{c['folder']}' across connections "
                f"'{clash}' and '{name}' - two connections must never "
                f"write one folder"
            )
        folders.append(c["folder"])

    groups: dict[str, list[str]] = {}
    for name, c in connections.items():
        g = c.get("serial_group")
        if g:
            groups.setdefault(g, []).append(name)

    ungrouped = [n for n, c in connections.items() if not c.get("serial_group")]
    max_conc = max((c["table_concurrency"] for c in connections.values()), default=1)
    return {
        "max_parallel_connections": max_parallel_connections,
        "connections": connections,
        "serial_groups": groups,
        "ungrouped": ungrouped,
        "tasks": len(ungrouped) + len(groups),
        "worst_case_sessions": max_parallel_connections * max_conc,
        "plan_date": plan_date,
    }


def format_schedule_visibility(conns: dict[str, dict], plan_date: dt.date) -> list[str]:
    """Due/not-due lines for the plan date - one line per connection.

    Same is_due the extractors use at run time (schedule.is_due via
    the connection-summary shim), so the banner can never disagree
    with the run's decider. As-of (T-0/T-1/T-2) is NOT part of this
    block: schedule says WHEN, as_of says HOW FAR BACK - and dry-run
    shows due-set, not coverage math.
    """
    from dpl.common import schedule as schedule_mod

    due: list[str] = []
    not_due: list[str] = []
    for name, c in conns.items():
        if "schedule" in c:
            if schedule_mod.is_due_connection(c, plan_date):
                due.append(name)
            else:
                not_due.append(name)
    lines = [
        "",
        f"schedule (for {plan_date.isoformat()}):",
        f"  due      : {', '.join(due) if due else '(none)'}",
        f"  not due  : {', '.join(not_due) if not_due else '(none)'}",
        ("  (connections without a schedule are due every day - not listed above)"),
    ]
    return lines


def format_plan(plan: dict) -> str:
    """Render the plan as the operator-facing dry-run block (stdout).

    Column widths adapt to the longest actual value (floored at the
    column label) so long connection/folder names can never break
    alignment; the banner width derives from the table itself.
    """
    conns = plan["connections"]

    w_conn = max([len("connection")] + [len(n) for n in conns]) + 2
    w_type = max([len("type")] + [len(c["type"]) for c in conns.values()]) + 2
    w_fold = max([len("folder")] + [len(c["folder"]) for c in conns.values()]) + 2
    w_num = len("backoff") + 2  # right-aligned numeric columns

    header = (
        f"{'connection':<{w_conn}}{'type':<{w_type}}{'folder':<{w_fold}}"
        f"{'conc':>{w_num}}{'retries':>{w_num}}{'backoff':>{w_num}}"
        "  serial_group"
    )
    width = (math.floor(len(header) / 2) * 2) + 2

    lines = [
        "=" * width,
        " " * (math.floor(width / 2) - 8) + "EXTRACTION PLAN",
        "=" * width,
        (
            f"max_parallel_connections : {plan['max_parallel_connections']}"
            "  (settings: extraction.max_parallel_connections)"
        ),
        (
            "keepalive_minutes    : see settings (driver keepalive: Oracle uses"
            " expire_time; AD ruling: reconnect on drop - no keepalive)"
        ),
        "",
        header,
    ]
    for name, c in conns.items():
        lines.append(
            f"{name:<{w_conn}}{c['type']:<{w_type}}{c['folder']:<{w_fold}}"
            f"{c['table_concurrency']:>{w_num}}{c['retries']:>{w_num}}"
            f"{c['retry_backoff_seconds']:>{w_num}}"
            f"  {c.get('serial_group', '-')}"
        )
    if plan["serial_groups"]:
        lines.append("")
        lines.append("serial groups (members NEVER run in parallel):")
        for g, members in plan["serial_groups"].items():
            lines.append(f"  {g}: {', '.join(members)}  -> one chain (config order)")
    max_conc = max((c["table_concurrency"] for c in conns.values()), default=1)
    lines += [
        "",
        (
            f"schedulable tasks   : {plan['tasks']} "
            f"({len(plan['ungrouped'])} free folder(s) + "
            f"{len(plan['serial_groups'])} chain(s))"
        ),
        (
            f"worst-case sessions : {plan['worst_case_sessions']} "
            f"(= max_parallel_connections {plan['max_parallel_connections']} x "
            f"max table_concurrency {max_conc})"
        ),
    ]
    # PT-032 (B8, design 4): schedule visibility - which connections are
    # due today, which are not. Rendered only when at least one summary
    # carries a schedule block, so unscheduled legacy configs see no new
    # banner. The date is the run date, stated (schedule questions are
    # date questions); weekend/month-end edge words come from the same
    # schedule.is_due the extractors use at run time.
    if any("schedule" in c for c in conns.values()):
        lines += format_schedule_visibility(conns, plan["plan_date"])
    lines += ["=" * width]
    return "\n".join(lines)
