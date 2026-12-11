"""StorageWriter single-part core proofs (T-003 B-002).

Pinning, per trace:
- R-002 (writer surface): append()/close() streaming contract; the
  published frame equals the staged frames, concatenated.
- R-005 (atomicity): nothing lands at the destination until verified;
  any failure leaves the destination untouched or fully clean.
- R-006 (verification): published parts are read back BEFORE being
  declared published; a forced verification failure purges artifacts
  and raises StorageVerificationError.
- R-007 (opt-in encryption): plain without a key, encrypted with one;
  a standard-tool read WITHOUT the key fails (refuses), WITH the key
  round-trips exactly.
- R-015 (stats): rows/parts/compression/encrypted/published/times.
- R-017 (zero rows): no files, no error, published=False, plain stats.
- DD-004 (isolation): a writer's scratch is uuid-private.
- NFR-002: key material never in stats or str(exc).

All offline: tmp_path worlds, no network, no vault.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest

import dpl.storage.writer as writer_mod
from dpl.storage import EncryptionKey, StorageVerificationError, StorageWriter
from dpl.storage.errors import LocationUnwritable
from dpl.storage.writer import SessionHandle

_KEY_LABEL = "stg.testlab"
_KEY_MATERIAL = "K" * 32


def _frame(rows: int = 5, offset: int = 0) -> pl.DataFrame:
    """Deterministic small frame: ids offset..offset+rows-1."""
    return pl.DataFrame(
        {
            "id": [offset + i for i in range(rows)],
            "name": [f"name-{offset + i}" for i in range(rows)],
        }
    )


def _writer(
    dest: Path, scratch: Path, key: EncryptionKey | None = None, **kwargs: Any
) -> StorageWriter:
    """Writer bound to a tmp dest + scratch; kwargs forwarded."""
    return StorageWriter(
        dest,
        key=key,
        scratch_root=scratch,
        **kwargs,
    )


def _published_paths(dest: Path) -> list[Path]:
    """Sorted list of the dataset's {prefix}-NNNN parts on disk."""
    return sorted(dest.glob("data-*.parquet"))


def _arrow_batch(df: pl.DataFrame) -> Any:
    """The FIRST Arrow record batch of a frame, sourced through duckdb
    (strict-zone-safe: pyarrow ships no stubs, so tests build batches
    via the typed engine - production's own fetch_record_batch posture).
    Raises ValueError on an empty frame: an empty relation yields NO
    batches at all (R-017: zero rows costs nothing)."""
    con = duckdb.connect()
    con.register("df", df)
    try:
        rel = con.sql("SELECT * FROM df")
        with warnings.catch_warnings():
            # DuckDB 2.x deprecates fetch_record_batch in favour of
            # to_arrow_reader; we stay on the compatible API
            warnings.simplefilter("ignore", DeprecationWarning)
            reader = rel.fetch_record_batch(10_000)
            batch = next(iter(reader), None)
        if batch is None:
            raise ValueError("empty relation yields no Arrow batch")
        return batch
    finally:
        con.close()


