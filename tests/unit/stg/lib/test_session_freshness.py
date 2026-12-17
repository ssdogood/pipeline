"""T-004 B-002: FolderSession freshness (idle tracking + ensure_fresh).

DD-001 (idle-gap recycle, primary), DD-002 (bounded probe safety net,
connector-supplied - the SQL literal and its call_timeout handling
live in the connector, DD-008), DD-004 (swap = single slot, close on
a corpse never waited on), DD-005 (every verdict logs). Clock and
probe are injected - no driver, no network, fully offline.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pytest

from dpl.connectors.session_pool import FolderSession, run_folder_tables


class FakeClock:
    """Injectable monotonic clock: starts at 0, advances on demand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance_min(self, minutes: float) -> None:
        self.now += minutes * 60.0


class Conn:
    """Stand-in connection object; generation identity distinguishes swaps."""

    def __init__(self, gen: int) -> None:
        self.gen = gen


class Factory:
    """Connect factory yielding context managers over Conn generations."""

    def __init__(self) -> None:
        self.gen = 0

    @contextmanager
    def __call__(self) -> Generator[Conn, None, None]:
        self.gen += 1
        yield Conn(self.gen)


@pytest.fixture()
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture()
def factory() -> Factory:
    return Factory()


def _session(factory: Factory, clock: FakeClock, **kw: Any) -> FolderSession:
    return FolderSession(factory, label="t/lane0", clock=clock, **kw)


# ------------------------------------------------------------ DD-001 arm --


def test_idle_gap_recycles_beyond_threshold(factory: Factory, clock: FakeClock) -> None:
    s = _session(factory, clock, idle_recycle_minutes=5)
    s.open()
    s.mark_used()  # a table completed; the idle clock starts NOW
    clock.advance_min(6)
    conn = s.ensure_fresh()
    assert conn.gen == 2, "idle 6 > 5 min must swap to a fresh generation"
    assert s.opens == 2 and s.recycles == 1


def test_idle_gap_boundary_equal_does_not_recycle(
    factory: Factory, clock: FakeClock
) -> None:
    """Boundary: gap == threshold -> NOT stale (strict >)."""
    s = _session(factory, clock, idle_recycle_minutes=5)
    s.open()
    clock.advance_min(5)
    conn = s.ensure_fresh()
    assert conn.gen == 1 and s.recycles == 0


def test_first_use_exempt_no_gap(factory: Factory, clock: FakeClock) -> None:
    """A never-opened session has no idle gap; lazy open proceeds."""
    s = _session(factory, clock, idle_recycle_minutes=5)
    clock.advance_min(999)
    conn = s.ensure_fresh()
    assert conn.gen == 1 and s.opens == 1 and s.recycles == 0


def test_zero_is_unbounded_sentinel(factory: Factory, clock: FakeClock) -> None:
    """0 disables the idle arm entirely (DD-003 sentinel)."""
    s = _session(factory, clock, idle_recycle_minutes=0)
    s.open()
    clock.advance_min(120)
    conn = s.ensure_fresh()
    assert conn.gen == 1 and s.recycles == 0


def test_no_gap_until_first_mark_used(factory: Factory, clock: FakeClock) -> None:
    """Idle arm inert until a completed attempt stamps the clock:
    _last_used None -> no recycle, whatever the elapsed wall time."""
    s = _session(factory, clock, idle_recycle_minutes=5)
    s.open()
    clock.advance_min(60)
    conn = s.ensure_fresh()
    assert conn.gen == 1


# ------------------------------------------------------------ DD-002 arm --


def test_probe_alive_no_swap(factory: Factory, clock: FakeClock) -> None:
    calls = {"n": 0}

    def probe(conn: Any) -> None:
        calls["n"] += 1

    s = _session(factory, clock, probe_fn=probe)
    s.open()
    conn = s.ensure_fresh()
    assert calls["n"] == 1
    assert conn.gen == 1 and s.recycles == 0


def test_probe_dead_swaps(factory: Factory, clock: FakeClock) -> None:
    def probe(conn: Any) -> None:
        raise RuntimeError("DPY-4011: database or network closed the connection")

    s = _session(factory, clock, probe_fn=probe)
    s.open()
    conn = s.ensure_fresh()
    assert conn.gen == 2 and s.recycles == 1


