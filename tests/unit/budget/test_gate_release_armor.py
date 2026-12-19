# tests/unit/budget/test_gate_release_armor.py
"""T-010 B-010 (R-011/AC-011, DD-009): the SessionGate release guarantee.

Owner ruling 2026-12-18 (HANDOFF §4.3): held-slot release is MECHANICAL —
every failure path (exception, worker death, teardown) releases its slot;
no module-global state can strand a held bit; a cap=1 gate is always
re-acquirable after a failed task.

The guarantee under test (session seams):
  * storage.engine.create_session attaches a GC-driven abandonment
    backstop (weakref.finalize) — when the last reference to a session
    disappears (abandonment, a worker thread dying on BaseException, a
    teardown crash), the slot is released WITHOUT vigilance. CPython's
    reference counting makes this effectively deterministic at the
    abandonment moment.

T-011 B-007 note: the second seam (write_parquet._duckdb_session) died
with the owner override — stg now stores AS-IS and holds no session of
its own; the gate guarantee rides the storage engine seam alone. The
armour was repointed here, not weakened: every release path is still
pinned through the seam that exists.

Born pyright-STRICT (ratchet: new files join the strict list same batch).
Hermetic: absolute tmp paths only (the J-068 lesson); cap=1 gates so a
stranded slot would DEADLOCK the next acquire — the armour bites.
"""

from __future__ import annotations

import gc
from pathlib import Path
from typing import Any

from dpl.budget import policy as _budget_policy
from dpl.budget.gate import SessionGate
from dpl.connectors.session_pool import run_folder_tables
from dpl.storage.engine import DuckDBEngine

CAP1 = {"duckdb": {"max_sessions": 1}}


def _engine_session(scratch: Path) -> Any:
    """A policy-bounded engine session - the seam that survived T-011 B-007."""
    engine = DuckDBEngine()
    return engine.create_session(scratch_dir=scratch, memory_limit=None, threads=None)


def _observer(scratch: Path) -> SessionGate:
    """A cap=1 gate over the same canonical key — the observer and the
    re-acquirability probe in one."""
    return SessionGate(scratch, 1)


class TestAbandonmentReleases:
    """AC-011: an abandoned session's slot comes back without vigilance."""

    def test_abandoned_write_parquet_session_is_reacquirable(
        self, tmp_path: Path
    ) -> None:
        # T-011 B-007: the stg seam is gone - the same AC-011 wording is
        # pinned through the engine seam (the only DuckDB session factory
        # left on the stg path).
        scratch = tmp_path / "scratch"
        house = Path(_budget_policy.house_scratch_root())
        con = _engine_session(scratch)
        assert con.execute("SELECT 1").fetchone() == (1,)
        assert _observer(house).held_count() == 1
        del con
        gc.collect()
        assert _observer(house).held_count() == 0
        # the AC-011 wording, literally: a subsequent acquire at cap=1 succeeds
        con2 = _engine_session(scratch)
        assert con2.execute("SELECT 1").fetchone() == (1,)
        con2.close()

    def test_abandoned_engine_session_is_reacquirable(self, tmp_path: Path) -> None:
        # the engine seam gates on the HOUSE scratch root (policy-derived),
        # not the per-call scratch_dir - the observer watches that gate
        house = Path(_budget_policy.house_scratch_root())
        engine = DuckDBEngine()
        con = engine.create_session(
            scratch_dir=tmp_path / "scratch", memory_limit=None, threads=None
        )
        assert con.execute("SELECT 1").fetchone() == (1,)
        assert _observer(house).held_count() == 1
        del con
        gc.collect()
        assert _observer(house).held_count() == 0
        con2 = engine.create_session(
            scratch_dir=tmp_path / "scratch", memory_limit=None, threads=None
        )
        assert con2.execute("SELECT 1").fetchone() == (1,)
        con2.close()

    def test_worker_raising_mid_task_releases_its_slot(self, tmp_path: Path) -> None:
        """The AC-011 scenario, end to end through the real pool: a task
        that opens a session then raises leaves ZERO held slots."""
        scratch = tmp_path / "scratch"
        house = Path(_budget_policy.house_scratch_root())

        def task_fn(_conn: Any) -> dict[str, Any]:
            con = _engine_session(scratch)
            con.close()
            raise RuntimeError("worker death mid-task")

        class _FakeCM:
            def __enter__(self) -> object:
                return object()

            def __exit__(self, *exc: object) -> bool:
                return False

        def factory() -> _FakeCM:
            return _FakeCM()

        outcomes = run_folder_tables(
            "f",
            [("t1", task_fn), ("t2", task_fn)],
            factory,
            table_concurrency=1,
            retries=0,
            sleeper=lambda _s: None,
        )
        assert [o["status"] for o in outcomes] == ["failed", "failed"]
        assert _observer(house).held_count() == 0

    def test_repeated_failure_paths_converge_to_zero(self, tmp_path: Path) -> None:
        """Convergence: five abandon cycles, zero stranded bits after each."""
        scratch = tmp_path / "scratch"
        house = Path(_budget_policy.house_scratch_root())
        for _ in range(5):
            con = _engine_session(scratch)
            del con
            gc.collect()
            assert _observer(house).held_count() == 0


class TestBackstopMechanics:
    def test_non_weakrefable_object_falls_back_silently(self) -> None:
        """The attach helper's contract: a non-weakrefable object cannot
        carry a backstop - the explicit close path remains the owner
        (a platform fact, not an error)."""
        from dpl.budget.gate import attach_abandonment_backstop

        attach_abandonment_backstop([], lambda: None)  # lists are not weakrefable


class TestExplicitCloseUnchanged:
    """The explicit close path remains primary (backstop is a backstop)."""

    def test_closed_session_slot_comes_back_on_abandonment(
        self, tmp_path: Path
    ) -> None:
        """The seam contract, stated plainly: con.close() closes the DB
        session; the GATE slot is owned by the writer's release path or
        the abandonment backstop — so after the reference disappears the
        slot is back, whatever order the closes happen in."""
        scratch = tmp_path / "scratch"
        house = Path(_budget_policy.house_scratch_root())
        con = _engine_session(scratch)
        con.close()
        del con
        gc.collect()
        assert _observer(house).held_count() == 0

    def test_double_release_is_a_safe_noop(self, tmp_path: Path) -> None:
        gate = _observer(tmp_path / "scratch")
        slot = gate.acquire()
        gate.release(slot)
        gate.release(slot)  # unknown slot: swallowed, not raised
        assert gate.held_count() == 0
