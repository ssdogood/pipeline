# tests/unit/budget/test_structural_demand.py
"""T-011 B-001/B-002/B-003 — the single-source expected-demand formula,
the startup capacity guard, and the run-end tripwire, born strict.

Proves BR R-004 (AC-003) + DD-001, and BR R-002 (AC-001) + DD-002:

  - ``structural_demand`` is PURE and exact: worst_case_sessions x
    DISCIPLINE_SESSIONS_PER_TABLE, at the boundaries and beyond;
  - the discipline constant is 1 (flipped from the interim 2 at T-011
    B-009, owner doctrine 2026-12-19; J-076 final form: cap >= per-leg
    tables-in-flight, no multiplier) — the pin test FAILED at the flip
    until this batch updated it deliberately (the ratchet bites, not
    vigilance);
  - SINGLE SOURCE parity (AC-003): exactly one production module defines
    the constant, and the wrapper consumes the formula instead of
    carrying its own arithmetic;
  - bad input is refused loudly, naming the argument (house rule: bools
    are NOT ints);
  - B-003 (R-003/AC-002, owner ruling RV-002): the run-end tripwire
    fires ONLY when the observed peak exceeds the structural ceiling
    (ceiling semantics: at-or-below is compliant, never a violation);
    the ceiling the wrapper passes follows the discipline constant.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

import pytest

from dpl.budget import policy as budget_policy
from dpl.budget.policy import (
    DISCIPLINE_SESSIONS_PER_TABLE,
    BudgetPolicy,
    structural_demand,
    validate_startup_capacity,
)

SRC_DPL = Path(budget_policy.__file__).resolve().parent.parent  # src/dpl


def _policy(cap: object) -> BudgetPolicy:
    """A frozen policy carrying the cap under test (and nothing else that
    matters here). cap is typed object on purpose: the guard must refuse
    non-int caps too (house rule: bools are NOT ints)."""
    return BudgetPolicy(
        total_ram_bytes=64 * 1024**3,
        budget_percent=40,
        budget_bytes=64 * 1024**3 * 40 // 100,
        max_sessions=cast(int, cap),  # type: ignore[arg-type]
        per_session_bytes=1,
        spill_per_session_bytes=1,
    )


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


def test_discipline_constant_is_the_flipped_one() -> None:
    """ONE gated session per table (owner doctrine 2026-12-19).

    The interim x2 rule was flipped to 1 at T-011 B-009 (stg stores the
    source result set AS-IS — its cleansing session is gone by
    construction; J-076 final form: cap >= per-leg tables-in-flight, no
    multiplier). This pin FAILED at the flip until the B-009 batch
    updated it deliberately — the ratchet bites, not vigilance.
    """
    assert DISCIPLINE_SESSIONS_PER_TABLE == 1


@pytest.mark.parametrize("bad", [True, False, -1, "2", 2.0, None])
def test_structural_demand_refuses_bad_input(bad: object) -> None:
    """Non-int / negative input is refused, naming the argument."""
    with pytest.raises(ValueError, match="worst_case_sessions"):
        structural_demand(bad)  # type: ignore[arg-type]


def test_single_source_parity_ac_003() -> None:
    """The discipline constant has exactly ONE production definition.

    AC-003's mechanical half: a second copy of the discipline
    arithmetic anywhere in the production tree fails this gate, not a
    future reviewer's grep.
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


# ------------------------------------------------- B-003: run-end tripwire ---


class _FakeRunLogger:
    """Captures formatted log lines for the tripwire assertions (the
    house _FakeLogger pattern: msg % args, lists per level)."""

    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []

    def info(self, msg: str, *args: object) -> None:
        self.infos.append(msg % args if args else msg)

    def warning(self, msg: str, *args: object) -> None:
        self.warnings.append(msg % args if args else msg)


def _hold_peak(n: int) -> None:
    """Drive the per-process observed-peak high-water mark to n through a
    REAL SessionGate (the smoke-suite pattern) - no mocking of the gate."""
    from dpl.budget import SessionGate

    g = SessionGate(budget_policy.house_scratch_root(), n)
    slots = [g.acquire() for _ in range(n)]
    for slot in slots:
        g.release(slot)


def test_tripwire_fires_above_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """observed peak ABOVE the structural maximum -> ONE named WARNING
    line carrying both numbers (R-003/AC-002); the T-008 observed-peak
    info line still rides along (never masks the run record)."""
    from dpl.wrapper import run

    fake = _FakeRunLogger()
    monkeypatch.setattr(
        run,
        "get_run_logger",
        lambda name: fake,  # type: ignore[reportUnknownLambdaType]
    )
    _hold_peak(3)
    run.log_observed_peak(expected=2)
    trip = [w for w in fake.warnings if "TRIPWIRE" in w]
    assert len(trip) == 1
    assert "(3)" in trip[0]
    assert "(2)" in trip[0]
    assert len(fake.infos) == 1


