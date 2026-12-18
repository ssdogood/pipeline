"""
Shared pytest fixtures for the pipeline test suite.

Conventions enforced here (industry standard, and the basis of the
Phase 0 "offline, hermetic" guarantee):

  * Every test builds its own world inside pytest's tmp_path - throwaway
    keys, throwaway vaults. Nothing ever touches the developer's real
    secrets/ directory or the real bin/ contents in place.
  * Real binaries are used (copied into the temp tree), never mocked
    crypto - the tests must prove exactly what ships.
  * The pass_mgr module-level cache is reset around EVERY test (autouse
    fixture) so tests are independent and order-insensitive.
  * Imports use the installed package (dpl is installed in editable
    mode), so tests import via dpl.secrets - no sys.path tricks,
    no shadowing markers needed.

TWO PROJECT FIXTURES (choose deliberately):
  * `project`     - temp tree WITH the pinned binaries copied in. Use for
                    vault-provider tests that exercise real binaries.
                    Tri-state: all pinned binaries -> full run;
                    none -> SKIP (Fernet-only machine, honestly reduced
                    coverage); partial -> loud fail (broken download).
  * `project_nobin` - temp tree WITHOUT binaries. Use for tests that
                    need no external tools (config, Fernet) so those
                    suites stay green on any machine, at any stage of
                    bootstrap. Binary-using methods on this instance
                    (binary-needing fixtures) raise if called.
"""

from __future__ import annotations

import atexit
import datetime
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

# --- C1-TEST-001: the hermetic home (set BEFORE any dpl import) -------------
# dpl modules resolve the project root at IMPORT time (env/loader.py,
# vault_ops.py, logging/core.py), so DPL_HOME must already be the seed by
# the time the first test module is collected - conftest is imported
# first, and this block runs at conftest import, before the dpl imports
# below.

#: The repo that CONTAINS this file - the harness's own anchor. The test
#: harness must never depend on the environment under test, so it anchors
#: by module location; the CODE under test anchors by DPL_HOME (the seed).
_REPO_ROOT = Path(__file__).resolve().parents[1]

#: Machine-steerable env vars that could leak host state into the suite.
_MACHINE_ENV_VARS = ("DPL_SETTINGS", "DPL_LOG_DIR", "DPL_HISTORY_DB")


#: T-007 (J-068): the template's RELATIVE path placeholder tokens, and
#: the throwaway-home-relative paths they become in the SEEDED
#: development settings - the world the runtime resolves. Non-path
#: placeholders (duckdb.memory_limit) are NOT substituted (T007-DD-001):
#: a filesystem path in a memory knob would be semantically untruth; the
#: seed world mirrors an unfilled environment truthfully.
_PATH_PLACEHOLDER_SUBSTITUTIONS: tuple[tuple[str, str], ...] = (
    ("REPLACE_ME_STAGING_PATH", "data/staging"),
    ("REPLACE_ME_SCRATCH_PATH", "data/scratch"),
    ("REPLACE_ME_HISTORY_DB_PATH", "data/staging/_history/dpl_history.db"),
)


def _substitute_path_placeholders(settings_path: Path, root: Path) -> None:
    """Replace the RELATIVE REPLACE_ME_* path placeholder tokens with
    absolute paths under the throwaway home (T-007/J-068)."""
    text = settings_path.read_text(encoding="utf-8")
    for token, rel in _PATH_PLACEHOLDER_SUBSTITUTIONS:
        text = text.replace(token, str(root / rel))
    settings_path.write_text(text, encoding="utf-8")


