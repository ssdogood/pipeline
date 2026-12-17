# tests/unit/test_knob_registry.py
"""PT-040 Phase 2: the knob registry - unknown-key loud refusals.

Complements test_common.py's settings tests (which keep passing
unchanged: same types/ranges/defaults for known knobs). These tests
cover the NEW protection: unknown sections, unknown knobs, retired
sections - each refusing with the file, section and key named.
"""

import pytest
import yaml

from dpl.common.knob_registry import SETTINGS_KNOBS, validate_knob_registry
from dpl.env.loader import SETTINGS_SCHEMA, load_settings, validate_unknown_knobs

# ---------------------------------------------------------------- fixtures


def _base_settings() -> dict:
    """The minimal known-good settings payload (matches the old
    test_common.py fixture's shape: mandatory paths + duckdb)."""
    return {
        "paths": {
            "landing_root": "data/staging",
            "scratch_root": "data/scratch",
        },
        "duckdb": {},
    }


def _write_settings(tmp_path, payload: dict) -> str:
    p = tmp_path / "settings.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return str(p)


# ---------------------------------------------------------------- registry self-check


def test_registry_self_check_passes():
    validate_knob_registry()


def test_registry_covers_every_live_section():
    assert set(SETTINGS_KNOBS) == {
        "polars",
        "paths",
        "duckdb",
        "writer",
        "extraction",
        "pause",
        "storage",  # B-010: the export-gate section
    }


def test_registry_defaults_match_old_schema():
    """Defaults must not drift from the retired hand-written schema."""
    polars = SETTINGS_SCHEMA.validate(
        _base_settings()
        | {
            "polars": {},
            "writer": {},
            "extraction": {},
            "pause": {},
        }
    )
    assert polars["polars"]["batch_rows"] == 50000
    assert polars["polars"]["strict_cast"] is True
    assert polars["writer"]["compression"] == "zstd"
    # compression_level: deliberately no schema default (DuckDB applies
    # its own when absent) - absence is the faithful old behaviour
    assert "compression_level" not in polars["writer"]
    assert polars["writer"]["max_file_mb"] == 512
    assert polars["writer"]["keep_scratch_on_success"] is False
    assert polars["extraction"]["max_parallel_connections"] == 1
    assert polars["pause"]["stale_days"] == 14


# ---------------------------------------------------------------- known-knob sanity (old protection preserved)


def test_known_payload_still_loads_via_load_settings(tmp_path):
    settings = load_settings(_write_settings(tmp_path, _base_settings()))
    assert settings is not None
    # normalize_settings derived default applied as before
    # PT-046: separator-free (Windows yields backslashes)
    from pathlib import Path as _P

    assert _P(settings["paths"]["runs_root"]).name == "_runs"


def test_invalid_range_still_refused(tmp_path):
    # in-range values fine
    ok = _base_settings() | {"writer": {"compression_level": 22}}
    assert load_settings(_write_settings(tmp_path, ok)) is not None
    # out-of-range refused
    bad = _base_settings() | {"writer": {"compression_level": 23}}
    assert load_settings(_write_settings(tmp_path, bad)) is None


# ---------------------------------------------------------------- unknown section


def test_unknown_section_refuses_loudly(tmp_path):
    payload = _base_settings() | {"polars_extra": {"batch_rows": 1}}
    with pytest.raises(ValueError) as ei:
        validate_unknown_knobs(payload, "settings.yaml")
    msg = str(ei.value)
    assert "unknown settings section 'polars_extra'" in msg
    assert "knob_registry" in msg
    assert "polars" in msg and "duckdb" in msg  # legal sections named


def test_unknown_knob_in_known_section_refuses_naming_it(tmp_path):
    payload = _base_settings() | {"duckdb": {"memori_limit": "10GB"}}
    with pytest.raises(ValueError) as ei:
        validate_unknown_knobs(payload, "settings.yaml")
    msg = str(ei.value)
    assert "unknown knob 'memori_limit'" in msg
    assert "section 'duckdb'" in msg
    assert "budget_percent" in msg  # legal knobs named


def test_misspelled_paths_knob_no_longer_silent(tmp_path):
    """THE headline regression: the old schema's catch-all silently
    ignored 'landing_roots'; the registry refuses it by name."""
    payload = {
        "paths": {
            "landing_roots": "data/staging",  # typo'd
            "scratch_root": "data/scratch",
        },
        "duckdb": {},
    }
    with pytest.raises(ValueError) as ei:
        load_settings(_write_settings(tmp_path, payload))
    msg = str(ei.value)
    assert "unknown knob 'landing_roots'" in msg
    assert "section 'paths'" in msg


