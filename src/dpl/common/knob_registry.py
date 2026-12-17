# dpl/common/knob_registry.py
"""
The knob registry: the single authority for every legal knob in
settings.yaml.

Born in PT-040 Phase 2 (2026-11-20), replacing the old design rule
"unknown keys are tolerated" - misspelled knobs were silently ignored
and hunts began in the wrong machine. The registry inverts that:
  - every legal knob is declared HERE first (with type + default),
  - anything else in a settings file refuses LOUDLY naming the
    file, section, and key,
  - _templates/ documents the same knobs with comments, and the
    registry/_templates parity test keeps them in lockstep.

A knob is born here, then in _templates/ - never the reverse.

NOT used for per-source config.yaml files (connections/tables) - the
connector registry owns those. This registry owns settings.yaml only.
"""

from __future__ import annotations

from typing import Any

# ---------------------------------------------------------------------------
# Registry shape:
#   section -> knob -> {type, required, default, description}
# "type" is a python callable that the loaded yaml value must satisfy;
# validated by build_settings_schema() in common.py into a strict
# Schema (no Optional(str) catch-alls anywhere).
# ---------------------------------------------------------------------------

SETTINGS_KNOBS: dict[str, dict[str, dict[str, Any]]] = {
    # --- vault layer wiring (RETIRED in Phase 4 - lives in the env folder
    #     from then on). Kept as a tombstone section so the loud refusal
    #     can explain WHERE the key went instead of a bare "unknown key".
    #     empty = the section is refused if present; removal planned with
    #     Phase 4's vault rewiring.
    # "pass_mgr": {},     # RETIRED - see RETIRED_SETTINGS_SECTIONS
    "polars": {
        "batch_rows": {
            "type": int,
            "required": False,
            "default": 50000,
            "positive": True,
            "description": "rows per fetch/Polars batch in flight",
        },
        "strict_cast": {
            "type": bool,
            "required": False,
            "default": True,
            "description": "true: dtype overflow fails the table loudly; "
            "false: emergency silent-coerce valve (logged)",
        },
    },
    "paths": {
        "landing_root": {
            "type": str,
            "required": True,
            "nonempty": True,
            "description": "final published data root "
            "(<landing_root>/<date>/<folder>/<table>/)",
        },
        "scratch_root": {
            "type": str,
            "required": True,
            "nonempty": True,
            "description": "transient working area (DuckDB spill + staged "
            "parts) - SAME filesystem as landing_root",
        },
        "runs_root": {
            "type": str,
            "required": False,
            "nonempty": True,
            "description": "manifest archive root; omitted -> derived as "
            "<landing_root>/_runs by normalize_settings()",
        },
        "history_db": {
            "type": str,
            "required": False,
            "nonempty": True,
            "description": "SQLite history DB path; must not sit inside a "
            "landing date-dir",
        },
    },
    "storage": {
        "export_enabled": {
            "type": bool,
            "required": False,
            "description": "master switch for data-export writes (the "
            "operator entry point refuses export work when absent or "
            "false - default-DENY, R-020/DD-012); enabling REQUIRES "
            "export_notify_recipients",
        },
        "export_notify_recipients": {
            "type": list,
            "required": False,
            "nonempty": True,
            "item_type": str,
            "description": "mailboxes that receive exactly one audit "
            "email per export; REQUIRED (non-empty) when "
            "storage.export_enabled is true",
        },
    },
    "duckdb": {
        # T-008 B-002 (owner ruling): the legacy memory_limit knob is
        # RETIRED - see RETIRED_SETTINGS_KNOBS below. The per-session
        # limit is DERIVED from the budget knobs; nothing else sets it.
        "budget_percent": {
            "type": int,
            "required": False,
            "default": 40,
            "min": 1,
            "max": 60,
            "description": "aggregate DuckDB budget as a PERCENTAGE of total "
            "machine RAM (T-008 owner ruling: percentage, never absolute); "
            "ceiling 60 (owner ruling 2026-12-13: DuckDB's 80% default assumes "
            "sole occupancy - DPL shares the box with Python/Polars/Oracle/OS); "
            "the derived per-session limit = RAM x pct/100 / max_sessions",
        },
        "max_sessions": {
            "type": int,
            "required": False,
            "default": 8,
            "min": 1,
            "description": "machine-wide concurrent DuckDB session cap "
            "(all legs share it when trf/dwh arrive; growth is a measured "
            "per-environment decision)",
        },
        "spill_per_session": {
            "type": str,
            "required": False,
            "nonempty": True,
            # T-009 B-001 (owner ruling 2026-12-15, OQ-003): binary family
            # keeps the effective cap at 8 x 1024^3 now that "GB" scores
            # decimal (DuckDB unit semantics, J-072).
            "default": "8GiB",
            "description": "per-session spill ceiling (the engine knob is "
            "per-instance, so the aggregate on disk is max_sessions x this; "
            "a startup guard warns when that exceeds free scratch disk)",
        },
        "threads": {
            "type": int,
            "required": False,
            "positive": True,
            "description": "DuckDB parallelism; omitted -> all cores",
        },
    },
    "writer": {
        "compression": {
            "type": str,
            "required": False,
            "default": "zstd",
            "choices": ("zstd", "snappy"),
            "description": "Parquet codec: zstd (size/speed balance) or "
            "snappy (faster writes, larger files)",
        },
        "compression_level": {
            "type": "zstd_level",
            "required": False,
            # NOTE: deliberately NO default - matches the retired schema;
            # downstream (write_parquet) applies DuckDB's own default
            # when the key is absent.
            "description": "zstd codec level 1-22 (DuckDB default: 3)",
        },
        "max_file_mb": {
            "type": int,
            "required": False,
            "default": 512,
            "positive": True,
            "description": "part-split threshold in MB (target ~90% of this size)",
        },
        "keep_scratch_on_success": {
            "type": bool,
            "required": False,
            "default": False,
            "description": "retain the temp dir after success (debugging "
            "only; never true in production)",
        },
    },
    "extraction": {
        "max_parallel_connections": {
            "type": int,
            "required": False,
            "default": 1,
            "min": 1,
            "description": "how many connection folders extract "
            "simultaneously (renamed from "
            "max_parallel_folders by PT-041)",
        },
        "keepalive_minutes": {
            "type": int,
            "required": False,
            "min": 1,
            "description": "Oracle expire_time probe interval in minutes; "
            "below the firewall idle timeout",
        },
        # T-004 (DD-003): session-survival knobs. Both optional; the
        # deployed settings files stay byte-identical (code defaults
        # apply when absent) so the A/B legs differ by code only.
        "session_idle_recycle_minutes": {
            "type": int,
            "required": False,
            "default": 5,
            "min": 0,  # 0 = unbounded sentinel (DD-003); otherwise >= 1
            "description": "close+reopen a lane's session when its "
            "measured idle gap before a new table exceeds this many "
            "minutes (0 = never recycle on idle)",
        },
        "session_liveness_probe": {
            "type": bool,
            "required": False,
            "default": True,
            "description": "pre-fetch liveness probe safety net "
            "(read-only SQL on the EXISTING session - never a network/"
            "ICMP ping); false when corporate DB policy constrains "
            "probe-shaped SQL; idle-recycle keeps working without it",
        },
    },
    "pause": {
        "stale_days": {
            "type": int,
            "required": False,
            "default": 14,
            "min": 1,
            "description": "pause age (days) entering the once-per-night "
            "stale-pause digest email",
        },
    },
}

