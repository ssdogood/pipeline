# dpl/budget/policy.py
"""T-008 — the aggregate memory budget: PURE policy + one thin edge.

DuckDB scopes ``memory_limit`` PER SESSION; it never bounds a machine's
total DuckDB footprint (DuckDB team: the limit "applies to that process
alone", and even then only the buffer manager). The AGGREGATE bound is
the pipeline's job (T-008 BR R-001): a percentage-of-RAM budget, divided
by a fixed session cap, applied at session creation and never re-divided
live (the PostHog duckgres walk-back lesson, Feb 2026).

Layering (DD-001): this is a ROOT-LEVEL cross-cutting module - it imports
NO stage package and NO dpl.storage; dpl.storage and dpl.stg both import
IT (the same dependency direction as dpl.common). The memory-domain
primitives (``parse_memory_limit_bytes``, ``total_system_memory_bytes``)
live here as their single source of truth; dpl.stg.lib.extraction_config
re-exports them for its existing consumers (C1-PERF-001 warning path).

Purity (Coding-Standards §2.1): ``derive_limits`` and ``clamp_session_limit``
are PURE transforms; ``resolve_policy`` is the thin edge that touches the
environment (settings dict in, machine RAM probed, refusal on unknown RAM).

Template defaults (owner ruling 2026-12-13 [user]): budget 40% of total
RAM, session cap 8, spill 8GB/session. They live HERE as the single source
of truth; the knob registry (B-002) references these constants.

Born pyright-strict (ratchet convention, 2026-11-25).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import cast

from dpl.logging import get_run_logger

__func_msg__ = {
    "name": "budget policy",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "the aggregate DuckDB memory budget (T-008):\n"
        "   1. pure derivation (RAM x percent / cap -> per-session bytes),\n"
        "   2. the clamped legacy memory_limit semantics (min(explicit, derived)),\n"
        "   3. the settings edge: resolve_policy refuses when total RAM is unknown"
    ),
}

log = get_run_logger("dpl.budget")

# ------------------------------------------------------- template defaults ---
#: Owner ruling 2026-12-13 [user] (OI-01): the aggregate budget is a
#: PERCENTAGE of machine RAM, never an absolute number. Template value.
DEFAULT_BUDGET_PERCENT = 40
#: Owner ruling 2026-12-13 [user] (OI-03): machine-wide concurrent
#: session cap. Template value; holds when trf/dwh arrive (all legs share
#: the cap - T-001 sets its worker knobs against this mechanism).
DEFAULT_MAX_SESSIONS = 8
#: Owner ruling 2026-12-13 [user] (OI-04): per-session spill ceiling.
#: Template value; the engine knob is per-instance, so the aggregate on
#: disk is cap x this - guarded at resolve time (DD-006). The STRING form
#: is what the settings templates carry; the BYTES form is the policy
#: constant - a test pins that the two agree.
DEFAULT_SPILL_PER_SESSION = "8GB"
DEFAULT_SPILL_PER_SESSION_BYTES: int = 8 * 1024**3

# --------------------------------------------- memory-domain primitives ---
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


# ------------------------------------------------------------- policy core ---
def _int_in_range(value: object, low: int, high: int, label: str) -> int:
    """An int value within [low, high] - bools are NOT ints here.

    Runtime validation for untyped callers (settings can carry anything);
    the message names the offending value and the accepted range.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}: expected an int in [{low}, {high}], got {value!r}")
    if not low <= value <= high:
        raise ValueError(f"{label}: expected an int in [{low}, {high}], got {value!r}")
    return value


