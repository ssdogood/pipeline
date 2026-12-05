"""dpl.storage.reader — ParquetReader, convenience mode (T-003 B-004).

The reader surface of the storage family (R-003): given a file or
folder location and an optional caller-built EncryptionKey, return
the Polars DataFrame for the caller to manipulate. This module born
in B-004 ships the SINGLE-DATASET CONVENIENCE MODE (DD-006):

    ParquetReader(location=..., key=...).read() -> pl.DataFrame

- location is a FILE or a FOLDER of parts; folders are globbed
  {prefix}-*.parquet and ordered by part number (-0001 first), so
  multi-part datasets written by StorageWriter reassemble in
  publish order (R-009).
- key is OPTIONAL (R-007): with one, the read is encrypted; without
  one, plain. The mismatch is refused BY NAME both directions
  (NFR-002, no silent fallback): encrypted file + no key = KeyRequired;
  plain file + key = SpecInvalid (a key was declared for plain data).
- encrypted detection is byte-level (parquet magic: plain = PAR1,
  encrypted = PARE), so mismatches refuse loudly BEFORE any engine
  error could surface.
- location-not-found = LocationUnwritable named refusal listing the
  missing path.

Query mode (DD-006 Option C, consumer-authored SELECT/WITH with the
label->key map) joins in B-005; this module stays convenience-only
until then — no speculative surface.

Instance-per-operation (DD-004): each reader opens a private
short-lived read-only session via the engine seam and tears it down
after read(). Parallel readers are isolated by construction.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl

from dpl.logging import get_run_logger
from dpl.storage.engine import get_default_engine
from dpl.storage.errors import KeyRequired, LocationUnwritable, SpecInvalid
from dpl.storage.keys import EncryptionKey

__func_msg__ = {
    "name": "storage_reader",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "Reader surface of the dpl.storage parquet I/O service:\n"
        "   location + optional caller-declared key -> Polars frame;\n"
        "   multi-part datasets reassemble in part order; encrypted/plain\n"
        "   mismatch is refused by name, never silently fallen back"
    ),
}

log = get_run_logger("dpl.storage.reader")

#: parquet magic at start and end of file: plain vs encrypted footers
_PLAIN_MAGIC = b"PAR1"
_ENCRYPTED_MAGIC = b"PARE"


def _sql_str(value: str) -> str:
    """SQL string literal, single-quote dialect (embedded ' doubled)."""
    return "'" + value.replace("'", "''") + "'"


def _magic_of(path: Path) -> bytes:
    """First 4 bytes of the file (cheap peek, no full read)."""
    with path.open("rb") as fh:
        return fh.read(4)


class ParquetReader:
    """Single-dataset convenience reader: location (+ key) -> frame.

    Born B-004 (convenience mode only, DD-006). Construction is cheap:
    the session opens lazily on first read(); each read() opens a
    fresh private read-only session and tears it down after - readers
    are cheap to make, safe to run in parallel (DD-004).
    """

    def __init__(
        self,
        *,
        location: Path | str,
        key: EncryptionKey | None = None,
        threads: int | None = None,
        engine: Any | None = None,
    ) -> None:
        #: file or folder of parts (R-003); folders glob {prefix}-*.parquet
        self.location = Path(location)
        #: optional caller-built key (R-007); None = expect plain data
        self.key = key
        self._threads = threads
        self._engine = get_default_engine() if engine is None else engine
        #: per-reader throwaway scratch for the read session's engine
        #: spill requirements (reads spill nothing by nature; created
        #: lazily on read(), swept there in the finally)
        self._read_scratch: Path | None = None

        # resolve the file list UP FRONT: location-not-found and empty
        # folders refuse before any session exists (R-013, loud, named)
        self._files = self._resolve_files()

    # ------------------------------------------------------------- public
    def read(self) -> pl.DataFrame:
        """Return the full frame for the declared location.

        Encrypted parts are read back with the declared key; multi-part
        datasets concatenate in part-number order (R-009).
        """
        if not self._files:
            raise LocationUnwritable(
                f"ParquetReader refused: no parquet found at '{self.location}'"
            )

        # byte-level encryption state of the dataset (first part decides)
        encrypted_on_disk = self._dataset_is_encrypted()
        self._refuse_key_mismatch(encrypted_on_disk)

        cfg = ""
        if self.key is not None:
            cfg = f", encryption_config={{footer_key: {_sql_str(self.key.label)}}}"

        import shutil
        import tempfile

        self._read_scratch = Path(tempfile.mkdtemp(prefix="dpl_read_"))
        # no connection-level read_only: DuckDB refuses in-memory
        # read-only sessions (probed 2026-12-05); read-only-ness is a
        # STATEMENT property here (module-authored SELECT only) and a
        # GUARD property in query mode (B-005, DD-006)
        session: Any = self._engine.create_session(
            scratch_dir=self._read_scratch,
            memory_limit=None,
            threads=self._threads,
        )
        try:
            if self.key is not None:
                self._engine.register_key(session, self.key.label, self.key.material)
            paths = ", ".join(_sql_str(p.as_posix()) for p in self._files)
            rel = session.sql(f"SELECT * FROM read_parquet([{paths}]{cfg})")
            return rel.pl()
        finally:
            self._engine.close(session)
            shutil.rmtree(self._read_scratch, ignore_errors=True)

    # ---------------------------------------------------------- internals
    def _resolve_files(self) -> list[Path]:
        """Ordered file list for the location; [] if nothing is there.

        A FILE location: that one file. A FOLDER: {prefix}-*.parquet
        parts sorted by part NUMBER (extracted from the -NNNN suffix),
        falling back to name order for foreign names.
        """
        loc = self.location
        if loc.is_file():
            return [loc]
        if loc.is_dir():
            parts = sorted(loc.glob("*-*.parquet"))
            if not parts:
                raise LocationUnwritable(
                    f"ParquetReader refused: folder '{loc}' contains no "
                    "{prefix}-*.parquet parts; check the dataset was "
                    "published"
                )

            # part-number ordering: -0001 before -0010 (numeric, not
            # lexicographic on odd-length names)
            def part_num(p: Path) -> tuple[int, str]:
                stem = p.stem  # e.g. 'data-0002'
                suffix = stem.rsplit("-", 1)[-1]
                return (int(suffix), p.name) if suffix.isdigit() else (10**9, p.name)

            return sorted(parts, key=part_num)
        return []

    def _dataset_is_encrypted(self) -> bool:
        """Byte-level encryption check on the first part (magic peek)."""
        return _magic_of(self._files[0]) == _ENCRYPTED_MAGIC

    def _refuse_key_mismatch(self, encrypted_on_disk: bool) -> None:
        """NFR-002 both directions, by name, before any engine error."""
        if encrypted_on_disk and self.key is None:
            raise KeyRequired(
                f"ParquetReader refused: dataset at '{self.location}' is "
                "ENCRYPTED but no key was declared; pass the caller-built "
                "EncryptionKey this dataset was written with"
            )
        if not encrypted_on_disk and self.key is not None:
            raise SpecInvalid(
                f"ParquetReader refused: dataset at '{self.location}' is "
                "PLAIN but a key was declared; remove the key or point the "
                "reader at the encrypted dataset"
            )
