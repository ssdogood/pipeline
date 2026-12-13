"""dpl.env.loader — config/settings loading (T-002 B-007b).

dpl.env charter (owner ruling 2026-12-02): environment resolution
PLUS config/settings IO loading. The settings-schema cluster pairs
with dpl.common.knob_registry; load_config/load_settings are the
impure loaders every area needs. Constants derive from
dpl.common.paths. IMPURE by charter — never moved into dpl.common.
Moved verbatim from dpl/lib/common.py at T-002 B-007b dissolution;
no logic edits. See Tracker/items/T-002/b007-dissolution-table.md.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from schema import And, Optional, Schema, SchemaError

from dpl.common.paths import get_project_root
from dpl.logging import get_run_logger

log = get_run_logger()


PROJECT_ROOT = get_project_root()
CONFIG_DIR = PROJECT_ROOT / "config"
SECRET_DIR = PROJECT_ROOT / "secrets"


def build_settings_schema() -> Schema:
    """Compile the knob registry into a strict schema (no catch-alls).

    The schema library cannot name the offending key on unknown-key
    refusals (it reports a generic validation failure), so strictness
    is enforced in TWO layers:
      1. THIS schema validates known knobs' types/ranges/defaults -
         the old protection, preserved exactly;
      2. load_settings() pre-passes the raw yaml against the registry
         (validate_unknown_knobs) so unknown keys get a refusal naming
         file, section and key - the new protection.
    """
    from dpl.common.knob_registry import (
        SETTINGS_KNOBS,
    )

    def knob_validator(spec: dict) -> And:
        t = spec["type"]
        if t == "zstd_level":  # special: int 1-22
            return And(int, lambda n: 1 <= n <= 22)
        checks = [t]
        # list-typed knobs validate their ITEMS (registry pairing:
        # 'item_type' - see validate_knob_registry)
        if t is list:
            item = spec.get("item_type", str)
            checks.append(
                lambda xs, _item=item: all(
                    isinstance(x, _item) and len(x.strip()) > 0 for x in xs
                )
            )
        if spec.get("positive"):
            checks.append(lambda n: n > 0)
        if "min" in spec:
            m = spec["min"]
            checks.append(lambda n: n >= m)
        if "max" in spec:
            mx = spec["max"]
            checks.append(lambda n, _mx=mx: n <= _mx)
        if "choices" in spec:
            c = spec["choices"]
            checks.append(lambda s: s in c)
        if spec.get("nonempty"):
            if t is list:
                checks.append(lambda xs: len(xs) > 0)
            else:
                checks.append(lambda s: isinstance(s, str) and len(s.strip()) > 0)
        return And(*checks)

    schema_dict: dict = {}
    for section, knobs in SETTINGS_KNOBS.items():
        section_items: dict = {}
        for name, spec in knobs.items():
            if spec.get("required"):
                section_items[name] = knob_validator(spec)
            else:
                kw = {}
                if "default" in spec:
                    kw["default"] = spec["default"]
                section_items[Optional(name, **kw)] = knob_validator(spec)
        # A section whose knobs are ALL optional may itself be ABSENT
        # (callers read via .get(section, {}) and apply defaults there -
        # e.g. pause_digest; duckdb joined that class in T-008 B-002).
        # A section with a required knob (paths) must be present.
        # Mirrors the retired hand-written schema exactly.
        if any(spec.get("required") for spec in knobs.values()):
            schema_dict[section] = section_items
        else:
            schema_dict[Optional(section)] = section_items
    return Schema(schema_dict)


SETTINGS_SCHEMA = build_settings_schema()


# ------------------------------------------------------- unknown-knob guard


def validate_unknown_knobs(raw: dict, source: str) -> None:
    """Pre-pass: refuse anything the registry doesn't know, loudly.

    Runs BEFORE schema validation so the refusal can name the exact
    file, section and key - the schema library alone would produce a
    generic message. Also delivers the tombstone refusal for retired
    sections (e.g. pass_mgr -> moved to the environment folder).
    """
    from dpl.common.knob_registry import (
        RETIRED_SETTINGS_KNOBS,
        RETIRED_SETTINGS_SECTIONS,
        SETTINGS_KNOBS,
    )

    if not isinstance(raw, dict):
        return  # schema layer will refuse non-mappings in its own words

    for section, value in raw.items():
        if section in RETIRED_SETTINGS_SECTIONS:
            raise ValueError(
                f"{source}: RETIRED section '{section}': "
                f"{RETIRED_SETTINGS_SECTIONS[section]}"
            )
        if section not in SETTINGS_KNOBS:
            known = ", ".join(
                sorted(list(SETTINGS_KNOBS) + list(RETIRED_SETTINGS_SECTIONS))
            )
            raise ValueError(
                f"{source}: unknown settings section '{section}'. "
                f"Legal sections: {known}. "
                f"New knobs are born in dpl/common/knob_registry.py."
            )
        if not isinstance(value, dict):
            raise ValueError(
                f"{source}: section '{section}' must be a mapping of "
                f"knobs, got {type(value).__name__}"
            )
        for knob in value:
            if knob not in SETTINGS_KNOBS[section]:
                retired_key = f"{section}.{knob}"
                if retired_key in RETIRED_SETTINGS_KNOBS:
                    raise ValueError(
                        f"{source}: RETIRED knob '{section}.{knob}': "
                        f"{RETIRED_SETTINGS_KNOBS[retired_key]}"
                    )
                legal = ", ".join(sorted(SETTINGS_KNOBS[section]))
                raise ValueError(
                    f"{source}: unknown knob '{knob}' in section "
                    f"'{section}'. Legal knobs: {legal}. "
                    f"Check spelling or register the knob in "
                    f"dpl/common/knob_registry.py first."
                )


def normalize_settings(settings: dict) -> dict | None:
    """Post-validation fix-ups. Currently: derive runs_root default.

    runs_root omitted -> <landing_root>/_runs (sibling of the landing
    date-dirs, inside the staging root - the prune-safety contract in
    _prune_date_dirs depends on this location staying non-date-named).
    """
    if settings is None:
        return None
    paths = settings.get("paths", {})
    if not paths.get("runs_root"):
        paths["runs_root"] = str(Path(paths["landing_root"]) / "_runs")
    return settings


def load_config(path: str, schema: Schema) -> dict | None:
    """Load and validate a YAML file. Defaults to the per-source CONFIG_SCHEMA."""
    try:
        with open(path, "r") as fh:
            cfg = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        log.error("syntax error in %s: invalid YAML -> %s", path, exc)
        return None
    except FileNotFoundError:
        log.error("configuration file not found: %s", path)
        return None

    try:
        schema.validate(cfg)
    except SchemaError as e:
        log.error("validation error in %s: %s", path, e)
        return None

    from dpl.stg.lib.registry import _reject_retired_keys

    _reject_retired_keys(cfg)  # NEW - raises ValueError
    return cfg


def load_settings(path: str) -> dict[str, Any] | None:
    """Load the global writer/runtime settings from the given YAML file.

    Mandatory path argument - no guessing or defaults. Applies the
    runs_root derived default after schema validation.

    PT-040 Phase 2: unknown knobs refuse LOUDLY here (registry
    pre-pass) - a typo'd key never survives to confuse a run silently.
    Missing/unparsable files still return None (logged by load_config)
    - same behaviour as before; only the unknown-key case changed.
    """
    try:
        with open(path, "r") as fh:
            raw = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError):
        # missing/unparsable: let load_config deliver its own logged
        # error and None, exactly as before
        settings = load_config(path, SETTINGS_SCHEMA)
        return normalize_settings(settings) if settings else settings
    if isinstance(raw, dict):
        validate_unknown_knobs(raw, path)  # raises loudly - house pattern
    settings = load_config(path, SETTINGS_SCHEMA)
    return normalize_settings(settings) if settings else settings


# --------------------------------------------------------------- landing i/o
