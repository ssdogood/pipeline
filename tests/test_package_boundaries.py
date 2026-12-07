"""Package boundary disciplines, statically enforced (T-002 B-014, AC-011).

The restructure's rules are TESTS, not aspirations. This suite walks the
import graph of src/dpl/ with the ast module (nothing is executed) and
fails loudly the moment a discipline is violated, so regressions are
caught at the gate instead of at runtime.

Rules enforced (DD; BR R-005/R-006):
  1. Stage <-> stage imports forbidden: stg, trf, dwh never import
     each other - stages meet only through the outer wrapper (V-08).
  2. Wrapper touches stages through facades only: dpl.wrapper may
     import dpl.<stage>.facade, never stage internals (R-004/B-006).
  3. Stdlib-shadowing imports forbidden: no code may do
     'from dpl import logging' or 'from dpl import email' - the
     dpl.logging/dpl.email packages shadow stdlib names and such an
     import would silently bind the WRONG module.
  4. ARCH-D1: src/dpl/history/history_db.py is the ONLY module in
     src/dpl/ that may import sqlite3 (doctrine, CR-001/CR-006).
  5. CR-002 class extinction: no Path(__file__).resolve().parents[N]
     depth anchors anywhere in src/dpl/ - use dpl.common.paths.
  6. Connectors purity (B-006b A-18): dpl.connectors is a cross-cutting
     sibling of raw generic plumbing - it NEVER imports stage code
     (stg/trf/dwh), and stage vocabulary never leaks into it. The
     default session classifier staying transport-only is this rule's
     Sit-1 expression; this rule is its static guarantee.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
DPL = SRC / "dpl"

STAGES = ("stg", "trf", "dwh")
#: modules dpl.wrapper may import from each stage package - facade only
WRAPPER_ALLOWED_STAGE_IMPORTS = {f"dpl.{stage}.facade" for stage in STAGES}

_PY_FILES = sorted(DPL.rglob("*.py"))


def _modules() -> list[Path]:
    assert _PY_FILES, "src/dpl/ unexpectedly empty - test walker broken"
    return _PY_FILES


def _rel(path: Path) -> str:
    return str(path.relative_to(SRC))


def _imports_of(tree: ast.Module) -> set[str]:
    """Absolute imported module names (top level + relative resolved naively).

    Relative imports ('from . import x') are collected as-is with their
    level prefix; they matter only inside dpl, where absolute-name rules
    below are what we police.
    """
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.module:
                mods.add(("." * node.level) + node.module)
            elif node.module:
                mods.add(node.module)
            elif node.level:
                mods.add("." * node.level)
    return mods


def _dotted(path: Path) -> str:
    """Module path e.g. 'dpl.stg.lib.registry' for a file under src/."""
    parts = path.relative_to(SRC).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _owning_package(mod: str) -> str | None:
    """Which top-level dpl package a module belongs to ('stg', 'wrapper'...)."""
    if not mod.startswith("dpl."):
        return None
    parts = mod.split(".")
    return parts[1] if len(parts) > 1 else parts[0]


def _is_stage(pkg: str | None) -> bool:
    return pkg in STAGES


# ------------------------------------------------------------ rule helpers --


def _iter_modules() -> list[tuple[Path, str, ast.Module]]:
    out: list[tuple[Path, str, ast.Module]] = []
    for path in _modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        out.append((path, _dotted(path), tree))
    return out


MODULES = None


@pytest.fixture(scope="module")
def modules() -> list[tuple[Path, str, ast.Module]]:
    global MODULES
    if MODULES is None:
        MODULES = _iter_modules()
    return MODULES


# ------------------------------------------------------------------ rule 1 --


def test_stages_never_import_each_other(modules) -> None:
    """stg/trf/dwh may not import from one another, facade included."""
    violations: list[str] = []
    for _path, dotted, tree in modules:
        owner = _owning_package(dotted)
        if not _is_stage(owner):
            continue
        for mod in _imports_of(tree):
            target = _owning_package(mod)
            if _is_stage(target) and target != owner:
                violations.append(f"{dotted} imports {mod}")
    assert not violations, "stage<->stage imports:\n" + "\n".join(violations)


# ------------------------------------------------------------------ rule 2 --


def test_wrapper_imports_stages_via_facade_only(modules) -> None:
    """dpl.wrapper* may import stage FACADES only, never internals."""
    violations: list[str] = []
    for _path, dotted, tree in modules:
        owner = _owning_package(dotted)
        if owner != "wrapper":
            continue
        for mod in _imports_of(tree):
            target = _owning_package(mod)
            if _is_stage(target) and mod not in WRAPPER_ALLOWED_STAGE_IMPORTS:
                violations.append(f"{dotted} imports {mod}")
    assert not violations, "wrapper bypassed a stage facade:\n" + "\n".join(violations)


# ------------------------------------------------------------------ rule 3 --


def test_no_stdlib_shadow_imports(modules) -> None:
    """'from dpl import logging/email' binds the dpl package, not stdlib -
    which is precisely backwards for every caller. Forbidden outright."""
    hits: list[str] = []
    for path, _dotted, tree in modules:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "dpl":
                for alias in node.names:
                    if alias.name in ("logging", "email"):
                        hits.append(
                            f"{_rel(path)}:{node.lineno}: from dpl import {alias.name}"
                        )
    assert not hits, (
        "stdlib-shadow imports (bind dpl.logging/dpl.email, not stdlib):\n"
        + "\n".join(hits)
    )


# ------------------------------------------------------------------ rule 4 --


def test_sqlite3_confined_to_history_db(modules) -> None:
    """ARCH-D1: only dpl/history/history_db.py may import sqlite3."""
    violations: list[str] = []
    for path, dotted, tree in modules:
        if dotted == "dpl.history.history_db":
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlite3":
                        violations.append(f"{dotted}: import sqlite3")
            elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
                violations.append(f"{dotted}: from sqlite3 import ...")
    assert not violations, "ARCH-D1 violations:\n" + "\n".join(violations)


# ------------------------------------------------------------------ rule 5 --


def test_no_depth_anchor_patterns(modules) -> None:
    """CR-002 class: parents[N] breaks on every file move. Extinct in src.

    Text-level scan: flag only lines where '__file__' and 'parents['
    appear together - the depth-anchor pattern. parents[...] on other
    objects (e.g. dpl.common.paths' own upward walk over a parameter) is
    legitimate and not flagged.
    """
    violations: list[str] = []
    for path in _modules():
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "__file__" in line and "parents[" in line:
                violations.append(f"{_rel(path)}:{lineno}: {line.strip()}")
    assert not violations, "depth-anchor (CR-002) regressions:\n" + "\n".join(
        violations
    )


# ------------------------------------------------------------ rule 6 --


def test_connectors_never_import_stages(modules) -> None:
    """B-006b A-18: dpl.connectors is raw generic plumbing - importing
    any stage (stg/trf/dwh) reintroduces the upward dependency the
    family promotion exists to prevent."""
    violations: list[str] = []
    for _path, dotted, tree in modules:
        owner = _owning_package(dotted)
        if owner != "connectors":
            continue
        for mod in _imports_of(tree):
            target = _owning_package(mod)
            if _is_stage(target):
                violations.append(f"{dotted} imports {mod}")
    assert not violations, "connectors<->stage imports:\n" + "\n".join(violations)


# ------------------------------------------------------------ rule 7 --


#: B-010 owner-sanctioned exception (control-plane ruling, 2026-12-07):
#: the export RUNNER (dpl.storage.export) reads vault day keys through
#: dpl.secrets.stg_keys - the nightly-proven stg acquisition path. The
#: writer/engine/reader/formats stay vault-blind; ONLY this module and
#: ONLY stg_keys. This mirrors tests/unit/storage/test_boundary.py rule 8
#: (SANCTIONED_SECRETS_IMPORTS) at the repo-root boundary tier.
SANCTIONED_EXPORT_SECRETS_REACH = "dpl.storage.export"


def test_storage_never_imports_stages_or_secrets(modules) -> None:
    """T-003 R-001/NFR-006, DD-001: dpl.storage is a cross-cutting
    family like connectors - importing any stage (stg/trf/dwh) or the
    secrets/vault subsystem would smuggle stage doctrine or key-store
    coupling into root-level generic code. Key material arrives only
    as caller-built EncryptionKey objects (DD-003).

    B-010 exception: the export runner (dpl.storage.export) may reach
    dpl.secrets.stg_keys ONLY - pinned by module name; any other vault
    reach from any storage module still fails this rule."""
    violations: list[str] = []
    for _path, dotted, tree in modules:
        owner = _owning_package(dotted)
        if owner != "storage":
            continue
        for mod in _imports_of(tree):
            target = _owning_package(mod)
            if _is_stage(target) or target == "secrets":
                if dotted == SANCTIONED_EXPORT_SECRETS_REACH and mod == "dpl.secrets":
                    # the pinned runner reach: 'from dpl.secrets import
                    # stg_keys' records as the parent package here
                    continue
                violations.append(f"{dotted} imports {mod}")
    assert not violations, "storage boundary violations:\n" + "\n".join(violations)


# -------------------------------------------------------------- meta checks --


def test_stage_packages_have_facades() -> None:
    """Every stage exposes a facade - the wrapper's ONLY entry point."""
    for stage in STAGES:
        facade = DPL / stage / "facade.py"
        assert facade.is_file(), f"stage {stage} is missing its facade"


def test_boundary_test_walks_expected_module_count() -> None:
    """Guard against a silently-empty walk (e.g. wrong SRC root)."""
    count = len(_modules())
    assert count > 30, f"expected dozens of modules under src/dpl/, got {count}"
