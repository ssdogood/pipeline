# tests/unit/budget/test_policy.py
"""T-008 B-001 — the aggregate-memory budget policy, born strict.

Proves the BR requirements that live in dpl/budget/policy.py:
  - R-001/R-002: derivation is exact (the per-session limit is DERIVED,
    never configured — the legacy memory_limit knob is retired by owner
    ruling 2026-12-13);
  - R-005: unparseable knob values warn loudly and fall back to the
    template value (owner ruling OI-02) — never a silent default;
  - R-007: unknown total RAM REFUSES (never a silent guess);
  - the template constants (40 / 8 / 8GiB) are pinned, and the string
    and bytes spill constants agree (8GiB since T-009 B-001: "GB" scores
    decimal under DuckDB unit semantics, J-072);
  - total_system_memory_bytes' platform branches are all exercised,
    including the Windows ctypes path via a fake ctypes module
    (sys.modules patch — no private-attribute tricks).
"""

from __future__ import annotations

import os
import sys
import types

import pytest

from dpl.budget import policy as budget_policy
from dpl.budget.policy import (
    DEFAULT_BUDGET_PERCENT,
    DEFAULT_MAX_SESSIONS,
    DEFAULT_SPILL_PER_SESSION,
    DEFAULT_SPILL_PER_SESSION_BYTES,
    BudgetPolicy,
    derive_limits,
    parse_memory_limit_bytes,
    resolve_policy,
    total_system_memory_bytes,
)

GIB = 1024**3


class _RecordingLogger:
    """Captures warning() calls — the house fake-logger pattern."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, msg: str, *args: object) -> None:
        self.warnings.append(msg % args if args else msg)


@pytest.fixture()
def recorder(monkeypatch: pytest.MonkeyPatch) -> _RecordingLogger:
    rec = _RecordingLogger()
    monkeypatch.setattr(budget_policy, "log", rec)
    return rec


@pytest.fixture()
def ram_32(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic machine RAM for the resolve tests."""
    monkeypatch.setattr(budget_policy, "total_system_memory_bytes", lambda: 32 * GIB)


def _raise_oserror(name: str) -> int:
    raise OSError(f"sysconf({name!r}) unavailable in test")


# ------------------------------------------------- DuckDB parity (J-072) ---
def test_parse_memory_limit_bytes_duckdb_parity() -> None:
    """T-009 B-001 (J-072, owner ruling 2026-12-15): the parser mirrors
    DuckDB's OWN unit semantics - SHORT units KB..TB are DECIMAL (1000^i),
    the BINARY family KiB..TiB is 1024^i, and unit matching is
    case-insensitive (DuckDB accepts "8gb"/"8gib" alike). Verified against
    DuckDB 2.0.0 on 2026-12-15: "8GB" reads back 7.4 GiB, "8GiB" reads
    back 8.0 GiB - decimal vs binary, exactly as pinned here."""
    # decimal family (DuckDB: KB..TB = 1000^i)
    assert parse_memory_limit_bytes("1KB") == 1000
    assert parse_memory_limit_bytes("512 MB") == 512 * 1000**2
    assert parse_memory_limit_bytes("8GB") == 8 * 1000**3
    assert parse_memory_limit_bytes("1TB") == 1000**4
    # binary family (DuckDB: KiB..TiB = 1024^i)
    assert parse_memory_limit_bytes("1KiB") == 1024
    assert parse_memory_limit_bytes("512MiB") == 512 * 1024**2
    assert parse_memory_limit_bytes("8GiB") == 8 * GIB
    assert parse_memory_limit_bytes("1TiB") == 1024**4
    # case-insensitivity (empirically confirmed on DuckDB 2.0.0)
    assert parse_memory_limit_bytes("8gb") == 8 * 1000**3
    assert parse_memory_limit_bytes("8gib") == 8 * GIB
    # B and unitless stay exact bytes (parser-side leniency, unchanged)
    assert parse_memory_limit_bytes("8B") == 8
    assert parse_memory_limit_bytes("1073741824") == 1073741824
    # unknown unit still refuses to guess
    assert parse_memory_limit_bytes("8XY") is None


# ------------------------------------------------------- template constants ---
def test_template_constants_pinned() -> None:
    assert DEFAULT_BUDGET_PERCENT == 40
    assert DEFAULT_MAX_SESSIONS == 8
    # T-009 B-001 (owner ruling 2026-12-15, OQ-003): the template string
    # carries the BINARY family so the effective cap stays 8 x 1024^3 even
    # though the parser now scores "GB" decimal (DuckDB semantics)
    assert DEFAULT_SPILL_PER_SESSION == "8GiB"
    # the string and bytes forms of the spill default AGREE (the policy
    # uses the bytes constant; the templates carry the string)
    assert parse_memory_limit_bytes(DEFAULT_SPILL_PER_SESSION) == (
        DEFAULT_SPILL_PER_SESSION_BYTES
    )
    assert DEFAULT_SPILL_PER_SESSION_BYTES == 8 * GIB