# Sections that USED to exist in settings.yaml and moved elsewhere. A
# present tombstone section gets a louder, more specific refusal than a
# plain unknown section: it names the destination.
RETIRED_SETTINGS_SECTIONS = {
    "pass_mgr": "the vault layer now reads pass_mgr.yaml from the ACTIVE "
    "ENVIRONMENT FOLDER (see config/environment.yaml) - remove the "
    "section from settings.yaml",
}

# Knobs that USED to exist in settings.yaml and are now retired (owner
# ruling 2026-12-13, T-008). Same tombstone pattern as the sections map:
# a present retired knob gets a louder, more specific refusal than a
# plain unknown knob - it names the replacement. Keys are "section.knob".
RETIRED_SETTINGS_KNOBS: dict[str, str] = {
    "duckdb.memory_limit": "retired by T-008 (the aggregate-memory bound): "
    "the per-session DuckDB limit is now DERIVED from "
    "duckdb.budget_percent / duckdb.max_sessions - remove the key; the "
    "budget knobs are the single source of truth",
}


def validate_knob_registry() -> None:
    """Self-check: the registry itself must be well-formed.

    Called by tests; a malformed registry is a developer error caught
    before any settings file ever reads it.
    """
    allowed_keys = {
        "type",
        "required",
        "default",
        "description",
        "positive",
        "min",
        "max",
        "choices",
        "nonempty",
        "item_type",
    }
    # KNOB-LEVEL retirement guard: a retired knob must NOT also be live
    # (owner ruling 2026-12-13, T-008 - same drift class as the section
    # overlap below).
    for retired in RETIRED_SETTINGS_KNOBS:
        r_section, _, r_knob = retired.partition(".")
        if r_section in SETTINGS_KNOBS and r_knob in SETTINGS_KNOBS[r_section]:
            raise ValueError(
                f"registry: '{retired}' is both retired and live - fix the registry"
            )
    # SECTION-LEVEL retirement check FIRST (bug found 2026-11-20: the
    # old knob-level overlap compared knob names against retired
    # SECTION names and never fired for a retired section itself).
    overlap = set(SETTINGS_KNOBS) & set(RETIRED_SETTINGS_SECTIONS)
    if overlap:
        raise ValueError(
            f"registry: section(s) {sorted(overlap)} are both "
            f"live and retired - fix the registry"
        )
    for section, knobs in SETTINGS_KNOBS.items():
        if not isinstance(section, str) or not section:
            raise ValueError(f"registry: bad section name {section!r}")
        for knob, spec in knobs.items():
            extra = set(spec) - allowed_keys
            # a list-typed knob MUST declare the item type; the schema
            # builder enforces list[str] through this pairing
            if spec.get("type") is list and "item_type" not in spec:
                raise ValueError(
                    f"registry: {section}.{knob}: list-typed knob must "
                    f"declare 'item_type'"
                )
            if extra:
                raise ValueError(
                    f"registry: {section}.{knob}: unknown spec key(s) {sorted(extra)}"
                )
            if spec.get("required") and "default" in spec:
                raise ValueError(
                    f"registry: {section}.{knob}: required knob cannot carry a default"
                )
            if not spec.get("required") and "default" not in spec:
                # allowed (e.g. threads: 'omitted -> all cores') but the
                # schema builder must know to treat it as no-default.
                pass
