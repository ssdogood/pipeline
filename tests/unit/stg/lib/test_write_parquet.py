"""Unit tests for dpl.stg.lib.write_parquet (ported from embedded smoke tests).

Provenance: these were the test_* functions that lived at the bottom of
src/dpl/stg/lib/write_parquet.py, run manually via
`python -m dpl.stg.lib.write_parquet`. Moved here so test code never ships in
the production wheel. Assertions are unchanged; the harness changed:
pytest's tmp_path fixture (fresh per test) replaces the hand-rolled
TemporaryDirectory, and print("[PASS] ...") lines were dropped.

Coverage summary (T-011 B-007 — the owner override removed dedup/sort/
cleanse from stg; the tests that pinned those behaviours went with them):
  - AS-IS passthrough: the published parquet IS the source result set
    (case, whitespace, duplicates, order all preserved; encryption applied)
  - failure modes: midstream generator death, zero rows
  - multi-part splits and stale-part clearing on rerun

Run with:  pytest tests/unit/test_write_parquet.py -v
"""

from __future__ import annotations

import random
import string
from datetime import date
from pathlib import Path

import duckdb
import polars as pl
import pytest
from cryptography.fernet import Fernet

from dpl.secrets import stg_keys
from dpl.stg.lib.write_parquet import write_table


# ------------------------------------------------------------------ PT-048
@pytest.fixture(autouse=True)
def _stg_key_for_oracle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse PT-048 fixture: every legacy writer test gets a scratch
    key bin with a provisioned key for its source name(s). Always-on
    encryption (R-12) means no write can happen without one."""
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
    # NOTE: extend this list if the source= grep shows names beyond oracle
    stg_keys.provision(["oracle"], date(2026, 10, 17))


# ------------------------------------------------------------------ helpers
def _writer_settings(root: Path) -> dict:
    """Settings dict pointing landing/scratch inside the test's tmp_path."""
    return {
        "paths": {
            "landing_root": str(root / "landing"),
            "scratch_root": str(root / "scratch"),
        },
        "duckdb": {"threads": 2},
        "writer": {
            "compression": "zstd",
            "compression_level": 3,
            "max_file_mb": 512,
            "keep_scratch_on_success": False,
        },
    }


def _read_back(path_pattern: str) -> pl.DataFrame:
    """PT-048: files are encrypted; read back via DuckDB with the
    provisioned day key (Polars' reader cannot decrypt them).
    fetchall() - tuples all the way down, no Arrow API variance."""
    con = duckdb.connect()
    try:
        key_name = stg_keys.key_name("oracle")
        material = stg_keys.get("oracle", date(2026, 10, 17))
        con.execute(f"PRAGMA add_parquet_key('{key_name}', '{material}')")
        cursor = con.execute(
            f"SELECT * FROM read_parquet('{path_pattern}', "
            f"encryption_config={{footer_key: '{key_name}'}})"
        )
        cols = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
        return pl.DataFrame(rows, schema=cols, orient="row")
    finally:
        con.close()


def _glob_table(table: str, settings: dict, load_date: date) -> Path:
    return (
        Path(settings["paths"]["landing_root"])
        / load_date.isoformat()
        / "oracle"
        / table
    )


# ------------------------------------------------------------------ as-is (T-011 B-007)
def test_asis_passthrough(tmp_path):
    """The owner's four-point contract, pinned: the published parquet IS
    the source result set — case, whitespace, duplicates and row order all
    preserved; nothing is cleansed, deduped, sorted or transformed.

    Unicode (Greek/Cyrillic/Japanese) rides along untouched; the internal
    sequencing column never reaches the published parquet.
    """
    cfg = {"transforms": {"uppercase": True}}  # INERT: stg no longer reads it
    settings = _writer_settings(tmp_path)
    load_date = date(2026, 10, 17)

    batches = [
        pl.DataFrame(
            {
                "code": [" ab ", "AB"],
                "desc_el": ["α β γ", "δ  ε  ζ"],  # Greek, untouched now
                "desc_ru": ["привет", "мир\tмир"],  # Cyrillic (tab inside)
                "amount": [1, 2],
            }
        ),
        pl.DataFrame(
            {
                "code": ["   aB   "],  # duplicate of 'ab' modulo case — KEPT as-is
                "desc_el": ["θ"],
                "desc_ru": ["тест"],
                "amount": [3],
            }
        ),
    ]

    stats = write_table(cfg, settings, "oracle", "SMOKE1", load_date, iter(batches))

    assert stats["published"], f"publish failed: {stats}"
    assert stats["rows_read"] == 3, stats
    assert stats["rows_written"] == 3, stats  # AS-IS: duplicates are data
    assert "dedup" not in stats and "dedup_mode" not in stats, stats

    out = _glob_table("smoke1", settings, load_date)
    parts = sorted(out.glob("smoke1-*.parquet"))
    assert [p.name for p in parts] == ["smoke1-0001.parquet"], parts

    df = _read_back(str(parts[0]))

    # every value lands exactly as sent - no upper(), no collapse, no dedup
    assert df["code"].to_list() == [" ab ", "AB", "   aB   "], df["code"].to_list()
    assert df["desc_el"].to_list() == ["α β γ", "δ  ε  ζ", "θ"], df["desc_el"].to_list()
    assert df["desc_ru"].to_list() == ["привет", "мир\tмир", "тест"], df[
        "desc_ru"
    ].to_list()
    assert df["amount"].to_list() == [1, 2, 3], df["amount"].to_list()

    # no internal sequencing column ever reaches the published parquet
    assert "_stage_seq" not in df.columns, df.columns


