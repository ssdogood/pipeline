# tests/unit/test_pipe_examples_shape.py
"""T-010 B-006 (J-063): the tracked pipe EXAMPLES carry the shape the
loader actually accepts — AC-007's copy-and-fill onboarding dry-run.

The bug this armours against: the examples documented a name-nested
shape (`oracle_example:` wrapping `connections:`) that `_route_pipe`
REFUSES ("no connections: block") — the copy-and-fill onboarding trap
failed at the first run.

The dry-run, mechanically: fill every REPLACE_ME token, and the wrapper's
own routing validator must accept the result for BOTH pipe families. The
_templates/_example byte-identity is pinned here too (Vivas' sweep note:
the two trees must move together).

Born pyright-STRICT (ratchet: new files join the strict list same batch).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from dpl.stg.lib.extraction_config import validate_dpl_table_ids
from dpl.wrapper import run as run_mod

_PROJECT = Path(__file__).resolve().parents[2]
_TEMPLATES = _PROJECT / "config" / "_templates" / "stg"
_EXAMPLE = _PROJECT / "config" / "_example" / "stg"

_TOKEN = re.compile(r"REPLACE_ME_\w+")


def _filled(pipe: str) -> dict[str, Any]:
    """The example as an operator would leave it: every REPLACE_ME token
    filled, shape otherwise untouched."""
    text = (_TEMPLATES / f"{pipe}.yaml.example").read_text(encoding="utf-8")
    text = text.replace("REPLACE_ME_DPL_TABLE_ID", "demo_tbl")
    text = _TOKEN.sub("x", text)
    return yaml.safe_load(text)


class TestExampleShape:
    def test_both_examples_carry_the_loader_accepted_shape(self) -> None:
        """_route_pipe demands a TOP-LEVEL connections: mapping (J-063)."""
        for pipe in ("oracle_to_stg", "ad_to_stg"):
            doc = _filled(pipe)
            assert isinstance(doc.get("connections"), dict) and doc["connections"], (
                f"{pipe}.yaml.example: the example must document the "
                f"top-level connections: shape the loader accepts"
            )

    def test_copy_and_fill_routes_clean(self) -> None:
        """AC-007: the wrapper's OWN routing validator accepts the
        filled examples, for both families."""
        for pipe in ("oracle_to_stg", "ad_to_stg"):
            doc = _filled(pipe)
            assert validate_dpl_table_ids([(pipe, doc["tables"])]) is None

    def test_filled_example_passes_route_pipe(self, tmp_path: Path) -> None:
        """The end-to-end dry-run: file written where the wrapper looks
        for it, routed by the wrapper's real validator."""
        for pipe in ("oracle_to_stg", "ad_to_stg"):
            doc = _filled(pipe)
            (tmp_path / f"{pipe}.yaml").write_text(
                yaml.safe_dump(doc), encoding="utf-8"
            )
            routed = run_mod._route_pipe(pipe, tmp_path)  # pyright: ignore[reportPrivateUsage]
            assert routed.name == pipe

    def test_template_and_example_trees_are_byte_identical(self) -> None:
        """Vivas' sweep note (2026-12-18): the two example sets move
        together — pin it mechanically."""
        for name in ("oracle_to_stg.yaml.example", "ad_to_stg.yaml.example"):
            assert (_TEMPLATES / name).read_bytes() == (_EXAMPLE / name).read_bytes(), (
                f"{name}: _templates and _example diverged"
            )