def _seed_hermetic_home() -> Path:
    """Throwaway session tree mirroring the repo's TRACKED config shape.

    resolve_environment() refuses when the declared env folder is missing
    and tells the operator to copy config/_templates/ to it - the seed
    does exactly that, plus the tracked template/example/template-mail
    trees the parity suites read and a parseable pyproject.toml (the CLI
    version-lookup tests read one). Everything here is throwaway: atexit
    removes it and no test ever writes the machine's real tree.
    """
    root = Path(tempfile.mkdtemp(prefix="dpl-hermetic-home-"))
    cfg = root / "config"
    cfg.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (cfg / "environment.yaml").write_text(
        "environment: development\n", encoding="utf-8"
    )
    for name in ("_templates", "_example", "email_templates"):
        shutil.copytree(_REPO_ROOT / "config" / name, cfg / name)
    # the shape resolve_environment()'s own error message commands
    shutil.copytree(cfg / "_templates", cfg / "development")
    # T-007 (J-068): the seeded development settings carry the template's
    # RELATIVE path placeholders; substitute them with absolute paths inside
    # the throwaway home so no test resolving paths from the seeded world can
    # reach the repo tree. Only the runtime-resolved seeded copy is
    # substituted - the _templates copy stays verbatim (the tracked contract;
    # the parity tests depend on it).
    _substitute_path_placeholders(cfg / "development" / "settings.yaml", root)
    shutil.copy2(_REPO_ROOT / "config" / "logging.yaml", cfg / "logging.yaml")
    # the CLI/registry introspection tests read source files through
    # PROJECT_ROOT (env-driven); the seed carries the source tree too
    shutil.copytree(
        _REPO_ROOT / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__")
    )
    for sub in ("secrets", "logs", "data"):
        (root / sub).mkdir()
    return root


_HERMETIC_HOME = _seed_hermetic_home()
os.environ["DPL_HOME"] = str(_HERMETIC_HOME)
for _var in _MACHINE_ENV_VARS:
    os.environ.pop(_var, None)
atexit.register(shutil.rmtree, _HERMETIC_HOME, ignore_errors=True)


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """C1-TEST-001: re-pin DPL_HOME around EVERY test and keep the
    machine-steerable settings-path env vars absent - a test that leaks
    os.environ changes cannot poison the next one, and the machine's
    environment can never reach the gate. Tests that build their own
    world monkeypatch per-test as they already do (restored after)."""
    monkeypatch.setenv("DPL_HOME", str(_HERMETIC_HOME))
    for _var in _MACHINE_ENV_VARS:
        monkeypatch.delenv(_var, raising=False)


# --- make the real pass_mgr importable -------------------------------------
# The module lives at src/dpl/secrets/. For the module name to be
# 'pass_mgr', the directory DIRECTLY CONTAINING it must be on sys.path.
from dpl.secrets import reset as _reset_pass_mgr

#: Harness anchor: the repo that contains tests/ (module location - stable
#: across moves, never the environment under test).
PROJECT_ROOT = _REPO_ROOT

# Binaries live in the real bin/, with their exact upstream release names.
BIN_DIR = PROJECT_ROOT / "bin"

#: Substring used to find each tool in bin/ by its release-name prefix.


@pytest.fixture(autouse=True)
def _gate_state_reset():
    """T-010 (owner-observed intermittent suite hang, 2026-12-18):
    SessionGate keeps its held-bitmap in MODULE GLOBALS; a test exercising
    a failure/teardown path can leave a slot held after the test ends,
    and a LATER test opening a cap=1 gate (the smoke suite's peak-line
    test) then blocks forever in acquire()'s poll loop. Resetting the
    gate's process-global state after EVERY test makes the suite
    order-independent by MECHANICS - not vigilance (the J-068/J-079
    lesson: lessons applied as vigilance recur)."""
    yield
    import dpl.budget.gate as gate_mod

    for key, idxs in list(gate_mod._HELD.items()):
        handles = gate_mod._HANDLES.get(key, {})
        for i in list(idxs):
            h = handles.pop(i, None)
            if h is not None:
                try:
                    h.close()  # closing the fd drops the flock
                except OSError:
                    pass
        idxs.clear()


@pytest.fixture(autouse=True)
def _cold_pass_mgr():
    """Reset the module-level dispatcher before and after every test.

    Without this, one test's init() would leak its cached vault into the
    next test - order-dependence, the classic test-suite disease.
    """
    _reset_pass_mgr()
    yield
    _reset_pass_mgr()


