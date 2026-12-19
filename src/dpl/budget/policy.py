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

Purity (Coding-Standards §2.1): ``derive_limits`` is a PURE transform;
``resolve_policy`` is the thin edge that touches the environment (settings
dict in, machine RAM probed, refusal on unknown RAM). Owner ruling
2026-12-13: the legacy ``duckdb.memory_limit`` knob is RETIRED - the
per-session limit is DERIVED, never configured (one source of truth).

Template defaults (owner ruling 2026-12-13 [user]): budget 40% of total
RAM, session cap 8, spill 8GiB/session (binary family since T-009 B-001,
owner ruling 2026-12-15); the CEILING on budget_percent is 60
(owner ruling: DuckDB's 80% default assumes sole occupancy - DPL is a
co-tenant). They live HERE as the single source of truth; the knob registry
(B-002) references these constants.

Resolution edge (B-004): get_policy() memoises the policy resolved from
the ACTIVE environment's settings (house resolve_environment + load_settings
- the same lazy pattern history_db.py uses); install_policy/reset_policy
are the test/hermetic override seam.

Born pyright-strict (ratchet convention, 2026-11-25).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from dpl.logging import get_run_logger

__func_msg__ = {
    "name": "budget policy",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "the aggregate DuckDB memory budget (T-008):\n"
        "   1. pure derivation (RAM x percent / cap -> per-session bytes),\n"
        "   2. the settings edge: resolve_policy refuses when total RAM is unknown"
    ),
}

log = get_run_logger("dpl.budget")

# ------------------------------------------------------- template defaults ---
#: Owner ruling 2026-12-13 [user] (OI-01): the aggregate budget is a
#: PERCENTAGE of machine RAM, never an absolute number. Template value.
DEFAULT_BUDGET_PERCENT = 40
#: Owner ruling 2026-12-13 [user]: the CEILING on budget_percent is 60 -
#: DuckDB's own 80% default assumes sole occupancy; DPL shares the box
#: with Python, Polars, the Oracle client and the OS. The registry enforces
#: the same ceiling at the config layer (test pins both to 60).
_BUDGET_PERCENT_CEILING = 60
#: Owner ruling 2026-12-13 [user] (OI-03): machine-wide concurrent
#: session cap. Template value; holds when trf/dwh arrive (all legs share
#: the cap - T-001 sets its worker knobs against this mechanism).
DEFAULT_MAX_SESSIONS = 8
#: Owner ruling 2026-12-13 [user] (OI-04): per-session spill ceiling.
#: Template value; the engine knob is per-instance, so the aggregate on
#: disk is cap x this - guarded at resolve time (DD-006). The STRING form
#: is what the settings templates carry; the BYTES form is the policy
#: constant - a test pins that the two agree. T-009 B-001 (owner ruling
#: 2026-12-15, OQ-003): the string carries the BINARY family ("8GiB") so
#: the effective cap stays exactly 8 x 1024^3 now that the parser scores
#: "GB" decimal (DuckDB semantics, J-072).
DEFAULT_SPILL_PER_SESSION = "8GiB"
DEFAULT_SPILL_PER_SESSION_BYTES: int = 8 * 1024**3

# --------------------------------------------- memory-domain primitives ---
#: DuckDB unit semantics (T-009 B-001, owner ruling 2026-12-15, J-072):
#: the SHORT family KB..TB is DECIMAL (1000^i); the BINARY family
#: KiB..TiB is 1024^i. Verified empirically against DuckDB 2.0.0 on
#: 2026-12-15 ("8GB" reads back 7.4 GiB; "8GiB" reads back 8.0 GiB).
#: Unit matching is case-insensitive - DuckDB accepts "8gb"/"8gib" alike.
_MEMORY_UNITS_DECIMAL = {
    "B": 1,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
}
_MEMORY_UNITS_BINARY = {"KIB": 1024, "MIB": 1024**2, "GIB": 1024**3, "TIB": 1024**4}


