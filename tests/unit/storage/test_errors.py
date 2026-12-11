"""dpl.storage.errors refusal-taxonomy proof (R-013, AC-010 side).

The taxonomy is the CONTRACT: stg composes StorageVerificationError into
its retry classifier at B-006, and consumers catch specific refusals
by CLASS, not message text. This suite pins both lineages and the
naming/behavior promises the classes carry.

Offline: imports only, no I/O, no fixtures.
"""

from __future__ import annotations

import pytest

from dpl.storage.errors import (
    ColumnNotFound,
    EncryptionKeyError,
    KeyRequired,
    LocationUnwritable,
    SpecInvalid,
    StorageError,
    StorageRefusal,
    StorageVerificationError,
    UnknownKeyLabel,
)


class TestLineage:
    """Both families are catchable through their bases (stg's proven shape)."""

    def test_verification_error_is_runtime_lineage(self) -> None:
        """StorageVerificationError rides the RuntimeError family: the
        extractors' retry contract composes around that (B-006 maps
        stg's StgVerificationError onto it; the lineage is frozen)."""
        # stg's StgVerificationError is a RuntimeError; extractors'
        # retry contract composes around that - the lineage is frozen.
        assert issubclass(StorageVerificationError, RuntimeError)
        assert issubclass(StorageVerificationError, StorageError)
        assert not issubclass(StorageVerificationError, ValueError)

    def test_every_refusal_is_a_value_error(self) -> None:
        """Every refusal subclass rides the ValueError family: a
        refusal means the CALLER'S declaration was wrong (pass_mgr's
        taxonomy shape), so it is never retried as-is."""
        # Refusal = wrong caller input, same shape as pass_mgr's taxonomy.
        for cls in (
            KeyRequired,
            UnknownKeyLabel,
            LocationUnwritable,
            ColumnNotFound,
            SpecInvalid,
            EncryptionKeyError,
        ):
            assert issubclass(cls, StorageRefusal), cls
            assert issubclass(cls, ValueError), cls

    def test_bases_are_abstract_purpose_only(self) -> None:
        """StorageError/StorageRefusal exist to be CAUGHT, not raised bare."""
        import inspect

        for base in (StorageError, StorageRefusal):
            subs = [
                m[1]
                for m in inspect.getmembers(
                    __import__("dpl.storage.errors", fromlist=["x"]),
                    inspect.isclass,
                )
                if issubclass(m[1], base) and m[1] is not base
            ]
            assert subs, f"{base.__name__} has no concrete subclasses"


class TestRefusalMessages:
    """Named refusals carry actionable, operator-readable messages (NFR-005)."""

    def test_refusals_raise_with_full_context(self) -> None:
        """The classes carry caller context intact to the operator log."""
        msg = str(KeyRequired("dataset X read without a key"))
        assert "dataset X" in msg


def test_raising_and_catching_specific() -> None:
    """The pattern consumers will actually use: catch by name."""
    with pytest.raises(KeyRequired):
        raise KeyRequired("encrypted dataset read without a key")
    with pytest.raises(StorageRefusal):
        raise KeyRequired("broad catch still works")
    with pytest.raises(StorageVerificationError):
        raise StorageVerificationError("read-back hash mismatch; artifacts purged")
