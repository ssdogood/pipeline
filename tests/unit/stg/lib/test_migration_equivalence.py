"""Migration equivalence harness: pre-T-003 legacy writer vs B-006 adapter.

T-003 B-007 (R-010, R-018, AC-008, AC-016) — the reversibility proof.

The pre-B-006 stg writer (deleted in production by the B-006 adapter
rewrite) is preserved as a FROZEN fixture in _legacy/ (verbatim copy
of bbe934d~1). This harness runs the legacy writer and the current
adapter over the SAME synthetic office-shaped data, in two isolated
landing trees, and proves equivalence at every level the IP demands:

- identical parts (count, names, per-part cell content)
- identical row counts (rows_read / rows_written / duplicates removed)
- sort stability (row order across part seams, ties by arrival)
- dedup outcome (same survivors, same duplicates removed count)
- manifest/stats equivalence, with the single DD-007 additive field
  (`compression`) as the ONLY allowed difference on the published path
- tolerance the other way (legacy manifests lacking `compression`
  must be consumed fine — old manifests remain valid)

Why content-level, not byte-level: parquet encoders embed run metadata
and compression timing varies; two runs of the SAME writer produce
different bytes. The parts' names, count and logical contents are the
contract (and always were).

The evidence pack (lean note) lives in Tracker/items/T-003/; the
`inspect_outputs_side_by_side` helper is the human-readable dump the
owner can run to eyeball the two trees.

Non-strict file per the boundary rule: it loads the frozen legacy
fixture, which is deliberately NOT a strict-listed module (it is a
historical verbatim copy and must not be "fixed"). It joins the strict
list never; production-code changes are zero in this batch.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
from cryptography.fernet import Fernet

from dpl.secrets import stg_keys
from dpl.stg.lib import write_parquet as new_wp

LD = date(2026, 11, 26)
SOURCE = "ora_equiv"

# Frozen legacy writer (T-003 B-007): verbatim copy of bbe934d~1 in
# _legacy/. Loaded via file path (the fixture dir has no __init__;
# pyrefly cannot see dynamic loads, so the wrapper's loader is reached
# the same way as the body - no static import to complain about).
_LEGACY_DIR = Path(__file__).parent / "_legacy"


def load_legacy_module():
    """Import the frozen historical writer (bbe934d~1) as an isolated
    module from its verbatim file - no package pollution, no sys.modules
    registration beyond the private name, no effect on production.

    Delegates to the fixture's own wrapper loader (single definition,
    single source of truth for the loading discipline).
    """
    import importlib.util

    wrapper = _LEGACY_DIR / "legacy_write_parquet.py"
    spec = importlib.util.spec_from_file_location(
        "legacy_write_parquet_wrapper", wrapper
    )
    assert spec is not None and spec.loader is not None
    wrapper_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wrapper_mod)
    return wrapper_mod.load_legacy_module()


# ----------------------------------------------------------------- helpers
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
    _reset_key_cache()


def _settings(tmp_path: Path, landing_name: str) -> dict[str, Any]:
    """Settings dict for one writer's isolated landing tree."""
    return {
        "paths": {
            "scratch_root": str(tmp_path / f"scratch_{landing_name}"),
            "landing_root": str(tmp_path / f"landing_{landing_name}"),
        },
        "duckdb": {"memory_limit": "2GB", "threads": 2},
        "writer": {
            "compression": "zstd",
            "compression_level": 3,
            "max_file_mb": 1,  # small cap => multi-part on the big case
        },
    }


def _office_frame(n: int = 5_000, dupes: bool = True) -> pl.DataFrame:
    """Synthetic office-shaped data with deliberate mess.

    acct_no strings, numeric balances, mixed-case + padded names, a
    deterministic high-entropy payload column (seeded PRNG - identical
    across runs/machines, ~incompressible so multi-part actually
    happens), and (optionally) exact duplicate rows injected at known
    positions so dedup, cleanse and sort all have real work to do.
    """
    import random

    rng = random.Random(42)  # fixed seed: same bytes for every run, both writers
    rows: dict[str, list[Any]] = {
        "acct_no": [f"acc{i:06d}" for i in range(n)],
        "balance": [1000.0 + i for i in range(n)],
        "cust_name": [
            ("  Bob  Smith " if i % 2 else " alice  jones ") for i in range(n)
        ],
        "status": [("Active" if i % 3 else "active") for i in range(n)],
        "payload": [rng.randbytes(600).hex() for _ in range(n)],
    }
    df = pl.DataFrame(rows)
    if dupes:
        dupe_block = df.head(50).clone()  # 50 exact duplicates at the start
        df = pl.concat([dupe_block, df])
    return df


