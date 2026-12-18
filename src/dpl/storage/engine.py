"""dpl.storage.engine — the engine seam (R-012, DD-002).

The narrow protocol through which ALL engine mechanics flow. Writer/
reader orchestration sees ``EngineAdapter`` and NOTHING else; DuckDB
is merely today's implementation. Swapping engines (Arrow tomorrow)
means writing one new adapter class in this package and moving the
factory default — consumers hand over and receive frames and never
see the engine (R-012, NFR-004).

Design boundary: modules in this PACKAGE are the only code allowed to
import duckdb; writer.py/reader.py address the engine exclusively
through this protocol. Tomorrow's swap touches only this file.

Plain-language picture (DD):

    consumer (stg/trf/dwh)          dpl.storage                      inside engine.py
    ─────────────────────           ───────────                      ─────────────────
    frame in ──►  ParquetWriter ──► EngineAdapter protocol ◄──implemented by── DuckDBEngine
    frame out ◄─ ParquetReader ──►  (stage, write parts,             (tomorrow: ArrowEngine)
                                   verify, publish —
                                   pure orchestration)

Session model (DD-004, instance-per-operation): each writer/reader
instance owns a PRIVATE, short-lived session created here and torn
down when the operation completes. No shared pool — parallelism is
the caller's, isolation comes free because instances share nothing
but the filesystem.

Session options mirror stg's proven ``_duckdb_session`` verbatim
(configured from caller-declared parameters, not settings — the
module never reads config): memory_limit (e.g. "2GB"), threads, and
a scratch-backed spill/temp directory for larger-than-memory work
(NFR-001). ``read_only=True`` yields the reader's guarded session
(DD-006).
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import duckdb

from dpl.budget import policy as _budget_policy
from dpl.budget.gate import SessionGate, attach_abandonment_backstop
from dpl.storage.errors import LocationUnwritable

__func_msg__ = {
    "name": "storage_engine",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "Engine seam of the dpl.storage parquet I/O service:\n"
        "   a narrow EngineAdapter protocol owns ALL engine mechanics\n"
        "   (sessions, staging, COPY options); DuckDBEngine is today's\n"
        "   implementation, replaceable inside the package without any\n"
        "   change to consumer code (T-003 R-012, DD-002)"
    ),
}


def _need_duckdb_session(obj: object) -> duckdb.DuckDBPyConnection:
    """Narrow an untyped session handle to DuckDB's, by NAME if not."""
    if not isinstance(obj, duckdb.DuckDBPyConnection):
        raise TypeError(
            "DuckDBEngine methods need a DuckDB session; got "
            f"{type(obj).__name__} - pass the session create_session returned"
        )
    return obj


@runtime_checkable
class EngineAdapter(Protocol):
    """The narrow interface between orchestration and engine mechanics.

    Method count is deliberately minimal (risk-table rule: a too-
    permissive protocol proves the seam badly). Orchestration logic
    stays format-blind above this line; engines below it speak
    primitives: create a session, register a key, tear down.

    B-001 ships the session lifecycle (create_session/register_key/
    close). Staging-table SQL, COPY mechanics, and encrypted-COPY
    options join the protocol in B-002/B-003 with the writer they
    serve — the protocol grows on demand, never speculatively.
    """

    def create_session(
        self,
        *,
        scratch_dir: Path | str,
        memory_limit: str | None,
        threads: int | None,
    ) -> Any:
        """An ENGINE-OWNED session handle, opaque to orchestration.

        Typed Any at the seam by design (R-012): the concrete class is
        an engine detail; adapters may narrow it (DuckDBEngine returns
        DuckDBPyConnection), never widen obligations on callers.

        NOTE: no read_only flag - DuckDB refuses in-memory read-only
        sessions outright (Catalog Error, probed 2026-12-05). Read-
        only-ness is a STATEMENT-LEVEL property owned by the reader's
        guards (DD-006), never a connection property.

        T-008 note: ``memory_limit`` is kept for protocol shape /
        engine-neutral adapters; the DuckDB adapter IGNORES it for
        enforcement - the budget policy (dpl.budget) is the only memory
        surface (R-002).
        """
        ...

    def register_key(self, session: object, label: str, material: str) -> None:
        """Register key material under its label, per-session.

        Session-scoped and memory-only: the pair applies to this one
        session and dies with it. Implementation MUST never log or
        echo material (NFR-002).
        """
        ...

    def close(self, session: object) -> None:
        """Tear the session down; safe on already-closed sessions.

        The whole session lifecycle is this and create_session; no
        detach/reopen exists - a new read/write means a new session.
        """
        ...


