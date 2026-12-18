# tests/unit/stg/lib/test_handoff_marker_set.py
"""T-006 B-003: AC-001 - the marker set IS the successfully-extracted
table set (oracle AND ad pipes).

Wiring test over the legacy extractors' bare-dict signatures, born
pyright-STRICT (reviewer finding G1-TEST-002, B-003: the strict-zone
exemption rationale was contradicted by house practice ONE FILE AWAY -
test_oracle_to_stg_wiring.py is a strict-zone wiring test over the same
legacy family and is pyright-clean). The precedent pattern is followed
exactly: typed named stubs, inline `# pyright: ignore[reportPrivateUsage]`
for the private _build_stats calls. AC-008 holds literally.

The proof: run_folder_tables is stubbed to report mixed outcomes
(extracted / paused / failed); the handoff folder must contain exactly
the extracted tables' markers - truthful absence for everything else
(R-001: failed or paused emits NO marker).

T-010 B-001 (J-082): the stubs are CONTRACT-FAITHFUL - they invoke the
extractor's on_table_done callback for every ok outcome, exactly as the
real run_folder_tables does in-lane; the marker-set assertions below now
prove the callback wiring, not a post-hoc loop.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

import dpl.logging as dpl_logging
from dpl.common.handoff import parse_marker_filename
from dpl.env.environment import ResolvedEnvironment
from dpl.stg.extractors import ad_to_stg as adx
from dpl.stg.extractors import oracle_to_stg as orx
from dpl.stg.lib import handoff as hw


@pytest.fixture
def neutral(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Neutralise the extractor env/vault/registry seams (test_schedule_decider pattern)."""
    scratch = ResolvedEnvironment(
        name="development", folder=tmp_path / "config" / "development"
    )

    def _no_secrets() -> None:
        return None

    def _resolve_env() -> ResolvedEnvironment:
        return scratch

    def _pass_init(_e: object) -> None:
        return None

    def _empty_dict(_p: object) -> dict[str, Any]:
        return {}

    def _nothing(*a: object) -> None:
        return None

    def _ad_master(_p: object) -> dict[str, dict[str, Any]]:
        """T-010 B-002 (J-083): the AD extractor's structural child_ids
        validation reads the master, so the fixture must serve a real entry
        for the test's table. Child marker identities are YAML-DECLARED
        (`child_ids`) - the master drives structural validation only; with
        no mv flags here, parent-only markers are the truthful set."""
        return {"ad-main.subd-users": {"columns": {}, "flags": {}}}

    for mod in (orx, adx):
        monkeypatch.setattr(mod, "validate_secrets_layout", _no_secrets)
        monkeypatch.setattr(mod, "resolve_environment", _resolve_env)
        monkeypatch.setattr(mod.pass_mgr, "init", _pass_init)
        monkeypatch.setattr(mod, "load_schema_master", _empty_dict)
        monkeypatch.setattr(mod, "validate_master_vs_config", _nothing)
        monkeypatch.setattr(mod, "load_table_rules", _empty_dict)
        monkeypatch.setattr(mod, "validate_rules_references", _nothing)
    monkeypatch.setattr(adx, "load_schema_master", _ad_master)


@pytest.fixture
def settings(tmp_path: Path) -> dict[str, Any]:
    return {
        "paths": {
            "runs_root": str(tmp_path / "runs"),
            "landing_root": str(tmp_path / "land"),
        }
    }


