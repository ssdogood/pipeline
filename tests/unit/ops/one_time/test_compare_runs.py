# tests/unit/ops/one_time/test_compare_runs.py
"""C1-TEST-005: the equivalence-classification CLI gets its teeth.

compare_runs.py was the ONLY 0%-covered file in the tree at the cycle-1
cut-off. The equivalence logic itself is proven by test_manifest_compare
(next door); this file owns the CLI wrapper's contract: the four exit
codes, the verdict lines, and the loud refusals - driven end-to-end
through main() with synthetic manifests in tmp_path.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dpl.ops.one_time import compare_runs


def _envelope(folder: str) -> dict[str, str]:
    """Minimal manifest envelope - the keys compare() diffs."""
    return {
        "folder": folder,
        "profile": "inc",
        "status": "success",
        "load_date": "2026-12-11",
    }


def _write(root: Path, folder: str) -> None:
    d = root / folder
    d.mkdir(parents=True)
    (d / "_manifest_run1.json").write_text(
        json.dumps(_envelope(folder)), encoding="utf-8"
    )


class TestCompareRunsCLI:
    def test_equivalent_runs_exit_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base, cand = tmp_path / "base", tmp_path / "cand"
        _write(base, "f1")
        _write(cand, "f1")
        assert compare_runs.main([str(base), str(cand)]) == 0
        assert "MATCH" in capsys.readouterr().out

    def test_fatal_differences_exit_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base, cand = tmp_path / "base", tmp_path / "cand"
        _write(base, "f1")
        _write(base, "f2")
        _write(cand, "f1")
        assert compare_runs.main([str(base), str(cand)]) == 1
        assert "DIFFERENCES" in capsys.readouterr().out

    def test_wrong_arg_count_exit_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert compare_runs.main([]) == 2
        assert (
            "Usage" in capsys.readouterr().out
            or "usage" in capsys.readouterr().out.lower()
        )

    def test_missing_dir_exit_two(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base = tmp_path / "base"
        _write(base, "f1")
        assert compare_runs.main([str(base), str(tmp_path / "ghost")]) == 2
        assert "ERROR" in capsys.readouterr().out
