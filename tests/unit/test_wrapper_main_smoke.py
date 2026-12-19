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

import logging
import shutil
from pathlib import Path
from typing import cast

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


def _neutralise_vault_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """The REAL (non-dry-run) main() path walks the environment-owned
    write seams: the minimal world carries no pass_mgr.yaml (and
    PassMgrConfigError is not a (ValueError, FileNotFoundError) - it
    would propagate uncaught), and its settings carry the template's
    RELATIVE landing_root, so the staging README invariant would birth a
    repo-tree directory (the J-068 lesson: never relative). The vault
    layout, pass_mgr init, stg key bin and the README writer are
    neutralised so the early refusal paths can be driven to their real
    exit - the test_wrapper_handoff_cleanup.py _neutralise precedent,
    test-local (tests never import tests)."""

    def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(run, "validate_secrets_layout", _noop)
    monkeypatch.setattr("dpl.secrets.init", _noop)
    monkeypatch.setattr("dpl.secrets.stg_keys.init", _noop)
    monkeypatch.setattr("dpl.secrets.stg_keys.provision", _noop)
    monkeypatch.setattr(run, "_ensure_staging_readme", _noop)


class TestSettingsRefusalSurfacesCleanly:
    """T-009 B-002 (J-084): settings-validation refusals are CONFIG faults
    at the entry surface - exit 3 with the loader's message logged, never
    a raw ValueError/traceback (owner office run: "looks like the system
    crashed while it isn't"). The loader raises loudly (house pattern,
    PT-040 Phase 2); the ENTRY converts - that conversion is the contract
    proven here."""

    def test_empty_duckdb_section_exits_three(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _minimal_world(tmp_path)
        (home / "config" / "development" / "settings.yaml").write_text(
            "duckdb:\n", encoding="utf-8"
        )
        monkeypatch.setenv("DPL_HOME", str(home))
        assert run.main(["--dry-run"]) == run.EXIT_CONFIG

    def test_unknown_knob_exits_three(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _minimal_world(tmp_path)
        (home / "config" / "development" / "settings.yaml").write_text(
            "duckdb:\n  bogus_knob: 1\n", encoding="utf-8"
        )
        monkeypatch.setenv("DPL_HOME", str(home))
        assert run.main(["--dry-run"]) == run.EXIT_CONFIG


class TestStartupCapacityGuard:
    """T-011 B-002 (R-002/AC-001; owner ruling 2026-12-19, RV-001): the
    session-invariant guard is a CONFIG fault at the entry surface - a cap
    below the structural demand refuses with exit 3, before anything runs.
    Number-agnostic: exact cap == demand PASSES (not special-cased); the
    demand comes from the single source (dpl.budget.policy), so the T-001
    discipline flip moves the guard automatically.

    The arithmetic here: the minimal world carries ONE connection at
    table_concurrency 2 and the template's max_parallel_connections is 1,
    so worst_case_sessions = 1 x 2 = 2 and the demand = 1 x 2 = 2 (the
    discipline flipped 2→1 at T-011 B-009, owner doctrine).
    """

    def test_cap_below_demand_refuses_exit_three(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dpl.budget import policy as budget_policy

        home = _minimal_world(tmp_path)
        settings_path = home / "config" / "development" / "settings.yaml"
        raw = cast(
            dict[str, object], yaml.safe_load(settings_path.read_text(encoding="utf-8"))
        )
        duckdb = cast(dict[str, object], raw["duckdb"])
        duckdb["max_sessions"] = 1  # demand is 2 -> refusal
        settings_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        monkeypatch.setenv("DPL_HOME", str(home))
        budget_policy.reset_policy()
        try:
            assert run.main(["--dry-run"]) == run.EXIT_CONFIG
        finally:
            budget_policy.reset_policy()

    def test_cap_exact_to_demand_passes_exit_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dpl.budget import policy as budget_policy

        home = _minimal_world(tmp_path)
        settings_path = home / "config" / "development" / "settings.yaml"
        raw = cast(
            dict[str, object], yaml.safe_load(settings_path.read_text(encoding="utf-8"))
        )
        duckdb = cast(dict[str, object], raw["duckdb"])
        duckdb["max_sessions"] = 2  # demand is 2 -> exact passes (RV-001)
        settings_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        monkeypatch.setenv("DPL_HOME", str(home))
        budget_policy.reset_policy()
        try:
            assert run.main(["--dry-run"]) == run.EXIT_OK
        finally:
            budget_policy.reset_policy()


class TestRunContextTeardown:
    """T-007 (J-069; owner ruling T007-BR-001): the four post-attach
    EXIT_CONFIG refusal paths detach the run's logging handlers via
    try/finally - handlers never accumulate by construction. Pre-fix these
    fail: main() attached 5 handlers per call (master + 4 areas) and left
    them on the root "dpl" logger for the life of the process.

    NOTE: --dry-run exits BEFORE the run-context attach (run.py: "no
    run_id, no history rows, no vault init"), so the NORMAL exit paths
    (0/1/2) are pinned in test_wrapper_handoff_cleanup.py's
    TestRunContextTeardownFunnel, where the real profile main() funnel
    is tested."""

    @staticmethod
    def _tagged_run_handlers() -> int:
        return sum(
            1
            for h in logging.getLogger("dpl").handlers
            if getattr(h, "_dpl_run_id", None)
        )

    @pytest.mark.parametrize(
        "argv",
        [
            ["--paused-table"],
            ["--ignore-schedule"],
            ["--connection", "no_such_conn"],
        ],
    )
    def test_early_config_refusals_detach_run_handlers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
    ) -> None:
        """The post-attach EXIT_CONFIG refusals tear the run down too."""
        monkeypatch.setenv("DPL_HOME", str(_minimal_world(tmp_path)))
        _neutralise_vault_seams(monkeypatch)
        assert run.main(argv) == run.EXIT_CONFIG
        assert self._tagged_run_handlers() == 0

    def test_stg_keybin_outage_detaches_run_handlers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The vault-outage refusal (fourth early exit) tears the run down."""
        monkeypatch.setenv("DPL_HOME", str(_minimal_world(tmp_path)))
        _neutralise_vault_seams(monkeypatch)

        def boom() -> None:
            raise ValueError("vault unavailable")

        monkeypatch.setattr("dpl.secrets.stg_keys.init", boom)
        # the REAL path (default profile 'inc'), not --dry-run: the
        # dry-run gate exits BEFORE the stg key bin block.
        assert run.main([]) == run.EXIT_CONFIG
        assert self._tagged_run_handlers() == 0


class TestObservedPeakLine:
    """T-008 B-005 (R-008/AC-006; Vivas T-008-TEST-004): the run record's
    third element - main()'s exit funnel logs the OBSERVED peak concurrent
    session count (per-process semantics). Driven directly, the same way
    the warning dedup suite drives warn_memory_worst_case."""

    def test_peak_line_carries_the_observed_peak(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dpl.budget import house_scratch_root, observed_peak
        from dpl.budget.gate import SessionGate

        fake = TestMemoryWarningDedup._FakeLogger()  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(
            run,
            "get_run_logger",
            lambda name: fake,  # type: ignore[reportUnknownLambdaType]
        )

        g = SessionGate(house_scratch_root(), 1)
        slot = g.acquire()
        g.release(slot)
        expected = observed_peak(house_scratch_root())
        assert expected >= 1

        run.log_observed_peak()
        assert len(fake.infos) == 1
        assert (
            f"observed peak concurrent DuckDB sessions: {expected}" in (fake.infos[0])
        )

    def test_no_peak_line_when_no_session_was_held(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A config-refused run has nothing to report: no line, no crash."""
        fake = TestMemoryWarningDedup._FakeLogger()  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(
            run,
            "get_run_logger",
            lambda name: fake,  # type: ignore[reportUnknownLambdaType]
        )
        from dpl.budget import gate as gate_mod

        with gate_mod._STATE_LOCK:  # pyright: ignore[reportPrivateUsage]
            gate_mod._PEAK.clear()  # pyright: ignore[reportPrivateUsage]
        run.log_observed_peak()
        assert fake.infos == []


class TestMemoryWarningDedup:
    """Reviewer G1-LOG-001: the real path rebuilds the plan per profile
    step, so the memory warning is deduped - the operator sees each
    DISTINCT aggregate exactly once per run, never a repeat per step.

    T-008 B-005 (R-008/AC-006): the same site now ALSO logs the applied
    bound (budget %, RAM, derived per-session, cap, spill) - deduped the
    same way - and the C1-PERF-001 warning consumes the EFFECTIVE
    (derived) limit, not the retired memory_limit knob."""

    class _FakeLogger:
        def __init__(self) -> None:
            self.warnings: list[str] = []
            self.infos: list[str] = []

        def warning(self, msg: str, *args: object) -> None:
            self.warnings.append(msg % args if args else msg)

        def info(self, msg: str, *args: object) -> None:
            self.infos.append(msg % args if args else msg)

    def test_seen_set_dedupes_within_a_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the warning function's RAM view (extraction_config) and the
        # POLICY's RAM view (budget) are patched apart on purpose: a
        # 64 GiB policy RAM with a 40% budget and cap 8 yields a 3.2 GiB
        # per-session limit; x 4 sessions = 12.8 GiB > 8 GiB (half of the
        # 16 GiB warning view) -> the warning MUST fire.
        monkeypatch.setattr(
            "dpl.stg.lib.extraction_config.total_system_memory_bytes",
            lambda: 16 * 1024**3,
        )
        from dpl.budget import policy as budget_policy

        monkeypatch.setattr(
            budget_policy, "total_system_memory_bytes", lambda: 64 * 1024**3
        )
        budget_policy.reset_policy()
        try:
            fake = TestMemoryWarningDedup._FakeLogger()

            def _fake_get_logger(name: str) -> TestMemoryWarningDedup._FakeLogger:
                return fake

            monkeypatch.setattr(run, "get_run_logger", _fake_get_logger)
            settings: dict[str, object] = {"duckdb": {}}
            plan: dict[str, object] = {"worst_case_sessions": 4}
            seen: set[str] = set()
            for _ in range(3):
                run.warn_memory_worst_case(settings, plan, seen)
            assert len(fake.warnings) == 1
            # R-008/AC-006: the applied bound is recorded, deduped like
            # the warning (the hermetic template carries budget 40)
            assert len(fake.infos) == 2
            assert "DuckDB memory bound (T-008)" in fake.infos[0]
            assert "budget 40%" in fake.infos[0]
            # T-008 capacity rule (J-076/DOC-005): demand beside the cap;
            # the hermetic cap is 8 and demand is 2 x 4 = 8 -> not exceeded
            assert "capacity rule" in fake.infos[1]
            assert "DEMAND EXCEEDS CAP" not in fake.infos[1]
            # no seen set (the dry-run path): every call logs both
            fake.warnings.clear()
            fake.infos.clear()
            run.warn_memory_worst_case(settings, plan, None)
            run.warn_memory_worst_case(settings, plan, None)
            assert len(fake.warnings) == 2
            assert len(fake.infos) == 4
        finally:
            budget_policy.reset_policy()

    def test_capacity_line_warns_when_demand_exceeds_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """J-076/DOC-005: the stall configuration (cap below the plan's
        table ceiling x the discipline) is LOUD at runtime, not silent."""
        monkeypatch.setattr(
            "dpl.stg.lib.extraction_config.total_system_memory_bytes",
            lambda: 16 * 1024**3,
        )
        from dpl.budget import policy as budget_policy

        monkeypatch.setattr(
            budget_policy, "total_system_memory_bytes", lambda: 64 * 1024**3
        )
        budget_policy.reset_policy()
        try:
            fake = TestMemoryWarningDedup._FakeLogger()  # pyright: ignore[reportPrivateUsage]
            monkeypatch.setattr(
                run,
                "get_run_logger",
                lambda name: fake,  # type: ignore[reportUnknownLambdaType]
            )
            settings: dict[str, object] = {"duckdb": {}}
            # hermetic cap is 8; demand 1 x 9 = 9 exceeds it -> warn
            # (T-011 B-009: the discipline is 1 — worst 8 would now sit
            # AT the cap, compliant per the ceiling semantics)
            plan: dict[str, object] = {"worst_case_sessions": 9}
            run.warn_memory_worst_case(settings, plan, None)
            capacity = [m for m in fake.infos if "capacity rule" in m]
            assert len(capacity) == 1
            assert "DEMAND EXCEEDS CAP" in capacity[0]
            assert "max_sessions" in capacity[0]
        finally:
            budget_policy.reset_policy()