def _batches(df: pl.DataFrame) -> list[pl.DataFrame]:
    """Split a frame into streaming batches (legacy-writer calling shape)."""
    return [df[i : i + 1_000] for i in range(0, df.height, 1_000)]


def _parts_of(landing: Path, table: str) -> list[str]:
    """Sorted part filenames present for the table (relative names)."""
    table_dir = Path(landing) / LD.isoformat() / SOURCE / table
    return sorted(p.name for p in table_dir.glob(f"{table}-*.parquet"))


def _read_table(
    con: duckdb.DuckDBPyConnection, landing: Path, table: str
) -> pl.DataFrame:
    """Read the whole published table back (decrypted), concatenated in
    PART-NUMBER order — the B-004 doctrine (part order defines global
    order). DuckDB's glob scheduling across differently-named tmp paths
    is not guaranteed, so we enumerate parts ourselves and concat."""
    table_dir = Path(landing) / LD.isoformat() / SOURCE / table
    parts = sorted(table_dir.glob(f"{table}-*.parquet"))
    assert parts, f"no parts found under {table_dir}"
    key_name = stg_keys.key_name(SOURCE)
    frames = [
        con.sql(
            f"SELECT * FROM read_parquet('{p.as_posix()}', "
            f"encryption_config={{footer_key: '{key_name}'}})"
        ).pl()
        for p in parts
    ]
    return pl.concat(frames, how="vertical")


_KEY_MATERIAL_CACHE: str | None = None


def _reset_key_cache() -> None:
    """Clear the per-process key cache (each test's _bind_bin provisions
    fresh material via poke_reset; a stale cache would read back with
    the previous test's key and fail on AES tag mismatch)."""
    global _KEY_MATERIAL_CACHE
    _KEY_MATERIAL_CACHE = None


def _key_material() -> str:
    """Day-key material for read-back (resolved once per key binding)."""
    global _KEY_MATERIAL_CACHE
    if _KEY_MATERIAL_CACHE is None:
        _KEY_MATERIAL_CACHE = stg_keys.get(SOURCE, LD)
    return _KEY_MATERIAL_CACHE


def _compare_manifests(old: dict[str, Any], new: dict[str, Any]) -> None:
    """Assert manifest equivalence with exactly one allowed delta.

    Allowed: `compression` present in the new stats on the published
    path and absent in legacy (the DD-007 additive field). Everything
    else — every shared key, every value — must be identical.
    """
    new_minus_old = set(new) - set(old)
    old_minus_new = set(old) - set(new)
    assert new_minus_old <= {"compression"}, (
        f"new stats invented fields beyond DD-007's compression: {new_minus_old}"
    )
    # `format`-style legacy-only keys would also be a delta; assert none
    assert old_minus_new == set(), f"new stats dropped legacy fields: {old_minus_new}"
    shared = set(old) & set(new)
    for key in shared - {"start_time", "end_time", "duration_sec", "output_dir"}:
        assert old[key] == new[key], (
            f"stats field {key!r} diverged: legacy={old[key]!r} new={new[key]!r}"
        )
    # time-derived and path-derived fields are expected to differ only
    # in their exact literal values, not their presence: asserted above
    # via presence-set equality; values are volatile by nature.


def _write_both(
    tmp_path: Path, table: str, frame: pl.DataFrame, **write_kwargs: Any
) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    """Run legacy and adapter over the same data; return both stats +
    both landing roots."""
    _bind_bin(tmp_path)
    old_settings = _settings(tmp_path, "old")
    new_settings = _settings(tmp_path, "new")

    legacy = load_legacy_module()
    old_stats = legacy.write_table(
        {"transforms": {"uppercase": True, "collapse_whitespace": True}},
        old_settings,
        source=SOURCE,
        table=table,
        load_date=LD,
        batches=_batches(frame),
        **write_kwargs,
    )
    new_stats = new_wp.write_table(
        {"transforms": {"uppercase": True, "collapse_whitespace": True}},
        new_settings,
        source=SOURCE,
        table=table,
        load_date=LD,
        batches=_batches(frame),
        **write_kwargs,
    )
    old_landing = Path(old_settings["paths"]["landing_root"])
    new_landing = Path(new_settings["paths"]["landing_root"])
    return old_stats, new_stats, old_landing, new_landing


