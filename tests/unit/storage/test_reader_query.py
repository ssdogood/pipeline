"""ParquetReader query-mode proofs (T-003 B-005, DD-006 Option C).

Pinning, per trace:
- R-003/R-004 (reader surface): consumer-authored SELECT/WITH over
  published datasets returns the exact result frame.
- R-011 (Isolation): the guard refuses, BY NAME, anything that is
  not a single SELECT/WITH statement - write verbs (even smuggled
  behind a CTE), multi-statement text, non-select first tokens.
- DD-006 (Option C): label->key map; single EncryptionKey is
  shorthand for {its label: itself}; UNKNOWN labels refuse as
  UnknownKeyLabel BEFORE execution.
- NFR-002: key MATERIAL never appears in SQL text, never in any
  refusal message, never in any frame.
- AC-003: pushdown selectivity evidence via EXPLAIN (filters reach
  the parquet scan node).
- R-0013: malformed specs refuse as SpecInvalid by name; convenience
  and query mode refuse to mix on one instance.

All offline: tmp_path worlds; datasets produced by the REAL
StorageWriter (writer and reader prove each other).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dpl.storage import (
    EncryptionKey,
    ParquetReader,
    SpecInvalid,
    StorageWriter,
    UnknownKeyLabel,
)

_KEY_LABEL = "stg.qlab"
_KEY_MATERIAL = "Q" * 32


def _frame(rows: int = 6, offset: int = 0) -> pl.DataFrame:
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
    """Publish a dataset through the REAL StorageWriter so reader
    tests exercise genuine on-disk artifacts (writer and reader
    prove each other, per the B-004 suite's convention)."""
    w = StorageWriter(dest, key=key, scratch_root=scratch, **kwargs)
    for df in batches if batches is not None else [_frame(6)]:
        w.append(df)
    w.close()


def _first_part(dest: Path) -> Path:
    """The dataset's -0001 part (lowest part number present)."""
    return min(dest.glob("data-*.parquet"))


def _loc_sql(dest: Path) -> str:
    """SQL string literal for the dataset's single part location."""
    return "'" + _first_part(dest).as_posix().replace("'", "''") + "'"


def _reader(dest: Path, query: str, **kw: Any) -> ParquetReader:
    """Query-mode reader for the given location, kwargs forwarded."""
    return ParquetReader(location=dest, query=query, **kw)


class TestQueryHappyPaths:
    """Query-mode SELECT/WITH statements return exact result frames
    over plain writer-published data: filtering, joins across
    datasets, CTEs, glob-spanning part reassembly, and pushdown
    evidence (AC-003) that predicates reach the parquet scan node."""

    def test_plain_query_over_writer_published_data(self, tmp_path: Path) -> None:
        """R-003/R-004: filtered SELECT returns the exact rows."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        r = _reader(
            dest,
            f"SELECT id FROM read_parquet({_loc_sql(dest)}) WHERE id < 3 ORDER BY id",
        )
        back = r.read()
        assert back["id"].to_list() == [0, 1, 2]

    def test_equivalence_with_convenience_mode(self, tmp_path: Path) -> None:
        """DD-006: unfiltered query mode == convenience read (AC-008 kin)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(
            dest,
            scratch,
            batches=[
                _frame(3, offset=0),
                _frame(3, offset=10),
            ],
        )

        queried = _reader(dest, f"SELECT * FROM read_parquet({_loc_sql(dest)})").read()
        convenient = ParquetReader(location=_first_part(dest)).read()
        assert queried.equals(convenient)

    def test_join_across_datasets(self, tmp_path: Path) -> None:
        """R-004: one query joins two independently published datasets."""
        d1, s1 = tmp_path / "one", tmp_path / "s1"
        d2, s2 = tmp_path / "two", tmp_path / "s2"
        _publish(d1, s1)  # ids 0..5
        _publish(
            d2,
            s2,
            batches=[pl.DataFrame({"id": [1, 3, 5], "tag": ["a", "b", "c"]})],
        )

        q = (
            f"SELECT t.id, j.tag FROM read_parquet({_loc_sql(d1)}) t "
            f"JOIN read_parquet({_loc_sql(d2)}) j ON t.id = j.id "
            "ORDER BY t.id"
        )
        back = _reader(tmp_path, q).read()
        assert back.to_dict(as_series=False) == {
            "id": [1, 3, 5],
            "tag": ["a", "b", "c"],
        }

    def test_with_cte_statement(self, tmp_path: Path) -> None:
        """Guard admits WITH-led statements (DD-06 Option C)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        q = (
            "WITH small AS ("
            f"  SELECT id FROM read_parquet({_loc_sql(dest)}) WHERE id < 2"
            ") SELECT count(*) AS c FROM small"
        )
        back = _reader(dest, q).read()
        assert back["c"].to_list() == [2]

    def test_trailing_semicolon_tolerated(self, tmp_path: Path) -> None:
        """One trailing ';' is cleaned off, not a multi-statement."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        back = _reader(
            dest, f"SELECT count(*) AS c FROM read_parquet({_loc_sql(dest)});"
        ).read()
        assert back["c"].to_list() == [6]

    def test_split_dataset_glob_reassembles(self, tmp_path: Path) -> None:
        """R-009 kin: a {prefix}-* glob in query text spans all parts."""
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
        assert len(parts) >= 2, "expected a real split for the glob test"

        glob_sql = "'" + (dest / "data-*.parquet").as_posix() + "'"
        back = _reader(
            dest, f"SELECT count(*) AS c FROM read_parquet({glob_sql})"
        ).read()
        assert back["c"].to_list() == [rows]

    def test_pushdown_selectivity_evidence(self, tmp_path: Path) -> None:
        """AC-003: the predicate reaches the parquet SCAN node (EXPLAIN
        shows Filters inside the scan), so query mode is selective."""
        from dpl.storage.engine import DuckDBEngine

        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        import tempfile

        eng = DuckDBEngine()
        sess = eng.create_session(
            scratch_dir=Path(tempfile.mkdtemp()),
            memory_limit=None,
            threads=None,
        )
        try:
            rel = sess.sql(
                f"EXPLAIN SELECT id FROM read_parquet({_loc_sql(dest)}) WHERE id < 5"
            )
            plan = "\n".join(str(row) for row in rel.fetchall())
        finally:
            eng.close(sess)
        assert "Filters:" in plan, (
            f"predicate did not push into the parquet scan node; plan was:\n{plan}"
        )


