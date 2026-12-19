# tests/unit/budget/test_wiring.py
"""T-008 B-004 — the wiring proof: the bound goes live at the seams.

Proves, through the PUBLIC seams (plus the two documented private
observation points, house-precedent noqa'd):
  - the engine seam carries the installed policy (memory_limit + spill);
  - the engine gate CAPS concurrent sessions (the turnstile is live, not
    just unit-proven): a second creator WAITS while the first holds;
  - the reader path is bounded through the same seam (its legacy
    memory_limit=None no longer means the 80% engine default).

T-011 B-007: the stg seam (write_parquet._duckdb_session) is GONE —
stg stores the source result set AS-IS and holds no session of its own;
the policy/gate proofs above now carry the whole load (one DuckDB
session per table, structural).

Cross-process exclusion at the seam rides on the SAME gate machinery the
subprocess proofs in test_gate.py already establish (R-004); DPL parallelism
is ThreadPoolExecutor and fork stays out of the picture (Vivas observation).
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dpl.budget import gate as gate_mod
from dpl.budget import policy as budget_policy
from dpl.budget.policy import BudgetPolicy, install_policy
from dpl.storage import DuckDBEngine
from dpl.storage.engine import get_default_engine

GIB = 1024**3


@pytest.fixture()
def policy_1gib() -> BudgetPolicy:
    """A deterministic, identifiable policy: 1 GiB/session, 1 GiB spill."""
    pol = BudgetPolicy(
        total_ram_bytes=8 * GIB,
        budget_percent=50,
        budget_bytes=4 * GIB,
        max_sessions=4,
        per_session_bytes=GIB,
        spill_per_session_bytes=GIB,
    )
    install_policy(pol)
    return pol


def _memory_mib(con: Any) -> float:
    row = con.execute("SELECT current_setting('memory_limit')").fetchone()
    assert row is not None and row[0] not in (None, ""), row
    val = str(row[0])
    import re

    m = re.search(r"([\d.]+)", val)
    assert m is not None, f"unparsed memory_limit: {row}"
    num = float(m.group(1))
    return num * 1024 if "GIB" in val.upper() else num


# ------------------------------------------------------------ engine seam ---
def test_engine_session_carries_the_installed_policy(
    policy_1gib: BudgetPolicy, tmp_path: Path
) -> None:
    eng = DuckDBEngine()
    con = eng.create_session(scratch_dir=tmp_path, memory_limit="16GB", threads=None)
    try:
        assert 900 <= _memory_mib(con) <= 1100  # the policy's 1 GiB, not 16GB
        row = con.execute(
            "SELECT current_setting('max_temp_directory_size')"
        ).fetchone()
        assert row is not None and "G" in str(row[0]).upper(), row
    finally:
        eng.close(con)


def test_engine_gate_caps_concurrent_sessions(
    policy_1gib: BudgetPolicy, tmp_path: Path
) -> None:
    """cap=1 (installed): while session A is held, a second create_session
    BLOCKS until close - the turnstile is live through the seam.

    Scratch args are tmp_path-anchored (T-009 B-004, J-079): Path(".")
    here birthed pipeline/engine_spill/ at the repo root during the gate
    battery - the J-068 cwd-leak class, third instance."""
    cap1 = BudgetPolicy(
        total_ram_bytes=8 * GIB,
        budget_percent=50,
        budget_bytes=4 * GIB,
        max_sessions=1,
        per_session_bytes=GIB,
        spill_per_session_bytes=GIB,
    )
    install_policy(cap1)
    eng = DuckDBEngine()
    held = threading.Event()
    released = threading.Event()
    blocked_done = threading.Event()

    def holder() -> None:
        con = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        held.set()
        released.wait(timeout=15)
        eng.close(con)

    def blocked() -> None:
        con = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        eng.close(con)
        blocked_done.set()

    t1 = threading.Thread(target=holder)
    t2 = threading.Thread(target=blocked)
    t1.start()
    assert held.wait(timeout=10)
    t2.start()
    assert not blocked_done.wait(timeout=0.5), "second session must WAIT"
    released.set()
    t1.join(timeout=10)
    assert blocked_done.wait(timeout=10), "second session must proceed after release"
    t2.join(timeout=10)
    assert not t1.is_alive() and not t2.is_alive()


# ------------------------------------------------------------- reader path ---
def test_reader_is_bounded_through_the_seam(policy_1gib: BudgetPolicy) -> None:
    """The reader's legacy memory_limit=None no longer means the engine's
    80% default: its sessions ride the same policy-bounded seam, and the
    gate registry is empty again after the read (slot released)."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="dpl_wiring_read_"))
    pl.DataFrame({"a": [1, 2, 3]}).write_parquet(tmp / "data.parquet")

    from dpl.storage import ParquetReader

    frame = ParquetReader(location=str(tmp / "data.parquet")).read()
    assert frame.height == 3
    # the gate registry for the house scratch root holds NOTHING after the read
    key = str(budget_policy.house_scratch_root() / gate_mod.GATE_DIR_NAME)
    assert not gate_mod._HELD.get(key)  # pyright: ignore[reportPrivateUsage]
    default_eng: Any = get_default_engine()
    assert not default_eng._slots  # pyright: ignore[reportPrivateUsage]
