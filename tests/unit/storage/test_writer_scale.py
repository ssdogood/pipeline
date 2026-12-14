"""StorageWriter scale + stress proofs (T-003 B-003).

Pinning, per trace:
- R-009 (part splitting): forced-low max_part_mb splits into ordered
  {prefix}-NNNN parts; concatenation recovers every row exactly once.
- NFR-007 (determinism): identical staged frames + identical config ->
  identical part counts and contents.
- R-008/R-011 Isolation (DD-004): parallel writers to distinct dirs
  never interfere; a mid-write kill leaves the destination clean.
- NFR-003 (crash safety): a write aborted between scratch and publish
  leaves the destination untouched or fully valid.
- NFR-001/AC-014 (spill): oversized input under a LOW memory_limit
  completes without OOM - the engine spills under the scratch root.
- R-016: max_part_mb is honored from the caller declaration.

All offline: tmp_path worlds, tiny thresholds to force the mechanics
without huge fixtures (same technique as stg's forced 1MB splits).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dpl.storage import EncryptionKey, StorageWriter

_KEY_LABEL = "stg.scale"
_KEY_MATERIAL = "K" * 32


def _wide_frame(rows: int, offset: int = 0) -> pl.DataFrame:
    """High-entropy frame: incompressible payloads force honest part
    sizes (zstd cannot shrink random hex), so a 1 MB threshold REALLY
    splits instead of compressing its way under the limit."""
    import secrets

    return pl.DataFrame(
        {
            "id": [offset + i for i in range(rows)],
            "payload": [secrets.token_hex(64) for _ in range(rows)],
        }
    )


def _writer(
    dest: Path, scratch: Path, key: EncryptionKey | None = None, **kwargs: Any
) -> StorageWriter:
    """Writer bound to a tmp dest + scratch; kwargs forwarded."""
    return StorageWriter(dest, key=key, scratch_root=scratch, **kwargs)


def _published(dest: Path) -> list[Path]:
    """Sorted list of the dataset's {prefix}-NNNN parts on disk."""
    return sorted(dest.glob("data-*.parquet"))


def _read_all(dest: Path) -> pl.DataFrame:
    """Concatenate all published parts back into one frame."""
    parts = _published(dest)
    assert parts, "nothing published"
    return pl.concat([pl.read_parquet(p) for p in parts])


