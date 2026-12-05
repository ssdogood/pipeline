"""ParquetReader convenience-mode proofs (T-003 B-004).

Pinning, per trace:
- R-003 (reader surface): location (+ optional key) -> Polars frame.
- R-009 (reassembling): multi-part datasets concatenate in PART-NUMBER
  order; a folder of parts reads as one frame, complete and exact.
- DD-006 (convenience mode): the everyday single-dataset read.
- NFR-002 (both-direction refusals): encrypted dataset + no key =
  KeyRequired; plain dataset + key = SpecInvalid. Never a silent
  fallback, never a cryptic engine error.
- R-013: location-not-found and empty folders refuse by name.

All offline: tmp_path worlds; datasets produced by the REAL
StorageWriter (writer and reader prove each other).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dpl.storage import EncryptionKey, ParquetReader, StorageWriter

_KEY_LABEL = "stg.readlab"
_KEY_MATERIAL = "K" * 32


def _frame(rows: int = 5, offset: int = 0) -> pl.DataFrame:
    """Deterministic small frame: ids offset..offset+rows-1."""
    return pl.DataFrame(
        {
            "id": [offset + i for i in range(rows)],
            "name": [f"name-{offset + i}" for i in range(rows)],
        }
    )


def _publish(
    dest: Path,
    scratch: Path,
    *,
    key: EncryptionKey | None = None,
    batches: list[pl.DataFrame] | None = None,
    **kwargs: Any,
) -> None:
    """Publish through the REAL StorageWriter so reader tests exercise
    genuine on-disk artifacts (writer and reader prove each other)."""
    w = StorageWriter(dest, key=key, scratch_root=scratch, **kwargs)
    for df in batches if batches is not None else [_frame(5)]:
        w.append(df)
    w.close()


class TestFullFrame:
    """R-003 core: a declared location reads back as the EXACT frame
    written - single file, folder of parts, and streamed batches."""

    def test_single_file_location_returns_exact_frame(self, tmp_path: Path) -> None:
        """A FILE location returns exactly what that file holds."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)
        part = next(iter(dest.glob("data-*.parquet")))

        back = ParquetReader(location=part).read()
        assert back.equals(_frame(5))

    def test_folder_location_returns_exact_frame(self, tmp_path: Path) -> None:
        """A FOLDER location returns the whole dataset as one frame."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        back = ParquetReader(location=dest).read()
        assert back.equals(_frame(5))

    def test_multi_batch_single_part_concatenates(self, tmp_path: Path) -> None:
        """Streamed batches concatenate in arrival order (R-009 kin)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(
            dest,
            scratch,
            batches=[_frame(3, offset=0), _frame(3, offset=10)],
        )
        back = ParquetReader(location=dest).read()
        assert back["id"].to_list() == [0, 1, 2, 10, 11, 12]


