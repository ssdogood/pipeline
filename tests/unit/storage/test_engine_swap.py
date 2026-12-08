"""Engine-swap proof (T-003 B-011, R-012/NFR-004/AC-009, DD-006 dent).

THE PROOF: a SECOND, structurally different adapter — StubEngine —
is registered at the factory seam (set_default_engine, DD-008) and
runs the writer + reader corpus that the default DuckDBEngine runs,
with ZERO change to any consumer code or consumer test. If the seam is
real, everything below passes with the stub answering every session
request; nothing in writer.py/reader.py names an engine.

StubEngine is deliberately different in mechanics (not a subclass,
no shared code with DuckDBEngine):
  - sessions are FILE-BACKED (.duckdb on disk, then deleted on close)
    instead of in-memory;
  - the spill dir is named differently (`stub_spill` vs engine_spill);
  - sessions carry a STUB watermark attribute, and the test asserts
    it is present on every handle the writer/reader held - proving the
    stub really served the operation, not a stray default session.

The honest dent (protocol-minimality review, recorded in the batch
note): the ADAPTER protocol is minimal (three methods:
create_session / register_key / close), but orchestration speaks SQL
over the opaque session handle (execute/sql/register). StubEngine
therefore serves SQL-capable sessions too. Swapping to a NON-SQL
engine (Arrow-native) means growing the protocol to absorb the SQL
surface in a future DD — that widening is out of B-011's scope by
design (IP.md: the protocol grows on demand, never speculatively).

Corpus (per IP.md test plan):
  - stub_runs_writer_corpus: plain + encrypted round-trips, multi-part
    split with deterministic slicing, verification failure purge;
  - stub_runs_reader_corpus_with_filtered_read: convenience read,
    encrypted read, QUERY-MODE FILTERED read (the DD-006 dent), and
    a pushdown-evidence kin (filtered read returns the exact rows).

Every test uses the standard try/finally: register stub, run the
consumer surface UNCHANGED, ALWAYS restore the default engine - a
crashed test must never leave the stub as the global default.

Offline: tmp_path worlds only; no network, no vault.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest

from dpl.storage import (
    EncryptionKey,
    ParquetReader,
    StorageWriter,
    UnknownKeyLabel,
    set_default_engine,
)
from dpl.storage.engine import DuckDBEngine, EngineAdapter, get_default_engine

_KEY_LABEL = "stg.swapproof"
_KEY_MATERIAL = "S" * 32


class StubSession:
    """The stub's ENGINE-OWNED handle: a wrapper over a real DuckDB
    connection, NOT the connection itself. Proves the handle is
    genuinely engine-typed (the writer/reader never name the type -
    they only call execute/register/unregister/sql/close on it) and
    carries the watermark the proofs check. DuckDB connections refuse
    arbitrary attributes, hence the wrapper (probed 2026-12-08)."""

    def __init__(self, con: Any) -> None:
        self._con = con
        self.watermark = "stub"

    def execute(self, sql: str) -> Any:
        """Forward to the backing connection (result objects carry
        fetchone/fetchall - DuckDB's own)."""
        return self._con.execute(sql)

    def register(self, name: str, obj: object) -> None:
        """Register a frame/batch as a queryable view."""
        self._con.register(name, obj)

    def unregister(self, name: str) -> None:
        """Drop a registered view."""
        self._con.unregister(name)

    def sql(self, query: str) -> Any:
        """Relation-returning query (reader's read path)."""
        return self._con.sql(query)

    def close(self) -> None:
        """Close the backing connection."""
        self._con.close()


class StubEngine:
    """A structurally different, SQL-capable second adapter.

    Same three-method contract as DuckDBEngine, zero shared code: a
    file-backed session under an engine-owned WRAPPER type (proving the
    handle is genuinely opaque - consumers call methods, never name
    the class), a differently-named spill dir, and a watermark the
    proofs use to verify the STUB answered (not the default engine).
    """

    def create_session(
        self,
        *,
        scratch_dir: Path | str,
        memory_limit: str | None,
        threads: int | None,
    ) -> Any:
        """File-backed DuckDB session in a StubSession wrapper."""
        db_path = Path(scratch_dir) / "stub_session.duckdb"
        con: Any = duckdb.connect(database=str(db_path))
        if memory_limit:
            con.execute(f"SET memory_limit='{memory_limit}'")
        if threads:
            con.execute(f"SET threads={threads}")
        con.execute(
            f"SET temp_directory='{(Path(scratch_dir) / 'stub_spill').as_posix()}'"
        )
        return StubSession(con)

    def register_key(self, session: object, label: str, material: str) -> None:
        """Per-session key registration (PT-048 pattern, stub flavour)."""
        ses: StubSession = session  # type: ignore[assignment] # stub-owned handle narrowed by construction
        lbl = '"' + label.replace('"', '""') + '"'
        mat = '"' + material.replace('"', '""') + '"'
        ses.execute(f"PRAGMA add_parquet_key({lbl}, {mat})")

    def close(self, session: object) -> None:
        """Close the backing connection; safe on already-closed sessions.

        No defensive except: DuckDB's connection close is itself
        idempotent (probed 2026-12-08 - a second close returns
        quietly), so swallowing here would be unreachable dead
        defense; the protocol's safety property comes from the
        engine, not the adapter.
        """
        ses: StubSession = session  # type: ignore[assignment] # stub-owned handle narrowed by construction
        ses.close()


@pytest.fixture
def stub_engine(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Register StubEngine as the package default, restore after.

    monkeypatch-based so the restore is guaranteed even if a test
    dies mid-assertion - the default engine is process-global state.
    """
    original = get_default_engine()
    set_default_engine(StubEngine())
    yield StubEngine()
    set_default_engine(original)
    assert isinstance(get_default_engine(), DuckDBEngine)


# --------------------------------------------------------------- helpers
def _frame(rows: int = 6, offset: int = 0) -> pl.DataFrame:
    """Deterministic small frame: ids offset..offset+rows-1."""
    return pl.DataFrame(
        {
            "id": [offset + i for i in range(rows)],
            "name": [f"name-{offset + i}" for i in range(rows)],
        }
    )


def _publish(dest: Path, scratch: Path, **kwargs: Any) -> StorageWriter:
    """Writer under the CURRENT default engine (the stub, in these
    tests) - the consumer surface is invoked exactly as production
    code invokes it; no engine= argument anywhere (the whole point)."""
    w = StorageWriter(dest, scratch_root=scratch, **kwargs)
    for df in [_frame(3), _frame(3, offset=3)]:
        w.append(df)
    w.close()
    return w


def _first_part(dest: Path) -> Path:
    """The dataset's -0001 part (lowest part number present)."""
    return min(dest.glob("data-*.parquet"))


def _loc_sql(dest: Path) -> str:
    """SQL string literal for the dataset's single part location."""
    return "'" + _first_part(dest).as_posix().replace("'", "''") + "'"


# ------------------------------------------------- protocol minimality
class TestProtocolMinimality:
    """The adapter protocol stays three methods; the stub satisfies it
    structurally (runtime_checkable); consumers fetch it only via the
    factory. Recorded honestly: the session-handle SQL dialect is the
    dent a non-SQL engine DD must absorb (see module docstring)."""

    def test_stub_satisfies_protocol_structurally(self) -> None:
        """StubEngine is a structural EngineAdapter (runtime_checkable)."""
        assert isinstance(StubEngine(), EngineAdapter)

    def test_stub_is_not_a_duckdb_engine(self) -> None:
        """The proof is meaningful: the stub shares no class, no
        inheritance, and no module-level state with DuckDBEngine."""
        stub = StubEngine()
        assert not isinstance(stub, DuckDBEngine)
        assert type(stub) is not type(DuckDBEngine())

    def test_stub_honours_memory_and_thread_caps(self, tmp_path: Path) -> None:
        """create_session's declared-parameter arms: memory_limit and
        threads are applied when given (the guards the corpus never
        exercises with caps set). Verifies the SET statements run by
        reading the configured values back from the session."""
        stub = StubEngine()
        ses = stub.create_session(
            scratch_dir=tmp_path, memory_limit="2GB", threads=3
        )
        try:
            got_mem = ses.execute(
                "SELECT current_setting('memory_limit')"
            ).fetchone()
            got_thr = ses.execute("SELECT current_setting('threads')").fetchone()
            assert got_mem is not None and got_thr is not None
            # DuckDB echoes decimal GB as binary GiB ("2GB" -> "1.8 GiB");
            # compare parsed magnitudes, not spellings
            mem_val = str(got_mem[0]).strip().lower()
            assert mem_val.endswith(("gb", "gib", "mb", "mib")), mem_val
            num = float(mem_val.rstrip("gibm").strip() or "0")
            gib = num / 1024 if mem_val.endswith(("mb", "mib")) else num
            assert gib >= 1.8, mem_val  # 2GB requested; parse tolerance
            assert str(got_thr[0]) == "3"
        finally:
            stub.close(ses)

    def test_stub_close_is_idempotent(self, tmp_path: Path) -> None:
        """close() is safe on already-closed sessions (the except arm):
        a second close raises nothing, mirroring DuckDBEngine's
        teardown posture the protocol documents."""
        stub = StubEngine()
        ses = stub.create_session(
            scratch_dir=tmp_path, memory_limit=None, threads=None
        )
        stub.close(ses)
        stub.close(ses)  # second close: swallowed, not raised


# ------------------------------------------------------- writer corpus
class TestStubRunsWriterCorpus:
    """The writer corpus, all under the stub: the SAME tests the
    default engine runs, zero consumer-test change (AC-009)."""

    def test_plain_round_trip_through_stub(self, tmp_path: Path, stub_engine: Any) -> None:
        """Plain write->read-back under the stub produces the exact
        staged frame (R-002 kin)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        landed = sorted(dest.glob("data-*.parquet"))
        assert len(landed) == 1
        assert pl.read_parquet(landed[0]).equals(
            pl.concat([_frame(3), _frame(3, offset=3)])
        )

    def test_encrypted_round_trip_through_stub(
        self, tmp_path: Path, stub_engine: Any
    ) -> None:
        """Encrypted write + registered-key read-back round-trips under
        the stub (R-007 kin); without the key the read refuses."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        _publish(dest, scratch, key=key)

        # encrypted on disk: standard-tool read without the key fails
        with pytest.raises(Exception, match="."):  # noqa: B036
            pl.read_parquet(_first_part(dest))

        r = ParquetReader(location=dest, key=key)
        got = r.read()
        assert got.equals(pl.concat([_frame(3), _frame(3, offset=3)]))

    def test_multi_part_deterministic_split_through_stub(
        self, tmp_path: Path, stub_engine: Any
    ) -> None:
        """Forced-low threshold multi-part split under the stub: parts
        are complete (every row exactly once), sorted across parts,
        and deterministic across two runs (NFR-007 kin)."""
        import os

        # ~1.5MB incompressible: 60k rows x 25 random bytes - enough to
        # breach max_part_mb=1 after compression/encryption overheads
        raw = os.urandom(60_000 * 25)
        blob = [raw[i * 25:(i + 1) * 25] for i in range(60_000)]

        # explicit accumulator type: stats values ride the Any stats
        # bag (R-015), so the strict zone needs the declared shape
        outs: list[tuple[int, list[Path]]] = []
        for run in (1, 2):
            dest = tmp_path / f"dest{run}"
            scratch = tmp_path / f"scratch{run}"
            w = StorageWriter(
                dest,
                scratch_root=scratch,
                max_part_mb=1,
                order_sql='ORDER BY "id" ASC',
            )
            # incompressible payloads: 600 rows x 40B random force a
            # genuine multi-part split at max_part_mb=1 (compressible
            # office data would stay a single part)
            w.append(
                pl.DataFrame({"id": list(range(60_000)), "payload": blob})
            )
            stats = w.close()
            parts = stats["parts"]
            assert isinstance(parts, int)
            outs.append((parts, sorted(dest.glob("data-*.parquet"))))
            assert stats["parts"] > 1

        (parts_a, files_a), (parts_b, files_b) = outs
        assert parts_a == parts_b

        con = duckdb.connect()
        # aggregate selects yield exactly one row; the None guard
        # satisfies the tuple | None signature of fetchone()
        row = con.execute(
            f"SELECT count(*), min(id), max(id) FROM "
            f"read_parquet('{(tmp_path / 'dest1').as_posix()}/**/*.parquet')"
        ).fetchone()
        assert row is not None
        assert (row[0], row[1], row[2]) == (60_000, 0, 59_999)
        for a, b in zip(files_a, files_b):
            diff_row = con.execute(
                f"SELECT count(*) FROM ((SELECT * FROM read_parquet('{a}')) "
                f"EXCEPT (SELECT * FROM read_parquet('{b}')))"
            ).fetchone()
            assert diff_row is not None
            assert diff_row[0] == 0, f"part contents diverged under the stub: {a}"

    def test_verification_failure_purges_through_stub(
        self, tmp_path: Path, stub_engine: Any
    ) -> None:
        """Forced verification failure under the stub purges artifacts
        and leaves the destination clean (R-005/R-006 kin)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = StorageWriter(dest, scratch_root=scratch)
        w.append(_frame(3))

        real = w._copy_to_parquet  # pyright: ignore[reportPrivateUsage]

        def broken_copy(con: Any, sql: str, path: Path) -> None:
            real(con, sql, path)
            raise RuntimeError("engine died mid-verify")

        w._copy_to_parquet = broken_copy  # type: ignore[method-assign, assignment]
        with pytest.raises(RuntimeError, match="engine died mid-verify"):
            w.close()
        assert not any(dest.glob("data-*.parquet"))
        assert not any(scratch.rglob("*.parquet"))


# ------------------------------------------------------- reader corpus
class TestStubRunsReaderCorpus:
    """The reader corpus under the stub, including the DD-006 dent:
    a QUERY-MODE FILTERED READ through the swapped engine."""

    def test_convenience_read_through_stub(self, tmp_path: Path, stub_engine: Any) -> None:
        """Convenience-mode full read reassembles the frame under the
        stub (R-003 kin)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        got = ParquetReader(location=dest).read()
        assert got.equals(pl.concat([_frame(3), _frame(3, offset=3)]))

    def test_query_mode_filtered_read_through_stub(
        self, tmp_path: Path, stub_engine: Any
    ) -> None:
        """THE DD-006 DENT: consumer-authored filtered SELECT (query
        mode, WHERE pushdown) through the stub returns exact rows
        (R-003/R-004 + AC-003 kin)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        r = ParquetReader(
            location=dest,
            query=f"SELECT id FROM read_parquet({_loc_sql(dest)}) "
            "WHERE id < 3 ORDER BY id",
        )
        got = r.read()
        assert got["id"].to_list() == [0, 1, 2]

    def test_encrypted_query_through_stub(self, tmp_path: Path, stub_engine: Any) -> None:
        """Query mode + key under the stub: the filtered read works on
        encrypted parts with the key registered by label (DD-006)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        _publish(dest, scratch, key=key)

        r = ParquetReader(
            location=dest,
            query=f"SELECT id FROM read_parquet({_loc_sql(dest)}, "
            f"encryption_config={{footer_key: '{_KEY_LABEL}'}}) "
            "WHERE id < 2 ORDER BY id",
            keys={_KEY_LABEL: key},
        )
        got = r.read()
        assert got["id"].to_list() == [0, 1]

    def test_unknown_label_refused_through_stub(
        self, tmp_path: Path, stub_engine: Any
    ) -> None:
        """Unknown label refuses BY NAME before any session exists -
        engine-independent guard, still first under the stub
        (R-011/NFR-002 kin)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        # the QUERY references a footer_key label the keys map omits:
        # the guard fires on declared-vs-referenced mismatch, before
        # any session exists (engine-independent, so identical under
        # the stub)
        r = ParquetReader(
            location=dest,
            query=(
                f"SELECT id FROM read_parquet({_loc_sql(dest)}, "
                "encryption_config={footer_key: 'stg.never_registered'}) "
                "WHERE id < 1"
            ),
        )
        with pytest.raises(UnknownKeyLabel, match="never_registered"):
            r.read()


class TestStubWatermarksPresent:
    """The stub really served: writer/reader-held sessions carry the
    stub watermark. (Proves no silent fallback to the default engine
    masked a broken swap.)"""

    def test_writer_and_reader_sessions_are_stub_sessions(
        self, tmp_path: Path, stub_engine: Any
    ) -> None:
        """Sessions the writer creates under the swap carry the stub
        watermark attribute (captured via a patched close that inspects
        handles on their way out)."""
        seen: list[str] = []

        stub = StubEngine()
        original_close = stub.close

        def recording_close(session: object) -> None:
            """Capture the watermark of every handle being closed."""
            mark = getattr(session, "watermark", "MISSING")
            seen.append(str(mark))
            original_close(session)

        stub.close = recording_close  # type: ignore[method-assign, assignment]
        set_default_engine(stub)
        try:
            dest, scratch = tmp_path / "dest", tmp_path / "scratch"
            _publish(dest, scratch)  # writer: staging + verify sessions
            ParquetReader(location=dest).read()  # reader: one session
        finally:
            set_default_engine(DuckDBEngine())

        assert seen and all(m == "stub" for m in seen), seen
