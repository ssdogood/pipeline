"""ParquetWriter verification contract through the migrated path (B-006).

Supersedes the internals-sabotaging tests that lived in
tests/unit/secrets/test_stg_verification.py: those poked
write_parquet's own _write_parts/_copy/_verify_parts, which B-006
deleted when part-writing/publish/verification moved to
dpl.storage.StorageWriter. This file carries the SAME assertions -
word for word where possible - against the NEW seam:

- published files are always REAL encrypted ciphertext
- staging holds verified files or nothing: corruption -> parts
  purged, StgVerificationError raised, retry classification intact
- row-count mismatch (a file that reads back fine but lies about its
  count) is still a verification failure
- compression-level fallback reissues the COPY with the FULL option
  set: encryption survives both branches
- the purge leaves pre-existing foreign files alone (loud, not blind)
- leave-nothing (owner ruling 2026-12-05): failed / zero-row / purged
  writes create NO new empty landing dirs - folders are truth to
  tree-walkers, so no folder may lie about a table having run

Sabotage mechanics point at dpl.storage.writer internals (the same
technique tests/unit/storage/test_writer_core.py uses) - the
monkeypatch is on the StorageWriter class method, reached through the
imported module, so the adapter's sw.close() path hits it.

Real DuckDB encryption round-trips against a scratch key bin - no
mocking of the crypto path. Non-strict file per the boundary rule
(write_parquet is not in the strict list); this file joins the strict
list when write_parquet does.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest
from cryptography.fernet import Fernet

from dpl.secrets import stg_keys
from dpl.stg.lib import write_parquet as wp
from dpl.stg.lib.write_parquet import StgVerificationError, write_table

LD = date(2026, 11, 26)
SOURCE = "ora_test"
TABLE = "cust_det"


def _settings(tmp_path: Path) -> dict[str, Any]:
    """Settings dict pointing landing/scratch inside the test's tmp_path."""
    return {
        "paths": {
            "scratch_root": str(tmp_path / "scratch"),
            "landing_root": str(tmp_path / "landing"),
        },
        "writer": {"compression": "zstd", "max_file_mb": 512},
    }


def _bind_bin(tmp_path: Path) -> None:
    """Scratch env tree + master key + init + provision SOURCE/LD."""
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
    stg_keys.provision([SOURCE], LD)


def _frame(n: int = 5) -> pl.DataFrame:
    """Deterministic small frame: acct_no strings + balances."""
    return pl.DataFrame(
        {
            "acct_no": [f"ACC{i:05d}" for i in range(n)],
            "balance": [1000.0 + i for i in range(n)],
        }
    )


def _batches(df: pl.DataFrame) -> list[pl.DataFrame]:
    """Single-batch list over a frame."""
    return [df]


def _dest(settings: dict[str, Any]) -> Path:
    """The table's landing dir for the suite's fixed load date/source."""
    return Path(settings["paths"]["landing_root"]) / "2026-11-26" / SOURCE / TABLE


def _landing_tree(settings: dict[str, Any]) -> set[str]:
    """Relative dir names currently under landing (the truth-walk view)."""
    root = Path(settings["paths"]["landing_root"])
    if not root.exists():
        return set()
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir()}