# ---------------------------------------------------------------- retired section


def test_retired_pass_mgr_section_explains_destination(tmp_path):
    payload = _base_settings() | {"pass_mgr": {"environment": "laptop"}}
    with pytest.raises(ValueError) as ei:
        load_settings(_write_settings(tmp_path, payload))
    msg = str(ei.value)
    assert "RETIRED section 'pass_mgr'" in msg
    assert "environment folder" in msg.lower()


# ---------------------------------------------------------------- version-skew framing


def test_version_skew_refusal_mentions_registration(tmp_path):
    """A config referencing a knob THIS code version doesn't know =
    code/config version skew - the refusal teaches where knobs are
    born, so a config travelling dev->test->prod names its fix."""
    payload = _base_settings() | {
        "writer": {"keep_scratch_on_succes": True}  # pre-PT-040 style typo
    }
    with pytest.raises(ValueError) as ei:
        load_settings(_write_settings(tmp_path, payload))
    assert "knob_registry" in str(ei.value)


# ---------------------------------------------------------------- registry self-check refusals
# validate_knob_registry() guards against DEVELOPER error (a malformed
# registry must die before any settings file reads it). Its refusal
# branches deserve coverage exactly like everything else.
#
# MUTATION-SAFETY NOTE (bug found 2026-11-20): the restore pattern must
# be a DEEP copy. dict(SETTINGS_KNOBS) shares nested spec dicts, so a
# test injecting a key into a nested spec poisons the registry for
# every later test while the top-level restore looks fine. Always
# copy.deepcopy here.

import copy as _copy


def _mutated_registry(mutate) -> None:
    """Run validate_knob_registry() against a mutated deep copy of the
    registry, then restore the pristine one - guaranteed."""
    from dpl.common import knob_registry as kr

    original = _copy.deepcopy(kr.SETTINGS_KNOBS)
    try:
        mutate(kr.SETTINGS_KNOBS)
        kr.validate_knob_registry()  # must NOT raise for a valid registry
    finally:
        kr.SETTINGS_KNOBS.clear()
        kr.SETTINGS_KNOBS.update(original)


def test_self_check_accepts_pristine_registry():
    from dpl.common.knob_registry import validate_knob_registry

    validate_knob_registry()  # None = well-formed; no assertion needed


def test_self_check_rejects_bad_section_name():
    from dpl.common import knob_registry as kr

    def poison(registry):
        registry[""] = {}

    with pytest.raises(ValueError, match="bad section name"):
        _mutated_registry(poison)
    # restore proof: self-check passes again afterwards
    kr.validate_knob_registry()


def test_self_check_rejects_unknown_spec_key():
    def poison(registry):
        registry["duckdb"]["threads"]["range"] = "1-4"

    with pytest.raises(ValueError, match="unknown spec key"):
        _mutated_registry(poison)


def test_self_check_rejects_required_knob_with_default():
    def poison(registry):
        # T-008 B-002: duckdb.memory_limit is no longer required, so the
        # poison targets a knob that IS (paths.landing_root)
        registry["paths"]["landing_root"]["default"] = "data/staging"

    with pytest.raises(ValueError, match="cannot carry a default"):
        _mutated_registry(poison)


def test_self_check_rejects_section_both_live_and_retired():
    def poison(registry):
        registry["pass_mgr"] = {"environment": {"type": str}}

    with pytest.raises(ValueError, match="both live and retired"):
        _mutated_registry(poison)


def test_mutation_leaves_registry_pristine_afterwards():
    """Regression lock for the shallow-copy poisoning bug: after any
    mutation test, the registry must pass the self-check unchanged."""
    from dpl.common import knob_registry as kr
    from dpl.common.knob_registry import validate_knob_registry

    snapshot_before = _copy.deepcopy(kr.SETTINGS_KNOBS)
    validate_knob_registry()
    assert kr.SETTINGS_KNOBS == snapshot_before


# ---------------------------------------------------------------- T-008 B-002: the aggregate-bound knobs


