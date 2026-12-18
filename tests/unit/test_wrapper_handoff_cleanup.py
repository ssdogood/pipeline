# tests/unit/test_wrapper_handoff_cleanup.py
"""T-006 B-004: AC-004 - the wrapper's exit funnel prunes the current
run's handoff folder on EVERY normal exit path, siblings untouched.

B-003 proved the marker set (what gets emitted at the publish-verified
moment); this file proves the close (what gets removed at run end):
the funnel's three normal exit paths - success (0), partial failure (1),
history failure (2) - each leave the current run's handoff folder GONE
while sibling run folders survive untouched (T6-05: cleanup at run
close, ONE generation ever; cleanup is NOT evidence of table success -
it runs whatever the exit code). A killed process performs no cleanup
at all - debris by design, owned by the deferred ops sweep; that path
is untestable in-process and out of scope here. The exit-3 paths are
out of scope too: all of them precede extraction, so no marker folder
can exist for them (G1-DOC-002: the cause is pre-extraction, not
run_id absence - four of those paths post-date run_id creation).

The world is hermetic end-to-end: DPL_HOME points at a tmp home built
the way the suite builds every world; ALL THREE LOG_DIR bindings are
redirected (core, run_context, and the package re-export) so the marker
root AND the per-run log folder land in tmp - no machine-state leakage
(the J-068 lesson, applied test-local); the environment-owned seams
(vault layout, pass_mgr init, stg key bin, email notifier, and the
extractor-side registry seams) are neutralised - the marker-set test's
neutral fixture precedent; the history DB carries the real schema
(init_db - the fresh_db pattern). The extractor's live seam
(run_folder_tables) is stubbed per exit path; prepare_run is spied ONLY
to capture the run_id main() generates (the spy delegates to the real
function); each test proves the emission itself happened during the run
(the run log's marker line - the anti-vacuity guarantee).

Wiring test over the legacy extractor's bare-dict signatures, born
pyright-STRICT (the ratchet convention): typed named stubs, inline
trailing `# pyright: ignore[reportPrivateUsage]` for the private
_build_stats calls - the test_handoff_marker_set.py precedent, followed
exactly.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

import dpl.logging as dpl_logging
import dpl.logging.core as logging_core
import dpl.logging.run_context as logging_run_context
from dpl.history.history_db import init_db
from dpl.stg.extractors import oracle_to_stg as orx
from dpl.wrapper import run

REPO_ROOT = Path(__file__).resolve().parents[2]

PIPE = "cleanup_pipe"
SIBLING_RUN_ID = "run_19700101_000000"
SIBLING_MARKER = "sibling_conn.t_sibling.20260101T000000Z.ready"


def _ora_conn(folder: str) -> dict[str, Any]:
    """One structurally-valid oracle connection: REPLACE_ME placeholders
    pass structural validation and fail at connect time - which the
    stubbed run_folder_tables never reaches (the _minimal_world shape,
    test_wrapper_main_smoke.py precedent)."""
    return {
        "type": "oracle",
        "schema": "auto",
        "host": "REPLACE_ME_HOST",
        "port": 1521,
        "service": "REPLACE_ME_SERVICE",
        "folder": folder,
        "users": {"ora_user": {"credential_ref": "oracle.stg_pass"}},
        "table_concurrency": 2,
        "retries": 3,
        "retry_backoff_seconds": 30,
    }


def _table(name: str, dpl_id: str, conn: str) -> dict[str, Any]:
    """One structurally-valid table entry: the dpl_table_id grammar is
    the contract's (T6-11), so Tier-1's validate_dpl_table_ids passes."""
    return {
        "connection": conn,
        "schema": "STG",
        "name": name,
        "dpl_table_id": dpl_id,
        "query": f"SELECT 1 FROM STG.{name}",
        "type": "master",
    }


def _neutralise(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise the environment-owned seams the real run path walks:
    the vault layout check, the pass_mgr vault init, the stg key bin,
    the email notifier (FR-17: email is never fatal - and never part of
    this file's concern), and the extractor-side registry seams (schema
    master / table rules - the test_handoff_marker_set.py neutral fixture
    precedent; the smoke world's dry-run never reaches prepare_run, so
    this file owns that seam for the real path)."""

    def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    def _empty_dict(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(run, "validate_secrets_layout", _noop)
    monkeypatch.setattr("dpl.secrets.init", _noop)
    monkeypatch.setattr("dpl.secrets.stg_keys.init", _noop)
    monkeypatch.setattr("dpl.secrets.stg_keys.provision", _noop)
    monkeypatch.setattr(run, "_notify", _noop)
    monkeypatch.setattr(orx, "validate_secrets_layout", _noop)
    monkeypatch.setattr(orx, "load_schema_master", _empty_dict)
    monkeypatch.setattr(orx, "validate_master_vs_config", _noop)
    monkeypatch.setattr(orx, "load_table_rules", _empty_dict)
    monkeypatch.setattr(orx, "validate_rules_references", _noop)


@pytest.fixture
def log_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Redirect ALL THREE LOG_DIR bindings (core, run_context, package)
    so the marker root AND the per-run log folder land in tmp - hermetic
    by construction (attribute access at call time; the AC-007 seam)."""
    target = tmp_path / "logs"
    monkeypatch.setattr(logging_core, "LOG_DIR", target)
    monkeypatch.setattr(logging_run_context, "LOG_DIR", target)
    monkeypatch.setattr(dpl_logging, "LOG_DIR", target)
    return target


@pytest.fixture
def run_ids(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spy the oracle extractor's prepare_run to capture the run_id
    main() generates (the wrapper passes it as a kwarg; the spy
    delegates to the real function - the world is otherwise untouched)."""
    captured: list[str] = []
    real_prepare_run = orx.prepare_run

    def _spy(
        cfg: dict[str, Any], settings: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        captured.append(str(kwargs.get("run_id", "-")))
        return real_prepare_run(cfg, settings, **kwargs)

    monkeypatch.setattr(orx, "prepare_run", _spy)
    return captured


def _world(
    tmp_path: Path,
    connections: dict[str, dict[str, Any]],
    tables: list[dict[str, Any]],
    history_db: Path,
) -> Path:
    """Build the hermetic wrapper world: valid registry + pipe markup,
    absolute tmp paths (the J-068 lesson: never relative), and a minimal
    wrapper profile - extract + update_history only (the funnel under
    test is exit-code-identical whatever the step list)."""
    home = tmp_path / "home"
    env_dir = home / "config" / "development" / "stg"
    env_dir.mkdir(parents=True)
    (home / "config" / "environment.yaml").write_text(
        "environment: development\n", encoding="utf-8"
    )
    (home / "config" / "development" / "run.yaml").write_text(
        f"pipes:\n  - {PIPE}\n", encoding="utf-8"
    )
    (env_dir / f"{PIPE}.yaml").write_text(
        yaml.safe_dump(
            {"transforms": {}, "tables": tables, "connections": connections},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    settings = yaml.safe_load(
        (REPO_ROOT / "config" / "_templates" / "settings.yaml").read_text(
            encoding="utf-8"
        )
    )
    paths = settings["paths"]
    paths["landing_root"] = str(tmp_path / "landing")
    paths["scratch_root"] = str(tmp_path / "scratch")
    paths["history_db"] = str(history_db)
    (home / "config" / "development" / "settings.yaml").write_text(
        yaml.safe_dump(settings, sort_keys=False), encoding="utf-8"
    )
    (home / "config" / "development" / "wrapper.yaml").write_text(
        yaml.safe_dump(
            {
                "retention": {"landing_days": 10, "manifest_days": 90},
                "run_id": {"prefix": "run_", "ts_format": "%Y%m%d_%H%M%S"},
                "profiles": {
                    "b004": {
                        "steps": [
                            {"name": "extract", "force": False},
                            {"name": "update_history"},
                        ]
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return home


def _outcomes_stub(
    tables_by_folder: dict[str, list[dict[str, Any]]],
    failed_folders: frozenset[str] = frozenset(),
) -> Callable[..., list[dict[str, Any]]]:
    """The extractor's live seam, stubbed per exit path: a stubbed
    run_folder_tables reports the outcome the test needs (all-extracted;
    or folder-level failure for the partial-failure path). Outcomes are
    POSITIONAL with the folder's tables - extract_folder zips them."""

    def _stub(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        folder = str(args[0])
        if folder in failed_folders:
            raise RuntimeError(f"folder '{folder}' failed (B-004 test stub)")
        load_date = dt.date.today()
        tables = tables_by_folder[folder]
        outs = [
            {
                "status": "ok",
                "result": orx._build_stats(  # pyright: ignore[reportPrivateUsage]
                    t, load_date, "extracted"
                ),
                "attempts": 1,
            }
            for t in tables
        ]
        # T-010 B-001 (J-082): contract-faithful - the real
        # run_folder_tables invokes on_table_done in-lane per ok task.
        cb = kwargs.get("on_table_done")
        if cb is not None:
            for t, oc in zip(tables, outs):
                if oc["status"] == "ok":
                    cb(t["name"], oc["result"])
        return outs

    return _stub


def _seed_sibling(log_root: Path) -> Path:
    """A sibling run's handoff folder with one marker - it must survive
    the current run's close cleanup untouched. Returns the handoff root."""
    sibling_dir = log_root / "handoff" / SIBLING_RUN_ID / "stg-trf"
    sibling_dir.mkdir(parents=True)
    (sibling_dir / SIBLING_MARKER).write_bytes(b"")
    return log_root / "handoff"


def _assert_emitted_during_run(log_root: Path, run_ids: list[str]) -> None:
    """The real extractor hook emitted DURING the run: the per-run log
    carries the marker line(s) (NFR-005 observability). This is the
    anti-vacuity guarantee for the folder assertions: the thing the
    funnel removes provably existed while the run was live."""
    run_log = (log_root / "runs" / run_ids[0] / "run.log").read_text(encoding="utf-8")
    assert "ready marker" in run_log


class TestExitFunnelPrunesCurrentRunFolder:
    """AC-004: every normal exit path removes the current run's handoff
    folder; sibling run folders are untouched."""

    def test_success_exit_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        log_root: Path,
        run_ids: list[str],
    ) -> None:
        """Exit 0 (success): the markers the real extractor hook emitted
        during the run are gone at close."""
        history_db = tmp_path / "history" / "dpl_history.db"
        init_db(history_db)  # the real schema (the fresh_db pattern)
        tables = [_table("T1", "t1", "ora_a"), _table("T2", "t2", "ora_a")]
        home = _world(tmp_path, {"ora_a": _ora_conn("fa")}, tables, history_db)
        monkeypatch.setenv("DPL_HOME", str(home))
        _neutralise(monkeypatch)
        monkeypatch.setattr(orx, "run_folder_tables", _outcomes_stub({"fa": tables}))
        handoff = _seed_sibling(log_root)

        assert run.main(["--profile", "b004"]) == run.EXIT_OK
        assert len(run_ids) == 1 and run_ids[0].startswith("run_")
        _assert_emitted_during_run(log_root, run_ids)
        assert not (handoff / run_ids[0]).exists()
        assert sorted(p.name for p in handoff.iterdir()) == [SIBLING_RUN_ID]
        assert (handoff / SIBLING_RUN_ID / "stg-trf" / SIBLING_MARKER).exists()

    def test_partial_failure_exit_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        log_root: Path,
        run_ids: list[str],
    ) -> None:
        """Exit 1 (partial failure): one folder fails at the extractor
        seam; the healthy folder's markers existed during the run and are
        gone at close. The history DB carries the schema: exit precedence
        2 > 1 must NOT mask the extraction failure with a history error."""
        history_db = tmp_path / "history" / "dpl_history.db"
        init_db(history_db)
        tables_a = [_table("T1", "t1", "ora_a")]
        tables_b = [_table("T2", "t2", "ora_b")]
        home = _world(
            tmp_path,
            {"ora_a": _ora_conn("fa"), "ora_b": _ora_conn("fb")},
            tables_a + tables_b,
            history_db,
        )
        monkeypatch.setenv("DPL_HOME", str(home))
        _neutralise(monkeypatch)
        monkeypatch.setattr(
            orx,
            "run_folder_tables",
            _outcomes_stub({"fa": tables_a}, failed_folders=frozenset({"fb"})),
        )
        handoff = _seed_sibling(log_root)

        assert run.main(["--profile", "b004"]) == run.EXIT_EXTRACT
        assert len(run_ids) == 1 and run_ids[0].startswith("run_")
        _assert_emitted_during_run(log_root, run_ids)
        assert not (handoff / run_ids[0]).exists()
        assert sorted(p.name for p in handoff.iterdir()) == [SIBLING_RUN_ID]
        assert (handoff / SIBLING_RUN_ID / "stg-trf" / SIBLING_MARKER).exists()

    def test_history_failure_exit_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        log_root: Path,
        run_ids: list[str],
    ) -> None:
        """Exit 2 (history failure): the history_db path points at a
        DIRECTORY, so the real sqlite gatekeeper raises on every open -
        no seam patching for this path. The markers the successful
        extraction emitted are STILL pruned at close: cleanup is not
        evidence of table success (T6-05)."""
        blocked_history = tmp_path / "blocked_history"
        blocked_history.mkdir()  # sqlite cannot open a directory: DbError
        tables = [_table("T1", "t1", "ora_a")]
        home = _world(tmp_path, {"ora_a": _ora_conn("fa")}, tables, blocked_history)
        monkeypatch.setenv("DPL_HOME", str(home))
        _neutralise(monkeypatch)
        monkeypatch.setattr(orx, "run_folder_tables", _outcomes_stub({"fa": tables}))
        handoff = _seed_sibling(log_root)

        assert run.main(["--profile", "b004"]) == run.EXIT_HISTORY
        assert len(run_ids) == 1 and run_ids[0].startswith("run_")
        _assert_emitted_during_run(log_root, run_ids)
        assert not (handoff / run_ids[0]).exists()
        assert sorted(p.name for p in handoff.iterdir()) == [SIBLING_RUN_ID]
        assert (handoff / SIBLING_RUN_ID / "stg-trf" / SIBLING_MARKER).exists()


class TestRunContextTeardownFunnel:
    """T-007 (J-069; owner ruling T007-BR-001): the try/finally around
    main()'s post-attach body detaches the run's logging handlers on
    EVERY normal exit path (0/1/2) - the same funnel the prune tests
    above drive. Pre-fix these fail: each main() call left 5 handlers
    (master + 4 areas) on the root "dpl" logger for the life of the
    process. The four early EXIT_CONFIG refusals are pinned in
    test_wrapper_main_smoke.py (TestRunContextTeardown)."""

    @staticmethod
    def _tagged_run_handlers() -> int:
        return sum(
            1
            for h in logging.getLogger("dpl").handlers
            if getattr(h, "_dpl_run_id", None)
        )

    def test_success_exit_detaches_run_handlers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        log_root: Path,
        run_ids: list[str],
    ) -> None:
        """Exit 0: the run's handlers are gone at close, AND the run
        files are complete (T007-AUDIT-001: R-004 clause 2 / AC-004 —
        proof, not argument)."""
        history_db = tmp_path / "history" / "dpl_history.db"
        init_db(history_db)
        tables = [_table("T1", "t1", "ora_a"), _table("T2", "t2", "ora_a")]
        home = _world(tmp_path, {"ora_a": _ora_conn("fa")}, tables, history_db)
        monkeypatch.setenv("DPL_HOME", str(home))
        _neutralise(monkeypatch)
        monkeypatch.setattr(orx, "run_folder_tables", _outcomes_stub({"fa": tables}))

        assert run.main(["--profile", "b004"]) == run.EXIT_OK
        assert len(run_ids) == 1 and run_ids[0].startswith("run_")
        assert self._tagged_run_handlers() == 0
        # T007-AUDIT-001 (R-004 clause 2 / AC-004): the done line is the
        # run's LAST record - written inside the try before the finally
        # tears the handlers down; the teardown must never truncate it.
        run_log = (log_root / "runs" / run_ids[0] / "run.log").read_text(
            encoding="utf-8"
        )
        assert "wrapper done" in run_log, (
            "R-004: run files must be complete after the close - the done "
            "line is the run's last record (T007-AUDIT-001)"
        )

    def test_partial_failure_exit_detaches_run_handlers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        log_root: Path,
        run_ids: list[str],
    ) -> None:
        """Exit 1: same funnel - handlers gone whatever the exit code."""
        history_db = tmp_path / "history" / "dpl_history.db"
        init_db(history_db)
        tables_a = [_table("T1", "t1", "ora_a")]
        tables_b = [_table("T2", "t2", "ora_b")]
        home = _world(
            tmp_path,
            {"ora_a": _ora_conn("fa"), "ora_b": _ora_conn("fb")},
            tables_a + tables_b,
            history_db,
        )
        monkeypatch.setenv("DPL_HOME", str(home))
        _neutralise(monkeypatch)
        monkeypatch.setattr(
            orx,
            "run_folder_tables",
            _outcomes_stub({"fa": tables_a}, failed_folders=frozenset({"fb"})),
        )

        assert run.main(["--profile", "b004"]) == run.EXIT_EXTRACT
        assert len(run_ids) == 1 and run_ids[0].startswith("run_")
        assert self._tagged_run_handlers() == 0

    def test_history_failure_exit_detaches_run_handlers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        log_root: Path,
        run_ids: list[str],
    ) -> None:
        """Exit 2: same funnel - handlers gone whatever the exit code."""
        blocked_history = tmp_path / "blocked_history"
        blocked_history.mkdir()
        tables = [_table("T1", "t1", "ora_a")]
        home = _world(tmp_path, {"ora_a": _ora_conn("fa")}, tables, blocked_history)
        monkeypatch.setenv("DPL_HOME", str(home))
        _neutralise(monkeypatch)
        monkeypatch.setattr(orx, "run_folder_tables", _outcomes_stub({"fa": tables}))

        assert run.main(["--profile", "b004"]) == run.EXIT_HISTORY
        assert len(run_ids) == 1 and run_ids[0].startswith("run_")
        assert self._tagged_run_handlers() == 0
