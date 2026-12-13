# tests/unit/stg/lib/test_handoff_writer.py
"""T-006 B-003: the stage-side handoff writer (dpl/stg/lib/handoff.py).

PURE writer/contract tests only - born pyright-strict (ratchet convention,
2026-11-25), 100% coverage doctrine for the writer module. The AC-001
marker-set proofs (which drive the LEGACY extractors' bare-dict
signatures) live in test_handoff_marker_set.py - a wiring test that, per
the strict-zone boundary rule, joins the zone only when the extractor
package does (the test_schedule_decider.py precedent).

Every loud-refusal row names the offender; the headline proofs:

  - AC-006: re-emission under the same run_id converges to exactly ONE
    marker per identity (identity dedupe - no duplicates, no orphans);
  - AC-007: the marker root follows the logging root, so markers and
    logs move together;
  - house modes 700/600 at creation, umask-independent (T6-15).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

import dpl.logging as dpl_logging
from dpl.common.handoff import parse_marker_filename
from dpl.stg.lib import handoff as hw

TS_GRAMMAR = r"^\d{8}T\d{6}Z$"


@pytest.fixture
def log_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the logging root at a tmp dir for the duration of a test."""
    monkeypatch.setattr(dpl_logging, "LOG_DIR", tmp_path)
    return tmp_path


class TestMarkerTs:
    def test_stamp_matches_the_grammar(self) -> None:
        assert re.fullmatch(TS_GRAMMAR, hw.marker_ts())

    def test_stamp_round_trips_through_the_contract(self) -> None:
        from dpl.common.handoff import marker_filename

        name = marker_filename("c", "t1", hw.marker_ts())
        _conn, _dpl_id, ts = parse_marker_filename(name)
        assert re.fullmatch(TS_GRAMMAR, ts)


