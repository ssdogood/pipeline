# tests/unit/stg/lib/test_marker_timing.py
"""T-010 B-001 (J-082) armour — .ready markers must appear per table,
DURING the run, never batched at connection-end.

The bug this armours against: emit_table_marker used to fire only in the
post-hoc ``zip(folder_tables, outcomes)`` loop of the extractors — i.e.
after run_folder_tables had joined ALL lane threads — so every marker of
a connection carried an end-of-connection timestamp and the trf watcher
could never pick a table up mid-run (T-006 BR R-001 violated).

The fix's seam: run_folder_tables grows ONE optional callback
(``on_table_done``), invoked inside the worker lane the moment a task's
publish verifies. The armour drives the REAL run_folder_tables and asserts
the callback (and the markers it writes, via the real emit_table_marker)
are observable table-by-table WHILE the queue is still being served.

Born pyright-STRICT (ratchet: new files join the strict list same batch).
Hermetic: fake connector factory, no-op sleeper, tmp LOG_DIR.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import dpl.logging as dpl_logging
from dpl.common.handoff import parse_marker_filename
from dpl.connectors.session_pool import run_folder_tables
from dpl.stg.lib import handoff as hw

RUN = "run_timing"
CONN = "ora"


class _FakeCM:
    """Context manager playing one connector connection."""

    def __init__(self) -> None:
        self.conn: object = object()

    def __enter__(self) -> object:
        return self.conn

    def __exit__(self, *exc: object) -> bool:
        return False


def _factory() -> Callable[[], _FakeCM]:
    def make() -> _FakeCM:
        return _FakeCM()

    return make


def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def log_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the logging root (and thus the marker root) at a tmp dir."""
    monkeypatch.setattr(dpl_logging, "LOG_DIR", tmp_path)
    return tmp_path


def _ids(directory: Path) -> set[str]:
    """The DPL TABLE ID set of the parseable markers in a directory."""
    found: set[str] = set()
    if not directory.is_dir():
        return found
    for entry in directory.iterdir():
        _conn, dpl_id, _ts = parse_marker_filename(entry.name)
        found.add(dpl_id)
    return found


def _task(status: str, dpl_id: str) -> Callable[[Any], dict[str, Any]]:
    def task_fn(_conn: Any) -> dict[str, Any]:
        return {"status": status, "dpl_table_id": dpl_id}

    return task_fn


def _extracting_tasks(
    ids: list[str],
) -> list[tuple[str, Callable[[Any], dict[str, Any]]]]:
    return [(i, _task("extracted", i)) for i in ids]


class TestMarkerTiming:
    """J-082 armour: markers are born per table, during the run."""

    def test_serial_lanes_markers_appear_table_by_table(self, log_root: Path) -> None:
        """Serial lane: callback for table i observes exactly tables 0..i-1's
        markers ALREADY on disk — emission is in-lane, not post-join."""
        observations: list[set[str]] = []

        def on_done(name: str, result: dict[str, Any]) -> None:
            hw.emit_table_marker(RUN, CONN, str(result["dpl_table_id"]))
            observations.append(_ids(hw.marker_dir(RUN)))

        assert _ids(hw.marker_dir(RUN)) == set()  # nothing before the run
        out = run_folder_tables(
            "f",
            _extracting_tasks(["t1", "t2", "t3"]),
            _factory(),
            table_concurrency=1,
            sleeper=_no_sleep,
            on_table_done=on_done,
        )
        assert [o["status"] for o in out] == ["ok", "ok", "ok"]
        # THE armour: each callback saw strictly more markers than the last
        assert observations == [{"t1"}, {"t1", "t2"}, {"t1", "t2", "t3"}]

    def test_failed_task_emits_no_marker_and_no_callback(self, log_root: Path) -> None:
        """Truthful absence survives the timing fix: a failed table neither
        calls the callback nor leaves a marker."""

        def task_fn(conn: Any, *, boom: bool = False) -> dict[str, Any]:  # type: ignore[unused-parameter]
            return {"status": "extracted", "dpl_table_id": "t1"}

        def failing(_conn: Any) -> dict[str, Any]:
            raise ConnectionError("DP: boom")

        seen: list[str] = []

        def on_done(name: str, result: dict[str, Any]) -> None:
            seen.append(name)
            hw.emit_table_marker(RUN, CONN, str(result["dpl_table_id"]))

        tasks = [
            ("t1", task_fn),
            ("t2", failing),
            ("t3", _task("extracted", "t3")),
        ]
        out = run_folder_tables(
            "f",
            tasks,
            _factory(),
            table_concurrency=1,
            # retries=1 exercises the backoff sleeper on the failure path
            retries=1,
            sleeper=_no_sleep,
            on_table_done=on_done,
        )
        assert [o["status"] for o in out] == ["ok", "failed", "ok"]
        assert seen == ["t1", "t3"]
        assert _ids(hw.marker_dir(RUN)) == {"t1", "t3"}

    def test_callback_exception_raises_loud_after_join(self, log_root: Path) -> None:
        """A raising callback is not swallowed: outcomes stay truthful inside
        the pool, and the run fails loudly after the join (the pre-fix
        propagation semantics of an emit failure)."""

        def on_done(name: str, result: dict[str, Any]) -> None:
            raise ValueError(f"boom-marker:{name}")

        with pytest.raises(ValueError, match="boom-marker:t1"):
            run_folder_tables(
                "f",
                _extracting_tasks(["t1"]),
                _factory(),
                table_concurrency=1,
                sleeper=_no_sleep,
                on_table_done=on_done,
            )

    def test_two_lanes_all_tables_eventually_marked(self, log_root: Path) -> None:
        """Parallel lanes: no ordering claim, but every extracted table is
        marked exactly once and the callback fires once per ok task."""
        calls: list[str] = []

        def on_done(name: str, result: dict[str, Any]) -> None:
            calls.append(name)
            hw.emit_table_marker(RUN, CONN, str(result["dpl_table_id"]))

        out = run_folder_tables(
            "f",
            _extracting_tasks(["t1", "t2", "t3", "t4"]),
            _factory(),
            table_concurrency=2,
            sleeper=_no_sleep,
            on_table_done=on_done,
        )
        assert [o["status"] for o in out] == ["ok"] * 4
        assert sorted(calls) == ["t1", "t2", "t3", "t4"]
        assert _ids(hw.marker_dir(RUN)) == {"t1", "t2", "t3", "t4"}

    def test_default_callback_is_zero_effect(self, log_root: Path) -> None:
        """Callers that do not pass on_table_done (generate_schemas et al.)
        keep today's exact behaviour."""
        out = run_folder_tables(
            "f",
            _extracting_tasks(["t1", "t2"]),
            _factory(),
            table_concurrency=1,
            sleeper=_no_sleep,
        )
        assert [o["status"] for o in out] == ["ok", "ok"]
        assert _ids(hw.marker_dir(RUN)) == set()
