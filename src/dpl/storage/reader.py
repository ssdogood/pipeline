"""dpl.storage.reader — ParquetReader: convenience + query modes
(T-003 B-004/B-005).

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

Query mode (DD-006 Option C) joined in B-005: the same reader now
also executes CONSUMER-AUTHORED SELECT/WITH statements against one
or more published locations, under guards:

    ParquetReader(location=..., query=..., keys={label: key}).read()

- the query is single-statement SELECT/WITH only; write verbs,
  multi-statement text, and empty specs refuse as SpecInvalid by
  name BEFORE any session exists (R-011, R-013);
- every footer_key LABEL cited in the query text must be present in
  the caller's label->EncryptionKey map (a single EncryptionKey is
  shorthand for its own label); unknown labels refuse as
  UnknownKeyLabel BEFORE execution - key MATERIAL never appears in
  SQL text (NFR-002);
- read-only-ness is this GUARD (DuckDB refuses in-memory read-only
  sessions; probe 2026-12-05), not a connection property.

Instance-per-operation (DD-004): each reader opens a private
short-lived read-only session via the engine seam and tears it down
after read(). Parallel readers are isolated by construction.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import polars as pl

from dpl.logging import get_run_logger
from dpl.storage.engine import get_default_engine
from dpl.storage.errors import (
    KeyRequired,
    LocationUnwritable,
    SpecInvalid,
    UnknownKeyLabel,
)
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

#: verbs that MUTATE state: refuse in query mode even inside a
#: SELECT/WITH first-token statement (e.g. CTE-attached DELETE).
#: Anything that is not a read of a relation is refused (R-011).
_WRITE_VERBS = (
    "insert",
    "update",
    "delete",
    "merge",
    "copy",
    "create",
    "drop",
    "alter",
    "attach",
    "detach",
    "pragma",
    "vacuum",
    "checkpoint",
    "truncate",
    "grant",
    "revoke",
    "call",
    "execute",
    "prepare",
    "export",
    "install",
    "load",
)

#: footer_key labels cited in query text: footer_key : 'label'
#: (or footer_key = 'label'; both spellings tolerated, quote kind
#: either). Key MATERIAL never appears in SQL text - labels only
#: (NFR-002).
_LABEL_RE = re.compile(r"footer_key\s*:?=?\s*['\"]([^'\"]+)['\"]")


def _sql_str(value: str) -> str:
    """SQL string literal, single-quote dialect (embedded ' doubled)."""
    return "'" + value.replace("'", "''") + "'"


def _magic_of(path: Path) -> bytes:
    """First 4 bytes of the file (cheap peek, no full read)."""
    with path.open("rb") as fh:
        return fh.read(4)


def _guarded_statement(query: str) -> str:
    """Validate the consumer-authored statement; return it cleaned.

    R-011 (Isolation) + R-013 (named refusals): only a single SELECT
    or WITH statement may run. Cheapest checks first, all by name,
    all BEFORE any session exists:

    - whitespace-stripped, ONE trailing ';' tolerated, then stripped;
    - empty spec after stripping -> SpecInvalid;
    - ';' remaining inside the statement -> multi-statement ->
      SpecInvalid;
    - first token (after a leading '(' run) must be select/with;
    - any write-family VERB appearing as a WORD in the text is
      refused: the CTE-attached-mutation trick ('WITH x AS (...)
      DELETE ...') starts with 'with' but still carries a mutating
      verb, and word-boundary matching keeps 'deleted_at' and words
      inside quoted strings out of the refusal path.
    """
    stripped = query.strip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    if not stripped:
        raise SpecInvalid(
            "ParquetReader refused: query is empty (or only "
            "whitespace/semicolon); supply a single SELECT or WITH "
            "statement"
        )
    if ";" in stripped:
        raise SpecInvalid(
            "ParquetReader refused: query must be a SINGLE statement "
            "(found ';' inside the statement text); split the work into "
            "separate reader calls"
        )

    lead = stripped.lstrip("(").lstrip()
    first = lead.split(None, 1)[0].lower()
    if first not in ("select", "with"):
        raise SpecInvalid(
            "ParquetReader refused: query must start with SELECT or WITH "
            f"(first keyword is {first!r}); query mode reads data, it "
            "never mutates"
        )

    for verb in _WRITE_VERBS:
        if re.search(rf"\b{verb}\b", stripped, flags=re.IGNORECASE):
            raise SpecInvalid(
                "ParquetReader refused: write-family keyword "
                f"{verb!r} appears in the query; query mode executes "
                "single SELECT/WITH statements only (R-011)"
            )
    return stripped


def _refuse_unknown_labels(stmt: str, keys: dict[str, EncryptionKey]) -> None:
    """UnknownKeyLabel for any cited footer_key label not declared.

    Runs BEFORE any session exists and BEFORE execution (NFR-002):
    the message names the MISSING LABELS only - key material never
    appears in SQL text and never in any refusal.
    """
    cited = {m.group(1) for m in _LABEL_RE.finditer(stmt)}
    missing = sorted(lbl for lbl in cited if lbl not in keys)
    if missing:
        raise UnknownKeyLabel(
            "ParquetReader refused: query cites footer_key label(s) "
            f"{missing} not present in the declared label->key map; "
            "register the label in keys= or remove it from the query "
            "(key material is never placed in SQL text)"
        )


class ParquetReader:
    """Reader for published datasets: convenience + query modes.

    Born B-004 (convenience mode, DD-006); query mode (DD-006 Option
    C) joined in B-005. Construction is cheap: the session opens
    lazily on first read(); each read() opens a fresh private session
    and tears it down after - readers are cheap to make, safe to run
    in parallel (DD-004).

    One mode per instance (violations refuse as SpecInvalid):
    - convenience: location (+ optional key) -> full frame;
    - query: location(s) + SELECT/WITH + label->key map -> filtered
      or joined frame; locations live in the query text, keys are
      registered by label before execution.
    """

    def __init__(
        self,
        *,
        location: Path | str,
        key: EncryptionKey | None = None,
        query: str | None = None,
        keys: dict[str, EncryptionKey] | EncryptionKey | None = None,
        threads: int | None = None,
        engine: Any | None = None,
    ) -> None:
        """Declare one read (exactly one mode) and resolve cheap facts.

        Convenience mode (no query): resolves the ordered file list UP
        FRONT so location-not-found and empty folders refuse before
        any session exists (R-013). Query mode: resolves nothing up
        front - locations live inside the query text and the guards
        own the pre-execution checks (see the class docstring).
        """
        #: file or folder of parts (R-003); folders glob {prefix}-*.parquet
        self.location = Path(location)
        #: optional caller-built key (R-007); convenience mode only;
        #: None = expect plain data
        self.key = key
        #: consumer-authored SELECT/WITH (query mode, DD-006 Option C,
        #: born B-005); None = convenience mode
        self.query = query
        #: label -> key map for query mode (R-007); a single
        #: EncryptionKey is shorthand for {its label: itself}
        self.keys: dict[str, EncryptionKey]
        if keys is None:
            self.keys = {}
        elif isinstance(keys, EncryptionKey):
            self.keys = {keys.label: keys}
        else:
            self.keys = dict(keys)
        self._threads = threads
        self._engine = get_default_engine() if engine is None else engine
        #: per-reader throwaway scratch for the read session's engine
        #: spill requirements (reads spill nothing by nature; created
        #: lazily on read(), swept there in the finally)
        self._read_scratch: Path | None = None

        # mode exclusivity: declaring BOTH the convenience key AND
        # query-mode keys would be two modes at once; one mode per
        # reader instance (SpecInvalid, R-013)
        if self.key is not None and (query is not None or keys is not None):
            raise SpecInvalid(
                "ParquetReader refused: declare either key= (convenience "
                "mode) or query=/keys= (query mode), not both - a reader "
                "runs exactly one mode per instance"
            )

        # convenience mode resolves the file list UP FRONT:
        # location-not-found and empty folders refuse before any
        # session exists (R-013, loud, named). Query mode resolves
        # nothing up front: its locations live inside the query text
        # and the guards own the pre-execution checks.
        self._files: list[Path] = [] if query is not None else self._resolve_files()

    # ------------------------------------------------------------- public
    def read(self) -> pl.DataFrame:
        """Return this reader's frame: query result or full dataset.

        Query mode (DD-006 Option C, born B-005): dispatches to the
        guarded SELECT/WITH execution. Otherwise convenience mode:
        the full frame for the declared location - encrypted parts
        read back with the declared key, multi-part datasets
        concatenate in part-number order (R-009).
        """
        if self.query is not None:
            return self._read_query()
        return self._read_convenience()

    def _read_convenience(self) -> pl.DataFrame:
        """Location + optional key -> full frame (B-004 surface)."""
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

    def _read_query(self) -> pl.DataFrame:
        """Guarded SELECT/WITH execution (DD-006 Option C, B-005).

        Guards run BEFORE any session exists, cheapest refusals
        first: spec shape (_guarded_statement), then label
        availability (_refuse_unknown_labels). Only then does a
        session materialize, every declared key is registered by
        label, and the statement runs through .sql() (NOT .execute():
        execute returns the connection; sql returns a relation whose
        .pl() is the frame).
        """
        stmt = _guarded_statement(self.query)  # type: ignore[arg-type]  # narrowed: query mode only

        import shutil
        import tempfile

        # unknown labels refuse BEFORE execution (NFR-002/R-013):
        # the message names the missing labels, never key material
        _refuse_unknown_labels(stmt, self.keys)

        self._read_scratch = Path(tempfile.mkdtemp(prefix="dpl_read_"))
        # no connection-level read_only: DuckDB refuses in-memory
        # read-only sessions (probe 2026-12-05); read-only-ness is
        # THIS GUARD - single-statement SELECT/WITH only (R-011).
        session: Any = self._engine.create_session(
            scratch_dir=self._read_scratch,
            memory_limit=None,
            threads=self._threads,
        )
        try:
            for label, k in self.keys.items():
                self._engine.register_key(session, label, k.material)
            rel = session.sql(stmt)  # relation; NOT .execute() (returns con)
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
                """Sort key: (part number, name); foreign suffixes last."""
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
