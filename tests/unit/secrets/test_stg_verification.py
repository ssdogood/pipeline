# tests/unit/test_stg_verification.py
"""PT-048 encrypted writes + mandatory verification - public surface.

Real DuckDB encryption round-trips against a scratch key bin - no
mocking of the crypto path. The writer is wired (imports write_parquet,
a non-strict legacy module), so per the strict-zone boundary rule this
test file is NOT added to the pyright strict list yet; it joins when
write_parquet.py does.

B-006 note (2026-12-05): the write_parquet internals this file used to
sabotage for purge/fallback coverage (_write_parts, _copy, _verify_parts)
moved to dpl.storage with the migration. The internals-dependent tests
were SUPERSEDED by tests/unit/stg/lib/test_write_parquet_verification.py,
whose sabotage mechanics point at the storage seam; the public-surface
tests below remain here, unchanged, and stay green through the
migration (they call write_table / the published contract only).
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


# ------------------------------------------------------------------- happy path
def test_encrypted_write_publishes_verified(tmp_path: Path) -> None:
    """Published stats tell the truth: verified, landed, counted."""
    _bind_bin(tmp_path)
    settings = _settings(tmp_path)
    stats = wp.write_table(
        {"transforms": {}},
        settings,
        source=SOURCE,
        table=TABLE,
        load_date=LD,
        batches=_batches(_frame()),
    )
    assert stats["verification_passed"] is True
    assert stats["published"] is True
    assert stats["output_dir"] == str(_dest(settings))
    assert stats["rows_written"] == 5


def test_unkeyed_read_is_refused(tmp_path: Path) -> None:
    """The published files must be REAL ciphertext - a bare session
    cannot read them (the PT-048 threat model, proven on disk)."""
    _bind_bin(tmp_path)
    settings = _settings(tmp_path)
    wp.write_table(
        {"transforms": {}},
        settings,
        source=SOURCE,
        table=TABLE,
        load_date=LD,
        batches=_batches(_frame()),
    )
    part = next(_dest(settings).glob("*.parquet"))
    con = duckdb.connect()
    with pytest.raises(duckdb.Error):
        con.execute(f"SELECT count(*) FROM read_parquet('{part.as_posix()}')")


def test_keyed_read_roundtrips(tmp_path: Path) -> None:
    """With the day key registered, a standard DuckDB read recovers the
    exact published rows."""
    _bind_bin(tmp_path)
    settings = _settings(tmp_path)
    wp.write_table(
        {"transforms": {}},
        settings,
        source=SOURCE,
        table=TABLE,
        load_date=LD,
        batches=_batches(_frame()),
    )
    part = next(_dest(settings).glob("*.parquet"))
    con = duckdb.connect()
    con.execute(
        f"PRAGMA add_parquet_key('{stg_keys.key_name(SOURCE)}', "
        f"'{stg_keys.get(SOURCE, LD)}')"
    )
    row = con.execute(
        f"SELECT count(*), min(acct_no) FROM read_parquet("
        f"'{part.as_posix()}', "
        f"encryption_config={{footer_key: '{stg_keys.key_name(SOURCE)}'}})"
    ).fetchone()
    assert row == (5, "ACC00000")


def test_zero_row_table_leaves_no_stamp_and_no_files(tmp_path: Path) -> None:
    """Absence semantics: verification_passed absent when nothing
    published (R-13 ruling); no key fetched, nothing on disk."""
    _bind_bin(tmp_path)
    settings = _settings(tmp_path)
    stats = wp.write_table(
        {"transforms": {}},
        settings,
        source=SOURCE,
        table=TABLE,
        load_date=LD,
        batches=[],
    )
    assert stats["published"] is False
    assert "verification_passed" not in stats
    assert not _dest(settings).exists()


# --------------------------------------------------------------- failure paths
def test_missing_key_is_loud_never_plaintext(tmp_path: Path) -> None:
    """R-12: no provisioned key -> loud refusal, zero files written."""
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
    # deliberately NO provision
    settings = _settings(tmp_path)
    with pytest.raises(stg_keys.StgKeyNotFoundError, match="provision"):
        wp.write_table(
            {"transforms": {}},
            settings,
            source=SOURCE,
            table=TABLE,
            load_date=LD,
            batches=_batches(_frame()),
        )
    assert not _dest(settings).exists()  # nothing plaintext landed
