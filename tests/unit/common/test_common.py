"""Unit tests for the dissolved dpl.lib.common pieces (ported from embedded smoke tests).

Provenance: these were the _smoke_* functions that used to live at the
dpl.secrets.layout (moved at T-002 B-007b), run manually via
Moved at T-002 B-007b; pieces now live in common/contract, env/loader,
stg/lib/registry, stg/lib/layout, secrets/layout.
fixtures never ship inside the production wheel. Assertions are
unchanged; only the harness changed: pytest's tmp_path replaces the
hand-rolled TemporaryDirectory, and print("[PASS] ...") lines were
dropped (pytest's own report replaces them).

One deliberate improvement: the prune tests originally used hard-coded
dates (2026-01-01 / 2026-10-17). The "recent" date was about to fall
outside its 30-day window and fail the test on a calendar technicality,
so both prune tests now compute their dates relative to date.today().

Run with:  pytest tests/unit/common/test_common.py -v
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
import yaml
from schema import SchemaError

import dpl.secrets.layout as common_layout  # validate_secrets_layout home
from dpl.common.contract import (
    landing_dir,
    make_run_id,
    runs_dir,
)
from dpl.env.loader import SETTINGS_SCHEMA, load_config, load_settings
from dpl.stg.lib.layout import (
    clean_scratch,
    prune_old_landing,
    prune_old_runs,
    write_manifest,
)
from dpl.stg.lib.registry import (
    load_schema_master,
    read_pending,
    reconcile_pending,
    table_collision_check,
    update_pending,
    validate_config_folders,
)


def _write(tmp_path, name: str, text: str):
    """Write a registry CSV fixture into tmp_path (helper, not a test)."""
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    return f


# ------------------------------------------------------------------ settings
def test_load_settings_minimal(tmp_path):
    """A minimal-but-valid settings.yaml loads and validates."""
    settings = {
        "paths": {
            "landing_root": str(tmp_path / "landing"),
            "scratch_root": str(tmp_path / "scratch"),
        },
        "duckdb": {"threads": 2},
        "writer": {"compression": "zstd", "max_file_mb": 512},
    }
    settings_file = tmp_path / "settings.yaml"
    settings_file.write_text(yaml.dump(settings))

    loaded = load_settings(str(settings_file))
    assert loaded is not None, "settings.yaml failed to load/validate"
    assert loaded["duckdb"]["threads"] == 2


def test_load_config_missing_file_returns_none(tmp_path):
    """A missing config file returns None, not a crash."""
    result = load_config(str(tmp_path / "no_such_file.yaml"), SETTINGS_SCHEMA)
    assert result is None, "missing file should return None"


def test_settings_runs_root(tmp_path):
    """runs_root: explicit value honored; absent -> derived landing/_runs."""
    base = {
        "paths": {
            "landing_root": str(tmp_path / "landing"),
            "scratch_root": str(tmp_path / "scratch"),
        },
        "duckdb": {},
    }

    # absent -> derived
    f = tmp_path / "s_derived.yaml"
    f.write_text(yaml.dump(base))
    s = load_settings(str(f))
    assert s is not None
    assert s["paths"]["runs_root"] == str(tmp_path / "landing" / "_runs"), s["paths"]

    # explicit -> honored verbatim
    base["paths"]["runs_root"] = str(tmp_path / "elsewhere" / "runs")
    f2 = tmp_path / "s_explicit.yaml"
    f2.write_text(yaml.dump(base))
    s2 = load_settings(str(f2))
    assert s2 is not None
    assert s2["paths"]["runs_root"] == str(tmp_path / "elsewhere" / "runs")

    # empty string -> rejected by schema (And(str, len))
    base["paths"]["runs_root"] = ""
    f3 = tmp_path / "s_empty.yaml"
    f3.write_text(yaml.dump(base))
    assert load_settings(str(f3)) is None


# ------------------------------------------------------------------ landing i/o
def test_landing_dir_layout(tmp_path):
    """landing_dir takes the root explicitly: <root>/<date>/<source>."""
    d = landing_dir(str(tmp_path), date(2026, 10, 17), "oracle")
    expected = tmp_path / "2026-10-17" / "oracle"
    assert d == expected, f"expected {expected}, got {d}"


def test_runs_dir_layout(tmp_path):
    """runs_dir mirrors landing layout: <root>/<date>/<folder>."""
    d = runs_dir(str(tmp_path), date(2026, 10, 28), "etl")
    assert d == tmp_path / "2026-10-28" / "etl", d


def test_write_manifest_round_trip(tmp_path):
    """write_manifest writes JSON that round-trips identically."""
    d = tmp_path / "manifest_test"
    payload = {"tables": 2, "source": "oracle"}
    write_manifest(d, "oracle", payload)

    out = d / "_manifest_oracle.json"
    assert out.exists(), "manifest not written"
    assert __import__("json").loads(out.read_text()) == payload


def test_clean_scratch_removes_only_parquet(tmp_path):
    """clean_scratch removes *.parquet only; other extensions survive."""
    scratch = tmp_path / "scratch"
    scratch.mkdir(parents=True)
    (scratch / "x.parquet").write_bytes(b"junk")
    (scratch / "keep.txt").write_text("junk")
    (scratch / "y.pq").write_bytes(b"junk")  # .pq extension, not .parquet

    clean_scratch(scratch)

    assert not (scratch / "x.parquet").exists(), "parquet not removed"
    assert (scratch / "keep.txt").exists(), "text file removed"
    assert (scratch / "y.pq").exists(), ".pq file removed"


# ------------------------------------------------------------------ pruning
def test_prune_old_landing_removes_only_old_date_dirs(tmp_path):
    """Old date dirs are pruned; recent and non-date dirs survive."""
    old = (date.today() - timedelta(days=40)).isoformat()
    recent = (date.today() - timedelta(days=5)).isoformat()

    (tmp_path / old).mkdir()
    (tmp_path / old / "f.parquet").write_bytes(b"x")
    (tmp_path / recent).mkdir()  # recent, must survive
    (tmp_path / "not_a_date").mkdir()  # non-date, must survive

    prune_old_landing(tmp_path, days=30)

    assert not (tmp_path / old).exists(), "old date dir survived"
    assert (tmp_path / recent).exists(), "recent date dir removed"
    assert (tmp_path / "not_a_date").exists(), "non-date dir removed"


def test_prune_protects_non_date_dirs(tmp_path):
    """THE safety lock: prune never removes runs/, history/, non-date dirs.

    Locks the invariant the shared staging root depends on. If prune
    ever learns to delete non-date dirs, manifests and history die
    with them.
    """
    root = tmp_path / "prune_safety"
    root.mkdir()
    old1 = (date.today() - timedelta(days=40)).isoformat()
    old2 = (date.today() - timedelta(days=39)).isoformat()
    (root / old1).mkdir()  # old landing date-dir: pruned
    (root / old2).mkdir()  # old archive date-dir: pruned
    (root / "_runs").mkdir()  # non-date: MUST SURVIVE
    (root / "_history").mkdir()  # non-date: MUST SURVIVE
    (root / "not_a_date").mkdir()  # non-date: MUST SURVIVE

    prune_old_landing(root, days=30)
    prune_old_runs(root, days=30)

    assert not (root / old1).exists(), "old landing dir survived"
    assert not (root / old2).exists(), "old archive dir survived"
    assert (root / "_runs").exists(), "PRUNE SAFETY VIOLATION: runs/ deleted"
    assert (root / "_history").exists(), "PRUNE SAFETY VIOLATION: history/ deleted"
    assert (root / "not_a_date").exists(), (
        "PRUNE SAFETY VIOLATION: non-date dir deleted"
    )


# ------------------------------------------------------------------ folders/tables
def test_validate_folders_unique_passes(tmp_path):
    """Unique folder check passes for distinct folders."""
    cfg = {
        "connections": {
            "ora_db": {
                "folder": "oracle",
                "type": "oracle",
                "host": "",
                "port": 1523,
                "service": "",
            },
            "pg_stg": {
                "folder": "postgres",
                "type": "postgres",
                "host": "",
                "port": 5432,
                "service": "",
            },
        }
    }
    validate_config_folders(cfg)
    assert cfg["folder_validated"] is True


def test_validate_folders_duplicate_raises(tmp_path):
    """Duplicate folders raise ValueError."""
    cfg = {
        "connections": {
            "ora_db": {
                "folder": "oracle",
                "type": "oracle",
                "host": "",
                "port": 1523,
                "service": "",
            },
            "pg_stg": {
                "folder": "oracle",
                "type": "postgres",
                "host": "",
                "port": 5432,
                "service": "",
            },
        }
    }
    with pytest.raises(ValueError, match="Duplicate folder 'oracle'"):
        validate_config_folders(cfg)


def test_validate_folder_safe_segments(tmp_path):
    """Unsafe folder names are rejected at validation time."""
    unsafe = ["../evil", "/absolute", "http://bad", "contains/slash"]
    for folder in unsafe:
        cfg = {"connections": {"c": {"folder": folder}}}
        with pytest.raises(SchemaError):
            validate_config_folders(cfg)


def test_table_collision_detection(tmp_path):
    """Same table name in the same folder -> ValueError."""
    cfg = {
        "connections": {
            "ora_db": {
                "folder": "oracle",
                "type": "oracle",
                "host": "",
                "port": 1523,
                "service": "",
            },
            "pg_stg": {
                "folder": "oracle",
                "type": "postgres",
                "host": "",
                "port": 5432,
                "service": "",
            },
        },
        "transforms": {},
        "tables": [
            {
                "connection": "ora_db",
                "schema": "STG",
                "name": "CUSTOMER",
                "query": "SELECT 1",
            },
            {
                "connection": "pg_stg",
                "schema": "STG",
                "name": "CUSTOMER",
                "query": "SELECT 1",
            },
        ],
    }
    with pytest.raises(ValueError, match="Table collision"):
        table_collision_check(cfg)


# ------------------------------------------------------------------ registries
MASTER_HEADER = (
    "folder,connection_name,schema,table_name,"
    "column_seq,column_name,dtype,description,policy_flags\n"
)


def test_load_schema_master(tmp_path):
    """Master loader: 9-col format, comments, order, duplicates."""
    auto = _write(
        tmp_path,
        "master_auto.csv",
        "# generated - do not edit by hand\n"
        + MASTER_HEADER
        + "oracle,ora_db,STG,customer,1,id,Int64,PK,tz=utc\n"
        "oracle,ora_db,STG,customer,2,name,Utf8,display name,\n"
        "\n"
        "etl,ora_db,STG,account,1,balance,Decimal(12.2),,\n",
    )

    master = load_schema_master(auto)  # ad omitted -> no AD tables
    cust = master["oracle.customer"]
    assert list(cust["columns"]) == ["id", "name"], cust  # order preserved
    assert cust["flags"]["id"] == {"tz": "utc"}
    assert cust["descriptions"]["name"] == "display name"
    assert cust["connection"] == "ora_db" and cust["schema"] == "STG"
    assert master["etl.account"]["columns"]["balance"] == "decimal(12.2)"

    # duplicate column raises
    dup = _write(
        tmp_path, "dup.csv", MASTER_HEADER + "o,c,S,t,1,x,Utf8,,\no,c,S,t,2,x,Utf8,,\n"
    )
    with pytest.raises(ValueError, match="duplicate column"):
        load_schema_master(dup)


def test_master_bad_seq_rejected(tmp_path):
    """Non-integer column_seq rejected with line number."""
    bad = _write(tmp_path, "m_seq.csv", MASTER_HEADER + "o,c,S,t,xyz,col,Utf8,,\n")
    with pytest.raises(ValueError, match="column_seq"):
        load_schema_master(bad)


def test_registry_csv_ragged_rows_rejected(tmp_path):
    bad = _write(
        tmp_path,
        "ragged.csv",
        MASTER_HEADER + "oracle,ora_db,STG,customer,1,id,Int64,,,EXTRA\n",
    )  # 10 cells against the 9-column master header
    with pytest.raises(ValueError, match=r":2:"):
        load_schema_master(bad)


# ------------------------------------------------------------------ pending ledger
def test_pending_ledger(tmp_path):
    p = tmp_path / "_pending.yaml"
    findings = [{"folder": "oracle", "table": "customer", "column": "deptcode"}]
    update_pending(findings, p)
    update_pending(findings, p)
    pend = read_pending(p)
    key = "oracle.customer.deptcode"
    assert pend[key]["occurrences"] == 2, pend
    assert "first_seen" in pend[key] and "last_seen" in pend[key]

    master = {
        "oracle.customer": {
            "columns": {"deptcode": "varchar"},
            "descriptions": {},
            "flags": {},
        }
    }
    resolved = reconcile_pending(master, p)
    assert resolved == [key], resolved
    assert read_pending(p) == {}


def test_validate_secrets_layout_accepts_stg_keys_bin(tmp_path, monkeypatch):
    """PT-048: the staging key bin passes the layout guard by pattern -
    any environment's bin, no resolver coupling."""
    monkeypatch.setattr(common_layout, "SECRET_DIR", tmp_path)
    (tmp_path / "secrets.fernet.bin").write_bytes(b"x")
    (tmp_path / "stg_keys-test.bin").write_bytes(b"x")
    (tmp_path / "backups").mkdir()
    common_layout.validate_secrets_layout()  # must not raise


def test_validate_secrets_layout_still_refuses_foreign_files(tmp_path, monkeypatch):
    """Guard rails stay up: anything not vault/bin/backups/logs still fails."""
    monkeypatch.setattr(common_layout, "SECRET_DIR", tmp_path)
    (tmp_path / "passwords.txt").write_bytes(b"x")
    with pytest.raises(ValueError, match="unexpected entries"):
        common_layout.validate_secrets_layout()


def test_make_run_id_renders_utc():
    """C1-HEALTH-012: the run_id timestamp follows the persistence-plane
    UTC doctrine (history_db require_utc_z, wrapper _utc_now_iso, timefmt).
    On any non-UTC machine this fails the moment a local-time rendering
    creeps back in; on a UTC machine it still pins the format.
    """
    rid = make_run_id(prefix="run_")
    assert rid.startswith("run_")
    stamped = datetime.strptime(rid[len("run_") :].strip(), "%Y%m%d_%H%M%S")
    now_utc = datetime.now(UTC).replace(tzinfo=None)
    # second-boundary straddle + scheduler jitter; a timezone offset is
    # hours, so the assertion still discriminates local vs UTC rendering.
    assert abs((stamped - now_utc).total_seconds()) <= 5
