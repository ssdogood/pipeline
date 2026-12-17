# tests/unit/budget/test_wiring.py
"""T-008 B-004 — the wiring proof: the bound goes live at the seams.

Proves, through the PUBLIC seams (plus the two documented private
observation points, house-precedent noqa'd):
  - the engine seam carries the installed policy (memory_limit + spill);
  - the engine gate CAPS concurrent sessions (the turnstile is live, not
    just unit-proven): a second creator WAITS while the first holds;
  - the stg seam (write_parquet) applies the policy from its settings and
    releases the gate slot on close;
  - the reader path is bounded through the same seam (its legacy
    memory_limit=None no longer means the 80% engine default).

Cross-process exclusion at the seam rides on the SAME gate machinery the
subprocess proofs in test_gate.py already establish (R-004); DPL parallelism
is ThreadPoolExecutor and fork stays out of the picture (Vivas observation).
"""

from __future__ import annotations

import threading
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from cryptography.fernet import Fernet

from dpl.budget import gate as gate_mod
from dpl.budget import policy as budget_policy
from dpl.budget.policy import BudgetPolicy, install_policy
from dpl.storage import DuckDBEngine
from dpl.storage.engine import get_default_engine

GIB = 1024**3


@pytest.fixture(autouse=True)
def _stg_key_for_oracle(tmp_path: Path) -> None:
    """PT-048 autouse (test_write_parquet.py's pattern): the stg seam test
    writes through the always-on encryption path, so a scratch key bin with
    a provisioned 'oracle' key must exist before write_table runs."""
    from dpl.secrets import stg_keys

    root = tmp_path / "envtree"
    (root / "config" / "development").mkdir(parents=True)
    (root / "secrets").mkdir(parents=True)
    (root / "config" / "environment.yaml").write_text(
        "environment: development\n", encoding="utf-8"
    )
    master = root / "master.key"
    master.write_text(Fernet.generate_key().decode(), encoding="utf-8")
    stg_keys.poke_reset()
    stg_keys.init(project_root=root, master_path=master)
    stg_keys.provision(["oracle"], date(2026, 12, 14))  # matches the writer load_date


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


# --------------------------------------------------------------- stg seam ---
def test_stg_seam_applies_policy_and_releases(tmp_path: Path) -> None:
    """The stg seam (_duckdb_session) carries the DERIVED policy values and
    manages its gate slot. Observed on the REAL session (a module-level
    duckdb proxy would break DuckDB's replacement scan, which resolves
    names from the CALLING frame). The full write_table path is covered
    end-to-end by the stg home's own suites."""
    from dpl.stg.lib import write_parquet as wp_mod

    settings: dict[str, Any] = {
        "paths": {
            "landing_root": str(tmp_path / "landing"),
            "scratch_root": str(tmp_path / "scratch"),
        },
        "duckdb": {
            "budget_percent": 50,
            "max_sessions": 2,
            "spill_per_session": "1GB",
            "threads": 2,
        },
        "writer": {"compression": "zstd", "max_file_mb": 512},
    }
    expected = budget_policy.resolve_policy(settings)

    con = wp_mod._duckdb_session(settings, tmp_path / "scratch")  # pyright: ignore[reportPrivateUsage]
    try:
        assert (
            0.9 * expected.per_session_bytes / GIB
            <= _memory_mib(con) / 1024
            <= 1.1 * expected.per_session_bytes / GIB + 1
        )
        row = con.execute(
            "SELECT current_setting('max_temp_directory_size')"
        ).fetchone()
        assert row is not None and str(row[0]) not in ("", "None"), row
        # the slot is tracked while the session lives...
        assert len(wp_mod._SESSION_SLOTS) == 1  # pyright: ignore[reportPrivateUsage]
    finally:
        wp_mod._release_gate_slot(con)  # pyright: ignore[reportPrivateUsage]
        con.close()
    # ...and released on teardown
    assert wp_mod._SESSION_SLOTS == {}  # pyright: ignore[reportPrivateUsage]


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
