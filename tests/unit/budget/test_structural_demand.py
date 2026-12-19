# tests/unit/budget/test_structural_demand.py
"""T-011 B-001 — the single-source expected-demand formula, born strict.

Proves BR R-004 (AC-003) and DD-001:

  - ``structural_demand`` is PURE and exact: worst_case_sessions x
    DISCIPLINE_SESSIONS_PER_TABLE, at the boundaries and beyond;
  - the discipline constant is the INTERIM 2 (owner ruling 2026-12-19;
    J-076 x2 rule) — T-001 flips it to 1 under owner doctrine, and that
    flip must FAIL this pin until the batch updates it deliberately (the
    ratchet bites, not vigilance);
  - SINGLE SOURCE parity (AC-003): exactly one production module defines
    the constant, and the wrapper consumes the formula instead of
    carrying its own arithmetic;
  - bad input is refused loudly, naming the argument (house rule: bools
    are NOT ints).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dpl.budget import policy as budget_policy
from dpl.budget.policy import DISCIPLINE_SESSIONS_PER_TABLE, structural_demand

SRC_DPL = Path(budget_policy.__file__).resolve().parent.parent  # src/dpl


def test_structural_demand_is_exact_multiplication() -> None:
    """structural_demand(w) == w x the discipline constant, exactly."""
    for worst in (0, 1, 2, 4, 8, 17, 1000):
        assert structural_demand(worst) == worst * DISCIPLINE_SESSIONS_PER_TABLE


def test_structural_demand_is_pure() -> None:
    """Repeated calls with the same input agree; no state is touched."""
    first = structural_demand(4)
    second = structural_demand(4)
    assert first == second
    assert structural_demand(4) == first  # unaffected by other calls


def test_discipline_constant_is_the_interim_two() -> None:
    """The interim x2 rule (owner ruling 2026-12-19, J-076).

    T-001 flips this constant to 1 under owner doctrine; this pin MUST
    fail at that flip until the T-001 batch updates it deliberately —
    the ratchet bites, not vigilance.
    """
    assert DISCIPLINE_SESSIONS_PER_TABLE == 2


@pytest.mark.parametrize("bad", [True, False, -1, "2", 2.0, None])
def test_structural_demand_refuses_bad_input(bad: object) -> None:
    """Non-int / negative input is refused, naming the argument."""
    with pytest.raises(ValueError, match="worst_case_sessions"):
        structural_demand(bad)  # type: ignore[arg-type]


def test_single_source_parity_ac_003() -> None:
    """The discipline constant has exactly ONE production definition.

    AC-003's mechanical half: a second copy of the x2 arithmetic
    anywhere in the production tree fails this gate, not a future
    reviewer's grep.
    """
    definition = re.compile(
        r"^DISCIPLINE_SESSIONS_PER_TABLE\s*(:\s*int)?\s*=", re.MULTILINE
    )
    homes: list[str] = []
    for path in sorted(SRC_DPL.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if definition.search(text):
            homes.append(str(path.relative_to(SRC_DPL)))
    assert homes == ["budget/policy.py"], homes


def test_wrapper_consumes_the_formula_not_own_arithmetic() -> None:
    """The wrapper's capacity line calls structural_demand; the inline
    ``2 * worst`` arithmetic is gone (T-011 B-001, DD-001)."""
    run_py = (SRC_DPL / "wrapper" / "run.py").read_text(encoding="utf-8")
    assert "structural_demand" in run_py
    assert "2 * worst" not in run_py
