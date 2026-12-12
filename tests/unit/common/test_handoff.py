# tests/unit/common/test_handoff.py
"""Exhaustive tests for the T-006 handoff contract (dpl/common/handoff.py).

Pure-module coverage doctrine: 100% target; every loud-refusal row of the
frozen grammar has a test asserting the ValueError and its message naming
the offender. The ROUND-TRIP PARSE battery (arbitrary conn strings,
including dotted ones) is the T6-12 safety net — it converts "unambiguous
by construction" from an assertion into gate evidence, and is the proof
T-001's reader inherits. Born pyright-strict (ratchet convention).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dpl.common.handoff import (
    DPL_TABLE_ID_MAX_LEN,
    DPL_TABLE_ID_PATTERN,
    HANDOFF_DIRS,
    handoff_dir,
    handoff_root,
    is_dpl_table_id,
    marker_filename,
    parse_marker_filename,
    run_handoff_dir,
)

TS = "20261212T213045Z"  # a valid timestamp for the round-trips


# ------------------------------------------------------- DPL TABLE ID ---
class TestDplTableIdPredicate:
    @pytest.mark.parametrize(
        "value",
        [
            "a",
            "acct_opening",
            "fts_transactions",
            "t2",
            "a1_b2",
            "x" * DPL_TABLE_ID_MAX_LEN,  # exactly at the cap: valid
        ],
    )
    def test_valid_identities(self, value: str) -> None:
        assert is_dpl_table_id(value) is True

    @pytest.mark.parametrize(
        "value",
        [
            "",  # empty
            "_lead",  # leading underscore: house reserves it
            "1lead",  # leading digit
            "Upper",  # uppercase
            "has-hyphen",  # hyphen
            "has.dot",  # dot — the load-bearing ban (T6-12)
            "sp ace",  # whitespace
            "trail ",  # trailing space
            "acct\n",  # G1-HEALTH-001: `$` matches before a trailing
            #            newline; fullmatch refuses it (the anchor trap)
            "abc\r",  # carriage return: never legal, defensive row
            "x" * (DPL_TABLE_ID_MAX_LEN + 1),  # over the cap
            0,  # non-str
            None,  # non-str
            ["x"],  # non-str
            1.5,  # non-str
            True,  # non-str (bool is not str)
        ],
    )
    def test_invalid_identities(self, value: object) -> None:
        assert is_dpl_table_id(value) is False

    def test_pattern_literal_matches_ruling(self) -> None:
        assert DPL_TABLE_ID_PATTERN.pattern == r"^[a-z][a-z0-9_]*$"


# ------------------------------------------------------ marker naming ---
class TestMarkerFilename:
    def test_builds_the_frozen_grammar(self) -> None:
        assert (
            marker_filename("ora_db", "fts_transactions", TS)
            == f"ora_db.fts_transactions.{TS}.ready"
        )

    def test_dotted_conn_is_opaque_and_preserved(self) -> None:
        assert marker_filename("a.b.c", "t1", TS) == f"a.b.c.t1.{TS}.ready"

    @pytest.mark.parametrize("conn", ["", None, 0, ["x"]])
    def test_empty_or_non_string_conn_refused(self, conn: object) -> None:
        with pytest.raises(ValueError, match="<conn> must be a non-empty string"):
            marker_filename(conn, "t1", TS)  # type: ignore[arg-type]

    @pytest.mark.parametrize("dpl_id", ["_x", "1x", "X", "has.dot", "x" * 65])
    def test_bad_id_refused_naming_the_component(self, dpl_id: str) -> None:
        with pytest.raises(ValueError, match="<dpl-table-id>"):
            marker_filename("c", dpl_id, TS)

    @pytest.mark.parametrize(
        "ts",
        ["", "20261212T213045", "2026121T213045Z", "20261212T213045Z\n", None, 0],
    )
    def test_bad_ts_refused_naming_the_component(self, ts: object) -> None:
        with pytest.raises(ValueError, match="<timestamp>"):
            marker_filename("c", "t1", ts)  # type: ignore[arg-type]


# ------------------------------------------------- round-trip parsing ---
class TestParseMarkerFilename:
    @pytest.mark.parametrize(
        "conn",
        [
            "ora_db",
            "ad_sudb",
            "a",
            "a.b.c",  # dotted conn: the safety net's whole point
            "x.y.z.w",  # four-segment conn
            "ora_db.extra.deeper",
        ],
    )
    @pytest.mark.parametrize("dpl_id", ["a", "t1", "x" * DPL_TABLE_ID_MAX_LEN])
    def test_round_trip_equality(self, conn: str, dpl_id: str) -> None:
        name = marker_filename(conn, dpl_id, TS)
        assert parse_marker_filename(name) == (conn, dpl_id, TS)

    @pytest.mark.parametrize(
        "name",
        [
            "ora_db.t1.20261212T213045Z",  # missing .ready
            "",  # empty
            "ora_db.t1.ready",  # two components only
            "ora_db.ready",  # one component
            ".t1.20261212T213045Z.ready",  # empty conn
            "ora_db._x.20261212T213045Z.ready",  # bad id (leading underscore)
            "ora_db.1x.20261212T213045Z.ready",  # bad id (leading digit)
            "ora_db.t1.20261212T213045.ready",  # ts missing Z
            "ora_db.t1.2026121T213045Z.ready",  # ts: seven digits
            "ora_db.t1.20261212T213045z.ready",  # ts: lowercase z
            "ora_db.t1.20261212T213045Zx.ready",  # ts: trailing junk
            "ora_db.acct\n.20261212T213045Z.ready",  # G1-HEALTH-001: newline-borne bad ID
            "c.t1.20261212T213045Z\n.ready",  # G1-HEALTH-001: newline-borne bad TS (reader half)
            None,  # non-str
            0,  # non-str
        ],
    )
    def test_malformed_names_refused_loudly(self, name: object) -> None:
        with pytest.raises(ValueError):
            parse_marker_filename(name)  # type: ignore[arg-type]

    def test_empty_conn_refusal_names_the_component(self) -> None:
        with pytest.raises(ValueError, match="empty <conn>"):
            parse_marker_filename(".t1.20261212T213045Z.ready")

    def test_bad_id_refusal_names_the_component(self) -> None:
        with pytest.raises(ValueError, match="<dpl-table-id>"):
            parse_marker_filename("ora_db._x.20261212T213045Z.ready")

    def test_bad_ts_refusal_names_the_component(self) -> None:
        with pytest.raises(ValueError, match="<timestamp>"):
            parse_marker_filename("ora_db.t1.20261212T213045.ready")

    def test_grammar_refusal_quotes_the_name(self) -> None:
        with pytest.raises(ValueError, match=r"does not carry the grammar"):
            parse_marker_filename("ora_db.t1.ready")


# ----------------------------------------------------- path derivation ---
class TestPathDerivation:
    def test_handoff_root_joins_the_logging_root(self) -> None:
        assert handoff_root(Path("/var/logs")) == Path("/var/logs/handoff")

    def test_handoff_root_accepts_str(self) -> None:
        assert handoff_root("/var/logs") == Path("/var/logs/handoff")  # type: ignore[arg-type]

    def test_run_handoff_dir_is_run_scoped(self) -> None:
        root = Path("/var/logs/handoff")
        assert run_handoff_dir(root, "run_20261212_013000") == (
            root / "run_20261212_013000"
        )

    @pytest.mark.parametrize("run_id", ["", ".", "..", "a/b", "/abs", None, 0])
    def test_bad_run_id_refused(self, run_id: object) -> None:
        with pytest.raises(ValueError, match="single path segment"):
            run_handoff_dir(Path("/var/logs/handoff"), run_id)  # type: ignore[arg-type]

    def test_handoff_dirs_is_the_closed_vocabulary(self) -> None:
        assert HANDOFF_DIRS == frozenset({"stg-trf", "trf-dwh"})

    @pytest.mark.parametrize("handoff", ["stg-trf", "trf-dwh"])
    def test_handoff_dir_valid_vocabulary(self, handoff: str) -> None:
        root = Path("/var/logs/handoff")
        assert handoff_dir(root, "run_x", handoff) == root / "run_x" / handoff

    @pytest.mark.parametrize("handoff", ["stg", "trf", "dwh", "", "STG-TRF", None, 0])
    def test_handoff_dir_outside_vocabulary_refused(self, handoff: object) -> None:
        with pytest.raises(ValueError, match="closed vocabulary"):
            handoff_dir(Path("/var/logs/handoff"), "run_x", handoff)  # type: ignore[arg-type]

    def test_handoff_dir_propagates_run_id_validation(self) -> None:
        with pytest.raises(ValueError, match="single path segment"):
            handoff_dir(Path("/var/logs/handoff"), "../escape", "stg-trf")