def parse_memory_limit_bytes(text: object) -> int | None:
    """Parse a DuckDB-style memory limit into bytes.

    DuckDB unit semantics (owner ruling 2026-12-15, J-072): the SHORT
    family KB..TB is DECIMAL (1000^i) and the BINARY family KiB..TiB is
    1024^i - "8GB" is 8 x 1000^3, "8GiB" is 8 x 1024^3. Unit matching
    is case-insensitive (DuckDB accepts both cases). "8B" and unitless
    strings stay exact bytes (parser-side leniency). None when the value
    does not parse - callers skip the worst-case check rather than guess.
    """
    if not isinstance(text, str):
        return None
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*", text)
    if not m:
        return None
    number, unit = m.group(1), m.group(2).upper()
    if unit == "":
        return int(float(number))
    mult = _MEMORY_UNITS_DECIMAL.get(unit)
    if mult is None:
        mult = _MEMORY_UNITS_BINARY.get(unit)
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
def format_memory_bytes(value: int) -> str:
    """DuckDB memory-string for an exact byte count: "<n>B".

    DuckDB 2.0 REQUIRES a unit on memory settings (a bare integer is a
    Parser Error); the "B" suffix is exact (no float rounding) and the
    engine normalises it for display. PURE.
    """
    return f"{value}B"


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
            positive, the percentage is outside 1-60 (the owner ceiling),
            or the cap is < 1.
    """
    _int_in_range(total_ram_bytes, 1, 2**63, "total_ram_bytes")
    _int_in_range(budget_percent, 1, _BUDGET_PERCENT_CEILING, "duckdb.budget_percent")
    _int_in_range(max_sessions, 1, 10**9, "duckdb.max_sessions")
    return max(1, (total_ram_bytes * budget_percent // 100) // max_sessions)


# --------------------------------------------- structural demand (T-011) ---
#: T-011 (owner rulings 2026-12-14/19; J-078/J-076): the session-
#: invariant discipline - how many gated DuckDB sessions ONE in-flight
#: table holds under the CURRENT architecture. Value 1 (flipped from the
#: interim 2 at T-011 B-009, owner doctrine 2026-12-19): stg now stores
#: the source result set AS-IS - its cleansing session is gone by
#: construction - so ONE table = ONE gated session (the storage writer's;
#: J-076 final form: cap >= per-leg tables-in-flight, no multiplier).
#: ONE named constant, ONE definition - "measure at one place and it
#: should be at one place only and exactly what is being set" (owner's
#: words; T-011 BR R-004 / DD-001). The startup guard, the run-end
#: tripwire, and the capacity line all consume structural_demand - the
#: flip moved all three with one edit (R-004).
DISCIPLINE_SESSIONS_PER_TABLE = 1


def structural_demand(worst_case_sessions: int) -> int:
    """PURE: the gated-session demand the current discipline implies.

    ``worst_case_sessions x DISCIPLINE_SESSIONS_PER_TABLE`` - the
    SINGLE-SOURCE expected-demand formula (T-011 R-004): the runtime
    capacity line, the startup guard (B-002), and the run-end tripwire
    (B-003) all consume THIS and nothing else, so the discipline flip
    (T-011 B-009) was one constant change reviewed at the gate - never
    three copies drifting apart.

    Args:
        worst_case_sessions: the plan's hard ceiling on tables in flight
            (max_parallel_connections x max table_concurrency; an int
            >= 0). Bools are NOT ints here (house rule).

    Returns:
        The structural session demand for that plan.

    Raises:
        ValueError: naming the argument when it is not an int >= 0.
    """
    _int_in_range(worst_case_sessions, 0, 10**9, "worst_case_sessions")
    return worst_case_sessions * DISCIPLINE_SESSIONS_PER_TABLE


def validate_startup_capacity(policy: BudgetPolicy, worst_case_sessions: int) -> None:
    """Fail-fast refusal when the session cap is below structural demand.

    T-011 R-002 (owner ruling 2026-12-19, RV-001): NUMBER-AGNOSTIC -
    the guard compares LIVE values at startup for any (cap, demand):
    cap >= demand PASSES (headroom or exact - neither is special-cased),
    cap < demand raises ValueError naming cap, demand, and the remedy.
    Demand comes from ``structural_demand`` - the single source (R-004) -
    so the discipline flip (T-011 B-009) moved the guard consistently.
    Nothing persists between runs: the comparison is live, every start (DD-002).

    Raises:
        ValueError: naming ``duckdb.max_sessions`` when the cap is below
            demand, or when the cap itself is not an int >= 1.
    """
    _int_in_range(policy.max_sessions, 1, 10**9, "duckdb.max_sessions")
    demand = structural_demand(worst_case_sessions)
    if policy.max_sessions < demand:
        raise ValueError(
            f"duckdb.max_sessions (cap {policy.max_sessions}) is below the "
            f"structural session demand ({demand} = "
            f"{DISCIPLINE_SESSIONS_PER_TABLE} x worst_case_sessions "
            f"{worst_case_sessions}) - raise duckdb.max_sessions to >= "
            f"{demand} or lower parallelism (T-011 session invariant: "
            f"source-side sessions never exceed connections x "
            f"table_concurrency)"
        )


@dataclass(frozen=True)
class BudgetPolicy:
    """The resolved aggregate-memory policy for one run (frozen contract).

    Attributes:
        total_ram_bytes: the machine's total physical memory (probed).
        budget_percent: the operator-set percentage of RAM (template 40).
        budget_bytes: total_ram_bytes x budget_percent / 100.
        max_sessions: the machine-wide concurrent-session cap (template 8).
        per_session_bytes: the derived per-session limit (DD-002).
        spill_per_session_bytes: the per-session spill ceiling (template 8GiB).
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
    cannot be computed without it). An unparseable ``spill_per_session``
    warns loudly and falls back to the template value (R-005, owner
    ruling OI-02: the fallback IS the budget path). The legacy
    ``memory_limit`` knob is RETIRED (owner ruling 2026-12-13): the
    per-session limit is DERIVED, never configured - one source of truth.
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
        _BUDGET_PERCENT_CEILING,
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


