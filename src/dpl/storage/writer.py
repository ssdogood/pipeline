"""dpl.storage.writer — streaming StorageWriter (T-003 B-002, R-002/R-005/R-006).

The writer surface of the storage family: consumers (stg, trf, dwh,
maintenance) stream Polars DataFrame batches in, and close() publishes
verified parquet — all-or-nothing. Everything stg's seven-time-proven
writer learned about atomicity rises here, minus every trace of stage
doctrine (cleansing, dedup, arrival-order tagging, landing layout):
those belong to callers and are NOT this module's business (BR
no-business-logic doctrine, DD-005).

Choreography (close()):
    1. assemble the staged relation
    2. write part file(s) into a private uuid-namespaced scratch dir
    3. read-back verify (fresh session, never the writer's own)
    4. publish: clear stale {prefix}-*.parquet, move verified parts in
    5. failure at ANY point -> destination untouched or fully cleaned,
       scratch swept, named error raised (never swallowed)

Opt-in encryption (R-007, DD-003): a caller-built EncryptionKey rides
along; no key, plain parquet. The key is registered per session and
its material never travels to logs, stats, or errors (NFR-002).

Instance-per-operation (DD-004): each writer owns a private, short-
lived engine session and its own scratch namespace — parallel writers
are isolated by construction; nothing is shared or pooled.

Engine seam (R-012): the writer addresses the engine ONLY through the
EngineAdapter protocol; swapping engines touches engine.py alone.

Born B-002; part splitting joined in B-003. Export mode joins in
B-009 (DD-011 rev. 2): export=True produces password-protected
parquet ONLY, with a one-time CSPRNG key that is never vaulted,
never stored, and printed exactly once to stdout AFTER successful
publish + verification — never through the logging framework.
"""

from __future__ import annotations

import secrets as _secrets
import shutil
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

import polars as pl

#: heterogeneous stats bag (R-015): bool/int/float/str/None values
StatsBag = dict[str, Any]

#: opaque engine session handle - engine-owned type, never named here
#: (naming it would leak the engine past the seam, boundary rule 10)
SessionHandle = Any

#: floor for the ordered-materialisation-derived bytes-per-row (guards
#: against the corner where a highly compressible table makes
#: rows_per_part explode)
_MIN_BYTES_PER_ROW = 16

#: hidden arrival-sequence column staged with every batch (F-4): the
#: writer's own total-order tiebreak, mirroring stg's proven _stage_seq
#: pattern. Dropped from all published parquet by the write-time
#: projection; reserved - a caller column with this name is refused
_SW_SEQ = "_sw_seq"

from dpl.logging import get_run_logger
from dpl.storage.engine import get_default_engine
from dpl.storage.errors import (
    EncryptionKeyError,
    LocationUnwritable,
    StorageVerificationError,
)
from dpl.storage.formats import FormatEncoder, get_encoder
from dpl.storage.keys import EncryptionKey

if TYPE_CHECKING:
    from dpl.storage.engine import EngineAdapter

__func_msg__ = {
    "name": "storage_writer",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "Writer surface of the dpl.storage parquet I/O service:\n"
        "   stream Polars frames into a session, then close() publishes\n"
        "   verified parquet atomically - scratch, verify, move; a\n"
        "   half-written dataset is never visible at the destination"
    ),
}

log = get_run_logger("dpl.storage.writer")