# ------------------------------------------------------- sabotage seam helpers
def _corrupt_first_written_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sabotage StorageWriter's part-COPY: after the real COPY writes a
    part to scratch, flip a byte in the footer region. The verify step
    then fails on genuinely corrupt ciphertext (real failure shape)."""
    import dpl.storage.writer as sw_mod

    real = sw_mod.StorageWriter._copy_to_parquet  # pyright: ignore[reportPrivateUsage] - sabotage seam, sanctioned pattern (test_writer_scale.py)

    def sabotaged(self: Any, con: Any, sql: str, path: Path) -> None:
        """Real COPY, then flip a tail byte of the produced part."""
        real(self, con, sql, path)
        blob = bytearray(path.read_bytes())
        blob[-3] ^= 0xFF  # corrupt the tail (footer) region
        path.write_bytes(bytes(blob))

    monkeypatch.setattr(sw_mod.StorageWriter, "_copy_to_parquet", sabotaged)


# ---------------------------------------------------------------- purge proofs
class TestCorruptionPurge:
    """R-13 through the migrated path: corrupt part -> parts deleted,
    StgVerificationError raised, staging holds verified files or
    nothing."""

    def test_corrupt_part_purged_and_loud(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Corrupted footer -> purge + loud error; no husk dir left."""
        _bind_bin(tmp_path)
        settings = _settings(tmp_path)
        _corrupt_first_written_part(monkeypatch)

        with pytest.raises(StgVerificationError, match="purged"):
            write_table(
                {"transforms": {}},
                settings,
                source=SOURCE,
                table=TABLE,
                load_date=LD,
                batches=_batches(_frame()),
            )
        assert not list(_dest(settings).glob("*.parquet"))  # purged
        assert not _dest(settings).exists()  # no husk dir

    def test_rowcount_mismatch_purges_and_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A part that reads back FINE but with wrong totals is still a
        verification failure: sabotage the verify's expected-row count
        so counts disagree with genuinely readable, decryptable data."""
        _bind_bin(tmp_path)
        settings = _settings(tmp_path)
        import dpl.storage.writer as sw_mod

        real = sw_mod.StorageWriter._verify_parts  # pyright: ignore[reportPrivateUsage] - sabotage seam, sanctioned pattern (test_writer_scale.py)

        def lying_count(self: Any, landed: list[Path], *, expected_rows: int) -> None:
            """Real verify against a deliberately wrong expected count."""
            real(self, landed, expected_rows=expected_rows + 1)

        monkeypatch.setattr(sw_mod.StorageWriter, "_verify_parts", lying_count)
        with pytest.raises(StgVerificationError, match="purged"):
            write_table(
                {"transforms": {}},
                settings,
                source=SOURCE,
                table=TABLE,
                load_date=LD,
                batches=_batches(_frame()),
            )
        assert not _dest(settings).exists()  # parts + empty dir removed

    def test_purge_leaves_nonempty_dir_logged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A foreign file in the destination survives the purge; only
        the writer's own parts are cleared (loud, not blind deletion)."""
        _bind_bin(tmp_path)
        settings = _settings(tmp_path)
        # pre-plant a foreign file in the destination BEFORE extraction
        dest = _dest(settings)
        dest.mkdir(parents=True)
        foreign = dest / "foreign.txt"
        foreign.write_text("not a parquet", encoding="utf-8")
        _corrupt_first_written_part(monkeypatch)

        with pytest.raises(StgVerificationError, match="purged"):
            write_table(
                {"transforms": {}},
                settings,
                source=SOURCE,
                table=TABLE,
                load_date=LD,
                batches=_batches(_frame()),
            )
        # foreign file survived; dir still exists (not-empty branch)
        assert foreign.exists()
        assert dest.exists()
        # parts purged: only the foreign file remains
        assert list(dest.glob("*.parquet")) == []