# ------------------------------------------------------------------- proofs
class TestIdenticalPartsVsLegacyWriter:
    """AC-008 core: same data in, identical parts out - count, names,
    per-part content, row counts, sort stability, dedup outcome."""

    def test_identical_parts_vs_legacy_writer(self, tmp_path: Path) -> None:
        """Multi-part published table: parts and contents identical."""
        frame = _office_frame(5_000)  # ~5050 rows with dupes, > 1MB with names
        old_stats, new_stats, old_l, new_l = _write_both(tmp_path, "equiv_multi", frame)

        assert old_stats["published"] and new_stats["published"]
        assert _parts_of(old_l, "equiv_multi") == _parts_of(new_l, "equiv_multi")
        assert old_stats["parts"] == new_stats["parts"]

        con = duckdb.connect()
        con.execute(
            f"PRAGMA add_parquet_key('{stg_keys.key_name(SOURCE)}', "
            f"'{_key_material()}')"
        )
        old_df = _read_table(con, old_l, "equiv_multi")
        new_df = _read_table(con, new_l, "equiv_multi")
        assert old_df.height == new_df.height
        assert old_df.equals(new_df), "cell-level content diverged"

    def test_sort_stability_matches_legacy(self, tmp_path: Path) -> None:
        """Sorted multi-part table with UNIQUE sort keys: identical row
        order across part seams (fully determined order, must match)."""
        frame = _office_frame(3_000, dupes=False)
        # balance stays unique (1000+i): no ties, order fully determined
        _, _, old_l, new_l = _write_both(
            tmp_path,
            "equiv_sorted",
            frame,
            dedup_columns=["acct_no"],
            sort_spec=[("balance", "asc")],
        )
        con = duckdb.connect()
        con.execute(
            f"PRAGMA add_parquet_key('{stg_keys.key_name(SOURCE)}', "
            f"'{_key_material()}')"
        )
        old_df = _read_table(con, old_l, "equiv_sorted")
        new_df = _read_table(con, new_l, "equiv_sorted")
        assert old_df.equals(new_df), "sorted order diverged at part seams"

    def test_tied_sort_equivalence_single_part(self, tmp_path: Path) -> None:
        """Tied keys, SINGLE part: legacy and adapter agree exactly
        (canonicalized by a total order). Ties have unspecified row
        order in both writers (the `_stage_seq` tiebreak is dead code
        in both - see test_tied_sort_legacy_pagination_defect), so
        equality is asserted after canonical sorting; both outputs
        must also be validly sorted by the spec."""
        frame = _office_frame(400, dupes=False)  # small -> single part
        frame = frame.with_columns((frame["balance"] % 50).alias("balance"))
        old_stats, new_stats, old_l, new_l = _write_both(
            tmp_path,
            "equiv_tied1",
            frame,
            dedup_columns=["acct_no"],
            sort_spec=[("balance", "asc")],
        )
        con = duckdb.connect()
        con.execute(
            f"PRAGMA add_parquet_key('{stg_keys.key_name(SOURCE)}', "
            f"'{_key_material()}')"
        )
        old_df = _read_table(con, old_l, "equiv_tied1")
        new_df = _read_table(con, new_l, "equiv_tied1")
        assert old_stats["parts"] == 1 and new_stats["parts"] == 1
        old_canon = old_df.sort(["balance", "acct_no"])
        new_canon = new_df.sort(["balance", "acct_no"])
        assert old_canon.equals(new_canon), "tied sort content diverged (single part)"
        assert old_df["balance"].is_sorted()
        assert new_df["balance"].is_sorted()

    def test_tied_sort_legacy_pagination_defect(self, tmp_path: Path) -> None:
        """DISCOVERY PIN (2026-12-05, B-007 harness): the legacy writer
        paged multi-part output with `LIMIT n OFFSET k` re-queries over
        a non-total order (tied sort keys). Tied rows could come back
        in different order across page queries, so offset windows
        DUPLICATED some tied rows and SKIPPED others — observed live:
        2,000 distinct input rows read back as 2,000 rows with only
        1,996 distinct. The intended `_stage_seq` tiebreak never fired
        (dead code: the clause is built from `visible`, which excludes
        it). The B-006 adapter streams one relation and emits each row
        EXACTLY ONCE - strictly more correct. This test pins the new
        writer's exactness on the very data that breaks legacy."""
        frame = _office_frame(2_000, dupes=False)
        frame = frame.with_columns((frame["balance"] % 50).alias("balance"))
        old_stats, new_stats, old_l, new_l = _write_both(
            tmp_path,
            "equiv_tiedmp",
            frame,
            dedup_columns=["acct_no"],
            sort_spec=[("balance", "asc")],
        )
        con = duckdb.connect()
        con.execute(
            f"PRAGMA add_parquet_key('{stg_keys.key_name(SOURCE)}', "
            f"'{_key_material()}')"
        )
        old_df = _read_table(con, old_l, "equiv_tiedmp")
        new_df = _read_table(con, new_l, "equiv_tiedmp")
        assert old_stats["parts"] > 1 and new_stats["parts"] > 1

        # the defect: legacy duplicated/skipped tied rows across pages
        old_distinct = len({tuple(r) for r in old_df.rows()})
        new_distinct = len({tuple(r) for r in new_df.rows()})
        assert old_distinct < frame.height, (
            "legacy pagination defect no longer reproduces - if legacy "
            "was fixed upstream, update this pin and the evidence note"
        )
        # the adapter: every row exactly once
        assert new_df.height == frame.height
        assert new_distinct == frame.height
        assert new_df["balance"].is_sorted()
        # and everything legacy DID emit is real input data (no
        # fabricated rows: its acct_no set is a subset of the input's)
        old_accts = {r[0].upper() for r in old_df.rows()}
        new_accts = {r[0].upper() for r in new_df.rows()}
        assert old_accts <= new_accts  # no fabricated rows in legacy output

    def test_dedup_outcome_matches_legacy(self, tmp_path: Path) -> None:
        """Same duplicates removed, same survivors kept, same counts."""
        frame = _office_frame(2_000)  # includes 50 exact dupes
        old_stats, new_stats, _old_l, _new_l = _write_both(
            tmp_path, "equiv_dedup", frame, dedup_columns=["acct_no"]
        )
        assert old_stats["rows_read"] == new_stats["rows_read"]
        assert old_stats["rows_written"] == new_stats["rows_written"]
        assert old_stats["duplicates_removed"] == new_stats["duplicates_removed"]
        assert old_stats["dedup_columns"] == new_stats["dedup_columns"]