class DuckDBEngine:
    """Today's engine: one adapter over fresh in-memory DuckDB sessions.

    T-008 B-004 (the bound goes live): every session is admitted through
    the machine-wide SessionGate (dpl.budget) and carries the DERIVED
    per-session memory limit + spill ceiling from the policy layer. The
    ``memory_limit`` argument of create_session is therefore IGNORED for
    enforcement - the protocol keeps it for engine-neutral adapters; the
    budget knobs (duckdb.budget_percent / max_sessions /
    spill_per_session) are the only memory surface (R-002: no path escapes
    the aggregate).
    """

    def __init__(self) -> None:
        self._slots: dict[int, int] = {}
        self._gate: SessionGate | None = None

    def _admit(self) -> tuple[int, SessionGate]:
        """Lazy gate (house settings resolved on FIRST session only) + one slot."""
        if self._gate is None:
            self._gate = SessionGate(
                _budget_policy.house_scratch_root(),
                _budget_policy.get_policy().max_sessions,
            )
        return self._gate.acquire(), self._gate

    def create_session(
        self,
        *,
        scratch_dir: Path | str,
        memory_limit: str | None,
        threads: int | None,
    ) -> duckdb.DuckDBPyConnection:
        """Fresh in-memory DuckDB session; spill dir created under scratch_dir.

        The gate slot is released by close() (id-keyed registry); a failed
        creation releases it immediately. memory_limit is accepted for
        protocol shape and IGNORED - the derived policy limit applies.
        """
        slot, gate = self._admit()
        con: duckdb.DuckDBPyConnection | None = None
        try:
            con = duckdb.connect(database=":memory:")
            policy = _budget_policy.get_policy()
            con.execute(
                "SET memory_limit='"
                f"{_budget_policy.format_memory_bytes(policy.per_session_bytes)}'"
            )
            con.execute(
                "SET max_temp_directory_size='"
                f"{_budget_policy.format_memory_bytes(policy.spill_per_session_bytes)}'"
            )
            if threads:
                con.execute(f"SET threads={threads}")

            spill_dir = Path(scratch_dir) / "engine_spill"
            try:
                spill_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                con.close()
                raise LocationUnwritable(
                    f"engine scratch/spill directory is not creatable at "
                    f"'{spill_dir}' ({exc}); check the scratch root exists and is writable"
                ) from exc
            con.execute(f"SET temp_directory='{spill_dir.as_posix()}'")
        except BaseException:
            if con is not None:
                con.close()
            gate.release(slot)
            raise
        _key = id(con)
        self._slots[_key] = slot
        # T-010 B-010 (R-011/DD-009): the GC abandonment backstop - the
        # slot is released when the last reference to the session
        # disappears, WITHOUT vigilance (abandonment, worker death,
        # teardown crash). The callback captures the engine + int key,
        # never the connection.
        attach_abandonment_backstop(con, functools.partial(self._abandon_key, _key))
        return con

    def register_key(self, session: object, label: str, material: str) -> None:
        """Register key material under its label — per-session, memory-only.

        Mirrors stg's proven PT-048 registration, hardened one notch:
        both arguments travel as DOUBLE-QUOTED string literals (DuckDB
        accepts them in this PRAGMA; probe 2026-12-05). A single-quote in
        a label then no longer breaks out of a '...'-quoted literal and
        cannot drag material into a parser-error echo. Material goes to
        the engine, never to a log (NFR-002).
        """
        lbl = '"' + label.replace('"', '""') + '"'
        mat = '"' + material.replace('"', '""') + '"'
        _need_duckdb_session(session).execute(f"PRAGMA add_parquet_key({lbl}, {mat})")

    def _abandon_key(self, key: int) -> None:
        """T-010 B-010 (R-011) backstop callback: pop the slot and release.

        Captures the engine + int key only - never the connection (a
        capture of the connection would keep it alive and defeat the
        backstop). Idempotent with the explicit close path.
        """
        slot = self._slots.pop(key, None)
        if slot is not None and self._gate is not None:
            self._gate.release(slot)

    def close(self, session: object) -> None:
        """Tear the session down; safe on already-closed sessions.

        Also releases the gate slot this engine handed out for the session
        (id-keyed registry; unknown/already-closed sessions are no-ops).
        """
        con = _need_duckdb_session(session)
        slot = self._slots.pop(id(con), None)
        con.close()
        if slot is not None and self._gate is not None:
            self._gate.release(slot)


# ---------------------------------------------------------------------------
# Default-engine factory seam (the one line a future swap changes)
# ---------------------------------------------------------------------------

_default_engine: EngineAdapter = DuckDBEngine()


def set_default_engine(adapter: EngineAdapter) -> None:
    """Point the package at a different adapter (swap-test seam, DD-008).

    Production code never calls this; the engine-swap proof (B-011)
    registers a stub adapter here and runs the corpus with zero
    consumer change. Call with DuckDBEngine() to restore the default.
    """
    global _default_engine
    _default_engine = adapter


def get_default_engine() -> EngineAdapter:
    """Current default adapter (writer/reader constructors fetch it)."""
    return _default_engine
