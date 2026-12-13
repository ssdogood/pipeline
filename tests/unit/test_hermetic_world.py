# tests/unit/test_hermetic_world.py
"""T-007 (J-068): the suite's hermetic world must never reach the repo tree.

The hermetic conftest seed copies config/_templates verbatim; the template
carries RELATIVE REPLACE_ME_* path placeholders. Before T-007, tests
resolving paths from the seeded settings (e.g. the default history-db
path <landing_root>/_history/dpl_history.db) resolved them against the
suite's cwd, birthing pipeline/REPLACE_ME_STAGING_PATH/ on every run -
git-blind (empty dir + *.db ignored) and silent. T-007 substitutes the
PATH placeholders in the seeded development settings with absolute paths
inside the throwaway home; these tests are the permanent armor (R-002):

  * the default history-db resolution is absolute and lands inside the
    hermetic home (fails pre-fix: relative);
  * rule-based drift guard: EVERY string value under paths: in the seeded
    settings is absolute and inside the home - a future placeholder that
    sneaks in relative fails HERE, not as a mystery directory.

Non-path placeholders (duckdb.memory_limit) stay at their blank-skeleton
markers by design (T007-DD-001): the seed world mirrors an unfilled
environment truthfully.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import cast

import yaml

from dpl.history.history_db import resolve_db_path


def _seeded_development_settings() -> dict[str, object]:
    """The seeded development settings - the world the runtime resolves."""
    home = Path(os.environ["DPL_HOME"])
    settings_file = home / "config" / "development" / "settings.yaml"
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    # cast, not an annotated assignment: pyright-strict flags annotated
    # assignments FROM isinstance-narrowed dicts (the bare-dict narrowing
    # carries Unknown); cast is the clean idiom (measured, T-007 B-001).
    return cast(dict[str, object], raw)


def test_default_history_db_lands_inside_the_hermetic_home() -> None:
    """The production default-path resolution never yields a repo-relative path."""
    home = Path(os.environ["DPL_HOME"])
    resolved = resolve_db_path()
    assert resolved.is_absolute(), (
        f"history db path is RELATIVE ({resolved}) - it would birth "
        f"{resolved} against the suite cwd (J-068/T-007)"
    )
    assert resolved.is_relative_to(home), (
        f"history db path {resolved} escaped the hermetic home {home}"
    )


def test_seeded_settings_paths_section_is_all_absolute() -> None:
    """Rule-based drift guard: every string under paths: is absolute and
    inside the throwaway home - future placeholder drift fails here."""
    home = Path(os.environ["DPL_HOME"])
    raw_paths = _seeded_development_settings()["paths"]
    assert isinstance(raw_paths, dict)
    paths = cast(dict[str, object], raw_paths)
    assert paths, "the seeded settings must carry a paths section"
    for key, value in paths.items():
        if isinstance(value, str):
            resolved = Path(value)
            assert resolved.is_absolute(), (
                f"paths.{key} is RELATIVE ({value!r}) - the seeded world "
                f"must resolve absolutely (T-007/J-068)"
            )
            assert resolved.is_relative_to(home), (
                f"paths.{key} ({value!r}) escaped the hermetic home"
            )