# ------------------------------------------------------ fallback + classification
class TestFallbackAndClassification:
    """The compression-level fallback keeps encryption in BOTH branches,
    and verification failures stay session-class (retry doctrine)."""

    def test_compression_level_fallback_stays_encrypted(self) -> None:
        """THE pinned fallback test (unit level): when a DuckDB build
        rejects COMPRESSION_LEVEL, the fallback branch reissues the
        COPY with the FULL option set - ENCRYPTION_CONFIG present in
        BOTH the rejected attempt and the fallback reissue. Never
        plaintext.

        Driven through the ADAPTER's own write path (settings carry a
        level; a rejecting engine session forces the fallback), so the
        pinned contract lives on the migrated seam. Recording fake
        con: no DuckDB internals are wrapped.
        """
        import dpl.storage.writer as sw_mod

        class FakeCon:
            """Records SQL; rejects COMPRESSION_LEVEL like an old build."""

            def __init__(self) -> None:
                self.sqls: list[str] = []

            def execute(self, sql: str) -> None:
                """Record; reject COMPRESSION_LEVEL to force fallback."""
                self.sqls.append(sql)
                if "COMPRESSION_LEVEL" in sql:
                    raise duckdb.Error(
                        "COMPRESSION_LEVEL not accepted by this DuckDB "
                        "(simulated old build)"
                    )

        fake = FakeCon()
        w = sw_mod.StorageWriter(
            Path("/tmp/never-used"),
            name_prefix="x",
            key=__import__("dpl.storage", fromlist=["EncryptionKey"]).EncryptionKey(
                label="stg.someconn", material="K" * 32
            ),
            compression="zstd",
            compression_level=3,
            scratch_root="/tmp",
        )
        w._copy_to_parquet(fake, "SELECT 1", Path("/tmp/any.parquet"))  # pyright: ignore[reportPrivateUsage] - fallback pin drives the private seam directly
        w._release(keep=False)  # pyright: ignore[reportPrivateUsage] - best-effort teardown of the never-published writer

        assert len(fake.sqls) == 2  # rejected attempt, then fallback reissue
        assert "COMPRESSION_LEVEL" in fake.sqls[0]
        assert "ENCRYPTION_CONFIG" in fake.sqls[0]
        assert "COMPRESSION_LEVEL" not in fake.sqls[1]
        assert "ENCRYPTION_CONFIG" in fake.sqls[1]
        assert "footer_key: 'stg.someconn'" in fake.sqls[1]

    def test_verification_failure_is_retry_class(self) -> None:
        """classify_session_error: StgVerificationError AND its storage
        parent both classify 'session' (retryable) - the extractor
        retry contract composes across the migration (DD-005)."""
        assert wp.classify_session_error(StgVerificationError("x")) == "session"
        from dpl.storage import StorageVerificationError

        assert wp.classify_session_error(StorageVerificationError("x")) == "session"
        # non-verification errors keep falling through to the transport
        # classifier unchanged (composition, not fork): a data-shape
        # error classifies 'data', never 'session'
        assert wp.classify_session_error(ValueError("x")) == "data"


# -------------------------------------------------------------- leave-nothing
class TestLeaveNothing:
    """Owner ruling 2026-12-05: landing folders must not lie. A table
    that never published (zero rows, failure, purge) leaves NO new
    folder behind - anything walking the tree reads folder existence
    as 'this table ran', and an empty dir would lie."""

    def test_zero_rows_leave_no_new_landing_dirs(self, tmp_path: Path) -> None:
        """Zero-row write: landing root absent/empty afterwards."""
        _bind_bin(tmp_path)
        settings = _settings(tmp_path)
        stats = write_table(
            {"transforms": {}},
            settings,
            source=SOURCE,
            table=TABLE,
            load_date=LD,
            batches=[],
        )
        assert stats["published"] is False
        assert _landing_tree(settings) == set()

    def test_failed_write_leaves_no_new_landing_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Corruption purge on a FIRST-EVER write: no landing tree at
        all afterwards (not even an empty source/date/table chain)."""
        _bind_bin(tmp_path)
        settings = _settings(tmp_path)
        _corrupt_first_written_part(monkeypatch)

        with pytest.raises(StgVerificationError, match="purged"):
            write_table(
                {"transforms": {}},
                settings,
                source=SOURCE,
                table=TABLE,
                load_date=LD,
                batches=_batches(_frame()),
            )
        assert _landing_tree(settings) == set()

    def test_preexisting_folders_survive_leave_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A sibling table's landing dir from an earlier run is NOT
        removed when this table's write fails (rmdir-if-empty +
        existed-before bookkeeping protects foreign trees)."""
        _bind_bin(tmp_path)
        settings = _settings(tmp_path)
        # a successful sibling table writes first
        write_table(
            {"transforms": {}},
            settings,
            source=SOURCE,
            table="sibling",
            load_date=LD,
            batches=_batches(_frame(3)),
        )
        before = _landing_tree(settings)
        assert before  # sibling landed

        # now a failing write for another table
        _corrupt_first_written_part(monkeypatch)
        with pytest.raises(StgVerificationError, match="purged"):
            write_table(
                {"transforms": {}},
                settings,
                source=SOURCE,
                table=TABLE,
                load_date=LD,
                batches=_batches(_frame()),
            )
        after = _landing_tree(settings)
        assert before <= after, f"sibling dirs vanished: {before} -> {after}"
