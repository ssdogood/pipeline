"""T-004 B-003: oracle_to_stg wiring - validated knobs -> lane construction.

The batch's contract in one sentence: the knobs born in B-001
(validated by validate_global_extraction) reach the lane workers with
their normalized values - idle threshold passthrough (0 = unbounded
sentinel disarms the gap arm), probe factory present only when the
probe knob is on - and the connector-supplied probe is the REAL one
(one-arg, Review B-002 Finding 1 shape).

Fixture doctrine: same neutral-monkeypatch pattern as
test_schedule_decider.py - prepare_run is heavy (vault, master CSV,
rules), so the guards are stubbed and extract_folder is driven
directly. Fully offline: the fake connection plays the driver.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import dpl.stg.extractors.oracle_to_stg as orx
from dpl.connectors.session_pool import run_folder_tables as _real_run_folder_tables
from dpl.env.environment import ResolvedEnvironment

WED = dt.date(2026, 12, 9)  # a Wednesday


class FakeConn:
    """Stand-in connection: records probe SQL and call_timeout states."""

    def __init__(self) -> None:
        self.call_timeout: float = 0
        self.executed: list[str] = []
        self.closes = 0

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def close(self) -> None:
        self.closes += 1


class FakeCursor:
    def __init__(self, conn: FakeConn) -> None:
        self._conn = conn

    def execute(self, sql: str) -> None:
        self._conn.executed.append(sql)

    def fetchone(self) -> tuple[int, ...]:
        return (1,)

    def close(self) -> None:
        pass


def _cfg() -> dict[str, Any]:
    conn: dict[str, Any] = {
        "type": "oracle",
        "folder": "stg",
        "retries": 1,
        "retry_backoff_seconds": 1,
        "as_of": "T-0",
    }
    tables: list[dict[str, Any]] = [
        {
            "connection": "ora_db",
            "schema": "STG",
            "name": "T1",
            "dpl_table_id": "t1",  # T-006 B-003: required markup field
            "query": "SELECT 1 FROM STG.T1",
            "type": "master",
        },
        {
            "connection": "ora_db",
            "schema": "STG",
            "name": "T2",
            "dpl_table_id": "t2",  # T-006 B-003: required markup field
            "query": "SELECT 1 FROM STG.T2",
            "type": "transaction",
            "window_days": 3,
        },
    ]
    return {"connections": {"ora_db": conn}, "tables": tables, "transforms": {}}


@pytest.fixture
def neutral(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    scratch = ResolvedEnvironment(
        name="development", folder=tmp_path / "config" / "development"
    )

    def _no_secrets() -> None:
        return None

    def _resolve_env() -> ResolvedEnvironment:
        return scratch

    def _pass_init(_e: object) -> None:
        return None

    def _empty_dict(_p: object) -> dict[str, Any]:
        return {}

    def _nothing(*_a: object) -> None:
        return None

    monkeypatch.setattr(orx, "validate_secrets_layout", _no_secrets)
    monkeypatch.setattr(orx, "resolve_environment", _resolve_env)
    monkeypatch.setattr(orx.pass_mgr, "init", _pass_init)
    monkeypatch.setattr(orx, "load_schema_master", _empty_dict)
    monkeypatch.setattr(orx, "validate_master_vs_config", _nothing)
    monkeypatch.setattr(orx, "load_table_rules", _empty_dict)
    monkeypatch.setattr(orx, "validate_rules_references", _nothing)


def _stats_task(tbl: dict[str, Any]) -> Callable[[Any], Any]:
    """Trivial task body for the healthy-night test: the worker's real
    machinery runs; only the per-table SQL/writer work is replaced by
    the stats dict the envelope consumes."""

    def task(_conn: Any) -> dict[str, Any]:
        # pyright: ignore[reportPrivateUsage] - pinned private seam,
        # same pattern as test_engine_swap/test_writer_core
        return orx._build_stats(tbl, WED, "extracted")  # pyright: ignore[reportPrivateUsage]

    return task


def _settings(extraction: dict[str, Any] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {
        "paths": {"runs_root": "/tmp/runs", "landing_root": "/tmp/land"}
    }
    if extraction is not None:
        s["extraction"] = extraction
    return s


def _drive(
    neutral: None,
    settings: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Run extract_folder with run_folder_tables stubbed to capture the
    lane-construction kwargs; returns the captured kwargs dict."""
    cfg = _cfg()
    ctx = orx.prepare_run(cfg, settings)
    captured: dict[str, Any] = {}

    def _stub(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        captured.update(kwargs)
        return [
            {
                "status": "ok",
                # pyright: ignore[reportPrivateUsage] - pinned private
                # seam; same pattern as test_engine_swap/test_writer_core
                "result": orx._build_stats(t, WED, "extracted"),  # pyright: ignore[reportPrivateUsage]
                "error": None,
                "attempts": 1,
            }
            for t in ctx["by_folder"]["stg"]
        ]

    monkeypatch.setattr(orx, "run_folder_tables", _stub)
    orx.extract_folder(ctx, cfg, settings, WED, "stg")
    return captured


# ------------------------------------------------------- knob passthrough --


def test_validated_knobs_reach_the_lane_workers(
    neutral: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-default knobs thread through: idle threshold passes as-is,
    probe knob on -> a real one-arg probe factory arrives."""
    captured = _drive(
        neutral,
        _settings({"session_idle_recycle_minutes": 7, "session_liveness_probe": True}),
        monkeypatch,
    )
    assert captured["idle_recycle_minutes"] == 7
    probe_factory: Callable[[], Callable[[Any], None]] = captured["probe_factory"]
    probe = probe_factory()
    conn = FakeConn()
    probe(conn)  # the ONE-ARG shape, exercised against a fake driver
    assert conn.executed == ["SELECT 1 FROM DUAL"]
    assert conn.call_timeout == 0


def test_missing_block_gets_code_defaults(
    neutral: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DD-003: deployed settings files stay byte-identical - no block ->
    defaults 5 / true, applied by the SAME validation function."""
    captured = _drive(neutral, _settings(), monkeypatch)
    assert captured["idle_recycle_minutes"] == 5
    assert captured["probe_factory"] is not None


def test_probe_off_and_zero_idle_pass_through(
    neutral: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corporate-policy escape hatch: probe false -> probe_factory None
    (the arm is invisible to the session: zero SQL). Idle 0 = the
    unbounded sentinel -> 0 reaches the worker (gap arm disarmed)."""
    captured = _drive(
        neutral,
        _settings({"session_idle_recycle_minutes": 0, "session_liveness_probe": False}),
        monkeypatch,
    )
    assert captured["probe_factory"] is None
    assert captured["idle_recycle_minutes"] == 0


def test_malformed_knobs_refuse_loudly_at_the_extractor(
    neutral: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manual-CLI path gets the same loud refusal as the wrapper:
    the ValueError names the offending key."""
    with pytest.raises(ValueError, match="session_liveness_probe"):
        _drive(neutral, _settings({"session_liveness_probe": "yes"}), monkeypatch)
    with pytest.raises(ValueError, match="session_idle_recycle_minutes"):
        _drive(neutral, _settings({"session_idle_recycle_minutes": -1}), monkeypatch)


# ------------------------------------------------- healthy night, end to end --


def test_healthy_night_zero_recycles_with_real_worker_and_real_probe(
    neutral: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The BR constraint, wired end to end: extract_folder's knobs feed
    the REAL run_folder_tables with a fake driver and the REAL
    connector probe -> two tables, one lane, ONE open, zero recycles,
    every outcome ok at attempts=1. Any stale-binding regression would
    surface here as churn, never silently.

    The TASKS are trivialized (the real _task_for closures would query
    and write parquet - the writer path has its own suites); the lanes,
    the gate, the probe and the worker are the real production ones."""
    conns: list[FakeConn] = []

    @contextmanager
    def factory(*_a: Any, **_k: Any):
        conn = FakeConn()
        conns.append(conn)
        yield conn

    monkeypatch.setattr(orx, "connect", factory)

    cfg = _cfg()
    settings = _settings(
        {"session_idle_recycle_minutes": 5, "session_liveness_probe": True}
    )
    ctx = orx.prepare_run(cfg, settings)
    tables = ctx["by_folder"]["stg"]

    def _stub(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        # The REAL worker, with exactly the kwargs extract_folder built;
        # only the per-table task bodies are swapped for stats factories.
        folder, tasks, factory_arg = args[0], args[1], args[2]
        trivial: list[tuple[str, Callable[[Any], Any]]] = [
            (name, _stats_task(_tbl)) for (name, _fn), _tbl in zip(tasks, tables)
        ]
        return _real_run_folder_tables(folder, trivial, factory_arg, **kwargs)

    monkeypatch.setattr(orx, "run_folder_tables", _stub)

    env = orx.extract_folder(ctx, cfg, settings, WED, "stg")

    assert len(conns) == 1, "one lane, one first open, zero recycles"
    assert env["tables_extracted"] == 2
    probe_sql = [s for c in conns for s in c.executed if s == "SELECT 1 FROM DUAL"]
    assert probe_sql, "the probe knob is on: the safety net ran"
    # The probe's bound never leaked into the lane's working state.
    assert all(c.call_timeout == 0 for c in conns)
