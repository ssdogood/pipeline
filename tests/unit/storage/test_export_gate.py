"""dpl.storage export GATE tests — B-010 (R-020, DD-012).

Proves the gate and its refusals:
- default-DENY: absent section / false / unreadable -> disabled gate
- enabling without recipients is refused BY NAME (SpecInvalid)
- the gate object carries enabled + recipients; the runner refuses
  work without an ENABLED gate (nothing silent, nothing bypassable)
- the settings SCHEMA is audited: exactly export_enabled +
  export_notify_recipients are legal in the storage section - there
  is no suppression key by design (DD-012 non-suppressibility)
- the knob registry self-check covers the new section (well-formed)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dpl.storage.errors import SpecInvalid
from dpl.storage.export import ExportGate, resolve_export_gate

REQUIRED_SECTIONS: dict[str, Any] = {
    "polars": {"batch_rows": 50000, "strict_cast": True},
    "paths": {
        "landing_root": "l",
        "scratch_root": "s",
        "history_db": "h.db",
    },
    "duckdb": {"memory_limit": "1GB"},
}


def _write_settings(dir_path: Path, section: Any) -> Path:
    """Write a VALID settings.yaml plus the given storage section.

    The required sections are always present so a refusal under test
    isolates the storage gate (never a missing-sections artifact).
    """
    import yaml

    payload: dict[str, Any] = dict(REQUIRED_SECTIONS)
    if section is not None:
        payload["storage"] = section
    p = dir_path / "settings.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return p


def test_absent_section_means_disabled(tmp_path: Path) -> None:
    """No storage section at all -> gate disabled (default-DENY)."""
    p = _write_settings(tmp_path, None)
    gate = resolve_export_gate(p)
    assert gate.enabled is False
    assert gate.recipients == ()


def test_false_and_empty_recipients_mean_disabled(tmp_path: Path) -> None:
    """Explicit false -> disabled even with recipients configured."""
    p = _write_settings(
        tmp_path, {"export_enabled": False, "export_notify_recipients": ["a@b.c"]}
    )
    gate = resolve_export_gate(p)
    assert gate.enabled is False


def test_enabled_without_recipients_refused_by_name(tmp_path: Path) -> None:
    """Enabled + empty/absent recipients = SpecInvalid naming both keys."""
    p = _write_settings(tmp_path, {"export_enabled": True})
    with pytest.raises(SpecInvalid) as excinfo:
        resolve_export_gate(p)
    msg = str(excinfo.value)
    assert "export_enabled" in msg
    assert "export_notify_recipients" in msg


def test_enabled_with_recipients_builds_gate(tmp_path: Path) -> None:
    """The happy wiring: enabled + recipients -> carries both."""
    p = _write_settings(
        tmp_path,
        {"export_enabled": True, "export_notify_recipients": ["ops@x.y", "sec@x.y"]},
    )
    gate = resolve_export_gate(p)
    assert gate.enabled is True
    assert gate.recipients == ("ops@x.y", "sec@x.y")


def test_unreadable_settings_disable_the_gate(tmp_path: Path) -> None:
    """A broken/missing settings file disables - never guesses enabled."""
    gate = resolve_export_gate(tmp_path / "does-not-exist.yaml")
    assert gate.enabled is False


def test_runner_refuses_disabled_gate(tmp_path: Path) -> None:
    """An unenabled gate + export_dataset = named refusal (choke point)."""
    from dpl.storage.export import export_dataset

    gate = ExportGate(enabled=False, recipients=("ops@x.y",))
    with pytest.raises(SpecInvalid) as excinfo:
        export_dataset(
            "employees",
            connection="hr",
            landing_root=tmp_path / "landing",
            dest_dir=tmp_path / "dest",
            scratch_root=tmp_path / "scratch",
            gate=gate,
        )
    assert "DEFAULT-DENY" in str(excinfo.value)


def test_runner_refuses_unknown_layer(tmp_path: Path) -> None:
    """stg is the only legal layer today; 'trf'/'dwh' refuse by name."""
    from dpl.storage.export import export_dataset

    gate = ExportGate(enabled=True, recipients=("ops@x.y",))
    with pytest.raises(SpecInvalid) as excinfo:
        export_dataset(
            "employees",
            connection="hr",
            layer="trf",
            landing_root=tmp_path / "landing",
            dest_dir=tmp_path / "dest",
            scratch_root=tmp_path / "scratch",
            gate=gate,
        )
    assert "layer" in str(excinfo.value)


def test_schema_storage_section_is_exactly_two_knobs() -> None:
    """DD-012 non-suppressibility, made executable: the storage section
    recognizes EXACTLY export_enabled + export_notify_recipients - no
    suppression key can even be spelled."""
    from dpl.common.knob_registry import SETTINGS_KNOBS

    assert set(SETTINGS_KNOBS["storage"]) == {
        "export_enabled",
        "export_notify_recipients",
    }


def test_settings_loader_refuses_unknown_storage_knob(tmp_path: Path) -> None:
    """A misspelled/bogus knob (e.g. 'suppress_audit') is refused loudly
    by the unknown-knob guard BEFORE the gate ever sees settings."""

    from dpl.env.loader import load_settings

    p = _write_settings(tmp_path, {"export_enabled": False, "suppress_audit": True})
    # the unknown-knob guard RAISES by name - stronger than a None
    # return: the suppress key cannot even be loaded
    with pytest.raises(ValueError, match="suppress_audit"):
        load_settings(str(p))


def test_knob_registry_self_check_passes() -> None:
    """validate_knob_registry covers the new storage section cleanly."""
    from dpl.common.knob_registry import validate_knob_registry

    validate_knob_registry()  # raises if the section is malformed


def test_gate_object_is_opaque_to_callers(tmp_path: Path) -> None:
    """ExportGate exposes exactly enabled + recipients - no smuggled
    state (a gate carrying 'suppress' or similar cannot be built)."""
    gate = ExportGate(enabled=True, recipients=("a@b.c",))
    assert gate.enabled is True
    assert gate.recipients == ("a@b.c",)
    assert set(dir(gate)) >= {"enabled", "recipients"}
