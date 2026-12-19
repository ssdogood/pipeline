# dpl/budget/__init__.py
"""T-008 — the DuckDB aggregate-memory bound (facade).

Root-level cross-cutting package: the machine's TOTAL DuckDB memory
demand is bounded here — a percentage-of-RAM budget (template 40%)
divided by a fixed session cap (template 8), applied at session creation.
DuckDB scopes memory_limit per session and never bounds the aggregate;
that bound is the pipeline's job (BR R-001).

This facade is the package's ONLY public surface: consumers (dpl.storage,
dpl.stg, dpl.wrapper) import from ``dpl.budget`` and nothing deeper.
"""

from __future__ import annotations

from dpl.budget.gate import SessionGate, observed_peak
from dpl.budget.policy import (
    DEFAULT_BUDGET_PERCENT,
    DEFAULT_MAX_SESSIONS,
    DEFAULT_SPILL_PER_SESSION,
    DISCIPLINE_SESSIONS_PER_TABLE,
    BudgetPolicy,
    derive_limits,
    format_memory_bytes,
    get_policy,
    house_scratch_root,
    install_policy,
    reset_policy,
    resolve_policy,
    structural_demand,
)

__all__ = [
    # facade
    "BudgetPolicy",
    "SessionGate",
    "observed_peak",
    "derive_limits",
    "format_memory_bytes",
    "get_policy",
    "house_scratch_root",
    "install_policy",
    "reset_policy",
    "resolve_policy",
    # structural demand (T-011 R-004/DD-001): the single-source formula
    "DISCIPLINE_SESSIONS_PER_TABLE",
    "structural_demand",
    # template defaults (owner ruling 2026-12-13 [user])
    "DEFAULT_BUDGET_PERCENT",
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_SPILL_PER_SESSION",
]
