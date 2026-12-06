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
            if not self._have_stage:
                con.execute("CREATE TABLE _stage AS SELECT * FROM df LIMIT 0")
                self._have_stage = True
            con.execute("INSERT INTO _stage SELECT * FROM df")
            self._rows_staged += df.height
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

            self._con.execute("CREATE TABLE _assemble AS SELECT * FROM _stage")

            self.stats["rows_written"] = self._con.execute(
                "SELECT count(*) FROM _assemble"
            ).fetchone()[0]

            # ---- write part(s) into scratch (R-009 two-pass split) -------
            self._scratch_dir.mkdir(parents=True, exist_ok=True)
            landed = self._write_parts("SELECT * FROM _assemble")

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

    def _write_parts(self, from_sql: str) -> list[Path]:
        """Write {prefix}-NNNN.parquet parts into scratch (R-009).

        Single part below max_part_bytes; above it, parts are sized from
        the MEASURED bytes-per-row of a first full write (stg-proven
        two-pass split), each slice cut with LIMIT/OFFSET so part
        contents are deterministic for identical staged frames and
        configuration (NFR-007).
        """
        single = self._scratch_dir / (
            f"{self.name_prefix}-0001{self._encoder.extension}"
        )
        self._copy_to_parquet(self._con, from_sql, single)

        size = single.stat().st_size
        if size <= self.max_part_bytes:
            return [single]

        # --- split: measure, then rewrite as parts (90% target) ---
        single.unlink()

        # count on the unordered base - cheaper; ordering is irrelevant
        # to the count
        assert self._con is not None  # close() guarantees the session here
        total_rows = self._con.execute(f"SELECT count(*) FROM ({from_sql})").fetchone()[
            0
        ]
        bytes_per_row = size / max(total_rows, 1)
        rows_per_part = max(1, int(self.max_part_bytes * 0.9 / bytes_per_row))
        num_parts = max(2, -(-total_rows // rows_per_part))  # ceil

        parts: list[Path] = []
        for i in range(num_parts):
            offset = i * rows_per_part
            part = self._scratch_dir / (
                f"{self.name_prefix}-{i + 1:04d}{self._encoder.extension}"
            )
            self._copy_to_parquet(
                self._con,
                f"{from_sql} LIMIT {rows_per_part} OFFSET {offset}",
                part,
            )
            parts.append(part)

        return parts

    def _verify_parts(self, landed: list[Path], *, expected_rows: int) -> None:
        """Lightweight mandatory read-back verification (R-006).

        A FRESH in-memory session (never the writer's own) re-reads every
        part: row count (forces footer/metadata decode) + sum(hash())
        over the first VARCHAR column (proves column-chunk ciphertext
        decrypts). Counts must total rows_written. Any failure -> the
        unverified artifacts are purged and StorageVerificationError is
        raised; the destination stays clean (R-005: verified data or
        nothing).
        """
        verify_con = self._engine.create_session(
            scratch_dir=self._scratch_dir,
            memory_limit=None,
            threads=None,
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
                row = verify_con.execute(
                    f"SELECT count(*) FROM read_parquet('{part.as_posix()}'{cfg_sql})"
                ).fetchone()
                total += int(row[0] if row else 0)
                desc = verify_con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet('{part.as_posix()}'{cfg_sql})"
                ).fetchall()
                if desc:
                    first_varchar = next(
                        (r[0] for r in desc if (r[1] or "").upper() == "VARCHAR"),
                        desc[0][0],
                    )
                    verify_con.execute(
                        f"SELECT sum(hash({_sql_ident(first_varchar)})) "
                        f"FROM read_parquet('{part.as_posix()}'{cfg_sql})"
                    ).fetchone()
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
