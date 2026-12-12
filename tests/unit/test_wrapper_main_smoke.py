# tests/unit/test_wrapper_main_smoke.py
"""C1-TEST-004: end-to-end smoke tests for the wrapper entry surface.

main() is the primary user-facing entry point (23.5% covered at the
cycle-1 cut-off: the suite drove its helpers but never the entry itself).
These tests drive it through the REAL validation chain - environment
resolution, run.yaml registry, settings load, extraction-knob validation,
plan build - with the hermetic conftest home (C1-TEST-001) and, for the
happy path, the test's own minimal world (the suite's convention), so
the wiring is proven with no machine state and no live system:

  * happy path: --dry-run walks every Tier-1 gate and exits 0;
  * blank skeleton: the _templates world's REPLACE_ME registry is
    refused LOUDLY with exit 3 (the doctrine, proven at the entry);
  * bad args: argparse refuses with exit code 2;
  * config fault: an unresolvable environment exits 3 (EXIT_CONFIG);
  * --help exits 0 (the operator's first stop).

The extraction path itself (run_folder_tables and beyond) is covered by
the folder-runner and wiring suites; this file owns the ENTRY contract.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from dpl.wrapper import run

REPO_ROOT = Path(__file__).resolve().parents[2]


def _minimal_world(tmp_path: Path) -> Path:
    """A minimal VALID environment world for the dry-run happy path.

    Built the way the suite builds every world: inside the test's own
    tmp_path. Shapes taken from the tracked templates + the loader's
    actual contract: environment.yaml (the closed vocabulary word),
    run.yaml (one registered pipe), stg/<pipe>.yaml (connections at the
    TOP level - the template example's name-nested shape is stale
    documentation; one structurally-valid oracle connection with the
    schema-required users block), settings.yaml + wrapper.yaml (the
    tracked templates). REPLACE_ME-style placeholders pass STRUCTURAL
    validation; they fail at connect time, which dry-run never reaches.
    """
    home = tmp_path / "home"
    env_dir = home / "config" / "development" / "stg"
    env_dir.mkdir(parents=True)
    (home / "config" / "environment.yaml").write_text(
        "environment: development\n", encoding="utf-8"
    )
    (home / "config" / "development" / "run.yaml").write_text(
        "pipes:\n  - smoke_pipe\n", encoding="utf-8"
    )
    (env_dir / "smoke_pipe.yaml").write_text(
        yaml.safe_dump(
            {
                "transforms": {},
                "tables": [],
                "connections": {
                    "ora_conn": {
                        "type": "oracle",
                        "schema": "auto",
                        "host": "REPLACE_ME_HOST",
                        "port": 1521,
                        "service": "REPLACE_ME_SERVICE",
                        "folder": "smoke_landing",
                        "users": {"ora_user": {"credential_ref": "oracle.stg_pass"}},
                        "table_concurrency": 2,
                        "retries": 3,
                        "retry_backoff_seconds": 30,
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    shutil.copy2(
        REPO_ROOT / "config" / "_templates" / "settings.yaml",
        home / "config" / "development" / "settings.yaml",
    )
    shutil.copy2(
        REPO_ROOT / "config" / "_templates" / "wrapper.yaml",
        home / "config" / "development" / "wrapper.yaml",
    )
    return home


class TestMainEntrySmoke:
    def test_dry_run_happy_path_wiring(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """--dry-run drives the full Tier-1 chain over a valid world: exit 0."""
        monkeypatch.setenv("DPL_HOME", str(_minimal_world(tmp_path)))
        rc = run.main(["--dry-run"])
        assert rc == run.EXIT_OK
        out = capsys.readouterr().out
        # the printed plan is the operator-facing contract of dry-run
        assert "connection" in out.lower()

    def test_blank_template_registry_refused_loudly(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The hermetic seed carries the BLANK skeleton (REPLACE_ME pipe):
        the wrapper refuses it loudly with exit 3 - the doctrine, proven
        at the entry surface."""
        rc = run.main(["--dry-run"])
        assert rc == run.EXIT_CONFIG

    def test_bad_args_exit_two(self) -> None:
        """Argparse refuses unknown flags with the documented exit code."""
        with pytest.raises(SystemExit) as excinfo:
            run.main(["--no-such-flag"])
        assert excinfo.value.code == 2

    def test_help_exits_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        """--help is the operator's first stop: usage, exit 0."""
        with pytest.raises(SystemExit) as excinfo:
            run.main(["--help"])
        assert excinfo.value.code == 0
        assert "usage:" in capsys.readouterr().out.lower()

    def test_config_fault_exits_three(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unresolvable environment is a CONFIG fault: exit 3, nothing runs."""
        monkeypatch.setenv("DPL_HOME", "/nonexistent-phantom-home")
        assert run.main(["--dry-run"]) == run.EXIT_CONFIG

    def test_dpl_table_id_fault_exits_three(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """T-006 B-002 (T6-11/T6-13): a malformed dpl_table_id in a
        registered pipe is a CONFIG fault - exit 3 at Tier-1, before ANY
        step runs. The wrapper is dumb: it propagates the stage-side
        validator's refusal."""
        home = _minimal_world(tmp_path)
        pipe_yaml = home / "config" / "development" / "stg" / "smoke_pipe.yaml"
        raw = yaml.safe_load(pipe_yaml.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        raw["tables"] = [{"name": "t1", "dpl_table_id": "_bad"}]
        pipe_yaml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        monkeypatch.setenv("DPL_HOME", str(home))
        assert run.main(["--dry-run"]) == run.EXIT_CONFIG


class TestMemoryWarningDedup:
    """Reviewer G1-LOG-001: the real path rebuilds the plan per profile
    step, so the memory warning is deduped - the operator sees each
    DISTINCT aggregate exactly once per run, never a repeat per step."""

    class _FakeLogger:
        def __init__(self) -> None:
            self.warnings: list[str] = []

        def warning(self, msg: str, *args: object) -> None:
            self.warnings.append(msg % args if args else msg)

    def test_seen_set_dedupes_within_a_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "dpl.stg.lib.extraction_config.total_system_memory_bytes",
            lambda: 16 * 1024**3,
        )
        fake = TestMemoryWarningDedup._FakeLogger()

        def _fake_get_logger(name: str) -> TestMemoryWarningDedup._FakeLogger:
            return fake

        monkeypatch.setattr(run, "get_run_logger", _fake_get_logger)
        settings: dict[str, object] = {"duckdb": {"memory_limit": "10GB"}}
        plan: dict[str, object] = {"worst_case_sessions": 4}
        seen: set[str] = set()
        for _ in range(3):
            run.warn_memory_worst_case(settings, plan, seen)
        assert len(fake.warnings) == 1
        # no seen set (the dry-run path): every call warns
        fake.warnings.clear()
        run.warn_memory_worst_case(settings, plan, None)
        run.warn_memory_worst_case(settings, plan, None)
        assert len(fake.warnings) == 2