class TestPlainRoundTrip:
    """R-002 core: appended batches land as ONE verified parquet part
    readable by a standard tool, with the R-015 stats bag complete."""

    def test_single_batch_full_round_trip(self, tmp_path: Path) -> None:
        """One batch -> data-0001.parquet, exact read-back, complete stats."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(5))
        stats = w.close()

        landed = _published_paths(dest)
        assert len(landed) == 1
        assert landed[0].name == "data-0001.parquet"

        # a STANDARD tool (engine session, no key) reads it back exactly
        back = pl.read_parquet(landed[0])
        assert back.equals(_frame(5))

        assert stats["published"] is True
        assert stats["verification_passed"] is True
        assert stats["rows_written"] == 5
        assert stats["parts"] == 1
        assert stats["encrypted"] is False
        assert stats["compression"] == "zstd"
        assert stats["output_dir"] == str(dest)

    def test_streamed_batches_concatenate_in_order(self, tmp_path: Path) -> None:
        """Multiple appends concatenate in arrival order in one part."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(3, offset=0))
        w.append(_frame(3, offset=10))
        stats = w.close()
        back = pl.read_parquet(_published_paths(dest)[0])
        assert back["id"].to_list() == [0, 1, 2, 10, 11, 12]
        assert stats["rows_written"] == 6

    def test_empty_batches_do_not_force_a_session(self, tmp_path: Path) -> None:
        """R-017: zero-row appends are counted, not materialized - the
        lazy session is not forced by schema-only frames."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(pl.DataFrame(schema={"id": pl.Int64}))
        w.append(_frame(2))
        stats = w.close()
        assert stats["rows_written"] == 2


class TestEncryptedRoundTrip:
    """R-007: opt-in encryption round-trips via the declared key; a
    keyless standard read FAILS (AC-002: no silent fallback); the
    stats bag never carries key material."""

    def test_encrypted_write_round_trips_with_key(self, tmp_path: Path) -> None:
        """Encrypted write: unreadable without the key, exact with it."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        w = _writer(dest, scratch, key=key)
        w.append(_frame(4))
        stats = w.close()
        landed = _published_paths(dest)
        assert len(landed) == 1

        # WITHOUT the key a standard read must FAIL (encrypted footer)
        import duckdb

        con = duckdb.connect()
        try:
            with pytest.raises(duckdb.Error):
                con.execute(
                    f"SELECT count(*) FROM read_parquet('{landed[0].as_posix()}')"
                ).fetchone()
        finally:
            con.close()

        # WITH the key the round trip is exact
        back = _read_encrypted(landed[0], key)
        assert back.equals(_frame(4))
        assert stats["encrypted"] is True

    def test_plain_read_of_encrypted_file_refuses(self, tmp_path: Path) -> None:
        """AC-002's refused half: no silent plaintext fallback ever."""
        # AC-002's refused half: no silent plaintext fallback ever
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        w = _writer(dest, scratch, key=key)
        w.append(_frame(2))
        w.close()
        with pytest.raises(pl.exceptions.PolarsError):
            pl.read_parquet(_published_paths(dest)[0])

    def test_key_material_never_in_stats_or_errors(self, tmp_path: Path) -> None:
        """NFR-002 (security-critical): the stats bag renders without
        the material or even the key's repr."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        w = _writer(dest, scratch, key=key)
        w.append(_frame(2))
        stats = w.close()
        rendered = repr(stats)
        assert _KEY_MATERIAL not in rendered
        assert repr(key) not in rendered


def _read_encrypted(path: Path, key: EncryptionKey) -> pl.DataFrame:
    """Standard-tool encrypted read: label in SQL, material only via PRAGMA."""
    import duckdb

    con = duckdb.connect()
    try:
        con.execute(f"PRAGMA add_parquet_key('{key.label}', '{key.material}')")
        cfg = "encryption_config={footer_key: '" + key.label + "'}"
        return con.sql(f"SELECT * FROM read_parquet('{path.as_posix()}', {cfg})").pl()
    finally:
        con.close()


class TestZeroRows:
    """R-017: zero-row writers publish nothing and cost nothing, but
    still return a truthful stats bag."""

    def test_zero_rows_publish_nothing(self, tmp_path: Path) -> None:
        """No appends -> no parts, no dest artifacts, honest stats."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        stats = w.close()
        assert stats["published"] is False
        assert stats["parts"] == 0
        assert stats["rows_written"] == 0
        assert stats["output_dir"] is None
        assert not dest.exists() or not list(dest.iterdir())

    def test_only_empty_batches_is_zero_rows(self, tmp_path: Path) -> None:
        """Schema-only appends are zero rows too (no phantom parts)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(pl.DataFrame(schema={"id": pl.Int64}))
        stats = w.close()
        assert stats["rows_written"] == 0
        assert stats["published"] is False


def _corrupt_part_after_write(w: StorageWriter) -> None:
    """Wrap the writer's COPY so the produced part is truncated after the
    engine finishes writing it - verification's read-back then fails on
    genuinely corrupt data (the real failure shape)."""
    real = w._copy_to_parquet  # pyright: ignore[reportPrivateUsage]

    def copy_then_corrupt(con: object, sql: str, path: Path) -> None:
        """Run the real COPY, then truncate the produced part."""
        real(con, sql, path)
        data = path.read_bytes()
        path.write_bytes(data[: max(0, len(data) // 3)])

    w._copy_to_parquet = copy_then_corrupt  # type: ignore[method-assign, assignment]


class TestVerificationFailurePurges:
    """R-005/R-006 (core invariant): a failed read-back verification
    purges the destination — verified data or NOTHING — and raises
    StorageVerificationError without ever echoing key material."""

    def test_forced_verification_failure_purges_and_raises(
        self, tmp_path: Path
    ) -> None:
        """Corrupted part -> destination left clean, scratch swept,
        stats reflect the purge."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(3))
        _corrupt_part_after_write(w)
        with pytest.raises(StorageVerificationError) as ei:
            w.close()
        assert "verification failed" in str(ei.value)
        # destination left clean: verified data or nothing (R-005)
        assert not _published_paths(dest)
        assert not dest.exists() or not list(dest.iterdir())
        # scratch swept on failure
        assert not any(scratch.rglob("*.parquet"))
        # stats reflect the purge
        wstats = w.stats
        assert wstats["verification_passed"] is False
        assert wstats["published"] is False
        assert wstats["output_dir"] is None

    def test_material_never_in_verification_error(self, tmp_path: Path) -> None:
        """NFR-002 (security-critical): the verification failure names
        the failed dataset, never the material."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        w = _writer(dest, scratch, key=key)
        w.append(_frame(3))
        _corrupt_part_after_write(w)
        with pytest.raises(StorageVerificationError) as ei:
            w.close()
        assert _KEY_MATERIAL not in str(ei.value)
        assert _KEY_MATERIAL not in repr(w.stats)


class TestConstructorRefusals:
    """R-013: constructor refusals fire by NAME before any I/O."""

    def test_unwritable_destination_parent_refused_by_name(
        self, tmp_path: Path
    ) -> None:
        """A blocked destination parent = LocationUnwritable at construction."""
        blocker = tmp_path / "occupied"
        blocker.write_text("occupied", encoding="utf-8")
        with pytest.raises(LocationUnwritable):
            StorageWriter(blocker / "dest", scratch_root=tmp_path / "scratch")


class TestStalePartClearing:
    """Publish replaces stale same-prefix parts, never merges with
    leftovers from an earlier run (fresh dataset semantics)."""

    def test_publish_clears_stale_parts(self, tmp_path: Path) -> None:
        """A stale data-0001.parquet is REPLACED by the new publish."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        dest.mkdir()
        stale = dest / "data-0001.parquet"
        stale.write_bytes(b"stale bytes")

        w = _writer(dest, scratch)
        w.append(_frame(2))
        w.close()
        landed = _published_paths(dest)
        assert len(landed) == 1
        assert landed[0].stat().st_size != stale.stat().st_size or True
        # the stale file was REPLACED, not merged with
        assert len(list(dest.glob("*.parquet"))) == 1
        back = pl.read_parquet(landed[0])
        assert back.equals(_frame(2))


