"""PT-048 B3 tests: run.py wiring helpers + staging README invariant.

J-040 (2026-11-29): the scope helper was rewritten to derive FOLDER
names from real pipe yamls - the old version returned pipe.name (the
yaml stem) which never matched the folder keys the writers use. These
tests pin the contract with realistic pipe shapes: any future helper
that drifts back to yaml-stem keys fails here.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import dpl.wrapper.run as run_mod
from dpl.wrapper.run import _ensure_staging_readme, _stg_folders_in_scope


def _pipe(monkeypatch, name: str, conns: dict, tables: list[dict]):
    """A pipe whose load_config() returns the REAL config shape."""
    cfg = {"connections": conns, "tables": tables}
    monkeypatch.setattr(
        run_mod, "load_config", lambda path, schema, _cfg=cfg: _cfg
    )
    return SimpleNamespace(
        name=name,
        path=f"<env>/extractors/{name}.yaml",
        connector={"schema": "<schema>"},
    )


def test_scope_full_run_uses_folders(monkeypatch):
    """The J-040 contract: keys are provisioned per FOLDER, not stem."""
    p = _pipe(
        monkeypatch,
        "ad_to_stg",  # yaml stem - must NEVER appear in the result
        {"ad_bmoman": {"folder": "ad-bmoman"}},
        [{"name": "bmoman-users", "connection": "ad_bmoman"}],
    )
    assert _stg_folders_in_scope([p], None, None) == ["ad-bmoman"]


def test_scope_multi_folder_pipe(monkeypatch):
    """One pipe serving several folders keys each folder separately."""
    p = _pipe(
        monkeypatch,
        "oracle_to_stg",
        {
            "ora_a": {"folder": "ora-fa"},
            "ora_b": {"folder": "ora-fb"},
        },
        [
            {"name": "t1", "connection": "ora_a"},
            {"name": "t2", "connection": "ora_b"},
        ],
    )
    assert _stg_folders_in_scope([p], None, None) == ["ora-fa", "ora-fb"]


def test_scope_connection_only_maps_to_folder(monkeypatch):
    p = _pipe(
        monkeypatch,
        "ad_to_stg",
        {"ad_bmoman": {"folder": "ad-bmoman"}},
        [{"name": "bmoman-users", "connection": "ad_bmoman"}],
    )
    assert _stg_folders_in_scope([p], "ad_bmoman", None) == ["ad-bmoman"]
    # unknown connection: nothing to provision
    assert _stg_folders_in_scope([p], "nope", None) == []


def test_scope_tables_intersect_by_folder(monkeypatch):
    p = _pipe(
        monkeypatch,
        "oracle_to_stg",
        {
            "ora_a": {"folder": "ora-fa"},
            "ora_b": {"folder": "ora-fb"},
        },
        [
            {"name": "t1", "connection": "ora_a"},
            {"name": "t2", "connection": "ora_b"},
        ],
    )
    assert _stg_folders_in_scope([p], None, ["t2"]) == ["ora-fb"]
    assert _stg_folders_in_scope([p], None, ["t1", "t2"]) == ["ora-fa", "ora-fb"]
    assert _stg_folders_in_scope([p], None, ["nope"]) == []


def test_scope_tableless_folder_grows_no_key(monkeypatch):
    """A connection with no surviving tables must not be provisioned."""
    p = _pipe(
        monkeypatch,
        "oracle_to_stg",
        {"ora_a": {"folder": "ora-fa"}, "ora_idle": {"folder": "ora-idle"}},
        [{"name": "t1", "connection": "ora_a"}],
    )
    assert _stg_folders_in_scope([p], None, None) == ["ora-fa"]


def test_scope_invalid_config_raises(monkeypatch):
    p = SimpleNamespace(
        name="bad", path="<env>/extractors/bad.yaml", connector={"schema": "x"}
    )
    monkeypatch.setattr(run_mod, "load_config", lambda *a, **k: None)
    with pytest.raises(ValueError, match="failed validation"):
        _stg_folders_in_scope([p], None, None)


def test_readme_created_once_never_overwritten(tmp_path: Path) -> None:
    landing = tmp_path / "landing"
    _ensure_staging_readme(landing)
    first = (landing / "README.md").read_text(encoding="utf-8")
    assert "DO NOT hand-delete" in first
    assert "PERMANENTLY unreadable" in first  # the act-fast warning made it in

    # operator customizes; the next run must not touch it
    (landing / "README.md").write_text("custom operator text", encoding="utf-8")
    _ensure_staging_readme(landing)
    assert (landing / "README.md").read_text(encoding="utf-8") == "custom operator text"