class TestPartReassemblyOrdered:
    """R-009: multi-part datasets reassemble in part-number order —
    including split datasets and tolerant handling of foreign files
    sitting in the same folder."""

    def test_parts_reassemble_in_part_number_order(self, tmp_path: Path) -> None:
        """R-009: a split dataset reads back as one frame with rows in
        publish order (-0001 contents first). High-entropy payloads
        force a genuine multi-part write at a 1 MB threshold."""
        import secrets

        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        rows = 30_000
        frame = pl.DataFrame(
            {
                "seq": list(range(rows)),
                "blob": [secrets.token_hex(64) for _ in range(rows)],
            }
        )
        _publish(dest, scratch, batches=[frame], max_part_mb=1)
        parts = sorted(dest.glob("data-*.parquet"))
        assert len(parts) >= 2, "expected a real split for the reassembly test"

        back = ParquetReader(location=dest).read()
        assert back.height == rows
        assert back["seq"].to_list() == list(range(rows)), (
            "part order was not preserved in reassembly"
        )

    def test_foreign_names_fall_back_to_name_order(self, tmp_path: Path) -> None:
        """Folder mode tolerates non-NNNN filenames (sorted by name,
        after all numbered parts) - the reader never crashes on a
        foreign neighbor, though callers own their layouts."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(
            dest,
            scratch,
            batches=[
                pl.DataFrame({"seq": [1, 2], "blob": ["a", "b"]}),
            ],
        )
        # a foreign parquet file with the SAME schema sorts LAST
        foreign = dest / "zzz-extra.parquet"
        pl.DataFrame({"seq": [-1], "blob": ["foreign"]}).write_parquet(foreign)

        back = ParquetReader(location=dest).read()
        # numbered part first, foreign file after (its seq lands last)
        assert back["seq"].to_list()[-1] == -1
        assert back.height == 3


class TestEncryptedRoundTrip:
    """R-007/NFR-002: encrypted reads round-trip with the declared
    key; both mismatch directions refuse BY NAME; material never
    appears in any refusal message."""

    def test_encrypted_read_with_key_round_trips(self, tmp_path: Path) -> None:
        """Encrypted dataset + its key reads back to the exact frame."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        _publish(dest, scratch, key=key)

        back = ParquetReader(location=dest, key=key).read()
        assert back.equals(_frame(5))

    def test_encrypted_dataset_without_key_refuses_by_name(
        self, tmp_path: Path
    ) -> None:
        """Encrypted data + NO key = KeyRequired (never a plaintext
        fallback, never a cryptic engine error)."""
        from dpl.storage.errors import KeyRequired

        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        _publish(dest, scratch, key=key)

        with pytest.raises(KeyRequired, match="ENCRYPTED"):
            ParquetReader(location=dest).read()

    def test_plain_dataset_with_key_refuses_by_name(self, tmp_path: Path) -> None:
        """Plain data + a declared key = SpecInvalid: the key was
        declared for data that is not encrypted."""
        from dpl.storage.errors import SpecInvalid

        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)

        with pytest.raises(SpecInvalid, match="PLAIN"):
            ParquetReader(location=dest, key=key).read()

    def test_key_material_never_in_refusal_messages(self, tmp_path: Path) -> None:
        """NFR-002 (security-critical): the KeyRequired refusal advises
        but never echoes the material."""
        from dpl.storage.errors import KeyRequired

        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        _publish(dest, scratch, key=key)

        with pytest.raises(KeyRequired) as ei:
            ParquetReader(location=dest).read()
        assert _KEY_MATERIAL not in str(ei.value)
        assert _KEY_MATERIAL not in repr(ei.value)


class TestLocationNotFound:
    """R-013: missing locations and empty folders refuse by name
    BEFORE any session exists — the reader never wastes a session
    on a doomed read."""

    def test_missing_location_refuses_by_name(self, tmp_path: Path) -> None:
        """A nonexistent path = LocationUnwritable naming the miss."""
        from dpl.storage.errors import LocationUnwritable

        nowhere = tmp_path / "does-not-exist"
        with pytest.raises(LocationUnwritable, match="no parquet found"):
            ParquetReader(location=nowhere).read()

    def test_empty_folder_refuses_by_name(self, tmp_path: Path) -> None:
        """A folder with no {prefix}-*.parquet parts refuses by name."""
        from dpl.storage.errors import LocationUnwritable

        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(LocationUnwritable, match="contains no"):
            ParquetReader(location=empty).read()

    def test_refusal_fires_before_any_session(self, tmp_path: Path) -> None:
        """Constructing against a missing path must not allocate a
        session: the refusal happens up front (constructor resolves
        the file list; read() refuses)."""
        from dpl.storage.errors import LocationUnwritable

        reader = ParquetReader(location=tmp_path / "nowhere")
        assert reader._files == []  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(LocationUnwritable):
            reader.read()


class TestParallelReaders:
    """DD-004 on the read side: readers are cheap, isolated, and
    repeatable - safe to run concurrently and against the same
    location back-to-back."""

    def test_parallel_reads_are_isolated(self, tmp_path: Path) -> None:
        """DD-004 on the read side: concurrent readers on private
        sessions each get exactly their own dataset."""
        import concurrent.futures

        scratch = tmp_path / "scratch"
        n = 3

        for i in range(n):
            _publish(
                tmp_path / f"dest{i}",
                scratch,
                batches=[_frame(10, offset=i * 100)],
            )

        def run(i: int) -> tuple[int, list[int]]:
            """Read one reader's dataset; return (index, its ids)."""
            return (
                i,
                ParquetReader(location=tmp_path / f"dest{i}").read()["id"].to_list(),
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
            results = dict(ex.map(run, range(n)))

        for i in range(n):
            assert results[i] == [i * 100 + j for j in range(10)]

    def test_repeated_reads_of_same_location(self, tmp_path: Path) -> None:
        """One reader instance, several reads: every read opens a fresh
        session and returns the same frame; scratch swept each time."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        reader = ParquetReader(location=dest)
        first = reader.read()
        second = reader.read()
        assert first.equals(second)
        assert first.equals(_frame(5))