def derive_limits(total_ram_bytes: int, budget_percent: int, max_sessions: int) -> int:
    """PURE: the per-session memory limit the budget implies.

    ``total_ram_bytes x budget_percent / 100 / max_sessions`` with
    integer division, floored at 1 byte. The division is by the FIXED cap
    (not the live count - DD-002), so the total demand is <= budget by
    construction at any concurrency, and every session gets the same
    limit for the life of the run.

    Raises:
        ValueError: naming the offending argument when total RAM is not
            positive, the percentage is outside 1-100, or the cap is < 1.
    """
    _int_in_range(total_ram_bytes, 1, 2**63, "total_ram_bytes")
    _int_in_range(budget_percent, 1, 100, "duckdb.budget_percent")
    _int_in_range(max_sessions, 1, 10**9, "duckdb.max_sessions")
    return max(1, (total_ram_bytes * budget_percent // 100) // max_sessions)


def clamp_session_limit(per_session_bytes: int, explicit_bytes: int | None) -> int:
    """PURE: the effective per-session limit (R-002, DD-005).

    The legacy ``duckdb.memory_limit`` knob survives as an OPTIONAL
    per-session ceiling that can only TIGHTEN: effective = min(explicit,
    derived). No configuration path escapes the budget.
    """
    if explicit_bytes is None:
        return per_session_bytes
    return min(explicit_bytes, per_session_bytes)


@dataclass(frozen=True)
class BudgetPolicy:
    """The resolved aggregate-memory policy for one run (frozen contract).

    Attributes:
        total_ram_bytes: the machine's total physical memory (probed).
        budget_percent: the operator-set percentage of RAM (template 40).
        budget_bytes: total_ram_bytes x budget_percent / 100.
        max_sessions: the machine-wide concurrent-session cap (template 8).
        per_session_bytes: the derived per-session limit (DD-002).
        spill_per_session_bytes: the per-session spill ceiling (template 8GB).
    """

    total_ram_bytes: int
    budget_percent: int
    budget_bytes: int
    max_sessions: int
    per_session_bytes: int
    spill_per_session_bytes: int


def resolve_policy(settings: dict[str, object]) -> BudgetPolicy:
    """The thin edge: settings dict in, frozen policy out.

    Reads the ``duckdb:`` section (absent section = template defaults -
    the safe-upgrade pattern), validates each knob loudly, probes total
    machine RAM, and REFUSES (ValueError, actionable message) when the
    platform hides it (R-007: never a silent guess - a percentage OF RAM
    cannot be computed without it). An unparseable ``memory_limit`` or
    ``spill_per_session`` warns loudly and falls back to the template
    value (R-005, owner ruling OI-02: the fallback IS the budget path).
    """
    raw_section = settings.get("duckdb", {})
    if not isinstance(raw_section, dict):
        raise ValueError(
            f"settings duckdb: expected a mapping, got {type(raw_section).__name__}"
        )
    raw = cast(
        dict[str, object], raw_section
    )  # isinstance narrows to Unknown; cast once

    budget_percent = _int_in_range(
        raw.get("budget_percent", DEFAULT_BUDGET_PERCENT),
        1,
        100,
        "duckdb.budget_percent",
    )
    max_sessions = _int_in_range(
        raw.get("max_sessions", DEFAULT_MAX_SESSIONS), 1, 10**9, "duckdb.max_sessions"
    )

    spill = _warned_memory_setting(
        raw,
        "spill_per_session",
        DEFAULT_SPILL_PER_SESSION,
        DEFAULT_SPILL_PER_SESSION_BYTES,
    )

    # R-005: a present-but-unparseable legacy limit warns loudly; it
    # never silently inherits the engine default (the clamped semantics
    # make the knob safe either way - DD-005).
    if (
        "memory_limit" in raw
        and raw["memory_limit"] is not None
        and parse_memory_limit_bytes(raw["memory_limit"]) is None
    ):
        log.warning(
            "settings duckdb.memory_limit=%r does not parse; the derived "
            "budget share applies instead (the knob is optional and can "
            "only tighten)",
            raw["memory_limit"],
        )

    total = total_system_memory_bytes()
    if total is None or total <= 0:
        raise ValueError(
            "total system memory could not be determined on this platform - "
            "the percentage-based DuckDB budget needs it (R-007 refuses "
            "rather than guesses); consult the runbook"
        )

    per_session = derive_limits(total, budget_percent, max_sessions)
    return BudgetPolicy(
        total_ram_bytes=total,
        budget_percent=budget_percent,
        budget_bytes=total * budget_percent // 100,
        max_sessions=max_sessions,
        per_session_bytes=per_session,
        spill_per_session_bytes=spill,
    )


def _warned_memory_setting(
    raw: dict[str, object], key: str, fallback_text: object, fallback_bytes: int
) -> int:
    """A memory-string knob value: parsed, or warned-and-defaulted (R-005).

    The fallback is passed as a BYTES constant (house-controlled), so no
    re-parse can fail at runtime and no assert is needed (Coding-Standards
    §5: assert is test-only). A test pins that the string and bytes
    template constants agree.
    """
    value = raw.get(key, fallback_text)
    parsed = parse_memory_limit_bytes(value)
    if parsed is None or parsed <= 0:
        log.warning(
            "settings duckdb.%s=%r is missing or unparseable; falling back "
            "to the template value %r (owner ruling OI-02: warn, then apply "
            "the budget path)",
            key,
            value,
            fallback_text,
        )
        return fallback_bytes
    return parsed
