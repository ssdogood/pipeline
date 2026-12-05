"""dpl.storage.errors — named refusals for the storage family (R-013).

Taxonomy (DD "Interfaces & Changes"):
    StorageError                    RuntimeError  — family base
      StorageVerificationError                    — read-back verify failed
      StorageRefusal                ValueError    — refused-by-name base
        KeyRequired                               — encrypted data, no key
        UnknownKeyLabel                           — query cites label not registered
        LocationUnwritable                        — destination unusable
        ColumnNotFound                            — caller-cited column absent
        SpecInvalid                               — malformed caller spec
        EncryptionKeyError                        — malformed key object/use

Every refusal is raised BY NAME with an actionable, operator-readable
message (NFR-005): what was refused, why, and what to do about it.
Nothing is swallowed, nothing silently defaults. Key material NEVER
appears in any message (NFR-002).

The write-surface side keeps RuntimeError lineage (stg's proven
StgVerificationError is a RuntimeError; extractors' retry contract
composes around it — B-006 maps the two). The refusal side is
ValueError lineage: a refusal means the CALLER'S INPUT was wrong for
the operation as declared — the same shape pass_mgr's taxonomy uses.
"""

from __future__ import annotations


class StorageError(RuntimeError):
    """Base for every storage-family failure (R-013). Loud, never swallowed."""


class StorageVerificationError(StorageError):
    """Read-back verification of a freshly published dataset FAILED.

    The failed artifacts are purged before this is raised (R-006):
    the destination is left clean — verified data or nothing. Treat as
    a retry-eligible failure: the dataset on disk is NOT usable.
    """


class StorageRefusal(ValueError):
    """Base for by-name refusals: the caller's declaration was refused.

    Distinct subclasses let callers catch specific conditions without
    parsing message text. Refusals are NOT retried as-is: fix the
    input or the declaration, then call again.
    """


class KeyRequired(StorageRefusal):
    """Encrypted data was read or opened WITHOUT a key (NFR-002).

    No silent plaintext fallback ever: an encrypted dataset without
    its key is a named refusal, in both read and write directions.
    Supply the EncryptionKey the dataset was written with.
    """


class UnknownKeyLabel(StorageRefusal):
    """The consumer's query cites a key LABEL never registered.

    Reader query mode (DD-006): every ``footer_key`` label inside the
    query text must be present in the caller's label->EncryptionKey
    map, supplied at reader construction. Register the label or remove
    it from the query. (Material never appears in SQL text.)
    """


class LocationUnwritable(StorageRefusal):
    """The destination location cannot be written/published to.

    Check existence, permissions, and disk space on the destination
    path and its scratch root. Raised by name BEFORE any data is
    moved, so the destination is never left half-written.
    """


class ColumnNotFound(StorageRefusal):
    """A column the caller cited (sort key, projection) is absent.

    Column-existence checks fire before any I/O. Fix the caller's
    column list against the actual frame schema and retry.
    """


class SpecInvalid(StorageRefusal):
    """A caller-supplied spec is malformed.

    Specs arrive from consumers (e.g. format options, part-size
    declarations); they are validated before any I/O happens. This
    refusal names the spec and the reason it was rejected.
    """


class EncryptionKeyError(StorageRefusal):
    """Malformed or misused EncryptionKey declaration (R-007).

    Raised when the key object itself is unusable (empty/illegal
    label or material) or when a key is used where the operation
    forbids one (e.g. non-parquet export + key, DD-011). Material
    is never echoed in the message.
    """