def test_tripwire_silent_at_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """CEILING semantics (owner ruling RV-002): peak == maximum is
    COMPLIANT - the tripwire must not false-alarm (alarm fatigue)."""
    from dpl.wrapper import run

    fake = _FakeRunLogger()
    monkeypatch.setattr(
        run,
        "get_run_logger",
        lambda name: fake,  # type: ignore[reportUnknownLambdaType]
    )
    _hold_peak(3)
    run.log_observed_peak(expected=3)
    assert fake.warnings == []
    assert len(fake.infos) == 1


def test_tripwire_silent_below_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lower observed peak means less concurrency was used - healthy,
    never a violation."""
    from dpl.wrapper import run

    fake = _FakeRunLogger()
    monkeypatch.setattr(
        run,
        "get_run_logger",
        lambda name: fake,  # type: ignore[reportUnknownLambdaType]
    )
    _hold_peak(1)
    run.log_observed_peak(expected=4)
    assert fake.warnings == []


def test_tripwire_silent_without_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """expected=None keeps the pre-T-011 behaviour exactly (the smoke
    suite drives the no-arg call)."""
    from dpl.wrapper import run

    fake = _FakeRunLogger()
    monkeypatch.setattr(
        run,
        "get_run_logger",
        lambda name: fake,  # type: ignore[reportUnknownLambdaType]
    )
    _hold_peak(3)
    run.log_observed_peak()
    assert fake.warnings == []
    assert len(fake.infos) == 1


def test_tripwire_ceiling_follows_discipline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ceiling the wrapper passes comes from the SINGLE SOURCE:
    with discipline 1 a peak of 3 trips against structural_demand(2)=2;
    with discipline 2 the same peak is compliant against 4. The T-001
    flip moves the tripwire automatically (R-004)."""
    from dpl.wrapper import run

    fake = _FakeRunLogger()
    monkeypatch.setattr(
        run,
        "get_run_logger",
        lambda name: fake,  # type: ignore[reportUnknownLambdaType]
    )
    _hold_peak(3)
    monkeypatch.setattr(budget_policy, "DISCIPLINE_SESSIONS_PER_TABLE", 1)
    run.log_observed_peak(expected=budget_policy.structural_demand(2))
    assert len([w for w in fake.warnings if "TRIPWIRE" in w]) == 1
    monkeypatch.setattr(budget_policy, "DISCIPLINE_SESSIONS_PER_TABLE", 2)
    fake.warnings.clear()
    run.log_observed_peak(expected=budget_policy.structural_demand(2))
    assert fake.warnings == []


# ------------------------------------------------- B-002: startup guard ---


def test_startup_guard_passes_at_exact_cap() -> None:
    """cap == demand PASSES - exact is not special-cased (RV-001)."""
    validate_startup_capacity(_policy(4), 2)  # demand = 2 x 2 = 4 = cap


def test_startup_guard_passes_with_headroom() -> None:
    """cap > demand passes (headroom is healthy, never refused)."""
    validate_startup_capacity(_policy(8), 2)


def test_startup_guard_passes_at_zero_demand() -> None:
    """A plan with zero tables in flight demands zero; any cap >= 1 passes."""
    validate_startup_capacity(_policy(1), 0)


def test_startup_guard_refuses_below_demand() -> None:
    """cap < demand is a loud refusal naming the argument (AC-001)."""
    with pytest.raises(ValueError, match="duckdb.max_sessions"):
        validate_startup_capacity(_policy(2), 4)  # demand 4 > cap 2


def test_startup_guard_message_names_cap_demand_and_remedy() -> None:
    """The refusal names cap, demand, the multiplier, and the remedy
    (NFR-002: mis-blaming pre-empted by evidence, not vigilance)."""
    with pytest.raises(ValueError) as excinfo:
        validate_startup_capacity(_policy(2), 4)
    msg = str(excinfo.value)
    assert "cap 2" in msg
    assert "demand (4" in msg
    assert "worst_case_sessions 4" in msg
    assert "raise duckdb.max_sessions" in msg


@pytest.mark.parametrize("bad_cap", [True, False, 0, -1, "8", 8.0, None])
def test_startup_guard_refuses_bad_cap(bad_cap: object) -> None:
    """A non-int or < 1 cap is refused, naming the knob (bools are NOT
    ints - house rule)."""
    with pytest.raises(ValueError, match="duckdb.max_sessions"):
        validate_startup_capacity(_policy(bad_cap), 4)


def test_startup_guard_follows_the_discipline_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard consumes the SINGLE SOURCE: with discipline 1 a cap equal
    to worst_case_sessions passes; with discipline 2 the same numbers are
    refused. The discipline flip moves the guard automatically (R-004)."""
    monkeypatch.setattr(budget_policy, "DISCIPLINE_SESSIONS_PER_TABLE", 1)
    validate_startup_capacity(_policy(4), 4)
    monkeypatch.setattr(budget_policy, "DISCIPLINE_SESSIONS_PER_TABLE", 2)
    with pytest.raises(ValueError, match="duckdb.max_sessions"):
        validate_startup_capacity(_policy(4), 4)