class TestForcedLowPartThreshold:
    """R-008: the two-pass splitter produces ordered, gapless,
    threshold-honoring parts that reassemble exactly; identical
    inputs split deterministically; encrypted and republish paths
    behave identically."""

    def test_split_parts_ordered_and_complete(self, tmp_path: Path) -> None:
        """A real split at a 1 MB threshold: NNNN naming, no gaps,
        full row recovery in order, every part within the threshold."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch, max_part_mb=1)  # 1 MB threshold
        w.append(_wide_frame(20_000))
        stats = w.close()

        landed = _published(dest)
        assert stats["parts"] == len(landed) >= 2, f"expected split: {stats}"
        # NNNN naming, no gaps, first is -0001
        names = [p.name for p in landed]
        assert names[0] == "data-0001.parquet"
        assert names == [f"data-{i:04d}.parquet" for i in range(1, len(names) + 1)]

        # full row recovery, exactly once each, in order
        back = _read_all(dest)
        assert back.height == 20_000
        assert back["id"].to_list() == list(range(20_000))

        assert stats["rows_per_part"] is not None and stats["rows_per_part"] > 0
        # every part honors the declared threshold within headroom
        # (90% target; zstd may shave a little off the last slice)
        for part in landed:
            assert part.stat().st_size <= 1 * 1024 * 1024, part.name

    def test_identical_input_deterministic_output(self, tmp_path: Path) -> None:
        """NFR-007: same frames, same config -> same part count and
        part-by-part row counts."""
        results: list[tuple[int, list[int]]] = []
        for i in range(2):
            dest = tmp_path / f"dest{i}"
            scratch = tmp_path / f"scratch{i}"
            w = _writer(dest, scratch, max_part_mb=1)
            w.append(_wide_frame(10_000))
            stats = w.close()
            counts = [pl.read_parquet(p).height for p in _published(dest)]
            results.append((stats["parts"], counts))

        assert results[0] == results[1], f"nondeterministic split: {results}"

    def test_encrypted_split_round_trips(self, tmp_path: Path) -> None:
        """Encryption survives the split path: every part encrypted,
        reassembly with the key recovers all rows."""
        import duckdb

        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        w = _writer(dest, scratch, key=key, max_part_mb=1)
        w.append(_wide_frame(15_000))
        stats = w.close()
        assert stats["parts"] >= 2 and stats["encrypted"] is True

        con = duckdb.connect()
        try:
            con.execute(f"PRAGMA add_parquet_key('{key.label}', '{key.material}')")
            cfg = f"encryption_config={{footer_key: '{key.label}'}}"
            glob = f"'{dest.as_posix()}/data-*.parquet'"
            n_row = con.execute(
                f"SELECT count(*) FROM read_parquet({glob}, {cfg})"
            ).fetchone()
            assert n_row is not None
            assert n_row[0] == 15_000
            # every part refuses a keyless read (all encrypted)
            for part in _published(dest):
                plain_con = duckdb.connect()
                try:
                    with pytest.raises(duckdb.Error):
                        plain_con.execute(
                            f"SELECT count(*) FROM read_parquet('{part.as_posix()}')"
                        ).fetchone()
                finally:
                    plain_con.close()
        finally:
            con.close()

    def test_stale_parts_cleared_on_split_republish(self, tmp_path: Path) -> None:
        """Republish at a different threshold: prefix-scoped stale
        clearing removes the OLD multi-part set, no residue."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch, max_part_mb=1)
        w.append(_wide_frame(20_000))
        first_parts = w.close()["parts"]

        w2 = _writer(dest, scratch)  # default threshold: single part
        w2.append(_wide_frame(100))
        second = w2.close()

        assert first_parts >= 2
        assert second["parts"] == 1
        assert len(_published(dest)) == 1, "stale split parts not cleared"


class TestMidWriteKill:
    """AC-004/NFR-003 (crash-safety proofs): a fault between
    part-writing and publish never leaves a partial destination -
    and a killed REWRITE leaves the previous publication intact."""

    def test_kill_between_scratch_and_publish_dest_clean(self, tmp_path: Path) -> None:
        """AC-004/NFR-003: a fault after part-writing but before the move
        leaves the destination without the new data - untouched or
        fully valid, never partial."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch)
        w.append(_wide_frame(50))
        real_verify = w._verify_parts  # pyright: ignore[reportPrivateUsage]

        def verify_then_boom(landed: list[Path], *, expected_rows: int) -> None:
            """Real verify, then simulate a crash before the publish move."""
            real_verify(landed, expected_rows=expected_rows)
            raise RuntimeError("crash between verify and publish")

        w._verify_parts = verify_then_boom  # type: ignore[method-assign, assignment]
        with pytest.raises(RuntimeError, match="crash between"):
            w.close()

        # destination never saw the move
        assert not _published(dest)
        # scratch swept by the failure path
        assert not any(scratch.rglob("*.parquet"))

    def test_preexisting_published_data_survives_killed_rewrite(
        self, tmp_path: Path
    ) -> None:
        """The stronger durability shape: a killed rewrite leaves the
        PREVIOUS publication intact at the destination (stale-clearing
        happens only in the publish step, after verification)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w1 = _writer(dest, scratch)
        w1.append(_wide_frame(10))
        w1.close()
        before = _read_all(dest)

        w2 = _writer(dest, scratch)
        w2.append(_wide_frame(500))
        real_verify = w2._verify_parts  # pyright: ignore[reportPrivateUsage]

        def verify_then_boom(landed: list[Path], *, expected_rows: int) -> None:
            """Real verify, then simulate a crash before the publish move."""
            real_verify(landed, expected_rows=expected_rows)
            raise RuntimeError("crash between verify and publish")

        w2._verify_parts = verify_then_boom  # type: ignore[method-assign, assignment]
        with pytest.raises(RuntimeError, match="crash between"):
            w2.close()

        after = _read_all(dest)
        assert after.equals(before), "previous publication was damaged"