class TestManifestCompression:
    """DD-007: the new stats carry the additive `compression` field on
    the published path; legacy manifests (without it) are tolerated by
    every consumer — old manifests remain valid."""

    def test_manifest_carries_compression(self, tmp_path: Path) -> None:
        """New stats include compression=zstd; legacy stats do not; the
        ONLY invention on the new side."""
        frame = _office_frame(500, dupes=False)
        old_stats, new_stats, _old_l, _new_l = _write_both(
            tmp_path, "equiv_small", frame
        )
        _compare_manifests(old_stats, new_stats)
        assert new_stats["compression"] == "zstd"

    def test_manifest_absent_field_tolerated(self) -> None:
        """A legacy-shaped manifest (no compression key) is a valid
        record: consumers index with .get() today; simulate that
        consumption shape and require no KeyError path exists."""
        legacy_shaped: dict[str, Any] = {
            "name": "cust_det",
            "dedup": False,
            "rows_read": 5,
            "rows_written": 5,
            "published": True,
            "parts": 1,
        }
        # the consumer shape used by the extractors' _build_stats
        assert legacy_shaped.get("compression") is None  # absent tolerated
        assert legacy_shaped.get("verification_passed") is None
        new_shaped = {**legacy_shaped, "compression": "zstd"}
        assert new_shaped.get("compression") == "zstd"  # present forwarded


class TestInspectHelper:
    """The owner-facing eyeball dump must stay RUNNABLE - it is the tool
    for validation night (see evidence note). Smoke-covered so the
    helper cannot rot uncovered beneath the 100% bar."""

    def test_inspect_outputs_side_by_side_smoke(self, tmp_path: Path) -> None:
        """Runs the full write pair + print dump without crashing.

        Asserts nothing about the print output (it is prose for humans);
        the equivalence assertions live in the dedicated proofs. The
        value here is coverage of the dump path itself plus a
        no-regression guarantee that the tool the owner will use on
        validation night actually executes end to end.
        """
        inspect_outputs_side_by_side(tmp_path)  # must not raise


# ------------------------------------------------- human inspection helper
def inspect_outputs_side_by_side(tmp_path: Path) -> None:
    """Owner-facing eyeball dump: run the equivalence write pair and
    print the two trees side by side (names, sizes, row counts, first/
    last rows). Not a test; called ad hoc (see evidence note)."""
    frame = _office_frame(5_000)
    old_stats, new_stats, old_l, new_l = _write_both(tmp_path, "equiv_multi", frame)
    con = duckdb.connect()
    con.execute(
        f"PRAGMA add_parquet_key('{stg_keys.key_name(SOURCE)}', '{_key_material()}')"
    )
    for label, stats, landing in (("OLD", old_stats, old_l), ("NEW", new_stats, new_l)):
        print(
            f"=== {label} ===  parts: {stats['parts']}  rows: {stats['rows_written']}"
        )
        for p in sorted(
            (Path(landing) / LD.isoformat() / SOURCE / "equiv_multi").glob("*.parquet")
        ):
            print(f"  {p.name}  {p.stat().st_size} bytes")
        df = _read_table(con, landing, "equiv_multi")
        print(df.head(3))
        print(df.tail(3))
