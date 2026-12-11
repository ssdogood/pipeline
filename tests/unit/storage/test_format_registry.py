"""dpl.storage format registry tests — B-009 (R-019, DD-011 rev. 2).

Proves the registry SEAM is the deliverable:
- a third format registers and the writer's orchestration runs it with
  ZERO change to the publish choreography (the DD-011 seam claim,
  made executable)
- csv is absent BY DESIGN (DD-011 rev. 2: csv deferred; export is
  password-protected parquet only) — requesting it is a named refusal,
  never a fallback
- re-registering an existing name is refused (one format, one
  declaration, no capability drift)
- the shipped parquet entry declares the capabilities the writer relies
  on (key/parts/compression all true; .parquet extension)
"""

from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from dpl.storage import EncryptionKey, EncryptionKeyError, SpecInvalid, StorageWriter
from dpl.storage.formats import (
    FORMAT_REGISTRY,
    PARQUET_ENCODER,
    FormatEncoder,
    get_encoder,
    register_format,
)


@pytest.fixture(autouse=True)
def _restore_registry():
    """Keep registry mutations test-local: snapshot + restore around each test."""
    snapshot = dict(FORMAT_REGISTRY)
    yield
    FORMAT_REGISTRY.clear()
    FORMAT_REGISTRY.update(snapshot)


def test_shipped_parquet_entry_capabilities() -> None:
    """The parquet record declares what the writer relies on."""
    enc = get_encoder("parquet")
    assert enc is PARQUET_ENCODER
    assert enc.extension == ".parquet"
    assert enc.supports_key is True
    assert enc.supports_parts is True
    assert enc.supports_compression is True
    assert "read-back" in enc.verify_method


def test_unknown_format_refused_by_name() -> None:
    """An unregistered format is SpecInvalid, naming what IS registered."""
    with pytest.raises(SpecInvalid) as excinfo:
        get_encoder("xml")
    msg = str(excinfo.value)
    assert "xml" in msg
    assert "parquet" in msg  # the registered set is named for the operator


def test_csv_absent_but_seam_present() -> None:
    """csv is deferred BY DESIGN (DD-011 rev. 2): absent from the registry,
    refused by name, with the deferral explained in the message."""
    assert "csv" not in FORMAT_REGISTRY
    with pytest.raises(SpecInvalid) as excinfo:
        StorageWriter(
            "unused-dest",
            format="csv",
            scratch_root="unused-scratch",
        )
    assert "csv is deferred" in str(excinfo.value)


def test_reregistration_refused() -> None:
    """One format, one declaration: re-registering 'parquet' is refused."""
    with pytest.raises(SpecInvalid) as excinfo:
        register_format(PARQUET_ENCODER)
    assert "already registered" in str(excinfo.value)


def test_third_format_no_orchestration_change(tmp_path: Path) -> None:
    """THE seam test: register a synthetic third format and drive the
    writer's full choreography through it — constructor, append, close,
    publish — with zero change to the orchestration code path (the
    registry supplies extension + capabilities declaratively)."""
    register_format(
        FormatEncoder(
            name="test_csvish",
            extension=".csvish",
            supports_key=False,
            supports_parts=False,
            supports_compression=False,
            verify_method="synthetic - none (test format)",
        )
    )

    dest = tmp_path / "lands" / "hr_sample"
    stats: dict[str, object] = {}
    with StorageWriter(
        dest,
        format="test_csvish",
        name_prefix="data",
        scratch_root=tmp_path / "scratch",
    ) as writer:
        writer.append(pl.DataFrame({"employee_name": ["ada", "grace"], "n": [1, 2]}))
        stats = writer.close()

    # the registry's declared fields drove naming + stats, not hardcoded
    # parquet assumptions: extension in the published name, format in
    # the bag, capabilities honored (no key was demanded)
    assert stats["published"] is True
    assert stats["format"] == "test_csvish"
    published = list(dest.iterdir())
    assert len(published) == 1
    assert published[0].suffix == ".csvish"


def test_key_refused_on_format_without_key_support(tmp_path: Path) -> None:
    """Declarative capability gate: a key on a supports_key=False format
    is refused BY NAME from registry data (DD-011) — never silently
    ignored, never a silent-plaintext fallback (NFR-002)."""
    register_format(
        FormatEncoder(
            name="test_nocipher",
            extension=".nc",
            supports_key=False,
            supports_parts=False,
            supports_compression=False,
            verify_method="synthetic - none",
        )
    )
    with pytest.raises(EncryptionKeyError) as excinfo:
        StorageWriter(
            tmp_path / "lands" / "hr_sample",
            format="test_nocipher",
            key=EncryptionKey(label="stg.hr", material="0" * 32),
            scratch_root=tmp_path / "scratch",
        )
    assert "supports_key=False" in str(excinfo.value)


def test_new_format_extension_clears_only_its_own_stale_parts(
    tmp_path: Path,
) -> None:
    """Publish-glob follows the ENCODER's extension: a test-format publish
    clears stale .csvish files but leaves a sibling .parquet dataset
    alone (declared capabilities, not scattered hardcoded suffixes)."""
    register_format(
        FormatEncoder(
            name="test_sfx",
            extension=".sfx",
            supports_key=False,
            supports_parts=False,
            supports_compression=False,
            verify_method="synthetic - none",
        )
    )

    # a sibling parquet dataset already at the destination parent
    dest = tmp_path / "lands" / "hr_sample"
    dest.mkdir(parents=True)
    stats: dict[str, object] = {}
    parquet_sidecar = dest / "otherdata-0001.parquet"
    parquet_sidecar.write_bytes(b"not really parquet - staleness probe")
    stale = dest / "data-9999.sfx"
    stale.write_bytes(b"stale sfx artifact")

    with StorageWriter(
        dest,
        format="test_sfx",
        name_prefix="data",
        scratch_root=tmp_path / "scratch",
    ) as writer:
        writer.append(pl.DataFrame({"x": [1]}))
        stats = writer.close()

    assert stats["published"] is True
    assert not stale.exists()  # cleared: same prefix + own extension
    assert parquet_sidecar.exists()  # untouched: different extension