def test_t008_duckdb_knobs_registered():
    """The three T-008 knobs exist with the ruled template defaults, and
    the legacy memory_limit knob is RETIRED (owner ruling 2026-12-13:
    knocked off entirely - tombstone refusal, per DD-005 amendment)."""
    knobs = SETTINGS_KNOBS["duckdb"]
    assert knobs["budget_percent"]["default"] == 40
    assert knobs["budget_percent"]["min"] == 1
    assert knobs["budget_percent"]["max"] == 60  # owner ceiling ruling
    assert knobs["max_sessions"]["default"] == 8
    assert knobs["max_sessions"]["min"] == 1
    # T-009 B-001 (owner ruling 2026-12-15): binary family - "8GB" would
    # now score 8 x 1000^3 under DuckDB unit semantics (J-072)
    assert knobs["spill_per_session"]["default"] == "8GiB"
    # the legacy knob is RETIRED (owner ruling 2026-12-13)
    assert "memory_limit" not in knobs


@pytest.mark.parametrize("bad", [0, 61, 101, -5, "40", "abc"])
def test_budget_percent_out_of_range_refuses(bad, tmp_path):
    payload = _base_settings() | {"duckdb": {"budget_percent": bad}}
    assert load_settings(_write_settings(tmp_path, payload)) is None


@pytest.mark.parametrize("bad", [0, -1, "8"])
def test_max_sessions_out_of_range_refuses(bad, tmp_path):
    payload = _base_settings() | {"duckdb": {"max_sessions": bad}}
    assert load_settings(_write_settings(tmp_path, payload)) is None


@pytest.mark.parametrize("bad", ["", "   "])
def test_spill_per_session_empty_refuses(bad, tmp_path):
    payload = _base_settings() | {"duckdb": {"spill_per_session": bad}}
    assert load_settings(_write_settings(tmp_path, payload)) is None


def test_duckdb_defaults_fill_via_schema_layer():
    """A present-but-sparse duckdb section gets the template defaults
    filled by the schema layer (registry defaults are the single source;
    same pattern as test_registry_defaults_match_old_schema)."""
    validated = SETTINGS_SCHEMA.validate(_base_settings() | {"duckdb": {"threads": 2}})
    assert validated["duckdb"]["budget_percent"] == 40
    assert validated["duckdb"]["max_sessions"] == 8
    assert validated["duckdb"]["spill_per_session"] == "8GiB"


def test_duckdb_section_may_be_absent_entirely(tmp_path):
    """T-008 B-002: with every duckdb knob optional, the section itself
    is optional - settings without it load (the policy edge applies the
    template defaults from there)."""
    payload = {
        "paths": {"landing_root": "data/staging", "scratch_root": "data/scratch"}
    }
    settings = load_settings(_write_settings(tmp_path, payload))
    assert settings is not None
    assert "duckdb" not in settings or settings.get("duckdb") in (None, {})


def test_retired_memory_limit_knob_refuses_with_replacement(tmp_path):
    """T-008 B-002 (owner ruling): a settings file still carrying the
    retired duckdb.memory_limit key is refused LOUDLY, naming its
    replacement - the knob-level tombstone pattern (same as pass_mgr)."""
    payload = _base_settings() | {"duckdb": {"memory_limit": "16GB"}}
    with pytest.raises(ValueError) as ei:
        load_settings(_write_settings(tmp_path, payload))
    msg = str(ei.value)
    assert "RETIRED knob 'duckdb.memory_limit'" in msg
    assert "budget_percent" in msg  # the replacement is named


def test_registry_self_check_rejects_retired_knob_that_is_also_live():
    """The knob-level retirement guard fires if a tombstoned knob is
    ever re-registered as live (drift tripwire)."""
    from dpl.common import knob_registry as kr

    snapshot = _copy.deepcopy(kr.SETTINGS_KNOBS)
    retired_snapshot = dict(kr.RETIRED_SETTINGS_KNOBS)
    threads_snapshot = kr.SETTINGS_KNOBS["duckdb"]["threads"]
    try:
        kr.RETIRED_SETTINGS_KNOBS.clear()
        kr.RETIRED_SETTINGS_KNOBS["duckdb.threads"] = "test"
        kr.SETTINGS_KNOBS["duckdb"]["threads"] = {"type": int, "required": False}
        with pytest.raises(ValueError, match="both retired and live"):
            kr.validate_knob_registry()
    finally:
        kr.RETIRED_SETTINGS_KNOBS.clear()
        kr.RETIRED_SETTINGS_KNOBS.update(retired_snapshot)
        kr.SETTINGS_KNOBS["duckdb"]["threads"] = threads_snapshot
    validate_knob_registry()
    assert kr.SETTINGS_KNOBS == snapshot