class TestWriteReadyMarker:
    def test_zero_byte_file_house_modes(self, log_root: Path) -> None:
        directory = log_root / "handoff" / "run_x" / "stg-trf"
        path = hw.write_ready_marker(directory, "c.t1.20261212T000000Z.ready")
        assert path.is_file()
        assert path.stat().st_size == 0
        assert path.stat().st_mode & 0o777 == 0o600
        assert directory.stat().st_mode & 0o777 == 0o700

    def test_replace_failure_leaves_no_debris(
        self, log_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directory = log_root / "handoff" / "run_x" / "stg-trf"

        def boom(src: Any, dst: Any) -> None:
            raise OSError("simulated crash between tmp and rename")

        monkeypatch.setattr(hw.os, "replace", boom)
        with pytest.raises(OSError, match="simulated crash"):
            hw.write_ready_marker(directory, "c.t1.20261212T000000Z.ready")
        # a failed emission leaves NOTHING behind - no tmp, no final
        assert not directory.exists() or list(directory.iterdir()) == []

    def test_rerun_same_name_converges(self, log_root: Path) -> None:
        directory = log_root / "handoff" / "run_x" / "stg-trf"
        name = "c.t1.20261212T000000Z.ready"
        hw.write_ready_marker(directory, name)
        hw.write_ready_marker(directory, name)
        assert [p.name for p in directory.iterdir()] == [name]

    def test_unlink_failure_still_raises_the_original(
        self, log_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the cleanup of a failed emission is best-effort: when even the
        # unlink fails, the ORIGINAL exception still propagates (never a
        # silent swallow - house doctrine)
        directory = log_root / "handoff" / "run_x" / "stg-trf"

        def boom_replace(src: Any, dst: Any) -> None:
            raise OSError("simulated crash between tmp and rename")

        def boom_unlink(path: Any) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(hw.os, "replace", boom_replace)
        monkeypatch.setattr(hw.os, "unlink", boom_unlink)
        with pytest.raises(OSError, match="simulated crash"):
            hw.write_ready_marker(directory, "c.t1.20261212T000000Z.ready")

    def test_malformed_debris_is_skipped_never_removed(self, log_root: Path) -> None:
        # crash debris in the handoff folder: _same_id_markers skips it
        # (it is not this table's markers to judge) and the emission still
        # converges to exactly ONE marker per identity
        directory = log_root / "handoff" / "run_x" / "stg-trf"
        directory.mkdir(parents=True)
        debris = directory / "not-a-marker.txt"
        debris.write_bytes(b"")
        hw.emit_table_marker("run_x", "c", "t1")
        hw.emit_table_marker("run_x", "c", "t1")
        names = sorted(p.name for p in directory.iterdir())
        assert len(names) == 2
        assert debris.is_file()  # debris survives - never removed
        markers = [n for n in names if n != "not-a-marker.txt"]
        assert len(markers) == 1
        conn, dpl_id, _ts = parse_marker_filename(markers[0])
        assert (conn, dpl_id) == ("c", "t1")


class TestMarkerDir:
    def test_follows_the_logging_root(self, log_root: Path) -> None:
        # AC-007: the marker root IS derived from the logging root
        assert hw.marker_dir("run_x") == log_root / "handoff" / "run_x" / "stg-trf"

    def test_moves_with_the_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a different logging root moves the markers (the DPL_LOG_DIR
        # override's target - the env link itself is dpl.logging's
        # import-time contract)
        a = tmp_path / "logs-a"
        b = tmp_path / "logs-b"
        monkeypatch.setattr(dpl_logging, "LOG_DIR", a)
        assert hw.marker_dir("r") == a / "handoff" / "r" / "stg-trf"
        monkeypatch.setattr(dpl_logging, "LOG_DIR", b)
        assert hw.marker_dir("r") == b / "handoff" / "r" / "stg-trf"

    def test_run_id_traversal_refused(self, log_root: Path) -> None:
        with pytest.raises(ValueError, match="single path segment"):
            hw.marker_dir("../escape")


class TestPruneRunFolder:
    def test_removes_target_keeps_siblings(self, log_root: Path) -> None:
        keep = hw.marker_dir("run_keep")
        drop = hw.marker_dir("run_drop")
        hw.write_ready_marker(keep, "c.t1.20261212T000000Z.ready")
        hw.write_ready_marker(drop, "c.t2.20261212T000000Z.ready")
        hw.prune_run_folder("run_drop")
        assert not drop.exists()
        assert keep.is_dir()

    def test_absent_folder_is_a_noop(self, log_root: Path) -> None:
        hw.prune_run_folder("run_never_existed")  # must not raise

    def test_traversal_refused(self, log_root: Path) -> None:
        with pytest.raises(ValueError, match="single path segment"):
            hw.prune_run_folder("..")


class TestEmitTableMarker:
    def test_bad_id_refused_naming_the_grammar(self, log_root: Path) -> None:
        with pytest.raises(ValueError, match=r"dpl-table-id.*must match"):
            hw.emit_table_marker("run_x", "c", "_bad")

    def test_missing_id_refused(self, log_root: Path) -> None:
        # None fails the GRAMMAR check (is_dpl_table_id(None) is False) -
        # the refusal names the grammar and the offender
        with pytest.raises(ValueError, match=r"dpl-table-id.*must match.*None"):
            hw.emit_table_marker("run_x", "c", None)

    def test_empty_conn_refused(self, log_root: Path) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            hw.emit_table_marker("run_x", "", "t1")

    def test_emitted_name_round_trips(self, log_root: Path) -> None:
        path = hw.emit_table_marker("run_x", "ora_db", "fts_transactions")
        conn, dpl_id, ts = parse_marker_filename(path.name)
        assert (conn, dpl_id) == ("ora_db", "fts_transactions")
        assert re.fullmatch(TS_GRAMMAR, ts)

    def test_identity_dedupe_converges(
        self, log_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # AC-006: re-emission under the same run_id converges to exactly
        # ONE marker per identity - even across differing stamps
        stamps = iter(["20260101T000000Z", "20260102T000000Z"])

        def fake_ts() -> str:
            return next(stamps)

        monkeypatch.setattr(hw, "marker_ts", fake_ts)
        hw.emit_table_marker("run_x", "c", "t1")
        hw.emit_table_marker("run_x", "c", "t1")
        directory = hw.marker_dir("run_x")
        assert [p.name for p in directory.iterdir()] == ["c.t1.20260102T000000Z.ready"]
