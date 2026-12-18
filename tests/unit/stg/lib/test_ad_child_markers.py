# tests/unit/stg/lib/test_ad_child_markers.py
"""T-010 B-002 (J-083) armour — AD MV child tables get their OWN .ready
markers, with identities the OPERATOR DECLARES.

The bug this armours against: MV child tables (``<parent>_<attr>``, from
the master's mv=child policy flags) are published artifacts derived from
the parent's extraction task - they are never CONFIG table entries, so no
marker identity existed for them and the office marker set lacked every
child (owner ruling 2026-12-15: bug to fix, not truthful-absence).

The contract (T-010 DD-002, owner ruling 2026-12-18): the AD pipe yaml
declares, per table, ``child_ids: {<child_table_name>:
<dpl_table_child_id>}`` - the ONE source of child marker identities
(parent identity stays ``dpl_table_id``). Absent ``child_ids`` = no child
markers (truthful absence, never reconstructed). Validation: values share
the parent identity namespace (grammar + cross-pipe uniqueness - covered
in test_dpl_table_id_validation.py); the KEY set must equal the parent's
STRUCTURALLY derived child set (its own mv=child flags) - covered by the
refusal matrix below (orphan / missing / malformed / prefix-sibling trap).

Born pyright-STRICT (ratchet: new files join the strict list same batch).
Hermetic: run_folder_tables stubbed contract-faithfully; no LDAP.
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
from dpl.stg.lib import handoff as hw

RUN = "run_child"
CONN = "ad_main"
FOLDER = "ad-main"
LOAD_DATE = dt.date(2026, 12, 18)


@pytest.fixture
def neutral(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Neutralise the AD extractor env/vault seams (marker-set test pattern)."""
    scratch = ResolvedEnvironment(
        name="development", folder=tmp_path / "config" / "development"
    )

    def _no_secrets() -> None:
        return None

    def _resolve_env() -> ResolvedEnvironment:
        return scratch

    def _pass_init(_e: object) -> None:
        return None

    def _nothing(*a: object) -> None:
        return None

    monkeypatch.setattr(adx, "validate_secrets_layout", _no_secrets)
    monkeypatch.setattr(adx, "resolve_environment", _resolve_env)
    monkeypatch.setattr(adx.pass_mgr, "init", _pass_init)
    monkeypatch.setattr(adx, "validate_master_vs_config", _nothing)
    monkeypatch.setattr(adx, "validate_rules_references", _nothing)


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
    monkeypatch.setattr(dpl_logging, "LOG_DIR", tmp_path)
    return tmp_path


def _ids(directory: Path) -> set[str]:
    found: set[str] = set()
    if not directory.is_dir():
        return found
    for entry in directory.iterdir():
        _conn, dpl_id, _ts = parse_marker_filename(entry.name)
        found.add(dpl_id)
    return found


def _cfg(tables: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "connections": {
            CONN: {
                "type": "ldap",
                "folder": FOLDER,
                "page_size": 5,
                "as_of": "T-0",
            }
        },
        "tables": tables,
    }


def _users_table(child_ids: dict[str, str] | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "connection": CONN,
        "schema": "AD",
        "name": "subd_users",  # config name == master table_name (post-rename)
        "dpl_table_id": "subd_users",
        "search_base": "ou=x",
        "filter": "(objectClass=*)",
        "type": "master",
    }
    if child_ids is not None:
        entry["child_ids"] = child_ids
    return entry