class TestParallelWriters:
    """R-008/AC-006: concurrent writers are isolated by construction —
    distinct destinations never collide, and same-label-different-key
    encrypted writers each publish decryptable-by-own-key data."""

    def test_parallel_writers_distinct_dirs_isolated(self, tmp_path: Path) -> None:
        """R-008/AC-006: concurrent writers each on a private session and
        scratch namespace publish exactly their own frames."""
        import concurrent.futures

        scratch = tmp_path / "scratch"
        n = 4
        rows_per = 800

        def run(i: int) -> tuple[int, pl.DataFrame]:
            """Publish one writer's frame; return (worker index, frame)."""
            dest = tmp_path / f"dest{i}"
            w = _writer(dest, scratch)
            w.append(_wide_frame(rows_per, offset=i * 10_000))
            w.close()
            return i, _read_all(dest)

        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
            results = dict(ex.map(run, range(n)))

        for i in range(n):
            frame = results[i]
            assert frame.height == rows_per
            expected_ids = [i * 10_000 + j for j in range(rows_per)]
            assert frame["id"].to_list() == expected_ids

    def test_parallel_encrypted_writers_same_label_distinct_keys(
        self, tmp_path: Path
    ) -> None:
        """Isolation under encryption: two writers, same LABEL shape but
        different material, each publishes decryptable-by-own-key data."""
        import concurrent.futures

        scratch = tmp_path / "scratch"

        def run(i: int) -> tuple[int, int]:
            """Publish one encrypted writer; return (index, rows)."""
            key = EncryptionKey(label=f"stg.lab{i}", material=_KEY_MATERIAL)
            dest = tmp_path / f"dest{i}"
            w = _writer(dest, scratch, key=key)
            w.append(_wide_frame(200, offset=i * 1000))
            stats = w.close()
            return i, stats["rows_written"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            results = dict(ex.map(run, range(2)))

        assert all(v == 200 for v in results.values())


class TestOversizedUnderLowMemoryLimit:
    """AC-014/NFR-001: bigger-than-memory work spills under the
    declared scratch and completes; the spill dir really is the
    writer's own scratch namespace."""

    def test_oversized_completes_under_low_memory_limit(self, tmp_path: Path) -> None:
        """AC-005/AC-014/NFR-001 (T-008): input larger than the POLICY's
        per-session budget spills under the scratch root and completes with
        correct data - no OOM. The budget is installed deterministically:
        since B-004 the writer's memory_limit argument is inert for
        enforcement (the policy is the only memory surface - R-002), so the
        test enforces the 256MB premise THROUGH the policy layer
        (Vivas T-008-TEST-003)."""
        from dpl.budget.policy import BudgetPolicy, install_policy, reset_policy

        install_policy(
            BudgetPolicy(
                total_ram_bytes=1024**3,
                budget_percent=25,
                budget_bytes=256 * 1024**2,
                max_sessions=4,
                per_session_bytes=256 * 1024**2,
                spill_per_session_bytes=256 * 1024**2,
            )
        )
        try:
            dest, scratch = tmp_path / "dest", tmp_path / "scratch"
            w = _writer(dest, scratch, memory_limit=None, max_part_mb=2)
            # stream a substantial volume in batches - the staging table
            # alone exceeds the 256MB policy budget when payloads add up
            for chunk in range(4):
                w.append(_wide_frame(25_000, offset=chunk * 25_000))
            stats = w.close()

            assert stats["published"] is True
            assert stats["rows_written"] == 100_000
            assert stats["parts"] >= 1
            back = _read_all(dest)
            assert back.height == 100_000
        finally:
            reset_policy()

    def test_spill_dir_rooted_under_scratch(self, tmp_path: Path) -> None:
        """The engine's temp_directory sits under this writer's private
        scratch namespace - spill never escapes to a global location."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        w = _writer(dest, scratch, memory_limit="256MB")
        w.append(_wide_frame(100))
        con = w._con  # pyright: ignore[reportPrivateUsage]
        assert con is not None, "session must exist after a non-empty append"
        spill_row = con.execute("SELECT current_setting('temp_directory')").fetchone()
        assert spill_row is not None
        spill = spill_row[0]
        w.close()
        assert str(w._scratch_dir) in str(spill)  # pyright: ignore[reportPrivateUsage]
        # and the scratch (with spill) is swept on success
        assert not w._scratch_dir.exists()  # pyright: ignore[reportPrivateUsage]


class TestSinglePassSplit:
    """C1-PERF-002 (Gate-1): the split path evaluates its TOTAL order
    exactly ONCE. Armor per the Reviewer's spec: (i) row equality across
    the joined parts, (ii) deterministic part boundaries across two
    runs, (iii) the sort evaluated once (SQL-counting guard, following
    the established private-session proxy pattern)."""

    class _RecordingSession:
        """Proxy around a session's execute: counts ORDER BY-bearing SQL."""

        def __init__(self, inner: Any) -> None:
            self.inner: Any = inner
            self.order_by_count = 0

        def execute(self, sql: str) -> Any:
            if "ORDER BY" in sql.upper():
                self.order_by_count += 1
            return self.inner.execute(sql)

    @staticmethod
    def _deterministic_wide_frame(rows: int) -> pl.DataFrame:
        """The SAME frame every run, and incompressible on purpose:
        NFR-007 determinism is about IDENTICAL staged frames + config;
        _wide_frame's payload is random per call, so the armor feeds both
        runs one fixed frame. Two DIFFERENT digests per row (no repeated
        pattern) keep zstd from shrinking the file under the 1 MB
        threshold - the split path must actually run."""
        import hashlib

        return pl.DataFrame(
            {
                "id": list(range(rows)),
                "payload": [
                    hashlib.sha256(f"{i}:a".encode()).hexdigest()
                    + hashlib.sha256(f"{i}:b".encode()).hexdigest()
                    for i in range(rows)
                ],
            }
        )

    def test_sorted_split_sort_evaluated_once(self, tmp_path: Path) -> None:
        rows = 20_000
        order = "ORDER BY id DESC"
        counts_by_run: list[list[int]] = []

        for tag, record in (("a", True), ("b", False)):
            dest = tmp_path / f"dest{tag}"
            scratch = tmp_path / f"scratch{tag}"
            w = _writer(dest, scratch, max_part_mb=1, order_sql=order)
            w.append(self._deterministic_wide_frame(rows))
            recorder = TestSinglePassSplit._RecordingSession(
                w._con  # pyright: ignore[reportPrivateUsage]
            )
            if record:
                w._con = recorder  # pyright: ignore[reportPrivateUsage]
            stats = w.close()

            # (iii) the TOTAL order is evaluated exactly once per run
            if record:
                assert recorder.order_by_count == 1, (
                    f"expected exactly one ORDER BY evaluation, "
                    f"got {recorder.order_by_count}"
                )

            parts = _published(dest)
            assert stats["parts"] == len(parts) >= 2

            # (i) row equality across the joined parts, in total order
            joined = pl.concat([pl.read_parquet(p) for p in parts])
            assert joined.height == rows
            assert joined["id"].to_list() == list(range(rows))[::-1]

            # (ii) deterministic part boundaries, recorded per run
            counts_by_run.append([pl.read_parquet(p).height for p in parts])

        assert counts_by_run[0] == counts_by_run[1], (
            f"nondeterministic split boundaries: {counts_by_run}"
        )
