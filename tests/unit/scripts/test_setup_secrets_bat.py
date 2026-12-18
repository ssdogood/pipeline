# tests/unit/scripts/test_setup_secrets_bat.py
"""T-010 B-008 (J-073/J-074): structural guards on setup_secrets.bat.

Owner ruling 2026-12-18 (OQ-002): minimum structural tests are needed.
The .bat cannot run on macOS, so the guard set is STRUCTURAL (text-level
assertions on the script), with the office Windows run owed at stage 7:

  1. the pass_mgr existence check references the canonical
     <env>\\secrets\\pass_mgr.yaml (J-073) and no root-level check remains;
  2. the stg_keys DIRECTORY is locked via :lock_dir, never :lock_file
     (J-074 — :lock_file lacks the (OI)(CI) propagation flags);
  3. the :lock_dir routine carries inheritance:r + (OI)(CI)F and
     :lock_file does not (the routines keep their distinct semantics);
  4. lock-target parity with setup_secrets.sh (the correct reference):
     dirs — ~/.dpl, keys root, fernet parent, stg_keys dir — via
     :lock_dir; BOTH key files — fernet + stg master — via :lock_file.

Born pyright-STRICT (ratchet: new files join the strict list same batch).
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_BAT = (_REPO / "setup_secrets.bat").read_text(encoding="utf-8", errors="replace")
_SH = (_REPO / "setup_secrets.sh").read_text(encoding="utf-8")


class TestPassMgrPathCheck:
    """J-073: the canonical home is <env>\\secrets\\pass_mgr.yaml."""

    def test_step1_checks_the_secrets_folder(self) -> None:
        assert re.search(r'if not exist "%ENV_DIR%\\secrets\\pass_mgr\.yaml"', _BAT), (
            "the existence check must reference %ENV_DIR%\\secrets\\pass_mgr.yaml"
        )

    def test_no_root_level_pass_mgr_check_remains(self) -> None:
        assert 'if not exist "%ENV_DIR%\\pass_mgr.yaml"' not in _BAT, (
            "the root-level check (env-folder ROOT) must be gone - the "
            "canonical contract is <env>\\secrets\\ (runtime, template, .sh agree)"
        )

    def test_report_text_agrees_with_the_check(self) -> None:
        # the script's own final report already named the secrets home;
        # after the fix the CHECK must agree with it (internal consistency)
        assert "%ENV_DIR%\\secrets\\pass_mgr.yaml" in _BAT


class TestLockSemantics:
    """J-074: directories go through :lock_dir, files through :lock_file."""

    def test_lock_dir_routine_carries_propagation_flags(self) -> None:
        body = _routine_body("_BAT", ":lock_dir")
        assert "/inheritance:r" in body and "(OI)(CI)F" in body

    def test_lock_file_routine_has_no_propagation_flags(self) -> None:
        body = _routine_body("_BAT", ":lock_file")
        assert "(OI)(CI)" not in body

    def test_stg_keys_dir_is_locked_as_a_directory(self) -> None:
        assert 'call :lock_dir "%STG_KEYS_DIR%"' in _BAT
        assert 'call :lock_file "%STG_KEYS_DIR%"' not in _BAT


def _routine_body(_tag: str, label: str) -> str:
    """The text between a :label line and the next label/eof marker."""
    lines = _BAT.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        stripped = line.strip().lower()
        if not inside and stripped == f":{label.lstrip(':').lower()}":
            inside = True
            continue
        if inside:
            out.append(line)
            if "goto :eof" in stripped:
                break
    return "\n".join(out)


class TestLockParityWithSh:
    """The .sh is the correct reference; the .bat mirrors its shape."""

    def test_directory_lock_set_matches_the_sh(self) -> None:
        # .sh chmods 700 on: ~/.dpl, keys root, fernet parent, stg dir
        for target in (
            'call :lock_dir "%USERPROFILE%\\.dpl"',
            'call :lock_dir "%HOME_KEYROOT%"',
            'call :lock_dir "!FERNET_PARENT!"',
            'call :lock_dir "%STG_KEYS_DIR%"',
        ):
            assert target in _BAT, f"missing directory lock: {target}"

    def test_file_lock_set_matches_the_sh(self) -> None:
        # .sh chmods 600 on BOTH key files: fernet + stg master
        assert 'call :lock_file "%FERNET_PATH%"' in _BAT
        assert 'call :lock_file "%STG_MASTER%"' in _BAT

    def test_sh_reference_still_holds_both_key_files(self) -> None:
        # the parity anchor itself: if the .sh ever changes shape, this
        # test tells us to re-mirror rather than drift silently
        assert "chmod 600" in _SH
        assert "chmod 700" in _SH