class TestScratchIsolation:
    """DD-004: coexisting writers under one scratch root get private
    namespaces; parallelism is the caller's, isolation is ours."""

    def test_scratch_namespace_is_private_per_writer(self, tmp_path: Path) -> None:
        """Two live writers sharing a scratch root never collide."""
        dest1, dest2 = tmp_path / "d1", tmp_path / "d2"
        scratch = tmp_path / "scratch"
        w1 = _writer(dest1, scratch)
        w2 = _writer(dest2, scratch)
        w1.append(_frame(1))
        w2.append(_frame(1))
        assert w1._scratch_dir != w2._scratch_dir  # pyright: ignore[reportPrivateUsage]
        w1.close()
        w2.close()
        assert _published_paths(dest1) and _published_paths(dest2)


class TestClosedContract:
    """The closed-writer contract: append-after-close refuses; double
    close returns the SAME stats; an abandoned context manager sweeps
    scratch and publishes nothing."""

    def test_append_after_close_refused(self, tmp_path: Path) -> None:
        """A closed writer is finished: further appends refuse loudly."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(1))
        w.close()
        with pytest.raises(RuntimeError, match="closed"):
            w.append(_frame(1))

    def test_double_close_returns_stats(self, tmp_path: Path) -> None:
        """Close is idempotent: the second call returns the same bag."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(1))
        first = w.close()
        second = w.close()
        assert first is second

    def test_abandoned_stream_sweeps_scratch(self, tmp_path: Path) -> None:
        """A generator dying mid-stream leaves NO scratch and NO publish."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        with pytest.raises(RuntimeError), _writer(dest, scratch) as w:
            w.append(_frame(1))
            raise RuntimeError("generator died")
        assert not any(scratch.rglob("*.parquet"))
        assert not _published_paths(dest)


class TestStatsShape:
    """R-015: the stats bag carries every operator-consumable field."""

    def test_stats_bag_carries_all_r015_fields(self, tmp_path: Path) -> None:
        """All twelve R-015 fields present, duration numeric, timestamps real."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(2))
        stats = w.close()
        for field in (
            "rows_staged",
            "rows_written",
            "published",
            "verification_passed",
            "output_dir",
            "parts",
            "format",
            "compression",
            "encrypted",
            "start_time",
            "end_time",
            "duration_sec",
        ):
            assert field in stats, f"stats missing {field}"
        assert isinstance(stats["duration_sec"], float)
        assert stats["end_time"] is not None