# ------------------------------------------------------------ derive_limits ---
def test_derive_limits_exact_division() -> None:
    assert derive_limits(1000, 50, 2) == 250
    assert derive_limits(36 * GIB, 40, 8) == (36 * GIB * 40 // 100) // 8


def test_derive_limits_floors_at_one_byte() -> None:
    # tiny RAM x tiny percent / huge cap would be 0 - the floor holds
    assert derive_limits(100, 1, 1000) == 1


@pytest.mark.parametrize(
    "ram",
    ["32GB", 0, -5, True, None, 3.5],
)
def test_derive_limits_refuses_bad_ram(ram: object) -> None:
    with pytest.raises(ValueError, match="total_ram_bytes"):
        derive_limits(ram, 40, 8)  # type: ignore[arg-type]


@pytest.mark.parametrize("pct", [0, 61, 101, -1, "40", True])
def test_derive_limits_refuses_bad_percent(pct: object) -> None:
    with pytest.raises(ValueError, match="budget_percent"):
        derive_limits(32 * GIB, pct, 8)  # type: ignore[arg-type]


@pytest.mark.parametrize("cap", [0, -1, "8", None])
def test_derive_limits_refuses_bad_cap(cap: object) -> None:
    with pytest.raises(ValueError, match="max_sessions"):
        derive_limits(32 * GIB, 40, cap)  # type: ignore[arg-type]


# ------------------------------------------------------------- resolve_policy ---
def test_resolve_defaults_from_empty_settings(
    recorder: _RecordingLogger, ram_32: None
) -> None:
    pol = resolve_policy({})
    assert pol == BudgetPolicy(
        total_ram_bytes=32 * GIB,
        budget_percent=40,
        budget_bytes=32 * GIB * 40 // 100,
        max_sessions=8,
        per_session_bytes=(32 * GIB * 40 // 100) // 8,
        spill_per_session_bytes=8 * GIB,
    )
    assert recorder.warnings == []


def test_resolve_honours_explicit_knobs(
    recorder: _RecordingLogger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget_policy, "total_system_memory_bytes", lambda: 16 * GIB)
    settings: dict[str, object] = {
        "duckdb": {
            "budget_percent": 60,
            "max_sessions": 4,
            # T-009 B-001 (J-072): the BINARY family keeps this pin exact -
            # "1GB" now scores 1000^3 (DuckDB semantics), "1GiB" scores GIB
            "spill_per_session": "1GiB",
        }
    }
    pol = resolve_policy(settings)
    assert pol.budget_percent == 60
    assert pol.max_sessions == 4
    assert pol.spill_per_session_bytes == GIB
    assert pol.per_session_bytes == (16 * GIB * 60 // 100) // 4


def test_resolve_refuses_non_mapping_duckdb() -> None:
    with pytest.raises(ValueError, match="duckdb"):
        resolve_policy({"duckdb": "nope"})


@pytest.mark.parametrize("pct", [True, "40", 0, 61, 101])
def test_resolve_refuses_bad_budget_percent(pct: object) -> None:
    with pytest.raises(ValueError, match="budget_percent"):
        resolve_policy({"duckdb": {"budget_percent": pct}})


@pytest.mark.parametrize("cap", [0, -1, "8"])
def test_resolve_refuses_bad_max_sessions(cap: object) -> None:
    with pytest.raises(ValueError, match="max_sessions"):
        resolve_policy({"duckdb": {"max_sessions": cap}})


def test_resolve_warns_and_defaults_on_garbage_spill(
    recorder: _RecordingLogger, ram_32: None
) -> None:
    pol = resolve_policy({"duckdb": {"spill_per_session": "abc"}})
    assert pol.spill_per_session_bytes == 8 * GIB
    assert len(recorder.warnings) == 1
    assert "spill_per_session" in recorder.warnings[0]


def test_resolve_warns_and_defaults_on_zero_spill(
    recorder: _RecordingLogger, ram_32: None
) -> None:
    pol = resolve_policy({"duckdb": {"spill_per_session": "0B"}})
    assert pol.spill_per_session_bytes == 8 * GIB
    assert len(recorder.warnings) == 1


def test_resolve_refuses_when_ram_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # R-007: a percentage OF RAM cannot be computed without it
    monkeypatch.setattr(budget_policy, "total_system_memory_bytes", lambda: None)
    with pytest.raises(ValueError, match="total system memory"):
        resolve_policy({})


def test_resolve_refuses_when_ram_non_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(budget_policy, "total_system_memory_bytes", lambda: 0)
    with pytest.raises(ValueError, match="total system memory"):
        resolve_policy({})


# ------------------------------------------- total_system_memory_bytes paths ---
def test_total_memory_contract_on_this_platform() -> None:
    total = total_system_memory_bytes()
    assert total is None or (isinstance(total, int) and total > 0)


class _FakeStructure:
    """Stand-in for ctypes.Structure; the fields the policy path touches."""

    dwLength: int
    ullTotalPhys: int


class _FakeCtypesModule(types.ModuleType):
    """A declared-attribute ModuleType (strict mode forbids assigning
    undeclared attributes; the real module allows them at runtime)."""

    Structure: type
    c_ulong: type
    c_ulonglong: type
    sizeof: object
    byref: object
    windll: object


def _fake_sizeof(_cls: object) -> int:
    return 64


def _fake_byref(obj: object) -> object:
    return obj


def _fake_ctypes_module(windll: object) -> _FakeCtypesModule:
    fake = _FakeCtypesModule("ctypes")

    fake.Structure = _FakeStructure
    fake.c_ulong = int
    fake.c_ulonglong = int
    fake.sizeof = _fake_sizeof
    fake.byref = _fake_byref
    fake.windll = windll
    return fake


def test_posix_failure_falls_through_to_no_windll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # sysconf fails AND the platform has no windll -> None, never a guess
    monkeypatch.setattr(os, "sysconf", _raise_oserror)
    monkeypatch.setitem(
        sys.modules, "ctypes", _fake_ctypes_module(windll=types.SimpleNamespace())
    )
    assert total_system_memory_bytes() is None


def test_windows_branch_returns_reported_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the ctypes/GlobalMemoryStatusEx path, exercised via a fake ctypes
    class _FakeKernel32:
        @staticmethod
        def GlobalMemoryStatusEx(ref: _FakeStructure) -> int:
            ref.ullTotalPhys = 32 * GIB
            return 1

    monkeypatch.setattr(os, "sysconf", _raise_oserror)
    monkeypatch.setitem(
        sys.modules,
        "ctypes",
        _fake_ctypes_module(windll=types.SimpleNamespace(kernel32=_FakeKernel32)),
    )
    assert total_system_memory_bytes() == 32 * GIB


def test_windows_branch_attribute_error_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # windll present but kernel32 access raises -> None (the except path)
    monkeypatch.setattr(os, "sysconf", _raise_oserror)
    monkeypatch.setitem(sys.modules, "ctypes", _fake_ctypes_module(windll=object()))
    assert total_system_memory_bytes() is None


# ------------------------------------------------- resolution edge (B-004) ---
def test_house_scratch_root_relative_spelling_anchors_at_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A RELATIVE paths.scratch_root anchors at the project root, never
    at the cwd - the gate identity must not depend on where the process
    happens to run."""
    monkeypatch.setattr(
        budget_policy,
        "_active_settings",
        lambda: {"paths": {"scratch_root": "data/scratch"}},
    )
    from dpl.common.paths import get_project_root

    assert budget_policy.house_scratch_root() == get_project_root() / "data/scratch"


def test_get_policy_refuses_when_settings_unloadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolution edge refuses loudly when the active environment's
    settings fail to load - never a silent budget."""
    import dpl.env.loader as loader_mod

    monkeypatch.setattr(loader_mod, "load_settings", lambda path: None)  # type: ignore[reportUnknownLambdaType]
    budget_policy.reset_policy()
    with pytest.raises(ValueError, match="cannot resolve the DuckDB memory budget"):
        budget_policy.get_policy()
    budget_policy.reset_policy()


def test_guard_warns_when_spill_product_exceeds_free_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R-006/OI-04 startup guard: cap x spill over the free scratch volume
    warns (once per resolution); an unprobeable volume is silent, never
    fatal."""
    import shutil
    from types import SimpleNamespace

    recorder = _RecordingLogger()
    monkeypatch.setattr(budget_policy, "log", recorder)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda path: SimpleNamespace(free=1),  # type: ignore[reportUnknownLambdaType]
    )
    budget_policy.reset_policy()
    budget_policy.get_policy()
    assert any("spill headroom" in w for w in recorder.warnings)

    # the OSError branch: the guard never fails a run
    def _boom(path: object) -> SimpleNamespace:
        raise OSError("volume vanished")

    monkeypatch.setattr(shutil, "disk_usage", _boom)
    recorder.warnings.clear()
    budget_policy.reset_policy()
    budget_policy.get_policy()  # must not raise
    budget_policy.reset_policy()


# ------------------------------------------------------------------ facade ---
def test_facade_exports() -> None:
    import dpl.budget

    for name in dpl.budget.__all__:
        assert hasattr(dpl.budget, name), name
    assert dpl.budget.DEFAULT_BUDGET_PERCENT == DEFAULT_BUDGET_PERCENT
    assert dpl.budget.DEFAULT_MAX_SESSIONS == DEFAULT_MAX_SESSIONS
    assert dpl.budget.DEFAULT_SPILL_PER_SESSION == DEFAULT_SPILL_PER_SESSION