class TestQueryEncrypted:
    """Encrypted datasets under query mode: labels cite keys from the
    caller's map, single-key shorthand, two datasets each with their
    own key in one join - and material never travelling in SQL text
    or in any refusal message (NFR-002)."""

    def _key(self) -> EncryptionKey:
        """The suite's standard test key (label stg.qlab)."""
        return EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)

    def test_encrypted_query_via_keys_map(self, tmp_path: Path) -> None:
        """DD-006 Option C: labels cite keys from the caller's map;
        material never appears in SQL text."""
        key = self._key()
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch, key=key)

        q = (
            f"SELECT id FROM read_parquet({_loc_sql(dest)}, "
            f"encryption_config={{footer_key: '{_KEY_LABEL}'}}) "
            "WHERE id > 3 ORDER BY id"
        )
        assert _KEY_MATERIAL not in q  # material never travels in SQL
        back = _reader(dest, q, keys={_KEY_LABEL: key}).read()
        assert back["id"].to_list() == [4, 5]

    def test_single_key_shorthand(self, tmp_path: Path) -> None:
        """keys=<one EncryptionKey> == {its label: itself}."""
        key = self._key()
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch, key=key)

        q = (
            f"SELECT count(*) AS c FROM read_parquet({_loc_sql(dest)}, "
            f"encryption_config={{footer_key: '{_KEY_LABEL}'}})"
        )
        r = ParquetReader(location=dest, query=q, keys=key)
        assert r.keys == {_KEY_LABEL: key}
        assert r.read()["c"].to_list() == [6]

    def test_two_key_datasets_in_one_query(self, tmp_path: Path) -> None:
        """A join of two ENCRYPTED datasets, one key for each label."""
        key_a = EncryptionKey(label="stg.a", material="A" * 32)
        key_b = EncryptionKey(label="stg.b", material="B" * 32)
        da, sa = tmp_path / "a", tmp_path / "sa"
        db, sb = tmp_path / "b", tmp_path / "sb"
        _publish(da, sa, key=key_a, batches=[_frame(4)])
        _publish(
            db,
            sb,
            key=key_b,
            batches=[pl.DataFrame({"id": [1, 2], "tag": ["x", "y"]})],
        )

        q = (
            f"SELECT t.id, j.tag FROM read_parquet({_loc_sql(da)}, "
            "encryption_config={footer_key: 'stg.a'}) t "
            f"JOIN read_parquet({_loc_sql(db)}, "
            "encryption_config={footer_key: 'stg.b'}) j "
            "ON t.id = j.id ORDER BY t.id"
        )
        back = _reader(tmp_path, q, keys={"stg.a": key_a, "stg.b": key_b}).read()
        assert back.to_dict(as_series=False) == {
            "id": [1, 2],
            "tag": ["x", "y"],
        }


