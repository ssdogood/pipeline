# tests/unit/test_extraction_config.py
"""Unit tests for extraction_config: knobs, serial groups, plan math.

Offline/hermetic per doctrine - dict fixtures only, no connections.
Covering the fail-loud matrix and the plan arithmetic the dry-run
report shows operators.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dpl.stg.lib.extraction_config import (
    build_plan,
    duckdb_memory_worst_case_warning,
    format_plan,
    parse_memory_limit_bytes,
    total_system_memory_bytes,
    validate_connection,
    validate_global_extraction,
    validate_pipe_connections,
)


def _cfg(**over):
    """A valid minimal extractor-yaml-shaped config; kwargs override."""
    conn = {"type": "oracle", "folder": "etl"}
    conn.update(over)
    return {"connections": {"ora_db": conn}}


#: fixed plan date for schedule-visible banners (a Wednesday)
_WED = dt.date(2026, 11, 25)


def _settings(**over):
    block = {"max_parallel_connections": 4, "keepalive_minutes": 10}
    block.update(over)
    return {"extraction": block}


# ------------------------------------------------------------------ global --


def test_global_defaults_when_block_missing():
    assert validate_global_extraction({}) == {
        "max_parallel_connections": 1,
        "keepalive_minutes": 10,
        "session_idle_recycle_minutes": 5,
        "session_liveness_probe": True,
    }


def test_global_defaults_partial_block():
    """T-004: old-shape files (pre-T-004 keys only) stay valid, code defaults fill in."""
    assert validate_global_extraction(
        {"extraction": {"max_parallel_connections": 4, "keepalive_minutes": 4}}
    ) == {
        "max_parallel_connections": 4,
        "keepalive_minutes": 4,
        "session_idle_recycle_minutes": 5,
        "session_liveness_probe": True,
    }


def test_global_missing_block_warns(caplog):
    validate_global_extraction({})
    assert any("SEQUENTIAL" in r.message for r in caplog.records)


def test_global_explicit_values_roundtrip():
    assert validate_global_extraction(
        _settings(max_parallel_connections=2, keepalive_minutes=15)
    ) == {
        "max_parallel_connections": 2,
        "keepalive_minutes": 15,
        "session_idle_recycle_minutes": 5,
        "session_liveness_probe": True,
    }


def test_global_t004_roundtrip():
    assert validate_global_extraction(
        _settings(session_idle_recycle_minutes=9, session_liveness_probe=False)
    ) == {
        "max_parallel_connections": 4,
        "keepalive_minutes": 10,
        "session_idle_recycle_minutes": 9,
        "session_liveness_probe": False,
    }


def test_global_idle_recycle_zero_is_unbounded_sentinel():
    """T-004 (DD-003): 0 is the legal unbounded sentinel, not an error."""
    assert (
        validate_global_extraction(_settings(session_idle_recycle_minutes=0))[
            "session_idle_recycle_minutes"
        ]
        == 0
    )


@pytest.mark.parametrize("bad", [-1, True, "5", 2.5, None])
def test_global_bad_idle_recycle_fails_loud(bad):
    with pytest.raises(ValueError, match="session_idle_recycle_minutes"):
        validate_global_extraction(_settings(session_idle_recycle_minutes=bad))


@pytest.mark.parametrize("bad", [1, 0, "true", None])
def test_global_bad_liveness_probe_fails_loud(bad):
    """T-004 (DD-003): strict bool - truthy ints and strings refuse."""
    with pytest.raises(ValueError, match="session_liveness_probe"):
        validate_global_extraction(_settings(session_liveness_probe=bad))


@pytest.mark.parametrize("bad", [0, -1, True, "4", 2.5, None])
def test_global_bad_max_parallel_connections_fails_loud(bad):
    with pytest.raises(ValueError, match="max_parallel_connections"):
        validate_global_extraction(_settings(max_parallel_connections=bad))


@pytest.mark.parametrize("bad", [0, -1, True, "10", None])
def test_global_bad_keepalive_fails_loud(bad):
    with pytest.raises(ValueError, match="keepalive_minutes"):
        validate_global_extraction(_settings(keepalive_minutes=bad))


# ------------------------------------------------------------- connections --


def test_connection_defaults_applied():
    k = validate_connection("p", "ora_db", _cfg()["connections"]["ora_db"])
    assert k["table_concurrency"] == 1
    assert k["retries"] == 2
    assert k["retry_backoff_seconds"] == 5
    assert "serial_group" not in k


def test_connection_overrides_roundtrip():
    k = validate_connection(
        "p",
        "ora_db",
        _cfg(
            table_concurrency=2,
            retries=1,
            retry_backoff_seconds=10,
            serial_group="box_a",
        )["connections"]["ora_db"],
    )
    assert (
        k["table_concurrency"],
        k["retries"],
        k["retry_backoff_seconds"],
        k["serial_group"],
    ) == (2, 1, 10, "box_a")


@pytest.mark.parametrize("bad", [0, -1, 3, True, "2", None])
def test_bad_table_concurrency_fails_loud(bad):
    with pytest.raises(ValueError, match="table_concurrency"):
        validate_connection(
            "p", "ora_db", _cfg(table_concurrency=bad)["connections"]["ora_db"]
        )


@pytest.mark.parametrize("good", [1, 2])
def test_table_concurrency_ceiling_allows_1_and_2(good):
    k = validate_connection(
        "p", "ora_db", _cfg(table_concurrency=good)["connections"]["ora_db"]
    )
    assert k["table_concurrency"] == good


@pytest.mark.parametrize("bad", [-1, True, "2", None])
def test_bad_retries_fails_loud(bad):
    with pytest.raises(ValueError, match="'retries'"):
        validate_connection("p", "ora_db", _cfg(retries=bad)["connections"]["ora_db"])


@pytest.mark.parametrize("bad", [0, -1, True, "5", None])
def test_bad_backoff_fails_loud(bad):
    with pytest.raises(ValueError, match="retry_backoff_seconds"):
        validate_connection(
            "p", "ora_db", _cfg(retry_backoff_seconds=bad)["connections"]["ora_db"]
        )


@pytest.mark.parametrize("good", ["box_a", "a1", "box-a", "box1", "a"])
def test_serial_group_valid_names(good):
    k = validate_connection(
        "p", "ora_db", _cfg(serial_group=good)["connections"]["ora_db"]
    )
    assert k["serial_group"] == good


@pytest.mark.parametrize("bad", ["Box", "box a", "", "-x", "_x", "box.a", 5, None])
def test_serial_group_invalid_names_fail_loud(bad):
    with pytest.raises(ValueError, match="serial_group"):
        validate_connection(
            "p", "ora_db", _cfg(serial_group=bad)["connections"]["ora_db"]
        )


def test_pipe_validation_names_pipe_and_connection():
    with pytest.raises(ValueError) as ei:
        validate_pipe_connections("oracle_to_stg", _cfg(retries=-5))
    msg = str(ei.value)
    assert "oracle_to_stg" in msg and "ora_db" in msg and "'retries'" in msg


# -------------------------------------------------------------------- plan --


def _three_conns():
    return {
        "ora_db": {
            "type": "oracle",
            "folder": "etl",
            "table_concurrency": 1,
            "retries": 2,
            "retry_backoff_seconds": 5,
        },
        "ad_main": {
            "type": "ldap",
            "folder": "ad-main",
            "table_concurrency": 2,
            "retries": 2,
            "retry_backoff_seconds": 5,
            "serial_group": "box_a",
        },
        "ad_atm": {
            "type": "ldap",
            "folder": "ad-atm",
            "table_concurrency": 1,
            "retries": 2,
            "retry_backoff_seconds": 5,
            "serial_group": "box_a",
        },
    }


def test_plan_counts_tasks_with_chain():
    plan = build_plan(4, _three_conns(), _WED)
    assert plan["ungrouped"] == ["ora_db"]
    assert plan["serial_groups"] == {"box_a": ["ad_main", "ad_atm"]}
    assert plan["tasks"] == 2  # 1 free folder + 1 chain


def test_plan_no_groups_all_free():
    conns = {
        f"c{i}": {"type": "oracle", "folder": f"f{i}", "table_concurrency": 1}
        for i in range(3)
    }
    plan = build_plan(4, conns, _WED)
    assert plan["tasks"] == 3
    assert plan["serial_groups"] == {}


def test_plan_worst_case_sessions_mixed_concurrency():
    # cap 2 x max conc 2 = 4 ; cap 4 x max conc 2 = 8
    assert build_plan(2, _three_conns(), _WED)["worst_case_sessions"] == 4
    assert build_plan(4, _three_conns(), _WED)["worst_case_sessions"] == 8


def test_plan_duplicate_folders_raise():
    conns = {
        "a": {"type": "oracle", "folder": "same", "table_concurrency": 1},
        "b": {"type": "ldap", "folder": "same", "table_concurrency": 1},
    }
    with pytest.raises(ValueError, match="duplicate folder 'same'"):
        build_plan(4, conns, _WED)


def test_plan_group_order_preserved():
    plan = build_plan(4, _three_conns(), _WED)
    assert plan["serial_groups"]["box_a"] == ["ad_main", "ad_atm"]


def test_single_member_group_is_one_task():
    conns = {
        "a": {
            "type": "oracle",
            "folder": "f1",
            "table_concurrency": 1,
            "serial_group": "solo",
        },
        "b": {"type": "oracle", "folder": "f2", "table_concurrency": 1},
    }
    assert build_plan(4, conns, _WED)["tasks"] == 2


def test_format_plan_operator_block_mentions_keys():
    text = format_plan(build_plan(4, _three_conns(), _WED))
    for needle in (
        "max_parallel_connections",
        "box_a",
        "worst-case sessions",
        "schedulable tasks",
        "NEVER run in parallel",
    ):
        assert needle in text


# ── PT-041: the retired key must refuse loudly, never silently ──


def test_retired_max_parallel_folders_refused_loud():
    """The old spelling falling back to default(1) silently on every
    deployed settings file is the exact failure this rename refuses
    to allow. The error names the successor key."""
    with pytest.raises(ValueError, match="max_parallel_connections"):
        validate_global_extraction(
            {"extraction": {"max_parallel_folders": 4, "keepalive_minutes": 10}}
        )


# ------------------------------------------------------- schedule banner ---
def test_plan_carries_plan_date():
    plan = build_plan(4, _three_conns(), _WED)
    assert plan["plan_date"] == _WED


def test_format_plan_unscheduled_configs_have_no_banner():
    # backward compatibility: no schedule anywhere -> no schedule block
    text = format_plan(build_plan(4, _three_conns(), _WED))
    assert "schedule (for" not in text


def test_format_plan_shows_due_and_not_due_for_the_plan_date():
    conns = {
        "ora_db": {
            "type": "oracle",
            "folder": "etl",
            "table_concurrency": 1,
            "retries": 2,
            "retry_backoff_seconds": 5,
            "schedule": {"on": ["wed"]},
        },
        "ad_main": {
            "type": "ldap",
            "folder": "ad-main",
            "table_concurrency": 2,
            "retries": 2,
            "retry_backoff_seconds": 5,
            "schedule": {"on": ["sat"]},
        },
    }
    text = format_plan(build_plan(4, conns, _WED))
    assert f"schedule (for {_WED.isoformat()}):" in text
    assert "due      : ora_db" in text
    assert "not due  : ad_main" in text
    # unscheduled connections are not listed at all
    assert "(connections without a schedule" in text


def test_format_plan_banner_agrees_with_run_decider():
    # the banner uses schedule.is_due_connection - the SAME decider the
    # extractors use at run time (design 4: banner can never disagree)
    from dpl.common.schedule import is_due_connection

    conns = {
        "ora_db": {
            "type": "oracle",
            "folder": "etl",
            "table_concurrency": 1,
            "retries": 2,
            "retry_backoff_seconds": 5,
            "schedule": {"except": ["sun", "mon"]},
        },
        "ad_main": {
            "type": "ldap",
            "folder": "ad-main",
            "table_concurrency": 1,
            "retries": 2,
            "retry_backoff_seconds": 5,
            "schedule": {"on": [15, "last"]},
        },
    }
    text = format_plan(build_plan(2, conns, _WED))
    banner_due = "due      : ora_db" in text
    assert banner_due == is_due_connection(conns["ora_db"], _WED)
    banner_ad = "not due  : ad_main" in text
    assert banner_ad == (not is_due_connection(conns["ad_main"], _WED))


# ------------------------------------------------- C1-PERF-001: memory ---
class TestMemoryWorstCase:
    """The per-connection memory AGGREGATE warning.

    memory_limit is scoped PER CONNECTION by DuckDB, so the number
    infrastructure feels is memory_limit x worst_case_sessions. The
    warning is the operator's early warning for exactly that product;
    these tests pin the parse, the threshold, and the skip-when-unknown
    contract.
    """

    def test_parse_memory_limit_bytes(self) -> None:
        # T-009 B-001 (J-072): DuckDB unit semantics - KB..TB are DECIMAL
        # (1000^i); the full parity table is pinned in
        # tests/unit/budget/test_policy.py::test_parse_memory_limit_bytes_duckdb_parity
        assert parse_memory_limit_bytes("10GB") == 10 * 1000**3
        assert parse_memory_limit_bytes("512 MB") == 512 * 1000**2
        assert parse_memory_limit_bytes("1073741824") == 1073741824
        assert parse_memory_limit_bytes(" 8gb ") == 8 * 1000**3
        assert parse_memory_limit_bytes("garbage") is None
        assert parse_memory_limit_bytes("") is None
        assert parse_memory_limit_bytes(None) is None
        assert parse_memory_limit_bytes("10XB") is None

    def test_total_system_memory_bytes_contract(self) -> None:
        # Platform-dependent branches exercise on their own platforms
        # (sysconf on POSIX, windll on Windows); the contract holds on
        # every platform: a positive int, or None (skip the check).
        total = total_system_memory_bytes()
        assert total is None or (isinstance(total, int) and total > 0)

    def test_warning_fires_over_half_ram(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "dpl.stg.lib.extraction_config.total_system_memory_bytes",
            lambda: 16 * 1024**3,
        )
        warning = duckdb_memory_worst_case_warning("10GB", 4)
        assert warning is not None
        assert "aggregate" in warning

    def test_warning_silent_within_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "dpl.stg.lib.extraction_config.total_system_memory_bytes",
            lambda: 64 * 1024**3,
        )
        assert duckdb_memory_worst_case_warning("1GB", 4) is None

    def test_warning_skips_when_memory_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "dpl.stg.lib.extraction_config.total_system_memory_bytes",
            lambda: None,
        )
        assert duckdb_memory_worst_case_warning("10GB", 4) is None

    def test_warning_skips_when_sessions_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "dpl.stg.lib.extraction_config.total_system_memory_bytes",
            lambda: 16 * 1024**3,
        )
        assert duckdb_memory_worst_case_warning("10GB", 0) is None
