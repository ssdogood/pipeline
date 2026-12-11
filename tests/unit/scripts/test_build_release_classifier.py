# tests/unit/scripts/test_build_release_classifier.py
"""Regression armor for C1-CONF-002: the release classifier must DENY the
machine-local live env folders — the one category .gitignore protects —
so a bundle built on a populated machine can never distribute real
hostnames/recipients/vault-config pointers.

The DENY-prefix rule lives in ONE place (``classify``) and is shared by
the staging copy AND the staging re-verifier; the tests below pin both
halves of that sharing, plus the dry-run visibility contract.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_build_release():
    """scripts/ is not a package; load build_release.py by file path."""
    spec = importlib.util.spec_from_file_location(
        "build_release_under_test", _REPO_ROOT / "scripts" / "build_release.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


build_release = _load_build_release()


#: The live env words .gitignore protects (PT-040 4a selector regime).
LIVE_ENV_WORDS = ("development", "test", "production")


class TestLiveEnvDeny:
    """C1-CONF-002: live env folders never ship in the production bundle."""

    @pytest.mark.parametrize("word", LIVE_ENV_WORDS)
    def test_every_depth_of_live_env_folder_is_denied(self, word: str) -> None:
        for rel in (
            f"config/{word}/settings.yaml",
            f"config/{word}/secrets/pass_mgr.yaml",
            f"config/{word}/stg/backups/part-0001.parquet",
            f"config/{word}/email/email_service.yaml",
        ):
            included, reason = build_release.classify(Path(rel))
            assert included is False, rel
            assert "live env" in reason.lower(), reason

    @pytest.mark.parametrize(
        "rel",
        (
            "config/_example/settings.yaml",
            "config/_templates/settings.yaml",
            "config/environment.yaml",
            "config/logging.yaml",
        ),
    )
    def test_shared_config_still_ships(self, rel: str) -> None:
        included, _reason = build_release.classify(Path(rel))
        assert included is True, rel

    def test_staging_reverifier_braces_the_same_rule(self, tmp_path: Path) -> None:
        """The re-verifier shares classify(): a live-env file that ever
        reached the staging tree is a hard FATAL, not a silent ship."""
        staging = tmp_path / "staged"
        live = staging / "config" / "development" / "secrets"
        live.mkdir(parents=True)
        (live / "pass_mgr.yaml").write_text("method: fernet\n", encoding="utf-8")
        shared = staging / "config" / "_templates"
        shared.mkdir(parents=True)
        (shared / "settings.yaml").write_text("method: fernet\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            build_release._verify_staged(staging, build_release.classify)

    def test_clean_staging_tree_still_certifies(self, tmp_path: Path) -> None:
        """The brace must not fire on a legitimate tree (false-positive guard)."""
        staging = tmp_path / "staged"
        shared = staging / "config" / "_templates"
        shared.mkdir(parents=True)
        (shared / "settings.yaml").write_text("method: fernet\n", encoding="utf-8")
        count = build_release._verify_staged(staging, build_release.classify)
        assert count == 1

    def test_dry_run_prints_denial_reasons(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--dry-run makes every exclusion visible WITH reasons, even in
        non-verbose mode (the filter you cannot see is the filter you
        cannot trust — and C1-CONF-002 was exactly that)."""
        fake = tmp_path / "repo"
        fake.mkdir()
        (fake / "pyproject.toml").write_text(
            '[project]\nname = "dpl-fake"\nversion = "0.0.1"\n', encoding="utf-8"
        )
        (fake / "config" / "development").mkdir(parents=True)
        (fake / "config" / "development" / "settings.yaml").write_text(
            "a: 1\n", encoding="utf-8"
        )
        (fake / "config" / "_templates").mkdir(parents=True)
        (fake / "config" / "_templates" / "settings.yaml").write_text(
            "a: 1\n", encoding="utf-8"
        )
        build_release.dry_run(fake, verbose=False)
        out = capsys.readouterr().out
        assert "live env" in out.lower()
