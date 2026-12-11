"""dpl.storage boundary audit — static import-graph rules (AC-011).

Extends the connectors' established pattern (tests/test_package_boundaries.py
rules 1-6) with the storage-family rules the BR makes executable:

  7. dpl.storage NEVER imports stage code (stg/trf/dwh) — R-001.
  8. dpl.storage NEVER imports the secrets/vault subsystem — NFR-006,
     DD-003 (key material arrives caller-built inside EncryptionKey).
     B-010 exception (owner-sanctioned, control-plane ruling): the
     export RUNNER (export.py) reads day keys via dpl.secrets.stg_keys,
     the nightly-proven stg acquisition path - SANCTIONED_SECRETS_
     IMPORTS pins exactly this one import; everything else still bites.
  9. dpl.storage NEVER imports sqlite3 — ARCH-D1 (exports-table access
     rides dpl.history when it arrives in B-010).
 10. duckdb is imported ONLY by engine modules — the R-012 seam: if a
     duckdb reference appears in orchestration code the engine swap
     dies at that line (DD-002).
 11. stg consumes dpl.storage through its PUBLIC surface only — the
     DD-005 composition discipline (B-007): stage code may import the
     package root, never dpl.storage.writer/.engine/.reader internals.
     The adapter seam stays explicit; the engine swap stays possible.

Nothing here EXECUTES dpl.storage; it walks the import graph with ast
(same walker style as the pipeline-wide suite). A discipline that is
a test, not an aspiration.

Self-proof: the last two tests exercise the walker's own branches and
prove its TEETH on a synthetic rogue module (an audit that cannot fail
on real violations is decoration, not a gate).
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[3] / "src"
STORAGE = SRC / "dpl" / "storage"

FORBIDDEN_DPL_TARGETS = ("stg", "trf", "dwh", "secrets")


def _stg_modules() -> list[tuple[Path, str, ast.Module]]:
    """(path, dotted-name, parsed-tree) for every stg module, with the
    same wrong-root guard as _storage_modules (B-007: stg-side arm)."""
    root = SRC / "dpl" / "stg"
    mods: list[tuple[Path, str, ast.Module]] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parts = path.relative_to(SRC).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mods.append((path, ".".join(parts), tree))
    assert mods, "stg module walk came back empty - wrong root?"
    return mods


def _storage_reach_violations(
    mods: list[tuple[Path, str, ast.Module]],
) -> list[str]:
    """Rule 11 (B-007, DD-005 composition discipline): stg consumes
    dpl.storage through its PUBLIC surface only - the package root.
    Reaching into dpl.storage.writer / .engine / .reader internals from
    stage code couples stg to storage implementation modules, killing
    the seam the adapter architecture depends on (and the engine swap
    with it)."""
    violations: list[str] = []
    for _path, name, tree in mods:
        for mod in _imports_of(tree):
            if mod.startswith("dpl.storage.") and mod != "dpl.storage":
                violations.append(
                    f"{name}: reaches storage internals via {mod!r} "
                    "(composition must go through the public surface, DD-005)"
                )
    return violations


def _imports_of(tree: ast.Module) -> set[str]:
    """Collected imported module names, absolute where spellable.

    Storage modules import absolutely (dpl.storage.x, duckdb, sqlite3)
    and relatively only for package-internal names ('from .keys import
    ...'), which never implicate the policed targets. We record plain
    module names; the prefix rules below do the policing.
    """
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "dpl.secrets":
                # B-010: the vault boundary needs per-NAME precision -
                # record dpl.secrets.<alias> so SANCTIONED_SECRETS_IMPORTS
                # can pin stg_keys EXACTLY; any other vault name (a new
                # secrets module, forge_seal, etc.) still bites.
                for alias in node.names:
                    mods.add(f"{node.module}.{alias.name}")
            elif node.module:
                mods.add(node.module)
            # bare 'from . import x' (module is None): the imported NAMES
            # are package siblings - harmless here, but record them so a
            # sibling named e.g. 'duckdb' cannot slip through unseen.
            else:
                for alias in node.names:
                    mods.add(alias.name)
    return mods


def _storage_modules() -> list[tuple[Path, str, ast.Module]]:
    """(path, dotted-name, parsed-tree) for every storage module, with
    a guard against a silently-empty walk (wrong-root protection)."""
    out: list[tuple[Path, str, ast.Module]] = []
    for path in sorted(STORAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        parts = path.relative_to(SRC).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        out.append((path, ".".join(parts), tree))
    assert out, "storage package unexpectedly empty - walker broken"
    return out


#: B-010 owner-sanctioned exception (control-plane ruling, 2026-12-07):
#: the export RUNNER reads vault day keys through dpl.secrets.stg_keys -
#: the exact nightly-proven acquisition path stg itself uses. The
#: writer/engine/reader/formats stay vault-blind; ONLY this module and
#: ONLY stg_keys. Any other secrets reach from ANY storage module
#: still fails the audit.
SANCTIONED_SECRETS_IMPORTS = {"dpl.storage.export": "dpl.secrets.stg_keys"}


def _rule79_violations(
    modules: list[tuple[Path, str, ast.Module]],
) -> list[str]:
    """Rules 7-9 detector, factored so it can be proven on a rogue tree."""
    violations: list[str] = []
    for _path, dotted, tree in modules:
        for mod in _imports_of(tree):
            if mod == "sqlite3" or mod.startswith("sqlite3."):
                violations.append(f"{dotted}: import sqlite3 (ARCH-D1)")
            if not mod.startswith("dpl."):
                continue
            target = mod.split(".")[1] if mod.count(".") >= 1 else ""
            if target in FORBIDDEN_DPL_TARGETS:
                # the single sanctioned exception: export runner -> stg_keys
                if SANCTIONED_SECRETS_IMPORTS.get(dotted) == mod:
                    continue
                kind = "stage" if target in ("stg", "trf", "dwh") else "secrets/vault"
                violations.append(f"{dotted}: import {mod} ({kind} boundary)")
    return violations


def _rule10_violations(
    modules: list[tuple[Path, str, ast.Module]],
) -> list[str]:
    """Rule 10 detector, factored so it can be proven on a rogue tree."""
    violations: list[str] = []
    for path, dotted, tree in modules:
        if path.name == "engine.py":
            continue
        for mod in _imports_of(tree):
            if mod == "duckdb" or mod.startswith("duckdb."):
                violations.append(f"{dotted}: imports duckdb outside the engine seam")
    return violations


def test_no_stage_secrets_or_sqlite_imports() -> None:
    """Rules 7-9: no stage code, no vault subsystem, no sqlite3 — ever."""
    violations = _rule79_violations(_storage_modules())
    assert not violations, "dpl.storage boundary violations:\n" + "\n".join(violations)


def test_duckdb_confined_to_engine_modules() -> None:
    """Rule 10: the engine seam is real — duckdb appears ONLY in engine.py.

    Relative self-imports ('.engine', '.errors', ...) are fine in every
    module; the ENGINE itself is the only module allowed to name duckdb,
    so tomorrow's swap touches only one file (R-012, DD-002).
    """
    violations = _rule10_violations(_storage_modules())
    assert not violations, "duckdb leaked past the engine seam:\n" + "\n".join(
        violations
    )


def test_stg_consumes_storage_public_surface_only() -> None:
    """Rule 11 (B-007): stg's composition reaches dpl.storage ONLY via
    the package root (write_parquet.py imports EncryptionKey /
    StorageWriter / StorageVerificationError from dpl.storage - never
    from dpl.storage.writer or .engine internals)."""
    violations = _storage_reach_violations(_stg_modules())
    assert not violations, "stg reached into storage internals:\n" + "\n".join(
        violations
    )


# --------------------------------------------- walker self-proof (teeth) --


def test_walker_collects_every_import_form() -> None:
    """The ast walker sees every import FORM storage code could use.

    Positive proof on a synthetic module (not shipped code): absolute
    import, from-import, and bare relative 'from . import x' - so the
    helper's branches are all live and future storage modules that
    slip any import form through still get policed.
    """
    src = (
        "import duckdb\n"
        "from dpl.storage.errors import StorageError\n"
        "from . import keys\n"
        "from .keys import EncryptionKey\n"
    )
    tree = ast.parse(src)
    mods = _imports_of(tree)
    assert "duckdb" in mods
    assert "dpl.storage.errors" in mods
    assert "keys" in mods  # bare relative: module is None, names captured


def test_walker_bites_on_real_violations(tmp_path: Path) -> None:
    """A synthetic package with REAL violations must FAIL these audits.

    The two audited modules (rules 7-10) walk the SHIPPED tree, so their
    own teeth are proven here against a rogue package that commits all
    the sins: sqlite3, dpl.secrets, dpl.stg, and duckdb outside
    engine.py. If the walker regresses into toothlessness, this test
    catches it before any real module relies on it.
    """
    pkg = tmp_path / "dpl" / "storage"
    pkg.mkdir(parents=True)
    for good in ("__init__.py", "errors.py"):
        (pkg / good).write_text("", encoding="utf-8")
    sins = (
        "import sqlite3\n"  # ARCH-D1 violation
        "import duckdb\n"  # outside engine.py -> seam violation
        "from dpl.stg.lib import write_parquet\n"  # stage boundary
        "from dpl.secrets import stg_keys\n"  # vault boundary
    )
    (pkg / "rogue.py").write_text(sins, encoding="utf-8")

    # Walk the rogue package exactly as the audited tests walk the real
    # tree, then run the FACTORED detectors over it: every violation arm
    # (sqlite3, duckdb-seam, stage, vault, storage-internals reach) must
    # fire and be NAMED.
    rogue_modules: list[tuple[Path, str, ast.Module]] = []
    for path in sorted(pkg.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parts = path.relative_to(tmp_path).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        rogue_modules.append((path, ".".join(parts), tree))

    named = "\n".join(_rule79_violations(rogue_modules))
    assert "rogue: import sqlite3 (ARCH-D1)" in named
    assert "dpl.stg.lib (stage boundary)" in named
    # B-010: the walker records dpl.secrets imports PER-NAME, so the
    # rogue's stg_keys reach is named with full precision
    assert "dpl.secrets.stg_keys (secrets/vault boundary)" in named

    seam = "\n".join(_rule10_violations(rogue_modules))
    assert "rogue: imports duckdb outside the engine seam" in seam

    # Rule 11 teeth: a stg-side module reaching into storage internals
    # must be named by the composition detector.
    stg_pkg = tmp_path / "dpl" / "stg"
    stg_pkg.mkdir(parents=True)
    (stg_pkg / "rogue_stage.py").write_text(
        "from dpl.storage.writer import StorageWriter\n", encoding="utf-8"
    )
    stg_mods: list[tuple[Path, str, ast.Module]] = []
    for path in sorted(stg_pkg.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parts = path.relative_to(tmp_path).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        stg_mods.append((path, ".".join(parts), tree))
    reach = "\n".join(_storage_reach_violations(stg_mods))
    assert "rogue_stage: reaches storage internals" in reach
    # and the clean stg arm stays quiet for the real tree's imports
    clean_stg = [m for m in stg_mods if m[1] != "dpl.stg.rogue_stage"]
    assert _storage_reach_violations(clean_stg) == []

    # And the detector arms stay quiet for clean modules (__init__.py,
    # errors.py carry no imports of any policed kind).
    clean = rogue_modules[:2]
    assert _rule79_violations(clean) == []
    assert _rule10_violations(clean) == []