@pytest.fixture
def log_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the logging root at a tmp dir for the duration of a test."""
    monkeypatch.setattr(dpl_logging, "LOG_DIR", tmp_path)
    return tmp_path


def _marker_ids(directory: Path) -> set[str]:
    """The DPL TABLE ID set of the parseable markers in a directory."""
    ids: set[str] = set()
    for entry in sorted(directory.iterdir()):
        _conn, dpl_id, _ts = parse_marker_filename(entry.name)
        ids.add(dpl_id)
    return ids


def _mixed_oracle_outcomes(
    tables: list[dict[str, Any]], load_date: dt.date
) -> list[dict[str, Any]]:
    """Stub outcomes: tables 0-1 extracted, table 2 paused, table 3 failed."""
    outcomes: list[dict[str, Any]] = []
    for i, t in enumerate(tables):
        if i == 2:
            outcomes.append(
                {
                    "status": "ok",
                    "result": orx._build_stats(  # pyright: ignore[reportPrivateUsage]
                        t, load_date, "paused"
                    ),
                    "attempts": 1,
                }
            )
        elif i == 3:
            outcomes.append({"status": "failed", "error": "boom", "attempts": 1})
        else:
            outcomes.append(
                {
                    "status": "ok",
                    "result": orx._build_stats(  # pyright: ignore[reportPrivateUsage]
                        t, load_date, "extracted"
                    ),
                    "attempts": 1,
                }
            )
    return outcomes


def _mixed_ad_outcomes(
    tables: list[dict[str, Any]], load_date: dt.date
) -> list[dict[str, Any]]:
    """Stub outcomes: first table extracted, second failed."""
    return [
        {
            "status": "ok",
            "result": adx._build_stats(  # pyright: ignore[reportPrivateUsage]
                tables[0], load_date, "extracted"
            ),
            "attempts": 1,
        },
        {"status": "failed", "error": "boom", "attempts": 1},
    ]


class TestMarkerSetEqualsExtractedSet:
    """AC-001: the marker set IS the successfully-extracted table set."""

    def test_oracle_pipe(
        self,
        neutral: None,
        settings: dict[str, Any],
        log_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg: dict[str, Any] = {
            "connections": {
                "ora_db": {
                    "type": "oracle",
                    "folder": "stg",
                    "retries": 1,
                    "retry_backoff_seconds": 1,
                    "as_of": "T-0",
                }
            },
            "tables": [
                {
                    "connection": "ora_db",
                    "schema": "STG",
                    "name": "T1",
                    "dpl_table_id": "t1",
                    "query": "SELECT 1 FROM STG.T1",
                    "type": "master",
                },
                {
                    "connection": "ora_db",
                    "schema": "STG",
                    "name": "T2",
                    "dpl_table_id": "t2",
                    "query": "SELECT 1 FROM STG.T2",
                    "type": "transaction",
                    "window_days": 3,
                },
                {
                    "connection": "ora_db",
                    "schema": "STG",
                    "name": "T3",
                    "dpl_table_id": "t3",
                    "query": "SELECT 1 FROM STG.T3",
                    "type": "master",
                },
                {
                    "connection": "ora_db",
                    "schema": "STG",
                    "name": "T4",
                    "dpl_table_id": "t4",
                    "query": "SELECT 1 FROM STG.T4",
                    "type": "master",
                },
            ],
            "transforms": {},
        }
        load_date = dt.date(2026, 12, 12)
        ctx = orx.prepare_run(cfg, settings)

        def _stub(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            outs = _mixed_oracle_outcomes(cfg["tables"], load_date)
            cb = kwargs.get("on_table_done")
            if cb is not None:
                for i, oc in enumerate(outs):
                    if oc["status"] == "ok":
                        cb(cfg["tables"][i]["name"], oc["result"])
            return outs

        monkeypatch.setattr(orx, "run_folder_tables", _stub)
        env = orx.extract_folder(ctx, cfg, settings, load_date, "stg", run_id="run_x")
        assert env["tables_extracted"] == 2
        # the marker set IS the extracted set - paused/failed emit NOTHING
        assert _marker_ids(hw.marker_dir("run_x")) == {"t1", "t2"}

    def test_ad_pipe(
        self,
        neutral: None,
        settings: dict[str, Any],
        log_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg: dict[str, Any] = {
            "connections": {
                "ad_main": {
                    "type": "ldap",
                    "folder": "ad-main",
                    "page_size": 5,
                    "as_of": "T-0",
                }
            },
            "tables": [
                {
                    "connection": "ad_main",
                    "schema": "AD",
                    "name": "subd-users",
                    "dpl_table_id": "subd_users",
                    "search_base": "ou=x",
                    "filter": "(objectClass=*)",
                    "type": "master",
                },
                {
                    "connection": "ad_main",
                    "schema": "AD",
                    "name": "subd-groups",
                    "dpl_table_id": "subd_groups",
                    "search_base": "ou=x",
                    "filter": "(objectClass=*)",
                    "type": "master",
                },
            ],
        }
        load_date = dt.date(2026, 12, 12)
        ctx = adx.prepare_run(cfg, settings)

        def _stub(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            outs = _mixed_ad_outcomes(cfg["tables"], load_date)
            cb = kwargs.get("on_table_done")
            if cb is not None:
                for i, oc in enumerate(outs):
                    if oc["status"] == "ok":
                        cb(cfg["tables"][i]["name"], oc["result"])
            return outs

        monkeypatch.setattr(adx, "run_folder_tables", _stub)
        env = adx.extract_folder(
            ctx, cfg, settings, load_date, "ad-main", run_id="run_x"
        )
        assert env["tables_extracted"] == 1
        assert _marker_ids(hw.marker_dir("run_x")) == {"subd_users"}
