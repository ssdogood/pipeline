# tests/unit/test_run_log_retention.py
"""T-010 B-004 (J-077): logs/runs/ retention — configurable keep-window.

Owner ruling 2026-12-17: make it configurable, default 30 days. Absent
key -> 30 applied; present -> honoured; junk -> loud startup refusal
(the WRAPPER_SCHEMA gate names the key). This file pins both halves:

  * the validation matrix (absent / valid / junk through the real
    load_wrapper_config gate);
  * the pruner's behaviour (age from the CONFIGURED run_id stamp, mtime
    fallback for unparseable names, current-run exemption, idempotency).

Born pyright-STRICT (ratchet: new files join the strict list same batch).
Hermetic: every world is an absolute tmp path (the J-068 lesson).
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
import yaml

from dpl.logging import DEFAULT_RUN_LOG_DAYS
from dpl.logging.run_context import prune_old_run_logs
from dpl.wrapper.profiles import load_wrapper_config

TS = "%Y%m%d_%H%M%S"


def _wrapper_yaml(tmp_path: Path, retention: dict[str, Any]) -> Path:
    """A minimal valid wrapper.yaml carrying only the retention block."""
    doc = {
        "retention": retention,
        "run_id": {"prefix": "run_", "ts_format": TS},
        "profiles": {"full": {"steps": [{"name": "extract"}]}},
    }
    p = tmp_path / "wrapper.yaml"
    p.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return p


class TestRunLogDaysValidation:
    """AC-004: absent -> 30; valid honoured; junk -> loud refusal."""

    def test_default_is_thirty(self) -> None:
        assert DEFAULT_RUN_LOG_DAYS == 30

    def test_absent_key_loads_clean(self, tmp_path: Path) -> None:
        cfg = load_wrapper_config(
            str(_wrapper_yaml(tmp_path, {"landing_days": 10, "manifest_days": 90}))
        )
        assert cfg is not None
        assert "run_log_days" not in cfg["retention"]  # absence is valid

    def test_valid_value_loads_clean(self, tmp_path: Path) -> None:
        cfg = load_wrapper_config(
            str(
                _wrapper_yaml(
                    tmp_path,
                    {"landing_days": 10, "manifest_days": 90, "run_log_days": 7},
                )
            )
        )
        assert cfg is not None
        assert cfg["retention"]["run_log_days"] == 7

    @pytest.mark.parametrize("junk", [0, -5, "abc", "30", 3.5, None, True])
    def test_junk_value_refused(self, tmp_path: Path, junk: Any) -> None:
        cfg = load_wrapper_config(
            str(
                _wrapper_yaml(
                    tmp_path,
                    {"landing_days": 10, "manifest_days": 90, "run_log_days": junk},
                )
            )
        )
        assert cfg is None, f"junk {junk!r} must refuse, not load"


class TestPruneOldRunLogs:
    """The pruner: age from the configured stamp, mtime fallback, exempt
    current run, idempotent."""

    def _stamp(self, days_ago: int) -> str:
        then = dt.datetime.now(dt.UTC) - dt.timedelta(days=days_ago)
        return then.strftime(TS)

    def _mk(self, root: Path, name: str) -> Path:
        d = root / name
        d.mkdir(parents=True)
        return d

    def test_current_run_exempt_then_pruned_when_not_kept(self, tmp_path: Path) -> None:
        root = tmp_path / "logs" / "runs"
        root.mkdir(parents=True)
        old_name = f"run_{self._stamp(45)}"
        self._mk(root, old_name)
        # the CURRENT run is exempt even when it is ancient
        assert prune_old_run_logs(30, keep_run_id=old_name, root=root) == []
        assert (root / old_name).is_dir()
        # once it is NOT the current run, the window applies
        assert prune_old_run_logs(30, keep_run_id="run_other", root=root) == [old_name]
        assert not (root / old_name).exists()

    def test_recent_folders_survive(self, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        root.mkdir(parents=True)
        self._mk(root, f"run_{self._stamp(1)}")
        self._mk(root, f"run_{self._stamp(29)}")
        assert prune_old_run_logs(30, root=root) == []
        assert len(list(root.iterdir())) == 2

    def test_unparseable_name_falls_back_to_mtime(self, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        root.mkdir(parents=True)
        junk = self._mk(root, "run_not-a-stamp")
        old = dt.datetime.now(dt.UTC).timestamp() - 45 * 86400
        import os

        os.utime(junk, (old, old))
        assert prune_old_run_logs(30, root=root) == ["run_not-a-stamp"]
        assert not junk.exists()

    def test_configured_prefix_and_format_honoured(self, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        root.mkdir(parents=True)
        old = self._mk(root, "batch_20200101")
        recent = self._mk(root, "batch_29991231")
        pruned = prune_old_run_logs(30, prefix="batch_", ts_format="%Y%m%d", root=root)
        assert pruned == ["batch_20200101"]
        assert not old.exists() and recent.is_dir()

    def test_keep_run_id_exempt_even_when_old(self, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        root.mkdir(parents=True)
        old_name = f"run_{self._stamp(90)}"
        self._mk(root, old_name)
        assert prune_old_run_logs(30, keep_run_id=old_name, root=root) == []
        assert (root / old_name).is_dir()

    def test_idempotent_second_call_converges(self, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        root.mkdir(parents=True)
        self._mk(root, f"run_{self._stamp(45)}")
        first = prune_old_run_logs(30, root=root)
        second = prune_old_run_logs(30, root=root)
        assert len(first) == 1
        assert second == []

    def test_missing_root_is_a_noop(self, tmp_path: Path) -> None:
        assert prune_old_run_logs(30, root=tmp_path / "nowhere") == []

    def test_non_directory_entries_ignored(self, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        root.mkdir(parents=True)
        (root / "stray.txt").write_text("x", encoding="utf-8")
        assert prune_old_run_logs(30, root=root) == []
        assert (root / "stray.txt").exists()