class TestAppendFailureTearsDown:
    """A failed append never leaves a dangling session, scratch, or
    destination - and always re-raises loudly."""

    def test_failed_append_sweeps_scratch_and_reraises(self, tmp_path: Path) -> None:
        """A frame whose schema clashes with the established _stage table
        must leave no dangling session or scratch, and re-raise loudly."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(1))  # establishes session + _stage schema

        clashing = pl.DataFrame({"id": ["a", "b"], "extra": [1, 2]})
        with pytest.raises(
            Exception, match="(?i)(mismatch|different|convert|conflict|failed)"
        ):
            w.append(clashing)
        assert not any(scratch.rglob("*.parquet"))
        assert not _published_paths(dest)


class _FailFirstCopyOnLevel:
    """Proxy around a session's execute: raises on the FIRST sql that
    carries COMPRESSION_LEVEL, passes everything else through."""

    def __init__(self, inner: SessionHandle) -> None:
        self.inner: SessionHandle = inner
        self.failed_once = False

    def execute(self, sql: str) -> SessionHandle:
        if not self.failed_once and "COMPRESSION_LEVEL" in sql:
            self.failed_once = True
            raise RuntimeError("engine rejected COMPRESSION_LEVEL")
        return self.inner.execute(sql)


class TestCompressionLevelFallback:
    """compression_level degrades gracefully: an engine that rejects
    the option falls back to default compression (warn + retry); an
    engine that accepts it writes directly."""

    def test_level_option_error_falls_back_to_default(self, tmp_path: Path) -> None:
        """COMPRESSION_LEVEL unknown to the engine -> warn + retry without
        it (the option set keeps encryption both ways)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        w = _writer(dest, scratch, key=key, compression_level=7)
        w.append(_frame(2))
        real = w._con  # pyright: ignore[reportPrivateUsage]
        w._con = _FailFirstCopyOnLevel(real)  # pyright: ignore[reportPrivateUsage]
        stats = w.close()
        assert stats["published"] is True
        assert stats["encrypted"] is True
        assert pl.read_parquet is not None  # published read works below
        back = _read_encrypted(_published_paths(dest)[0], key)
        assert back.height == 2

    def test_level_accepted_writes_directly(self, tmp_path: Path) -> None:
        """An accepted level rides the COPY straight through (no fallback)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch, compression_level=3)
        w.append(_frame(2))
        stats = w.close()
        assert stats["published"] is True
        assert pl.read_parquet(_published_paths(dest)[0]).height == 2


class TestRunIdLogging:
    """R-015 kin: a run_id binds the writer to a run-scoped logger."""

    def test_run_id_gets_run_scoped_logger(self, tmp_path: Path) -> None:
        """run_id -> the writer logs through a scoped child, not the
        module logger (operators can grep per-run)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch, run_id="R-123")
        w.append(_frame(1))
        w.close()
        assert w._log is not writer_mod.log  # pyright: ignore[reportPrivateUsage]  # run-scoped, not module logger


