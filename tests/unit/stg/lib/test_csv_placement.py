# tests/unit/stg/lib/test_csv_placement.py
"""T-010 B-005 (J-085): the registry-CSV placement contract.

Owner ruling 2026-12-17/18 (IMPL-005): ``stg/extractors/`` IS the home
for the schema-master CSVs; the stale side was the generator default +
doc/default messages. (T-011 B-007: the table-rules CSVs are GONE -
owner override, stg stores AS-IS.) This file pins the CONTRACT
end to end so the placement can never drift silently again:

  * every runtime resolver (oracle + ad extractors, the wrapper's pipe
    router, the generator default) resolves under ``stg/extractors/``;
  * a CSV found at the LEGACY location (``stg/`` root) refuses loudly,
    naming the file and the contracted home (migration safety, house
    pattern - the drift becomes visible, never silent).

Born pyright-STRICT (ratchet: new files join the strict list same batch).
Hermetic: every world is an absolute tmp path (the J-068 lesson); legacy
files created by a test are removed in finally (hermetic-world armor).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dpl.stg.extractors import ad_to_stg as adx
from dpl.stg.extractors import oracle_to_stg as orx
from dpl.stg.lib import generate_schemas as gs
from dpl.stg.lib.registry import refuse_legacy_registry_csvs
from dpl.wrapper import run as run_mod


class TestResolverParity:
    """Contract README == runtime == generator: every resolver lands in
    stg/extractors/."""

    def test_oracle_resolvers_point_at_extractors(self) -> None:
        assert orx._master_auto().endswith(  # pyright: ignore[reportPrivateUsage]
            "stg/extractors/schema_master_oracle_to_stg.csv"
        )
        # T-011 B-007: the table_rules resolver is GONE (owner override -
        # stg stores AS-IS; no dedup, no sort, no table rules)

    def test_ad_resolvers_point_at_extractors(self) -> None:
        assert adx._master_auto().endswith(  # pyright: ignore[reportPrivateUsage]
            "stg/extractors/schema_master_ad_to_stg.csv"
        )
        # T-011 B-007: the table_rules resolver is GONE (owner override -
        # stg stores AS-IS; no dedup, no sort, no table rules)

    def test_generator_default_points_at_extractors(self) -> None:
        assert gs.default_master_out().endswith(
            "stg/extractors/schema_master_oracle_to_stg.csv"
        )

    def test_wrapper_pipe_master_points_at_extractors(self, tmp_path: Path) -> None:
        """The wrapper's Pipe.master (run.py) resolves under extractors/."""
        d = tmp_path / "stg"
        d.mkdir()
        (d / "oracle_to_stg.yaml").write_text(
            yaml.safe_dump({"connections": {"ora": {"type": "oracle"}}, "tables": []}),
            encoding="utf-8",
        )
        pipe = run_mod._route_pipe("oracle_to_stg", d)  # pyright: ignore[reportPrivateUsage]
        # the exact contract: the master sits one level under stg/, in
        # extractors/ - not at the stg/ root
        assert Path(pipe.master).parent.name == "extractors"
        assert Path(pipe.master).name == "schema_master_oracle_to_stg.csv"


class TestLegacyRefusal:
    """A CSV at the legacy stg/ root refuses loudly, naming the file."""

    def _seed_legacy(self, root: Path, name: str) -> Path:
        stg = root / "stg"
        stg.mkdir(parents=True, exist_ok=True)
        legacy = stg / name
        legacy.write_text("x", encoding="utf-8")
        return legacy

    def test_legacy_file_refuses_naming_the_file(self, tmp_path: Path) -> None:
        legacy = self._seed_legacy(tmp_path, "schema_master_oracle_to_stg.csv")
        try:
            with pytest.raises(ValueError, match="schema_master_oracle_to_stg.csv"):
                refuse_legacy_registry_csvs(tmp_path)
        finally:
            legacy.unlink()

    def test_clean_env_passes(self, tmp_path: Path) -> None:
        (tmp_path / "stg").mkdir()
        assert refuse_legacy_registry_csvs(tmp_path) is None

    def test_oracle_prepare_refuses_with_a_legacy_csv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Integration: the refusal reaches the real prepare_run gate."""
        from dpl.env.environment import ResolvedEnvironment

        home = tmp_path / "home"
        (home / "config" / "development").mkdir(parents=True)
        (home / "config" / "environment.yaml").write_text(
            "environment: development\n", encoding="utf-8"
        )
        monkeypatch.setenv("DPL_HOME", str(home))

        def _resolve() -> ResolvedEnvironment:
            return ResolvedEnvironment(
                name="development", folder=home / "config" / "development"
            )

        monkeypatch.setattr(orx, "resolve_environment", _resolve)
        monkeypatch.setattr(orx, "validate_secrets_layout", lambda: None)

        stg = home / "config" / "development" / "stg"
        stg.mkdir()
        legacy = stg / "schema_master_oracle_to_stg.csv"
        legacy.write_text("x", encoding="utf-8")
        try:
            with pytest.raises(ValueError, match="extractors"):
                orx.prepare_run({"connections": {}, "tables": []}, {"paths": {}})
        finally:
            legacy.unlink()