# ------------------------------------------------------------------ splits
def test_forced_split(tmp_path):
    """Force splitting at 1 MB; verify naming pattern and full row recovery."""
    cfg = {"transforms": {}}
    settings = _writer_settings(tmp_path)
    settings["writer"]["max_file_mb"] = 1  # force split
    load_date = date(2026, 10, 17)

    rnd = random.Random(42)
    rows = 40_000
    blob = ["".join(rnd.choices(string.ascii_letters, k=200)) for _ in range(rows)]
    batches = [pl.DataFrame({"seq": list(range(rows)), "blob": blob})]

    stats = write_table(cfg, settings, "oracle", "split", load_date, iter(batches))

    assert stats["published"] and stats["parts"] >= 2, f"expected split: {stats}"
    out = _glob_table("split", settings, load_date)
    names = sorted(p.name for p in out.glob("split-*.parquet"))
    assert names[0] == "split-0001.parquet", names

    df = _read_back(str(out / "*.parquet"))
    assert len(df) == rows, f"lost rows: {len(df)} vs {rows}"
    assert "_stage_seq" not in df.columns, df.columns


# ------------------------------------------------------------------ lifecycle
def test_zero_rows(tmp_path):
    """Empty input -> publish nothing, no folder."""
    cfg = {"transforms": {}}
    settings = _writer_settings(tmp_path)
    load_date = date(2026, 10, 17)

    stats = write_table(cfg, settings, "oracle", "empty_tbl", load_date, iter([]))

    assert not stats["published"] and stats["rows_read"] == 0
    assert not _glob_table("empty_tbl", settings, load_date).exists()


def test_midstream_failure(tmp_path):
    """Generator raises mid-stream: nothing published, scratch cleaned.

    Exercises __exit__: the facade's `with` propagates the generator's
    error, the abandoned writer tears down the storage writer and its
    scratch (T-011 B-007: stg holds no session of its own anymore).
    """
    cfg = {"transforms": {}}
    settings = _writer_settings(tmp_path)
    load_date = date(2026, 10, 17)

    def failing_batches():
        yield pl.DataFrame({"a": [1, 2]})
        raise RuntimeError("simulated connection drop")

    try:
        write_table(cfg, settings, "oracle", "fail_mid", load_date, failing_batches())
    except RuntimeError:
        pass

    assert not _glob_table("fail_mid", settings, load_date).exists()
    assert list((Path(settings["paths"]["scratch_root"])).glob("tmp_*")) == []


def test_rerun_clears_stale_parts(tmp_path):
    """Stale parts from a prior larger --force run are cleared on rerun."""
    cfg = {"transforms": {}}
    settings = _writer_settings(tmp_path)
    load_date = date(2026, 10, 17)
    batches = [pl.DataFrame({"a": list(range(10))})]

    stats = write_table(cfg, settings, "oracle", "rerun", load_date, iter(batches))
    out = Path(stats["output_dir"])

    # plant stale part
    (out / "rerun-9999.parquet").write_bytes(b"stale")

    stats2 = write_table(cfg, settings, "oracle", "rerun", load_date, iter(batches))
    names = sorted(p.name for p in out.glob("*.parquet"))
    assert "rerun-9999.parquet" not in names, names
    assert stats2["published"] and stats2["rows_written"] == 10, stats2