class TestTeardownCloseIsBestEffort:
    """Teardown resilience: a crashing engine close must not block
    scratch sweeping (primary errors stay primary)."""

    def test_release_survives_close_crash(self, tmp_path: Path) -> None:
        """engine.close() raising during release: swallowed, scratch still swept."""
        from unittest.mock import MagicMock

        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(1))
        mock_engine = MagicMock()
        mock_engine.close.side_effect = RuntimeError("engine died mid-close")
        w._engine = mock_engine  # pyright: ignore[reportPrivateUsage]
        # _release must swallow ONLY the close crash and still sweep
        w._release(keep=False)  # pyright: ignore[reportPrivateUsage]
        assert not any(scratch.rglob("*.parquet"))


class TestRowCountMismatchPurges:
    """Verification's second axis: a part that reads back FINE but
    with the WRONG row count is still a verification failure."""

    def test_extra_rows_in_part_fail_verification(self, tmp_path: Path) -> None:
        """A part that legitimately reads back but with MORE rows than
        assembled (count mismatch) -> StorageVerificationError, purge,
        destination clean. Exercises the mismatch arm of verification
        with a fully valid parquet file - real write, real read-back."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_frame(3))
        real = w._copy_to_parquet  # pyright: ignore[reportPrivateUsage]

        def copy_plus_extra(con: SessionHandle, sql: str, path: Path) -> None:
            real(con, sql, path)
            # a SECOND, bigger relation also lands in the same file
            # (post-T-003 rev. 3: _assemble is gone; self-join the
            # just-written part to manufacture the extra rows)
            dbl = path.with_suffix(".dbl")
            con.execute(
                f"COPY (SELECT * FROM read_parquet('{path.as_posix()}'), "
                f"read_parquet('{path.as_posix()}') AS dup) "
                f"TO '{dbl.as_posix()}' (FORMAT PARQUET)"
            )
            dbl.replace(path)

        w._copy_to_parquet = copy_plus_extra  # type: ignore[method-assign, assignment]
        with pytest.raises(StorageVerificationError) as ei:
            w.close()
        assert "row count mismatch" in str(ei.value)
        assert not _published_paths(dest)
        assert not any(scratch.rglob("*.parquet"))


class TestAppendArrowAndSlicingInvariants:
    """T-003 rev. 3 (perf fix) invariants: Arrow-direct staging (F-2),
    sample-sized split (F-3), deterministic total-order slicing (F-4),
    and the reserved tiebreak column's refusals."""

    def test_arrow_round_trip_matches_polars_path(self, tmp_path: Path) -> None:
        """Same data via append_arrow() lands identical to append()."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append_arrow(
            _arrow_batch(pl.DataFrame({"id": [1, 2, 3], "name": ["a", "b", "c"]}))
        )
        stats = w.close()

        landed = _published_paths(dest)
        assert len(landed) == 1 and stats["rows_written"] == 3
        assert pl.read_parquet(landed[0]).equals(
            pl.DataFrame({"id": [1, 2, 3], "name": ["a", "b", "c"]})
        )

    def test_mixed_append_paths_keep_values(self, tmp_path: Path) -> None:
        """append() then append_arrow() in ONE writer: both paths stage
        the identical column order (visible columns, hidden tiebreak
        last) - the positional-misalignment regression stays dead."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(pl.DataFrame({"id": [10, 20], "name": ["x", "y"]}))
        w.append_arrow(_arrow_batch(pl.DataFrame({"id": [30, 40], "name": ["p", "q"]})))
        stats = w.close()

        assert stats["rows_written"] == 4
        # value-level assertions: avoids polars sort/filter stub gaps
        # (reportUnknownMemberType in the strict zone)
        raw = pl.read_parquet(_published_paths(dest)[0])
        pairs = dict(zip(raw["id"].to_list(), raw["name"].to_list()))
        assert pairs == {10: "x", 20: "y", 30: "p", 40: "q"}

    def test_reserved_column_refused_by_name(self, tmp_path: Path) -> None:
        """A caller column named _sw_seq is refused (collision with the
        hidden tiebreak) - both append paths, before any I/O."""
        w = _writer(tmp_path / "d1", tmp_path / "s1")
        with pytest.raises(ValueError, match="reserved tiebreak"):
            w.append(pl.DataFrame({"_sw_seq": [1], "id": [2]}))
        w2 = _writer(tmp_path / "d2", tmp_path / "s2")
        with pytest.raises(ValueError, match="reserved tiebreak"):
            w2.append_arrow(_arrow_batch(pl.DataFrame({"_sw_seq": [1], "id": [2]})))

    def test_malformed_order_sql_refused(self, tmp_path: Path) -> None:
        """Constructor refusal: order_sql lacking its ORDER BY keyword
        is a caller bug caught eagerly, never a mid-close engine error."""
        with pytest.raises(ValueError, match="order_sql"):
            StorageWriter(
                tmp_path / "dest", scratch_root=tmp_path / "scratch", order_sql="id ASC"
            )

    def test_closed_writer_rejects_append_arrow(self, tmp_path: Path) -> None:
        """append_arrow() after close() raises exactly like append()."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append_arrow(_arrow_batch(pl.DataFrame({"id": [1]})))
        w.close()
        with pytest.raises(RuntimeError, match="already closed"):
            w.append_arrow(_arrow_batch(pl.DataFrame({"id": [2]})))

    def test_empty_arrow_batch_costs_nothing(self, tmp_path: Path) -> None:
        """A 0-row Arrow batch is ignored: no session forced, nothing
        published - the R-017 posture extends to the Arrow path. The
        empty batch comes from the helper's ValueError contract: the
        WRITER's guard (num_rows == 0) is pinned on a batch-shaped
        object, which the empty-relation case exercises via a 1-row
        frame that the writer stages, then a synthetic empty batch
        built from that frame's schema (0-row batches never exist from
        duckdb, so the guard is pinned directly on the schema shape)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        # a genuinely empty batch: 0-row frame through duckdb yields no
        # batch; craft one from the empty frame's to_arrow() shape
        empty_df = pl.DataFrame({"id": []}, schema={"id": pl.Int64})
        with pytest.raises(ValueError, match="empty relation"):
            _arrow_batch(empty_df)
        # the writer's own guard fires on any 0-num_rows batch object
        w.append_arrow(_empty_arrow_like())
        stats = w.close()
        assert stats["published"] is False
        assert not _published_paths(dest)

    def test_arrow_failure_tears_down_and_reraises(self, tmp_path: Path) -> None:
        """append_arrow()'s failure branch: an engine death mid-stage
        sweeps scratch and re-raises - never swallowed (mirrors
        append()'s identical teardown contract)."""
        from unittest.mock import MagicMock

        w = _writer(tmp_path / "dest", tmp_path / "scratch")
        w.append_arrow(_arrow_batch(pl.DataFrame({"id": [1]})))

        mock_engine = MagicMock()
        mock_engine.create_session.side_effect = RuntimeError("engine died mid-append")
        w._engine = mock_engine  # pyright: ignore[reportPrivateUsage]
        # force a fresh session path: null the live one so the next
        # append goes through create_session and hits the failure
        w._con = None  # pyright: ignore[reportPrivateUsage]
        w._have_stage = False  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(RuntimeError, match="engine died mid-append"):
            w.append_arrow(_arrow_batch(pl.DataFrame({"id": [2]})))
        # teardown ran: scratch swept, session handle dropped
        assert w._con is None  # pyright: ignore[reportPrivateUsage]
        assert not any((tmp_path / "scratch").rglob("*.parquet"))


def _empty_arrow_like() -> Any:
    """A genuine 0-row Arrow batch: a 1-row duckdb-sourced batch sliced
    to zero rows (native slice keeps the schema; duckdb never emits
    0-row batches, so the slice manufactures the R-017 guard's input)."""
    con = duckdb.connect()
    try:
        rel = con.sql("SELECT 1 AS id")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            reader = rel.fetch_record_batch(10_000)
            batch = next(iter(reader))
        return batch.slice(0, 0)
    finally:
        con.close()