@pytest.fixture(scope="session", autouse=True)
def _t009_root_entry_armor():
    """T-009 B-004 (J-079; the J-068 cwd-leak class): the suite's world
    must never reach the repo tree.

    A SESSION-scoped snapshot of the repo root, taken before the first
    test runs, asserted at session end: NO new root entry may be born by
    a full-suite run. Rule-based and mechanical - not vigilance (T-008
    lesson: lessons applied as vigilance recur; the cwd-leak class has now
    recursed twice, T-007 and T-008). HOME NOTE: the DD-007 draft placed
    this fixture in test_hermetic_world.py; a module-local session fixture
    only guards from THAT module's first test onward, so a leak born in an
    alphabetically earlier module (tests/unit/budget/...) would slip
    through - conftest is imported first and guards the WHOLE session.
    """
    before = set(os.listdir(_REPO_ROOT))
    yield
    after = set(os.listdir(_REPO_ROOT))
    # T009-IMPL-005 (Vivas, 2026-12-16): coverage.py's OWN per-worker temp
    # files (`.coverage.<host>.pid*`) are born at the root during a
    # parallel (`-n auto`) run and are removed by the controller at exit -
    # the armour's session-end diff would catch them mid-run (race-dependent
    # teardown ERRORs). Exempt the coverage tool's own artefact family by
    # its naming convention; every OTHER new root entry still fails the
    # armour. Zero false positives is the armour's credibility (T-008
    # lesson: alarm fatigue is the vigilance failure mode).
    new = sorted(e for e in after - before if not e.startswith(".coverage"))
    assert not new, (
        "the full-suite run BIRTHED new repo-root entr(ies): "
        f"{new} - the J-068/J-079 cwd-leak class: a test wrote outside "
        "its throwaway world (relative-path scratch arg? unanchored "
        "path?). Anchor the world absolutely or neutralise the write seam "
        "(the _neutralise precedent). See T-009 BR R-006."
    )


# ---------------------------------------------------------------------------
# Temp project tree builder
# ---------------------------------------------------------------------------