def _utc_now_iso() -> str:
    """UTC wall-clock timestamp for the stats bag (ISO-8601, seconds)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sql_str(value: str) -> str:
    """SQL string literal, single-quote dialect (embedded ' doubled).

    Only safe values ever pass through here (key LABELS, never
    material - that rides the engine's hardened PRAGMA quoting)."""
    return "'" + value.replace("'", "''") + "'"


def _sql_ident(name: str) -> str:
    """SQL double-quoted identifier (" escapes as "")."""
    return '"' + name.replace('"', '""') + '"'


def _normalize_order_sql(clause: str) -> str:
    """Sanitize a caller-supplied ORDER BY clause for slice embedding.

    Accepts '' or a clause starting with the ORDER BY keyword (case-
    insensitive, whitespace-tolerant); returns the normalized clause or
    ''. Anything else is a caller bug and refused BY NAME (R-013) -
    a malformed clause embedded into a slice SQL would surface as a
    confusing engine error mid-close, so it is caught at construction.
    """
    stripped = " ".join((clause or "").strip().split())
    if not stripped:
        return ""
    upper = stripped.upper()
    if upper == "ORDER BY" or not upper.startswith("ORDER BY "):
        raise ValueError(
            "StorageWriter refused: order_sql must be '' or a full "
            f"'ORDER BY ...' clause; got {clause!r}"
        )
    return stripped


class StorageWriter:
    """Streaming parquet writer: append() batches; close() publishes atomically.

    The session, scratch dir, and staging table are created lazily on the
    first non-empty append() — a writer that never receives data
    publishes nothing and costs nothing (R-017: zero rows, no files,
    no error, plain stats).

    Constructor refusals are by NAME (R-013) and fire before any I/O:
    - LocationUnwritable  — destination parent not creatable/writable
    - EncryptionKeyError  — a key supplied for a non-parquet format (B-009+
      registry era); parquet-only key use is enforced here from birth
    """

    def __init__(
        self,
        dest_dir: Path | str,
        *,
        name_prefix: str = "data",
        format: str = "parquet",
        export: bool = False,
        key: EncryptionKey | None = None,
        compression: str = "zstd",
        compression_level: int | None = None,
        max_part_mb: int = 512,
        order_sql: str = "",
        scratch_root: Path | str,
        memory_limit: str | None = None,
        threads: int | None = None,
        engine: EngineAdapter | None = None,
        run_id: str | None = None,
    ) -> None:
        """Validate the declaration eagerly; create nothing yet.

        Constructor refusals are by NAME (R-013, see class docstring)
        and fire before any I/O. The session, scratch dir, and staging
        table are deferred to the first non-empty append() (R-017):
        a data-less writer must cost nothing.
        """
        # ---- caller-declared destination + naming -------------------------
        self.dest_dir = Path(dest_dir)
        self.name_prefix = name_prefix

        # ---- format registry (R-019, DD-011 rev. 2): declared capabilities --
        self._encoder: FormatEncoder = get_encoder(format)
        self.stats: StatsBag = {}  # placeholder overwritten below; keeps pyright flow simple
        self._export = export

        # ---- export mode (DD-011 rev. 2): parquet-only, ALWAYS encrypted ----
        if export:
            # export is password-protected parquet ONLY: a format that
            # does not support keys cannot honour the export contract
            if not self._encoder.supports_key:
                raise EncryptionKeyError(
                    "StorageWriter refused: export mode is "
                    f"parquet-only (format {self._encoder.name!r} does "
                    "not support key-encrypted output; DD-011 rev. 2: "
                    "export is password-protected parquet, never "
                    "plaintext)"
                )
            # export OWNS key generation: a caller-supplied key would
            # be printed to the console, moving vault material into a
            # logging channel — a doctrine breach (NFR-002)
            if key is not None:
                raise EncryptionKeyError(
                    "StorageWriter refused: export mode generates its "
                    "own one-time key (DD-011 rev. 2); a caller-"
                    "supplied key would be printed to the console, "
                    "which no vault material may ever cross "
                    "(NFR-002) — drop the key= argument"
                )
            self._key = EncryptionKey(
                label="dpl.export",
                # CSPRNG, 32 ASCII chars = a 32-byte AES-256 key string
                # (the engine's required key length); never vaulted,
                # never stored, never logged
                material=_secrets.token_hex(16),
            )
        else:
            # ---- opt-in encryption (R-007): caller-built key, or None ------
            # declarative capability gate (DD-011): a key on a format that
            # DECLARES supports_key=False is refused from registry data,
            # never silently ignored (no silent plaintext fallback, NFR-002)
            if key is not None and not self._encoder.supports_key:
                raise EncryptionKeyError(
                    "StorageWriter refused: format "
                    f"{self._encoder.name!r} declares supports_key=False "
                    "(registry capabilities, DD-011) - it cannot honour "
                    "encrypted output; drop the key or choose the "
                    "'parquet' format"
                )
            self._key = key

        # ---- engine + resources -------------------------------------------
        self._engine = engine if engine is not None else get_default_engine()
        self.scratch_root = Path(scratch_root)
        import uuid

        self._scratch_dir = (
            self.scratch_root / f"sw_{self.name_prefix}_{uuid.uuid4().hex[:12]}"
        )
        self._memory_limit = memory_limit
        self._threads = threads

        # ---- compression (manifest-visible later, R-016/R-018) ------------
        self.compression = compression.lower()
        self.compression_level = compression_level
        # part-split threshold (R-009/R-016): parts target <= max_part_mb,
        # measured split aims at 90% (stg-proven headroom vs the limit)
        self.max_part_bytes = max(1, max_part_mb) * 1024 * 1024

        # ---- deterministic part slicing (F-4, NFR-007) ----------------------
        # caller-supplied ORDER BY clause, applied OUTERMOST in every
        # LIMIT/OFFSET slice so identical staged frames + config yield
        # identical part contents; '' means the caller has no sort
        self._order_sql = _normalize_order_sql(order_sql)

        # ---- run context for the central log (R-015, NFR-005) -------------
        if run_id:
            self._log = get_run_logger("dpl.storage.writer", run_id=run_id)
        else:
            self._log = log

        # ---- fail-fast refusals BEFORE any I/O (R-013) ---------------------
        # destination parent must be creatable/writable - refused by name
        # up front, never mid-publish
        parent = self.dest_dir.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LocationUnwritable(
                f"StorageWriter refused: destination parent '{parent}' is not "
                f"creatable/writable ({exc}); fix the path or its permissions "
                "and construct the writer again"
            ) from exc

        # ---- state --------------------------------------------------------
        # opaque engine session handle (engine-owned type; never named
        # here - that would leak the engine past the seam, rule 10)
        self._con: SessionHandle | None = None
        self._have_stage = False
        self._rows_staged = 0
        self._closed = False
        self._start_wall = time.time()
        self.stats: StatsBag = {
            "rows_staged": 0,
            "rows_written": 0,
            "published": False,
            "verification_passed": False,
            "output_dir": None,
            "parts": 0,
            "rows_per_part": None,
            "format": self._encoder.name,
            "export": export,
            "compression": self.compression,
            "encrypted": export or key is not None,
            "start_time": _utc_now_iso(),
            "end_time": None,
            "duration_sec": 0.0,
        }

    # ------------------------------------------------------------- streaming
    def append(self, df: pl.DataFrame) -> None:
        """Stage one batch. Empty frames are ignored (a 0-row batch is not
        an error and never forces a session into existence)."""
        if self._closed:
            raise RuntimeError("StorageWriter already closed")
        if df.height == 0:
            return
        self._reserve_check(df.columns)

        con: SessionHandle
        try:
            if self._con is None:
                self._scratch_dir.mkdir(parents=True, exist_ok=True)
                self._con = self._engine.create_session(
                    scratch_dir=self._scratch_dir,
                    memory_limit=self._memory_limit,
                    threads=self._threads,
                )
                self._register_key_into(self._con)
            con = self._con
            # register the row-indexed frame explicitly (same shape as
            # append_arrow): deterministic binding, no replacement-scan
            # reliance on local variable names. The column ORDER fix is
            # a SQL projection, not a Polars select (polars puts the
            # index column FIRST; both append paths must stage visible
            # columns first, hidden tiebreak LAST - a mixed-path writer
            # would otherwise misalign INSERT alignment positionally)
            con.register("tagged", df.with_row_index(_SW_SEQ, offset=self._rows_staged))
            col_list = ", ".join(
                [_sql_ident(c) for c in df.columns if c != _SW_SEQ]
                + [_sql_ident(_SW_SEQ)]
            )
            if not self._have_stage:
                con.execute(
                    f"CREATE TABLE _stage AS SELECT {col_list} FROM tagged LIMIT 0"
                )
                self._have_stage = True
            con.execute(f"INSERT INTO _stage SELECT {col_list} FROM tagged")
            con.unregister("tagged")
            self._rows_staged += df.height
            self.stats["rows_staged"] = self._rows_staged
        except Exception:  # opaque engine handle: any failure tears down, then re-raises (never swallowed)
            self._release(keep=False)  # no dangling engine locks on failure
            raise

    def append_arrow(self, batch: Any) -> None:
        """Stage one Arrow record batch directly (F-2, T-003 rev. 3).

        ``batch`` is an Arrow RecordBatch, typed ``Any`` at this seam by
        design (R-012 mirror of SessionHandle: pyarrow ships no stubs,
        naming the concrete type would flood the module with Unknown -
        boundary rule 10). Same contract as append(): empty batches
        ignored, 0-row batches never force a session into existence,
        any failure tears down and re-raises. The batch registers as an
        Arrow relation and inserts straight into _stage - no Polars
        detour, no second staging copy; consumers streaming from an
        engine relation skip the Arrow -> Polars -> Arrow round-trip
        entirely.
        """
        if self._closed:
            raise RuntimeError("StorageWriter already closed")
        if batch.num_rows == 0:
            return
        self._reserve_check(batch.schema.names)

        con: SessionHandle
        try:
            if self._con is None:
                self._scratch_dir.mkdir(parents=True, exist_ok=True)
                self._con = self._engine.create_session(
                    scratch_dir=self._scratch_dir,
                    memory_limit=self._memory_limit,
                    threads=self._threads,
                )
                self._register_key_into(self._con)
            con = self._con
            # register the batch as an Arrow view, then insert straight
            # into _stage WITH the arrival-sequence tiebreak column:
            # engine-native copy, no Polars detour, total order kept
            con.register("ab", batch)
            if not self._have_stage:
                con.execute(
                    f"CREATE TABLE _stage AS SELECT *, 0::BIGINT AS {_SW_SEQ} FROM ab LIMIT 0"
                )
                self._have_stage = True
            con.execute(
                f"INSERT INTO _stage SELECT *, {self._rows_staged}::BIGINT + "
                f"row_number() OVER () - 1 AS {_SW_SEQ} FROM ab"
            )
            con.unregister("ab")
            self._rows_staged += batch.num_rows
            self.stats["rows_staged"] = self._rows_staged
        except Exception:  # opaque engine handle: any failure tears down, then re-raises (never swallowed)
            self._release(keep=False)  # no dangling engine locks on failure
            raise

    # ------------------------------------------------------------- finalize
    def close(self) -> StatsBag:
        """Assemble, write scratch parts, verify, publish. -> stats bag.

        Zero rows -> publishes nothing, reports plainly (R-017).
        Verification failure -> artifacts purged, destination left
        clean, StorageVerificationError raised (R-006). All other
        failures propagate unsuppressed; the destination is untouched
        (parts still in scratch, swept).
        """
        if self._closed:
            return self.stats
        self._closed = True

        try:
            if self._con is None:
                self._log.info(
                    "writer(%s): zero rows staged - nothing published",
                    self.dest_dir.name,
                )
                return self._finish()

            # No _assemble copy (perf fix, T-003 rev. 3 F-1): the staged
            # _stage table IS the relation; rows_written is the count
            # append() already accumulated - no full-table copy, no
            # second full scan.
            self.stats["rows_written"] = self._rows_staged

            # ---- write part(s) into scratch (R-009; sample-sized split) ------
            # write-time projection: everything except the hidden
            # arrival-sequence tiebreak (_sw_seq drives deterministic
            # slicing but is NEVER published)
            self._scratch_dir.mkdir(parents=True, exist_ok=True)
            select_list = ", ".join(
                _sql_ident(r[0])
                for r in self._con.execute("DESCRIBE _stage").fetchall()
                if r[0] != _SW_SEQ
            )
            landed = self._write_parts(select_list)

            # T-008 B-005 (release-before-acquire): close OUR staging
            # session BEFORE verification opens its own. The verify read-back
            # scans the scratch FILES, never the staging session; holding
            # both was a hold-and-wait pattern against the machine-wide
            # session cap (n parallel writers x 2 sessions can saturate the
            # cap exactly -> circular wait). One session per writer at a
            # time is also the honest footprint.
            if self._con is not None:
                try:
                    self._engine.close(self._con)
                except Exception:  # noqa: BLE001, S110 - best-effort teardown close; must not mask a primary error, nothing to log (same pattern as _release)
                    pass
                self._con = None

            # ---- verify BEFORE declaring published (R-006) ---------------
            # verify reads back from SCRATCH (pre-publish posture); the
            # move below is only performed on verified data
            self._verify_parts(landed, expected_rows=self.stats["rows_written"])
            self.stats["rows_per_part"] = (
                self.stats["rows_written"] // len(landed) if landed else None
            )

            # ---- publish: clear stale parts, then move --------------------
            self.dest_dir.mkdir(parents=True, exist_ok=True)
            for old in self.dest_dir.glob(
                f"{self.name_prefix}-*{self._encoder.extension}"
            ):
                old.unlink()
            for part in landed:
                shutil.move(str(part), str(self.dest_dir / part.name))

            self.stats["published"] = True
            self.stats["verification_passed"] = True
            self.stats["output_dir"] = str(self.dest_dir)
            self.stats["parts"] = len(landed)

            self._log.info(
                "writer(%s): published %d row(s), %d part(s), %s, verified",
                self.dest_dir.name,
                self.stats["rows_written"],
                len(landed),
                "encrypted" if self._key is not None else "plain",
            )

            # ---- export mode: one-time key delivery (DD-011 rev. 2) --------
            # AFTER publish + verification, on success only; stdout
            # directly (never the logging framework — loggers write
            # files, and no key material may ever enter one, NFR-002).
            # The operator relays it to the analyst by their own trusted
            # human channel; it is shown exactly once and stored nowhere.
            if self._export:
                export_key = self._key
                assert (
                    export_key is not None
                )  # export mode constructed it; narrowed for the type checker
                sys.stdout.write(
                    "\n===== EXPORT KEY =====\n"
                    f"file: {self.dest_dir.resolve()}\n"
                    f"key:  {export_key.material}\n"
                    "This key is shown ONCE, is not stored anywhere,\n"
                    "and cannot be recovered. Note it down now and\n"
                    "relay it to the analyst by a trusted channel.\n"
                    "======================\n\n"
                )
                sys.stdout.flush()
            return self._finish()
        finally:
            # keep_scratch honoured only on success; failure sweeps
            self._release(keep=False)

    # ---------------------------------------------------- context manager
    def __enter__(self) -> Self:
        """Context-manager entry: the writer is its own handle."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        """Abandoned stream (generator died mid-way, caller skipped close()):
        mark closed, tear down session and scratch. Never swallows."""
        if not self._closed:
            self._closed = True
            self._release(keep=False)
        return False

    # ------------------------------------------------------------- internals
    def _reserve_check(self, columns: Sequence[str]) -> None:
        """Refuse a caller column colliding with the reserved tiebreak.

        A caller column named _sw_seq would collide with the hidden
        arrival-sequence column the writer stages for deterministic
        slicing - refused BY NAME (R-013) at append time, before any
        I/O, exactly like constructor refusals.
        """
        lowered = {c.lower() for c in columns}
        if _SW_SEQ in lowered:
            raise ValueError(
                "StorageWriter refused: a caller column collides with the "
                f"reserved tiebreak column {_SW_SEQ!r} (deterministic part "
                "slicing, NFR-007) - rename the caller column"
            )

    def _register_key_into(self, con: SessionHandle) -> None:
        """Register the caller-built key into a session (memory-only; the
        label is what SQL may carry, material never is - NFR-002)."""
        if self._key is None:
            return
        self._engine.register_key(con, self._key.label, self._key.material)

    def _copy_to_parquet(self, con: SessionHandle, sql: str, path: Path) -> None:
        """COPY the relation to a parquet file, plain or encrypted, with the
        COMPRESSION_LEVEL fallback carrying the FULL option set both ways."""
        opts = f"FORMAT PARQUET, COMPRESSION {self.compression}"
        if self._key is not None:
            opts += f", ENCRYPTION_CONFIG {{footer_key: {_sql_str(self._key.label)}}}"
        if self.compression_level is not None:
            try:
                con.execute(
                    f"COPY ({sql}) TO '{path.as_posix()}' "
                    f"({opts}, COMPRESSION_LEVEL {self.compression_level})"
                )
                return
            except Exception as exc:  # noqa: BLE001 - engine-opaque fallback: any error on the level option retries without it
                self._log.warning(
                    "COMPRESSION_LEVEL %s not accepted by this engine (%s); "
                    "using codec default",
                    self.compression_level,
                    exc,
                )
        con.execute(f"COPY ({sql}) TO '{path.as_posix()}' ({opts})")

    def _write_parts(self, select_list: str) -> list[Path]:
        """Write {prefix}-NNNN.parquet parts into scratch (R-009).

        Single part below max_part_bytes; above it, parts are sized from
        the ordered materialisation's measured bytes-per-row.

        C1-PERF-002 (Gate-1; shape (a), Reviewer-delegated): the split
        path evaluates its TOTAL order exactly ONCE. The old shape cut
        every part with ORDER BY ... LIMIT/OFFSET against the staged
        frame - K+1 order evaluations. Now the ordered relation is
        materialised ONCE to a scratch file, and each part is a
        contiguous row range (LIMIT/OFFSET) read from that already-
        ordered file: sequential reads with row-group skipping, zero
        re-sorts. The split reads the file per slice (K+1 sequential
        reads) because DuckDB has no single-pass multi-file writer
        outside COPY...PART_BY; shape (b) was rejected - duckdb>=2.0.0
        is a floor, not a pin, and PART_BY's file-naming/order contracts
        are version-dependent.

        One recorded deviation (dispositions, 'modified'): the sample-
        measure sizing (T-003 F-3) is folded into the ordered
        materialisation - its file size / row count IS the bytes-per-row
        measure, removing the sample's second order evaluation entirely
        (exactly one, per the Gate-1 armor spec).

        Part contents stay deterministic for identical staged frames +
        configuration (NFR-007): the total order is the caller's clause
        (self._order_sql, '' when unsorted) plus the hidden
        arrival-sequence tiebreak (_sw_seq ASC); the tiebreak is the
        discriminator that makes slices reproducible.
        """
        assert self._con is not None  # close() guarantees the session here
        seq_ident = _sql_ident(_SW_SEQ)
        # total order: caller clause first, arrival-sequence tiebreak last;
        # the bare-tiebreak branch needs its own ORDER BY keyword
        order_full = (
            f"{self._order_sql}, {seq_ident} ASC"
            if self._order_sql
            else f"ORDER BY {seq_ident} ASC"
        )
        single = self._scratch_dir / (
            f"{self.name_prefix}-0001{self._encoder.extension}"
        )
        self._copy_to_parquet(self._con, f"SELECT {select_list} FROM _stage", single)

        size = single.stat().st_size
        if size <= self.max_part_bytes:
            return [single]

        # --- split: materialise the TOTAL order ONCE (C1-PERF-002),
        # size from its own bytes, then slice the ordered file ---
        single.unlink()
        total_rows = self._rows_staged

        ordered = self._scratch_dir / f"_sw_ordered{self._encoder.extension}"
        self._copy_to_parquet(
            self._con, f"SELECT {select_list} FROM _stage {order_full}", ordered
        )
        try:
            ordered_size = ordered.stat().st_size
            bytes_per_row = max(ordered_size / max(1, total_rows), _MIN_BYTES_PER_ROW)
            rows_per_part = max(1, int(self.max_part_bytes * 0.9 / bytes_per_row))
            num_parts = max(2, -(-total_rows // rows_per_part))  # ceil

            # encrypted read-back carries the same footer_key config the
            # verifier uses; the key is registered on this session.
            cfg = (
                f"encryption_config={{footer_key: {_sql_str(self._key.label)}}}"
                if self._key is not None
                else ""
            )
            cfg_sql = f", {cfg}" if cfg else ""

            parts: list[Path] = []
            for i in range(num_parts):
                offset = i * rows_per_part
                part = self._scratch_dir / (
                    f"{self.name_prefix}-{i + 1:04d}{self._encoder.extension}"
                )
                self._copy_to_parquet(
                    self._con,
                    f"SELECT {select_list} FROM read_parquet('{ordered.as_posix()}'{cfg_sql}) "
                    f"LIMIT {rows_per_part} OFFSET {offset}",
                    part,
                )
                parts.append(part)
        finally:
            ordered.unlink(missing_ok=True)
        return parts

    def _verify_parts(self, landed: list[Path], *, expected_rows: int) -> None:
        """Lightweight mandatory read-back verification (R-006).

        A FRESH in-memory session (never the writer's own) re-reads every
        part: row count + sum(hash()) over the first VARCHAR column, in
        ONE aggregate per part (C1-PERF-003: the part is scanned once,
        not twice - the count forces footer/metadata decode, the hash
        proves column-chunk ciphertext decrypts). Counts must total
        rows_written. Any failure -> the unverified artifacts are purged
        and StorageVerificationError is raised; the destination stays
        clean (R-005: verified data or nothing).
        """
        verify_con = self._engine.create_session(
            scratch_dir=self._scratch_dir,
            # T-008 B-004: the DuckDB engine applies the POLICY-derived
            # limit to every session (the memory_limit argument is inert
            # for enforcement - R-002); the verification engine is capped
            # exactly like the writer's own session (F-5, T-003 rev. 3)
            memory_limit=self._memory_limit,
            threads=self._threads,
        )
        try:
            self._register_key_into(verify_con)
            total = 0
            for part in landed:
                cfg = (
                    f"encryption_config={{footer_key: {_sql_str(self._key.label)}}}"
                    if self._key is not None
                    else ""
                )
                cfg_sql = f", {cfg}" if cfg else ""
                desc = verify_con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet('{part.as_posix()}'{cfg_sql})"
                ).fetchall()
                if desc:
                    first_varchar = next(
                        (r[0] for r in desc if (r[1] or "").upper() == "VARCHAR"),
                        desc[0][0],
                    )
                    # C1-PERF-003: count + hash in ONE aggregate - the
                    # part is scanned once, not twice (the hash still
                    # forces the column-chunk decryption proof).
                    row = verify_con.execute(
                        f"SELECT count(*), sum(hash({_sql_ident(first_varchar)})) "
                        f"FROM read_parquet('{part.as_posix()}'{cfg_sql})"
                    ).fetchone()
                    total += int(row[0] if row else 0)
                else:
                    # Degenerate schema-less part: count-only proof -
                    # identical semantics to the pre-merge path.
                    row = verify_con.execute(
                        f"SELECT count(*) FROM read_parquet('{part.as_posix()}'{cfg_sql})"
                    ).fetchone()
                    total += int(row[0] if row else 0)
            if total != expected_rows:
                raise ValueError(
                    f"row count mismatch: wrote {expected_rows}, read back {total}"
                )
        except Exception as exc:  # every read-back failure IS a verification failure: purge + re-raise by name
            self._purge_unverified(landed, reason=exc)
            raise StorageVerificationError(
                f"StorageWriter({self.dest_dir}): verification failed ({exc}) - "
                "artifacts purged, destination untouched"
            ) from exc
        finally:
            self._engine.close(verify_con)

    def _purge_unverified(self, landed: list[Path], reason: object) -> None:
        """Delete failed scratch artifacts; leave no empty husk dirs."""
        for part in landed:
            part.unlink(missing_ok=True)
        self.stats["verification_passed"] = False
        self.stats["published"] = False
        self.stats["output_dir"] = None
        self._log.error(
            "writer(%s): verification FAILED (%s) - artifacts purged",
            self.dest_dir.name,
            reason,
        )

    def _release(self, keep: bool) -> None:
        """Close the engine session; sweep scratch unless told to keep it."""
        if self._con is not None:
            try:
                self._engine.close(self._con)
            except Exception:  # noqa: BLE001, S110 - best-effort teardown close; must not mask a primary error, nothing to log
                pass
            self._con = None
        if not keep and self._scratch_dir.exists():
            shutil.rmtree(self._scratch_dir, ignore_errors=True)

    def _finish(self) -> StatsBag:
        """Stamp end_time/duration onto the stats bag and return it."""
        self.stats["end_time"] = _utc_now_iso()
        self.stats["duration_sec"] = round(time.time() - self._start_wall, 2)
        return self.stats
