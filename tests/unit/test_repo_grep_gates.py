# tests/unit/test_repo_grep_gates.py
"""Repo-wide grep gates promised by the cycle-1 findings.

Two promises become enforcement here:

  * C1-HEALTH-003 + C1-HEALTH-010: the stale invocation-hint families
    (the dissolved ``lib.`` and ``wrapper.`` module spellings after
    ``python -m``) were swept on the batch-C branch; this gate makes the
    sweep permanent - a re-introduced stale spelling fails a test, not a
    3 AM operator confusion. The reviewer's recommended repo-wide grep
    gate, born as one. (This file deliberately never spells the stale
    patterns out literally - it would flag itself; the gate scans tests
    too, on purpose.)
  * C1-HEALTH-005(3): the stg_keys seam comment promises "Production
    code must NEVER call these (gate greps for it)" - THIS is that gate.
    The peek_/poke_/forge_ test seams must never appear in production
    sources outside their definition module.

Scope notes: gate 1 scans every tracked text file EXCEPT the runtime
artifact trees (logs/, secrets/, data/, dist/ - machine-local, not repo
truth). Gate 2 scans production sources only (src/, scripts/, demo/);
tests are the seams' sanctioned consumers.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Machine-local / build trees that are not repo truth.
SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        ".conda",
        ".tmp",
        ".vscode",
        "logs",
        "secrets",
        "data",
        "dist",
    }
)

TEXT_SUFFIXES = frozenset(
    {".py", ".md", ".yaml", ".yml", ".sh", ".bat", ".txt", ".toml", ".cfg", ".ini"}
)

#: C1-HEALTH-003 + C1-HEALTH-010: stale invocation spellings.
STALE_HINT = re.compile(r"python -m (?:lib|wrapper)\.")

#: C1-HEALTH-005(3): the peek_/poke_/forge_ test seams.
SEAM = re.compile(r"\b(?:peek_|poke_|forge_)")

#: The seams' sanctioned definition home (stg_keys.py:461-465 documents
#: the test-only surface; the gate above is what makes that promise true).
SEAM_DEFINITION_HOME = Path("src/dpl/secrets/stg_keys.py")


def _text_files(root: Path, *, skip_tests: bool) -> list[Path]:
    """Every text file under root, minus runtime trees (and tests, when asked)."""
    out: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIR_NAMES for part in rel.parts):
            continue
        if skip_tests and "tests" in rel.parts:
            continue
        out.append(path)
    return out


def _find_violations(
    root: Path,
    pattern: re.Pattern[str],
    *,
    skip_tests: bool,
    exclude_rel: Path | None = None,
    rel_base: Path = REPO_ROOT,
) -> list[Path]:
    """Every text file under root whose CONTENT matches pattern.

    Returned paths are relative to rel_base (REPO_ROOT for the real
    gates - the identity the messages print); exclude_rel is an
    exemption in that same space.
    """
    hits: list[Path] = []
    for path in _text_files(root, skip_tests=skip_tests):
        rel = path.relative_to(rel_base)
        if exclude_rel is not None and rel == exclude_rel:
            continue
        if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
            hits.append(rel)
    return hits


class TestStaleInvocationHints:
    """C1-HEALTH-003 + C1-HEALTH-010: the sweep stays swept."""

    def test_no_stale_python_dash_m_spelling(self) -> None:
        offenders = [
            p.as_posix()
            for p in _find_violations(REPO_ROOT, STALE_HINT, skip_tests=False)
        ]
        assert not offenders, (
            "stale invocation hint (a dissolved lib./wrapper. module "
            "spelling) - the dpl.* package moved; spell hints as "
            "'python -m dpl.stg.lib.generate_schemas' / "
            "'python -m dpl.wrapper.run': " + ", ".join(offenders)
        )

    def test_the_correct_spells_exist_where_the_sweep_put_them(self) -> None:
        """Belt: the gate must not pass vacuously (e.g. if a walker bug
        scanned nothing) - the dpl.* spells still exist at their swept sites."""
        joined = "\n".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in _text_files(REPO_ROOT, skip_tests=False)
            if p.relative_to(REPO_ROOT).parts[0] in {"src", "scripts"}
        )
        assert "python -m dpl.stg.lib.generate_schemas" in joined
        assert "python -m dpl.wrapper.run" in joined


class TestSeamUsage:
    """C1-HEALTH-005(3): production code never calls the test seams."""

    def test_seams_appear_only_in_their_definition_home(self) -> None:
        offenders: list[str] = []
        production_roots = (
            REPO_ROOT / "src",
            REPO_ROOT / "scripts",
            REPO_ROOT / "demo",
        )
        for root in production_roots:
            offenders += [
                p.as_posix()
                for p in _find_violations(
                    root, SEAM, skip_tests=True, exclude_rel=SEAM_DEFINITION_HOME
                )
            ]
        assert not offenders, (
            "peek_/poke_/forge_ test seams used outside their definition "
            "home (src/dpl/secrets/stg_keys.py) - production code must "
            "never call them: " + ", ".join(offenders)
        )

    def test_the_definition_home_still_defines_the_seams(self) -> None:
        """Belt: the seam home must remain the single definition site."""
        text = (REPO_ROOT / SEAM_DEFINITION_HOME).read_text(encoding="utf-8")
        for name in ("peek_entries", "poke_entries", "forge_seal"):
            assert f"def {name}" in text


class TestGateHelperUnits:
    """The walkers' filter branches, exercised on a planted tmp tree.

    These keep the gate machinery itself at 100% coverage AND prove the
    filters actually filter (a gate that scans nothing passes vacuously).
    """

    @staticmethod
    def _plant(root: Path) -> None:
        # The stale spells are BUILT, never spelled literally: gate 1 scans
        # this very file, so a literal planting would trip the gate on itself.
        lib_spell = "python -m " + "lib.legacy"
        wrapper_spell = "python -m " + "wrapper.run"
        (root / "src" / "pkg").mkdir(parents=True)
        (root / "src" / "pkg" / "clean.py").write_text("x = 1\n", encoding="utf-8")
        (root / "src" / "pkg" / "dirty.py").write_text(
            f"CMD = {lib_spell!r}\n", encoding="utf-8"
        )
        (root / "tests").mkdir()
        (root / "tests" / "test_dirty.py").write_text(
            f"{wrapper_spell}\n", encoding="utf-8"
        )
        (root / "logs").mkdir()
        (root / "logs" / "dirty.log.md").write_text(f"{lib_spell}\n", encoding="utf-8")
        (root / "notes.bin").write_bytes(b"\x00\x01")  # non-text suffix
        (root / "fake.txt").mkdir()  # a DIRECTORY wearing a text suffix

    def test_text_files_filters(self, tmp_path: Path) -> None:
        self._plant(tmp_path)
        all_scanned = _text_files(tmp_path, skip_tests=False)
        names = {p.relative_to(tmp_path).as_posix() for p in all_scanned}
        # non-text suffix + runtime tree + dir-wearing-text-suffix filtered
        assert "notes.bin" not in names
        assert not any(n.startswith("logs/") for n in names)
        assert "fake.txt" not in names
        # tests/ INCLUDED when skip_tests=False
        assert "tests/test_dirty.py" in names
        # tests/ EXCLUDED when skip_tests=True
        excluded = {
            p.relative_to(tmp_path).as_posix()
            for p in _text_files(tmp_path, skip_tests=True)
        }
        assert "tests/test_dirty.py" not in excluded
        assert "src/pkg/dirty.py" in excluded

    def test_find_violations_catches_planted_and_honours_exclude(
        self, tmp_path: Path
    ) -> None:
        self._plant(tmp_path)
        hits = {
            p.as_posix()
            for p in _find_violations(
                tmp_path, STALE_HINT, skip_tests=False, rel_base=tmp_path
            )
        }
        # logs/ is a SKIP_DIR_NAMES tree - the planted file there is filtered
        assert hits == {"src/pkg/dirty.py", "tests/test_dirty.py"}
        # skip_tests drops the tests/ hit
        hits2 = {
            p.as_posix()
            for p in _find_violations(
                tmp_path, STALE_HINT, skip_tests=True, rel_base=tmp_path
            )
        }
        assert hits2 == {"src/pkg/dirty.py"}
        # exclude_rel exempts the definition-home-style file
        hits3 = {
            p.as_posix()
            for p in _find_violations(
                tmp_path,
                STALE_HINT,
                skip_tests=False,
                rel_base=tmp_path,
                exclude_rel=Path("src/pkg/dirty.py"),
            )
        }
        assert hits3 == {"tests/test_dirty.py"}
