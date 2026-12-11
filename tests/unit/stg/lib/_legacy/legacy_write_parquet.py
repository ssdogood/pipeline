# tests/unit/stg/lib/_legacy/legacy_write_parquet.py
"""FROZEN TEST FIXTURE - DO NOT EDIT (T-003 B-007).

Faithful copy of src/dpl/stg/lib/write_parquet.py as it existed at
commit bbe934d~1 (i.e. immediately BEFORE the B-006 adapter rewrite;
byte-identical back through d107528 - the B-005a-era writer). This is
the "pre-T-003 legacy writer" that the migration-equivalence harness
compares the new adapter against (R-010, R-018, AC-008, AC-016).

Loaded via load_legacy() in test_migration_equivalence.py; NEVER
imported by production code; NEVER edited - if the old behaviour ever
needs re-examination, regenerate from git history:
    git show bbe934d~1:src/dpl/stg/lib/write_parquet.py
and verify equality with this file before trusting any divergence.

Everything below this banner is the historical file, verbatim.
"""

import importlib.util
from pathlib import Path


def _write_body_marker() -> None:
    """Fixture marker only; the historical module is loaded by the harness."""


_LEGACY_BODY_PATH = Path(__file__).with_name("legacy_write_parquet_body.py")


def load_legacy_module():
    """Import the frozen historical writer as an isolated module.

    Returns the module object (namespace `legacy_write_parquet`),
    loaded from the verbatim historical file beside this one - no
    package pollution, no sys.modules registration beyond the private
    name, no effect on the production tree.
    """
    spec = importlib.util.spec_from_file_location(
        "legacy_write_parquet", _LEGACY_BODY_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