def _master(*, flags: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """One master entry whose flagged columns carry the given policy flags."""
    key = f"{FOLDER}.subd_users".lower()
    return {
        key: {
            "columns": {"objectguid": "utf8", "memberof": "utf8"},
            "flags": flags,
        }
    }


def _fixed_master(master: dict[str, dict[str, Any]]) -> Any:
    """Typed load_schema_master stub factory (strict-zone hygiene)."""

    def _load(_p: object) -> dict[str, dict[str, Any]]:
        return master

    return _load


def _empty_rules(_p: object) -> dict[str, Any]:
    """Typed load_table_rules stub (empty registry)."""
    return {}


def _ok_outcomes_stub() -> Any:
    """Contract-faithful run_folder_tables stub: one extracted outcome for
    'subd_users', invoked through the extractor's on_table_done callback
    exactly as the real pool does in-lane. Shared by every
    extracted-outcome test, so the stub's own lines are covered across
    the class."""

    def _stub(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        cb = kwargs.get("on_table_done")
        outs = [
            {
                "status": "ok",
                "result": adx._build_stats(  # pyright: ignore[reportPrivateUsage]
                    _users_table(), LOAD_DATE, "extracted"
                ),
                "attempts": 1,
            }
        ]
        if cb is not None:
            for oc in outs:
                if oc["status"] == "ok":
                    cb("subd_users", oc["result"])
        return outs

    return _stub


class TestAdChildMarkers:
    """J-083: declared child_ids are the ONE identity source."""

    def test_declared_child_ids_produce_child_markers(
        self,
        neutral: None,
        settings: dict[str, Any],
        log_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """THE armour: the parent AND every DECLARED child carry markers,
        with exactly the identities the operator wrote in the yaml."""
        monkeypatch.setattr(
            adx,
            "load_schema_master",
            _fixed_master(_master(flags={"memberof": {"mv": "child"}})),
        )
        monkeypatch.setattr(adx, "load_table_rules", _empty_rules)
        monkeypatch.setattr(adx, "run_folder_tables", _ok_outcomes_stub())
        cfg = _cfg(
            [_users_table(child_ids={"subd_users_memberof": "subd_users_memberof"})]
        )
        ctx = adx.prepare_run(cfg, settings)
        adx.extract_folder(ctx, cfg, settings, LOAD_DATE, FOLDER, run_id=RUN)
        assert _ids(hw.marker_dir(RUN)) == {"subd_users", "subd_users_memberof"}

    def test_absent_child_ids_emits_no_child_markers(
        self,
        neutral: None,
        settings: dict[str, Any],
        log_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Absence is truthful (DD-002 rule 4): the master HAS mv=child
        flags, the yaml declares nothing -> only the parent is marked.
        No silent reconstruction - the J-083 lesson."""
        monkeypatch.setattr(
            adx,
            "load_schema_master",
            _fixed_master(_master(flags={"memberof": {"mv": "child"}})),
        )
        monkeypatch.setattr(adx, "load_table_rules", _empty_rules)
        monkeypatch.setattr(adx, "run_folder_tables", _ok_outcomes_stub())
        cfg = _cfg([_users_table()])
        ctx = adx.prepare_run(cfg, settings)
        adx.extract_folder(ctx, cfg, settings, LOAD_DATE, FOLDER, run_id=RUN)
        assert _ids(hw.marker_dir(RUN)) == {"subd_users"}

    def test_failed_parent_emits_no_markers(
        self,
        neutral: None,
        settings: dict[str, Any],
        log_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Truthful absence survives: a failed table emits NOTHING - the
        child set dies with its parent (the unit published nothing)."""
        monkeypatch.setattr(
            adx,
            "load_schema_master",
            _fixed_master(_master(flags={"memberof": {"mv": "child"}})),
        )
        monkeypatch.setattr(adx, "load_table_rules", _empty_rules)

        def _stub(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return [{"status": "failed", "error": "boom", "attempts": 1}]

        monkeypatch.setattr(adx, "run_folder_tables", _stub)
        cfg = _cfg(
            [_users_table(child_ids={"subd_users_memberof": "subd_users_memberof"})]
        )
        ctx = adx.prepare_run(cfg, settings)
        adx.extract_folder(ctx, cfg, settings, LOAD_DATE, FOLDER, run_id=RUN)
        assert _ids(hw.marker_dir(RUN)) == set()


class TestChildIdsRefusalMatrix:
    """AC-002: the structural refusals name the offender loudly."""

    def test_orphan_key_refused(
        self,
        neutral: None,
        settings: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A declared key with no mv=child flag behind it is an orphan."""
        monkeypatch.setattr(
            adx,
            "load_schema_master",
            _fixed_master(_master(flags={"memberof": {"mv": "child"}})),
        )
        monkeypatch.setattr(adx, "load_table_rules", _empty_rules)
        cfg = _cfg(
            [
                _users_table(
                    child_ids={
                        "subd_users_memberof": "subd_users_memberof",
                        "subd_users_bogus": "subd_users_bogus",
                    }
                )
            ]
        )
        with pytest.raises(ValueError, match="orphan"):
            adx.prepare_run(cfg, settings)

    def test_missing_key_refused_names_the_attribute(
        self,
        neutral: None,
        settings: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The master flags TWO mv=child attributes; declaring only one
        is a partial declaration - refused, naming the attribute."""
        monkeypatch.setattr(
            adx,
            "load_schema_master",
            _fixed_master(
                _master(
                    flags={
                        "memberof": {"mv": "child"},
                        "proxyaddresses": {"mv": "child"},
                    }
                )
            ),
        )
        monkeypatch.setattr(adx, "load_table_rules", _empty_rules)
        cfg = _cfg(
            [_users_table(child_ids={"subd_users_memberof": "subd_users_memberof"})]
        )
        with pytest.raises(ValueError, match="proxyaddresses"):
            adx.prepare_run(cfg, settings)

    def test_malformed_child_ids_refused(
        self,
        neutral: None,
        settings: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A non-mapping child_ids refuses, naming the table."""
        monkeypatch.setattr(
            adx,
            "load_schema_master",
            _fixed_master(_master(flags={"memberof": {"mv": "child"}})),
        )
        monkeypatch.setattr(adx, "load_table_rules", _empty_rules)
        cfg = _cfg([_users_table()])
        cfg["tables"][0]["child_ids"] = ["subd_users_memberof"]  # type: ignore[assignment]
        with pytest.raises(ValueError, match="must be a mapping"):
            adx.prepare_run(cfg, settings)

    def test_prefix_sibling_trap_cannot_misfire(
        self,
        neutral: None,
        settings: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """T-010-DD-004's trap: a parent whose name prefixes a sibling's.
        Structural parentage (flags) resolves it; lexical prefix scanning
        would have misfired. Two sibling parents each declare exactly
        their OWN flagged children - prepare_run must not refuse."""
        master = _master(flags={"memberof": {"mv": "child"}})
        sibling_key = f"{FOLDER}.subd_users_groups".lower()
        master[sibling_key] = {
            "columns": {"objectguid": "utf8", "member": "utf8"},
            "flags": {"member": {"mv": "child"}},
        }
        monkeypatch.setattr(adx, "load_schema_master", _fixed_master(master))
        monkeypatch.setattr(adx, "load_table_rules", _empty_rules)

        sibling = _users_table(
            child_ids={"subd_users_groups_member": "subd_users_groups_member"}
        )
        sibling["name"] = "subd_users_groups"
        sibling["dpl_table_id"] = "subd_users_groups"
        cfg = _cfg(
            [
                _users_table(child_ids={"subd_users_memberof": "subd_users_memberof"}),
                sibling,
            ]
        )
        ctx = adx.prepare_run(cfg, settings)  # must NOT refuse
        assert [t["name"] for t in ctx["by_folder"][FOLDER]] == [
            "subd_users",
            "subd_users_groups",
        ]