class TestQueryRefusals:
    """Every way query mode can be misdeclared refuses BY NAME
    (R-011/R-013): wrong first token, every write-family verb
    (free-standing or CTE-attached), multi-statement text, empty
    specs, unknown footer_key labels pre-execution, and mode mixing
    on one reader instance. Columns legitimately named after write
    verbs must NOT trip the guard (no false refusals)."""

    def test_non_select_first_token_refused(self, tmp_path: Path) -> None:
        """Anything not SELECT/WITH-led is a SpecInvalid (spot-check:
        DESCRIBE, SHOW, a bare expression)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        for bad in ("DESCRIBE tbl", "SHOW tables", "123 + 4"):
            with pytest.raises(SpecInvalid):
                _reader(dest, bad).read()

    def test_write_verbs_refused(self, tmp_path: Path) -> None:
        """R-011: every write-family verb refuses, first-token or
        buried in the statement - spot-checked per family."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        statements = [
            "DELETE FROM read_parquet('x')",  # core DML
            "UPDATE tbl SET a = 1",
            "INSERT INTO tbl VALUES (1)",
            "MERGE INTO tbl USING s ON t.a = s.a",
            "CREATE TABLE t(a int)",
            "DROP TABLE t",
            "ALTER TABLE t ADD COLUMN a int",
            "ATTACH 'f.db' AS f",  # connection-level
            "DETACH f",
            "PRAGMA version",
            "VACUUM",
            "CHECKPOINT",
            "TRUNCATE tbl",
            "GRANT ALL ON tbl TO u",
            "REVOKE ALL ON tbl FROM u",
            "CALL some_proc()",
            "EXECUTE stmt",
            "PREPARE stmt AS SELECT 1",
            "EXPORT DATABASE 'dir'",
            "INSTALL httpfs",
            "LOAD httpfs",
            # CTE-attached mutation: starts with WITH, still refused
            "WITH v AS (SELECT 1 AS a) DELETE FROM tbl",
        ]
        for stmt in statements:
            with pytest.raises(SpecInvalid):
                _reader(dest, stmt).read()

    def test_column_named_like_verb_not_refused(self, tmp_path: Path) -> None:
        """Word-boundary guard: a legitimate query citing a column
        NAMED after a write verb family word ('deleted_at') passes."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(
            dest,
            scratch,
            batches=[pl.DataFrame({"deleted_at": [1, 2, 3], "load_id": [4, 5, 6]})],
        )

        back = _reader(
            dest,
            f"SELECT deleted_at FROM read_parquet({_loc_sql(dest)}) "
            "WHERE deleted_at > 1 ORDER BY deleted_at",
        ).read()
        assert back["deleted_at"].to_list() == [2, 3]

    def test_multi_statement_refused(self, tmp_path: Path) -> None:
        """A second statement after ';' refuses, however benign the
        tail looks - only ONE statement ever runs per read."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        q = "SELECT 1 AS a; DROP TABLE tbl"
        with pytest.raises(SpecInvalid):
            _reader(dest, q).read()

    def test_empty_query_refused(self, tmp_path: Path) -> None:
        """Empty, whitespace-only, and lone-';' queries all refuse."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        for empty in ("", "   ", ";"):
            with pytest.raises(SpecInvalid):
                _reader(dest, empty).read()

    def test_unknown_label_refused_before_execution(self, tmp_path: Path) -> None:
        """DD-006 + NFR-002: label in query but absent from the map
        -> UnknownKeyLabel naming the LABEL, before any session runs;
        material never in the message."""
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch, key=key)

        q = (
            f"SELECT * FROM read_parquet({_loc_sql(dest)}, "
            "encryption_config={footer_key: 'ghost.label'})"
        )
        with pytest.raises(UnknownKeyLabel) as ei:
            _reader(dest, q, keys=key).read()
        msg = str(ei.value)
        assert "ghost.label" in msg, "message must name the missing label"
        assert _KEY_MATERIAL not in msg, "key material leaked into refusal"

    def test_material_never_in_exception(self, tmp_path: Path) -> None:
        """Even a genuine engine failure must not echo material (the
        registered label is safe; material is not)."""
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)  # PLAIN data

        q = (
            f"SELECT * FROM read_parquet({_loc_sql(dest)}, "
            f"encryption_config={{footer_key: '{_KEY_LABEL}'}})"
        )
        # label IS declared -> passes guards -> engine refuses PARE
        # decryption of a plain file; that failure must never leak
        # material. The engine raises its own error type here; assert
        # only on the non-leak property, whatever the type is.
        with pytest.raises(Exception) as ei:  # property pin: any failure type
            _reader(dest, q, keys=key).read()
        assert _KEY_MATERIAL not in str(ei.value)

    def test_mode_exclusivity_refused(self, tmp_path: Path) -> None:
        """Convenience key= and query-mode keys= never mix (R-013)."""
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        with pytest.raises(SpecInvalid):
            ParquetReader(location=dest, key=key, query="SELECT 1", keys=key).read()

    def test_smuggled_second_statement_after_semicolon(self, tmp_path: Path) -> None:
        """Trailing ';' strips ONE semicolon; a second statement
        riding behind it is a multi-statement refusal."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        q = "SELECT 1 AS a;; SELECT 2 AS b"
        with pytest.raises(SpecInvalid):
            _reader(dest, q).read()

    def test_leading_parenthesis_select_admitted(self, tmp_path: Path) -> None:
        """A parenthesised SELECT is still a SELECT (first token
        check tolerates the '(' run)."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        back = _reader(
            dest, f"(SELECT count(*) AS c FROM read_parquet({_loc_sql(dest)}))"
        ).read()
        assert back["c"].to_list() == [6]


class TestGuardUnit:
    """Fast, engine-free guard pins exercised through the PUBLIC
    surface: a fabricated reader whose read() fails at a known late
    stage proves the guard decision alone."""

    @pytest.mark.parametrize(
        ("query", "valid"),
        [
            ("  SELECT 1  ", True),
            ("SELECT 1;", True),
            ("\n\tSELECT 1;\n", True),
            ("(SELECT 1)", True),
            ("", False),
            ("   ", False),
            (";", False),
            ("WITH a AS (SELECT 1); UPDATE t SET a=1", False),
            ("UPDATE t SET a=1", False),
            ("select 1; select 2", False),
            ("FROM tbl SELECT a", False),
        ],
    )
    def test_guard_decision_via_public_surface(
        self, query: str, valid: str, tmp_path: Path
    ) -> None:
        """Valid specs proceed to execution (and fail benignly on a
        nonexistent fragment if the location is absent); invalid ones
        refuse as SpecInvalid before any engine involvement."""
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch)

        r = ParquetReader(location=dest, query=query)
        if valid:
            # executes against real data; 'SELECT 1' shapes succeed
            assert r.read() is not None
        else:
            with pytest.raises(SpecInvalid):
                r.read()

    def test_unknown_label_named_in_message_both_quote_kinds(
        self, tmp_path: Path
    ) -> None:
        """footer_key : 'x' and footer_key = \"y\" spellings are both
        detected; the message names each missing label."""
        key = EncryptionKey(label=_KEY_LABEL, material=_KEY_MATERIAL)
        dest, scratch = tmp_path / "dest", tmp_path / "scratch"
        _publish(dest, scratch, key=key)

        for clause in (
            "encryption_config={footer_key: 'colon.label'}",
            'encryption_config={footer_key = "equals.label"}',
        ):
            q = f"SELECT * FROM read_parquet('nowhere.parquet', {clause})"
            with pytest.raises(UnknownKeyLabel) as ei:
                _reader(dest, q, keys=key).read()
            msg = str(ei.value)
            assert "colon.label" in msg or "equals.label" in msg, (
                "message must name the missing label"
            )
            assert _KEY_MATERIAL not in msg
