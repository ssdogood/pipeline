# tests/unit/budget/conftest.py
"""Home-local hygiene for the budget test suite.

The policy layer memoises per process (dpl.budget.policy caches settings +
policy), and the DEFAULT engine (dpl.storage, module-level) caches its gate
once built. Tests that install an override policy must not leak EITHER into
other test homes (pytest runs homes alphabetically in ONE process): this
autouse fixture resets both around EVERY test in this home.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from dpl.budget import gate as gate_mod
from dpl.budget import policy as budget_policy


def _clear_gate_state() -> None:
    """Empty the gate registry (module-level in dpl.budget.gate) so no
    test leaks held slots or registry keys into the next one."""
    with gate_mod._STATE_LOCK:  # pyright: ignore[reportPrivateUsage]
        gate_mod._HELD.clear()  # pyright: ignore[reportPrivateUsage]
        gate_mod._HANDLES.clear()  # pyright: ignore[reportPrivateUsage]
        gate_mod._PEAK.clear()  # pyright: ignore[reportPrivateUsage]


def _neutralise_default_engine_gate() -> None:
    """Drop the default engine's cached gate so the next builder reads the
    CURRENT policy (test-only surgery; the gate is engine-private)."""
    from dpl.storage import engine as engine_mod

    eng: Any = engine_mod.get_default_engine()
    gate = getattr(eng, "_gate", None)
    if gate is not None:
        eng._gate = None  # pyright: ignore[reportPrivateUsage]
        eng._slots.clear()  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def _reset_budget_world() -> Iterator[None]:
    budget_policy.reset_policy()
    _neutralise_default_engine_gate()
    _clear_gate_state()
    yield
    budget_policy.reset_policy()
    _neutralise_default_engine_gate()
    _clear_gate_state()