# ------------------------------------------------- resolution edge (B-004) ---
_settings_cache: dict[str, object] | None = None
_policy_cache: BudgetPolicy | None = None


def _active_settings() -> dict[str, object]:
    """The ACTIVE environment's settings, memoised per process.

    House resolution: resolve_environment() (config/environment.yaml under
    DPL_HOME) -> load_settings() strict validation. The same lazy pattern
    dpl.history.history_db uses for the history DB path.
    """
    global _settings_cache
    if _settings_cache is None:
        from dpl.env.environment import resolve_environment
        from dpl.env.loader import load_settings

        path = str(resolve_environment().folder / "settings.yaml")
        loaded = load_settings(path)
        if loaded is None:
            raise ValueError(
                f"cannot resolve the DuckDB memory budget: settings file "
                f"{path!r} failed to load; fix the config or point DPL_HOME "
                f"at a healthy environment folder"
            )
        _settings_cache = cast(dict[str, object], loaded)
    return _settings_cache


def house_scratch_root() -> Path:
    """The machine-wide scratch root from the ACTIVE settings (absolute).

    The gate identity anchor: every seam resolves its gate directory
    through THIS value, so stg and storage sessions share one turnstile
    regardless of how each seam spells paths.scratch_root.
    """
    # the schema layer guarantees the paths section is a validated mapping
    paths_section = cast(dict[str, object], _active_settings().get("paths", {}))
    raw = paths_section.get("scratch_root", "data/scratch")
    root = Path(str(raw)).expanduser()
    if not root.is_absolute():
        from dpl.common.paths import get_project_root

        root = get_project_root() / root
    return root


def get_policy() -> BudgetPolicy:
    """The process-wide policy, resolved ONCE from the active settings.

    First resolution also runs the spill-headroom guard (R-006/OI-04):
    warns when cap x per-session spill exceeds the free scratch-disk
    bytes - the aggregate-on-disk product the engine's per-instance knob
    cannot bound by itself.
    """
    global _policy_cache
    if _policy_cache is None:
        settings = _active_settings()
        _policy_cache = resolve_policy(settings)
        _guard_spill_headroom(_policy_cache)
    return _policy_cache


def install_policy(policy: BudgetPolicy) -> None:
    """Override the memoised policy (test/hermetic seam)."""
    global _policy_cache
    _policy_cache = policy


def reset_policy() -> None:
    """Clear both caches (test seam; next get_policy re-resolves)."""
    global _settings_cache, _policy_cache
    _settings_cache = None
    _policy_cache = None


def _guard_spill_headroom(policy: BudgetPolicy) -> None:
    """Warn once when cap x spill exceeds the free scratch volume (R-006)."""
    import shutil

    try:
        free = shutil.disk_usage(house_scratch_root()).free
    except OSError:
        return  # unprobeable volume: never let the guard itself fail a run
    product = policy.max_sessions * policy.spill_per_session_bytes
    if product > free:
        log.warning(
            "duckdb spill headroom: max_sessions(%d) x spill_per_session(%.1f "
            "GiB) = %.1f GiB exceeds the %.1f GiB free on the scratch volume "
            "- lower duckdb.max_sessions or duckdb.spill_per_session (R-006 "
            "startup guard)",
            policy.max_sessions,
            policy.spill_per_session_bytes / 1024**3,
            product / 1024**3,
            free / 1024**3,
        )
