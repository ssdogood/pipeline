"""dpl.storage — cross-cutting parquet I/O service (T-003, BR R-001).

One root-level family, in the same position as dpl.connectors, owning
ALL parquet reading and writing for the pipeline. Consumers (stg, trf,
dwh, maintenance jobs) hand over Polars frames and locations and never
touch parquet mechanics themselves: atomic publish, read-back
verification, part splitting, encryption-by-key, and engine mechanics
live HERE, in one place (owner intent, BR session 2026-12-04).

Contract lines (DD):
- Writer surface (writer.py): stream frames + destination + optional
  EncryptionKey -> verified parquet on disk (R-002). Born in B-002
  (single-part path; part-splitting follows in B-003).
- Reader surface (reader.py): location (+ optional key) -> frame, or a
  consumer-authored DuckDB query executed under guards (R-003/R-004,
  DD-006 Option C). Born in B-004/B-005.
- Format registry (formats.py): declared capability record per output
  format (R-019, DD-011 rev. 2); parquet ships, csv is deferred, and a
  third format plugs in with ZERO orchestration change. Born in B-009.
- Export control plane (export.py): the OPERATOR entry point - gate
  (default-deny, settings-blessed via dpl.env), pending-first exports
  audit row (dpl.history), exactly-one audit email (dpl.email, park/
  drain), vault day-key read (dpl.secrets stg_keys - the one sanctioned
  secrets consumer inside this package, runner-side only; the writer
  itself stays vault-blind). Born in B-010 (DD-012).
- Engine seam (engine.py): the ONLY modules that may import duckdb.
  Everything above the adapter line is orchestration; the engine is a
  replaceable detail (R-012, DD-002). Ships in B-001.
- Errors (errors.py): named refusals with operator-readable messages;
  nothing is swallowed or defaulted (R-013, NFR-005). Ships in B-001.

Boundary doctrine (NFR-006, enforced by static test): this package
NEVER imports stage code (stg/trf/dwh) and NEVER imports the secrets/
vault subsystem. Key material arrives CALLER-declared inside the
EncryptionKey object (R-007, DD-003) — acquisition is consumer
business; this package is vault-blind by design.

No-business-logic doctrine (owner, BR session): dedup, cleansing,
arrival-order semantics and every other business decision stay with
the CALLER. This package manages I/O efficiently and effectively —
nothing else.

Promotion rule (family precedent, owner ruling 2026-12-03): a concern
graduates to its own directory when it needs its SECOND source file.
Within this package the same spirit applies: a sub-concern earns a new
module only when a second consumer-of-it exists (keys.py may fold into
writer/reader until that day).

Logging: via the central dpl.logging service only, same as every
family (R-015, NFR-005).
"""

from __future__ import annotations

from dpl.storage.engine import DuckDBEngine, EngineAdapter, set_default_engine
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
from dpl.storage.export import ExportGate, export_dataset, resolve_export_gate
from dpl.storage.formats import (
    FORMAT_REGISTRY,
    PARQUET_ENCODER,
    FormatEncoder,
    get_encoder,
    register_format,
)
from dpl.storage.keys import EncryptionKey
from dpl.storage.reader import ParquetReader
from dpl.storage.writer import StorageWriter

__all__ = [
    "ColumnNotFound",
    "ParquetReader",
    "StorageWriter",
    "FORMAT_REGISTRY",
    "FormatEncoder",
    "PARQUET_ENCODER",
    "DuckDBEngine",
    "EngineAdapter",
    "EncryptionKey",
    "EncryptionKeyError",
    "KeyRequired",
    "LocationUnwritable",
    "SpecInvalid",
    "StorageError",
    "StorageRefusal",
    "StorageVerificationError",
    "UnknownKeyLabel",
    "get_encoder",
    "register_format",
    "set_default_engine",
    "ExportGate",
    "export_dataset",
    "resolve_export_gate",
]