class TempProject:
    """A disposable pipeline tree with the pass_mgr layout, for one test.

    Provides write_config() and add_fernet_envelope();
    everything lands under pytest's tmp_path, so tests never touch real
    secrets/ or bin/ contents.

    include_binaries=False gives a binary-free tree for suites that need
    none (config, Fernet).
    """

    def __init__(
        self,
        root: Path,
        source_bin_dir: Path = BIN_DIR,
        include_binaries: bool = True,
    ):
        self.root = root
        self.source_bin_dir = source_bin_dir
        self.include_binaries = include_binaries
        self._bin_copied: dict[str, Path] = {}
        if include_binaries:
            self._setup_bin()
        else:
            (self.root / "bin").mkdir(parents=True, exist_ok=True)
        self.secrets_dir = root / "secrets"
        self.secrets_dir.mkdir(parents=True, exist_ok=True)

    # -- structure --------------------------------------------------------

    def _setup_bin(self) -> None:
        """Retired with SOPS+Age (J-039; T-002 B-012). Kept as a no-op
        so TempProject's shape stays stable; bin/ is created empty.
        """
        (self.root / "bin").mkdir(parents=True, exist_ok=True)

    def binary_path(self, tool: str) -> str:
        """Retired with SOPS+Age (J-039; T-002 B-012). No binaries exist
        anywhere in the project anymore; kept to fail loudly if any
        stale caller survives."""
        raise RuntimeError(
            f"binary_path('{tool}') is retired - SOPS/Age binaries no "
            f"longer exist (T-002 B-012). The vault is Fernet-only."
        )

    # -- config ----------------------------------------------------------

    def write_config(self, environment: str, config: dict) -> Path:
        """T-002 B-011 layout: config/<environment>/secrets/pass_mgr.yaml.

        The environment word labels the SCRATCH folder only; the file
        never carries it in its name. Production POLICY in tests is
        driven by the folder being literally named 'production'.
        """
        env_dir = self.root / "config" / environment
        (env_dir / "secrets").mkdir(parents=True, exist_ok=True)
        path = env_dir / "secrets" / "pass_mgr.yaml"
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        return path

    def write_config_default(
        self,
        environment: str = "development",
        default_method: str = "fernet",
        secrets: dict | None = None,
    ) -> Path:
        """Convenience: the canonical well-formed config from the design.
        Fernet-only since B-012 (SOPS+Age retired, J-039)."""
        secrets = secrets or {"oracle.stg_pass": {}, "ldap.service_pass": {}}
        return self.write_config(
            environment,
            {
                "version": 1,
                "default_method": default_method,
                "methods": {
                    "fernet": {
                        "key_file": "secrets/fernet.key",
                        "encrypted_file": "secrets/secrets.fernet.bin",
                    },
                },
                "secrets": secrets,
            },
        )

    # -- vaults -------------------------------------------------------------

    def add_fernet_envelope(
        self,
        entries: dict[str, str],
        name: str = "secrets.fernet.bin",
    ) -> Path:
        """Create the Fernet backup envelope with a fresh key.

        Envelope format per design §5.2 - the version field is present now
        solely so v2 rotation can detect old envelopes. Needs NO binaries
        (pure-Python cryptography) - safe on project_nobin.
        """
        from cryptography.fernet import Fernet

        key = Fernet.generate_key()
        (self.secrets_dir / "fernet.key").write_bytes(key)
        envelope = {
            "version": 1,
            "created_utc": datetime.datetime.now(datetime.UTC).isoformat(),
            "entries": entries,
        }
        token = Fernet(key).encrypt(json.dumps(envelope).encode("utf-8"))
        blob = self.secrets_dir / name
        blob.write_text(token.decode("ascii"), encoding="utf-8")
        return blob


@pytest.fixture
def project(tmp_path: Path) -> TempProject:
    """A disposable pipeline tree WITH pinned binaries copied in.

    Binaries were retired with SOPS+Age (J-039; T-002 B-012): the
    pipeline is Fernet-only, with no external binaries at all. The
    fixture remains for signature compatibility and always yields a
    plain temp tree.
    """
    return TempProject(tmp_path)


@pytest.fixture
def project_nobin(tmp_path: Path) -> TempProject:
    """A disposable pipeline tree WITHOUT binaries.

    Use for config and Fernet tests - they need no external tools, so
    they stay green on any machine at any bootstrap stage. Calling a
    binary-using method on this instance raises RuntimeError.
    """
    return TempProject(tmp_path, include_binaries=False)


# ---------------------------------------------------------------------------
# Sample data
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_entries() -> dict:
    """The canonical fixture vault contents, namespaced like production."""
    return {
        "oracle": {"stg_pass": "0ra-stg-pw-7f3"},
        "ldap": {"service_pass": "ld4p-svc-pw-9k1"},
    }


@pytest.fixture
def flat_sample_entries(sample_entries: dict) -> dict:
    """The same secrets, flattened to dotted names (Fernet envelope form)."""
    return {
        "oracle.stg_pass": "0ra-stg-pw-7f3",
        "ldap.service_pass": "ld4p-svc-pw-9k1",
    }


def _platform_binary_pattern(stem: str) -> str:
    """Mirror run_offline_tests.sh. A bare '<stem>-*' glob is unsafe: a
    tree carrying several platforms' binaries picks the wrong one
    (WinError 193 on Windows)."""
    if sys.platform.startswith(("win32", "msys", "cygwin")) or os.environ.get(
        "MSYSTEM"
    ):
        return f"{stem}-*amd64.exe"
    if sys.platform == "darwin":
        return f"{stem}-*darwin*"
    return f"{stem}-*linux.amd64"
