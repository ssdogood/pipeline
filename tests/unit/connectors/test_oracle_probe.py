"""T-004 B-003: the connector-owned liveness probe (DD-002/DD-008).

The Oracle-dialect literal `SELECT 1 FROM DUAL` and the bounded
call_timeout set/restore dance live in oracle_connect.py - the
connector owns ALL dialect knowledge; session_pool calls the probe
blind. These tests are hermetic: fake connection objects play the
driver, no network, no oracledb calls (the oracledb MODULE attribute
is monkeypatched only where connect() itself is under test).

The one-arg shape (probe(conn), Review B-002 Finding 1) is asserted
structurally here: the session hands its live handle at call time,
so the bounded timeout is ALWAYS applied to the current generation.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from dpl.connectors.oracle_connect import (
    PROBE_SQL,
    PROBE_TIMEOUT_MS,
    liveness_probe_factory,
    make_liveness_probe,
)
from dpl.connectors.session_pool import FolderSession


class FakeCursor:
    """Records the SQL it is given and the call_timeout in effect."""

    def __init__(self, conn: FakeConn) -> None:
        self._conn = conn
        self.closed = False

    def execute(self, sql: str) -> None:
        self._conn.executed.append(sql)
        # The half-open proof: the bound must be IN EFFECT at execute
        # time - that is the only moment a corpse could stall a lane.
        self._conn.timeout_during_execute = self._conn.call_timeout
        if self._conn.dead:
            raise RuntimeError("DPY-4011: database or network closed the connection")

    def fetchone(self) -> tuple[int, ...]:
        return (1,)

    def close(self) -> None:
        self.closed = True


class FakeConn:
    """Stand-in connection: call_timeout attribute + cursor factory.

    call_timeout mirrors the driver: an INT in MILLISECONDS (oracledb's
    own unit), 0 = unbounded.
    """

    def __init__(self, dead: bool = False) -> None:
        self.dead = dead
        self.call_timeout: int = 0  # oracledb default: unbounded
        self.executed: list[str] = []
        self.timeout_during_execute: int | None = None
        self.cursors: list[FakeCursor] = []
        self.timeout_at_close: int | None = None
        self.closes = 0

    def cursor(self) -> FakeCursor:
        cur = FakeCursor(self)
        self.cursors.append(cur)
        return cur

    def close(self) -> None:
        self.timeout_at_close = self.call_timeout
        self.closes += 1
        if self.dead:
            raise RuntimeError("DPY-4011: database or network closed the connection")


# ------------------------------------------------------------- probe unit --


def test_probe_runs_the_dual_literal_and_restores_timeout() -> None:
    probe = make_liveness_probe()
    conn = FakeConn()
    probe(conn)
    assert conn.executed == [PROBE_SQL]
    assert conn.executed == ["SELECT 1 FROM DUAL"], "the literal is connector-owned"
    # Half-open bound was in effect DURING the execute (the only moment
    # a firewall-dropped socket could stall a lane - DD-002).
    assert conn.timeout_during_execute == PROBE_TIMEOUT_MS
    # ...and is fully restored afterwards: the fetch path is NEVER
    # bounded by the probe (giants keep their unbounded row waits).
    assert conn.call_timeout == 0
    assert all(c.closed for c in conn.cursors)


def test_probe_dead_verdict_raises_and_timeout_is_restored() -> None:
    """Any exception IS the dead verdict - and the restore must survive
    the verdict path (finally), so the swapped-in session starts with
    the driver default, not the probe bound."""
    probe = make_liveness_probe()
    conn = FakeConn(dead=True)
    with pytest.raises(RuntimeError, match="DPY-4011"):
        probe(conn)
    assert conn.call_timeout == 0, "restore precedes the exception propagating"


def test_probe_custom_bound_is_applied_and_restored() -> None:
    """The bound is tunable (ms, the driver's unit) and always restored."""
    probe = make_liveness_probe(timeout_ms=2_500)
    conn = FakeConn()
    probe(conn)
    assert conn.timeout_during_execute == 2_500
    assert conn.call_timeout == 0


def test_probe_shape_is_one_arg() -> None:
    """Structural guard for Review B-002 Finding 1: the probe takes
    EXACTLY ONE argument (the connection). A zero-arg probe would let
    a connector bind stale; the shape makes that impossible."""
    probe = make_liveness_probe()
    params = list(inspect.signature(probe).parameters)
    assert len(params) == 1
    # (The zero-arg call refusal is enforced by the signature check
    # above + pyright strict on this file - no type: ignore needed,
    # suppression count stays 67 per NFR-4.)


def test_probe_factory_matches_the_session_seam() -> None:
    """run_folder_tables wants probe_factory: () -> probe(conn).
    The connector supplies exactly that shape."""
    factory = liveness_probe_factory()
    probe = factory()
    conn = FakeConn()
    probe(conn)
    assert conn.executed == ["SELECT 1 FROM DUAL"]
    assert conn.call_timeout == 0


# ------------------------------------------------- half-open end to end --


def test_session_half_open_socket_swaps_on_real_connector_probe() -> None:
    """Checkpoint 4, end to end: a lane whose FIRST generation is a
    corpse (probe raises DPY-4011) swaps BEFORE the fetch; the second
    generation is healthy and needs no further swap. The probe the
    session invokes is the REAL connector one - not a stub."""
    from contextlib import contextmanager

    dead, healthy = FakeConn(dead=True), FakeConn()
    gens: list[FakeConn] = [dead, healthy]

    @contextmanager
    def factory_cm():
        yield gens.pop(0)

    s = FolderSession(factory_cm, label="t/lane0", probe_fn=make_liveness_probe())
    s.open()
    assert s.conn is dead
    # Probe raises -> ensure_fresh swaps; the corpse close is absorbed
    # by reset()'s best-effort swallow (DD-004).
    conn = s.ensure_fresh()
    assert s.recycles == 1
    assert conn is healthy, "the swap lands on the healthy generation"
    # Healthy generation: probe passes, no further swap.
    conn2 = s.ensure_fresh()
    assert s.recycles == 1
    assert conn2 is conn


# ------------------------------------------------ DD-004 bounded close --


def _fake_driver_connect(fake_conn: FakeConn) -> Any:
    def _connect(*_a: Any, **_k: Any) -> FakeConn:
        return fake_conn

    return _connect


def _fake_makedsn(*_a: Any, **_k: Any) -> str:
    return "dsn"


def _fake_secret(_ref: str) -> str:
    return "pw"


def _ora_cfg() -> dict[str, Any]:
    return {
        "connections": {
            "ora_db": {
                "type": "oracle",
                "host": "h",
                "port": 1521,
                "service": "s",
                "users": {"u": {"credential_ref": "ora.u.password"}},
            }
        }
    }


def test_connect_bounds_the_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """DD-004 point 1: the swap-path close runs under the SAME temporary
    call_timeout bound as the probe - a close on a firewall-killed
    socket cannot hang the lane indefinitely; the bound is observable
    at close time."""
    import types

    import dpl.connectors.oracle_connect as oc

    fake_conn = FakeConn()
    fake_driver = types.SimpleNamespace(
        connect=_fake_driver_connect(fake_conn),
        makedsn=_fake_makedsn,
    )
    monkeypatch.setattr(oc, "oracledb", fake_driver)
    monkeypatch.setattr(oc.pass_mgr, "get_secret", _fake_secret)
    with oc.connect(_ora_cfg(), "ora_db"):
        pass
    assert fake_conn.closes == 1
    assert fake_conn.timeout_at_close == PROBE_TIMEOUT_MS


def test_connect_corpse_close_raises_for_the_session_to_swallow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close that raises on a corpse propagates out of the context
    manager - FolderSession.reset()'s documented best-effort swallow
    owns it (tested in test_session_freshness). The connector's job
    ends at BOUNDED; the pool's job is the swallow."""
    import types

    import dpl.connectors.oracle_connect as oc

    fake_conn = FakeConn(dead=True)
    fake_driver = types.SimpleNamespace(
        connect=_fake_driver_connect(fake_conn),
        makedsn=_fake_makedsn,
    )
    monkeypatch.setattr(oc, "oracledb", fake_driver)
    monkeypatch.setattr(oc.pass_mgr, "get_secret", _fake_secret)
    with (
        pytest.raises(RuntimeError, match="DPY-4011"),
        oc.connect(_ora_cfg(), "ora_db"),
    ):
        pass


def test_session_healthy_never_touches_call_timeout_beyond_restore() -> None:
    """Regression armor: on a healthy session the probe's bound is
    observable only DURING execute; after ensure_fresh returns, the
    connection carries the driver default again."""
    from contextlib import contextmanager

    conn = FakeConn()

    @contextmanager
    def cm():
        yield conn

    s = FolderSession(cm, label="t/lane0", probe_fn=make_liveness_probe())
    s.open()
    s.ensure_fresh()
    s.ensure_fresh()
    assert conn.call_timeout == 0
    assert conn.executed == ["SELECT 1 FROM DUAL", "SELECT 1 FROM DUAL"]