class _RecordingLogger:
    """Captures info() calls - the house fake-logger pattern."""

    def __init__(self) -> None:
        self.infos: list[str] = []

    def info(self, msg: str, *args: object) -> None:
        self.infos.append(msg % args if args else msg)


def test_probe_dead_verdict_names_the_exception_type(
    factory: Factory, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-009 B-003 (J-075, owner ruling 2026-12-14 Option 1): the
    dead-verdict log line names the EXCEPTION TYPE next to the message -
    an anonymous "'NoneType' object has..." fragment told the office
    nothing about WHAT fired."""
    from dpl.connectors import session_pool as sp_module

    rec = _RecordingLogger()
    monkeypatch.setattr(sp_module, "log", rec)

    def probe(conn: Any) -> None:
        raise TypeError("'NoneType' object has no attribute 'cursor'")

    s = _session(factory, clock, probe_fn=probe)
    s.open()
    s.ensure_fresh()
    verdicts = [m for m in rec.infos if "liveness probe failed" in m]
    assert len(verdicts) == 1
    assert "TypeError" in verdicts[0], "the verdict must name the exception type"
    assert "'NoneType' object has no attribute 'cursor'" in verdicts[0]


def test_probe_off_emits_no_sql_but_idle_recycle_still_works(
    factory: Factory, clock: FakeClock
) -> None:
    """Corporate-policy escape hatch: probe_fn None -> nothing invoked;
    idle recycling operates unchanged (DD-002 rev. 3)."""
    s = _session(factory, clock, idle_recycle_minutes=5)
    s.open()
    s.mark_used()
    clock.advance_min(30)
    conn = s.ensure_fresh()
    assert conn.gen == 2, "idle recycle keeps working with probe disabled"


def test_fresh_from_idle_swap_skips_probe(factory: Factory, clock: FakeClock) -> None:
    """The idle verdict short-circuits: a swapped session is fresh by
    construction; the probe would only re-confirm it. One recycle, no
    probe round trip on the recycle path."""
    probes = {"n": 0}

    def probe(conn: Any) -> None:
        probes["n"] += 1

    s = _session(factory, clock, idle_recycle_minutes=5, probe_fn=probe)
    s.open()
    s.mark_used()
    clock.advance_min(6)
    conn = s.ensure_fresh()
    assert conn.gen == 2
    assert probes["n"] == 0, "fresh-from-swap session needs no probe"


def test_probe_receives_the_live_conn_across_swaps(
    factory: Factory, clock: FakeClock
) -> None:
    """Review B-002 Finding 1 armor: the probe interface is ONE-ARG -
    ensure_fresh hands it the lane's CURRENT connection at call time.

    The failure mode this pins down: a connector that bound a conn in a
    closure at factory time would permanently probe the abandoned first
    generation after any swap (every raise -> swap -> churn, silently).
    Structurally impossible with the one-arg shape: the session always
    passes its live handle, so a stale binding cannot exist. This test
    asserts the identity chain - every probe invocation saw the session's
    conn as it stood at that call."""
    seen: list[Any] = []

    def probe(conn: Any) -> None:
        seen.append(conn)

    s = _session(factory, clock, idle_recycle_minutes=5, probe_fn=probe)
    s.open()
    first = s.ensure_fresh()  # probe arm runs on generation 1
    assert seen[-1] is first

    s.mark_used()
    clock.advance_min(6)
    after_swap = s.ensure_fresh()  # idle arm swaps; probe skipped this round
    assert after_swap.gen == 2
    s.mark_used()  # lane worker stamps after the attempt; gap restarts
    s.ensure_fresh()  # probe arm now runs against the swapped session
    assert seen[-1] is after_swap
    assert seen[-1] is not seen[0], "probe must never see the abandoned handle"


# ------------------------------------------------------------- DD-004 swap --


def test_swap_close_failure_never_stalls_lane(clock: FakeClock) -> None:
    """Hanging/failed close on a corpse: reset ignores it, reopen wins.

    Review B-002 F2 (warnings hygiene): the final explicit close()
    drives the LAST evil generator's close deterministically - the
    corpse-raise is then absorbed by reset()'s documented best-effort
    swallow, so the suite carries zero warnings instead of leaking one
    PytestUnraisableExceptionWarning through GC at teardown."""
    gen = {"n": 0}

    @contextmanager
    def evil_cm() -> Generator[Conn, None, None]:
        gen["n"] += 1
        try:
            yield Conn(gen["n"])
        finally:
            raise RuntimeError("close on corpse: WinError 10053")

    s = FolderSession(evil_cm, label="t/lane0", clock=clock)
    s.open()
    s.reset()  # best-effort close raises -> swallowed by design
    conn = s.open()
    assert conn.gen == 2
    s.close()  # deterministic shutdown: no suspended generator left for GC


def test_swap_single_slot_never_two_handles(factory: Factory, clock: FakeClock) -> None:
    """After a swap the session exposes exactly one handle; the old
    generation is unreachable through the pool (dereferenced)."""
    s = _session(factory, clock, idle_recycle_minutes=5)
    old = s.open()
    s.mark_used()
    clock.advance_min(6)
    new = s.ensure_fresh()
    assert old is not new
    assert s.conn is new


# ------------------------------------------------------- lane integration --


def _task_ok(conn: Any) -> dict[str, Any]:
    return {"t": id(conn)}


def test_dec10_pattern_one_recycle_zero_retry_cost(
    factory: Factory, clock: FakeClock
) -> None:
    """The scenario the item exists for: a lane idles >threshold while
    its partner grinds a giant; the next pickup swaps BEFORE the fetch
    and the task completes at attempts=1 with zero retries."""
    outcomes = run_folder_tables(
        "t",
        [("a", _task_ok), ("b", _task_ok)],
        factory,
        table_concurrency=1,
        retries=2,
        backoff_seconds=0,
        idle_recycle_minutes=5,
        clock=clock,
    )
    assert [o["status"] for o in outcomes] == ["ok", "ok"]
    assert [o["attempts"] for o in outcomes] == [1, 1]


def test_healthy_night_zero_recycles(factory: Factory, clock: FakeClock) -> None:
    """Regression (BR constraint): all gaps under threshold + probe ok
    -> ZERO swaps beyond the first opens; behavior identical to today.

    The barrier forces BOTH lanes to engage deterministically (with
    instant tasks, one lane could otherwise drain the queue before
    the other is ever scheduled - a benign race, but it would make
    the open-count assertion flaky). With both lanes guaranteed live,
    factory.gen == 2 proves exactly two first-opens and no recycles;
    any swap would push it to 3+."""
    import threading

    barrier = threading.Barrier(2, timeout=10)

    def barrier_task(conn: Any) -> dict[str, Any]:
        barrier.wait()  # 6 tasks / 2 parties = 3 full cycles
        return {"t": id(conn)}

    probe_calls = {"n": 0}

    def probe(conn: Any) -> None:
        probe_calls["n"] += 1

    outcomes = run_folder_tables(
        "t",
        [(f"tbl{i}", barrier_task) for i in range(6)],
        factory,
        table_concurrency=2,
        retries=2,
        backoff_seconds=0,
        idle_recycle_minutes=60,
        probe_factory=lambda: probe,
        clock=clock,
    )
    assert all(o["status"] == "ok" for o in outcomes)
    assert all(o["attempts"] == 1 for o in outcomes)
    assert factory.gen == 2, "two lanes, two first opens, no recycles"
    assert probe_calls["n"] >= 4, "probe runs per ensure_fresh after first use"


def test_doctrine_guard_session_pool_has_no_sql_literal() -> None:
    """DD-008: the Oracle-dialect SQL and driver imports must never
    appear in session_pool.py - the probe arrives injected or not at all."""
    import ast
    import inspect

    from dpl.connectors import session_pool

    src = inspect.getsource(session_pool)
    # IMPORT guard (doctrine is about dependencies, not prose): walk
    # the AST - no driver modules may be imported. (Prose may name
    # drivers when explaining error classification.)
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert "oracledb" not in imported and "ldap3" not in imported, (
        f"session_pool.py must not import drivers: {sorted(imported)}"
    )
    # SQL literal guard: the probe SQL lives in the connector;
    # classification needles like ORA-/DPI- are error-code strings.
    assert "from dual" not in src.lower()
    assert "select 1" not in src.lower()
