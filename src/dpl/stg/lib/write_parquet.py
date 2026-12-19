# dpl/stg/lib/write_parquet.py
"""Parquet writer: the owner's four-point as-is contract — dpl.storage publish.

T-011 B-007 (owner override 2026-12-19): stg holds EXACTLY the owner's
four-point contract — read the query from the YAML file, send it via the
established connection, write whatever result set comes back as Parquet
AS-IS applying only the encryption, hand the files directly to the
storage writer without any manipulation. The dedup/sort/cleanse SQL,
the table_rules machinery and the stg-owned staging DuckDB session are
GONE (DD-006/DD-007): this module is now a pure stream-copy adapter
between the extractors' Polars batches and dpl.storage.StorageWriter,
the single proven implementation of parquet mechanics (part splitting,
atomic publish, read-back verification, stale-part clearing). Stg's
intermediate session (#1 of the old 2-per-table) dies by construction —
ONE table = ONE DuckDB session (the storage writer's), structural.

Pipeline per table:
    1. append() receives Polars batches; each non-empty batch is
       converted to Arrow record batches and streamed straight into a
       dpl.storage.StorageWriter opened lazily on the first append.
       No stg-side SQL, no dedup, no sort, no cleanse, no transforms.
    2. StorageWriter.close() does parts/publish/verify/purge: verified
       data or nothing ever reaches landing (R-005/R-006 — verified
       upstream of publish).

Error contract (extractor retry doctrine, unchanged):
    - StgVerificationError re-parents onto StorageVerificationError
      (still RuntimeError lineage: retry-classification untouched);
      raised only AFTER the failed parts are purged and the
      destination left clean (staging holds verified files or
      nothing — the DT-005 compose-don't-fork seam).
    - classify_session_error keeps its exact contract: verification
      failure = session-class (retryable), everything else falls
      through to session_pool's transport classifier.

Leave-nothing doctrine (owner ruling, 2026-12-05): landing folders are
informational artifacts; an empty folder lying about a table having
run is dangerous (anything walking the tree treats existence as
truth). The adapter records which landing folders existed before a
write and removes any it created that finished empty (zero rows,
failure, purge) — rmdir-if-empty only, pre-existing data untouched.

Settings:
    paths.scratch_root, paths.landing_root       (as today)
    duckdb.*                                     (forwarded to the
                                                    storage writer; the
                                                    stg-owned session is
                                                    GONE - T-011 B-007)
    writer.compression, writer.compression_level (forwarded to storage)
    writer.max_file_mb                           (-> max_part_mb)
    writer.keep_scratch_on_success                  (stg session scratch
                                                    is gone with the
                                                    session; storage's own
                                                    scratch is always swept
                                                    - the key stays in the
                                                    config vocabulary, T-008
                                                    machinery untouched)

Guarantees (pinned by tests):
    - `write_table` keeps its positional config surface; the
      dedup_columns/sort_spec parameters are GONE (T-011 B-007)
    - Nothing appears in landing unless all parts verified
    - Tables with zero rows publish nothing (stats.published = False)
    - The published parquet is the source result set AS-IS (+ encryption)
    - failed/zero-row/purged writes leave NO new empty landing dirs

Logging: dpl/logging - "dpl.writer" under the central dpl tree.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from contextlib import ExitStack
from datetime import UTC, date, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import polars as pl

from dpl.common.contract import landing_dir
from dpl.connectors.session_pool import classify_error
from dpl.logging import get_run_logger
from dpl.secrets import stg_keys
from dpl.storage import EncryptionKey, StorageVerificationError, StorageWriter

__func_msg__ = {
    "name": "parquet writer",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "Parquet writer - as-is stream to dpl.storage for atomic,\n"
        "   verified publish (T-011 B-007: no dedup/sort/cleanse,\n"
        "   no stg-side session - the owner's four-point contract)"
    ),
}

#: module logger: get_run_logger is outside the strict zone (legacy
#: module) — typed Any at the seam so strict mode stays honest here.
log: Any = get_run_logger("dpl.writer")


class StgVerificationError(StorageVerificationError):
    """stg-flavoured verification failure (PT-048 R-13, DD-005).

    Re-parented onto StorageVerificationError in B-006 (compose-don't-
    fork): it IS the storage failure with stg's operator message.
    Still RuntimeError lineage, so extractors' retry classification
    (classify_session_error -> "session") is untouched. Raised only
    AFTER the offending table's parts are purged and its landing dir
    cleaned - staging holds verified files or nothing. Extractor
    contract: catch, re-extract the table ONCE; a second occurrence
    marks the table failed (continue-on-failure doctrine)."""


def classify_session_error(exc: BaseException) -> str:
    """stg wiring's extended session-classifier (PT-048 B2 / B-006b).

    Single shared definition: transports stay owned by session_pool's
    transport-only default (``classify_error``); this wrapper adds the
    stg-domain retryable types on top, composing the default rather
    than forking its match logic. Maintained HERE, consumed via the
    ``classify`` parameter of ``run_folder_tables`` / session wiring.
    Runtime contract unchanged: verification failure = session-class
    (retryable; the writer purges parts, so a retry starts clean).

    B-006 note: StgVerificationError IS-A StorageVerificationError now
    (subclassing), so the isinstance checks cover both by lineage —
    no forked match logic.
    """
    if isinstance(exc, StorageVerificationError):
        return "session"
    return classify_error(exc)


def _utc_now_iso() -> str:
    """UTC wall-clock timestamp for the stats bag (ISO-8601, seconds)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------- public API
class ParquetWriter:
    """Streaming Parquet writer: append() batches, close() publishes atomically.

    Thin stream-copy adapter over dpl.storage.StorageWriter (T-011
    B-007): stg owns NOTHING between the extractors' batches and the
    storage engine — no staging session, no SQL, no dedup/sort/cleanse.
    The StorageWriter is opened lazily on the first non-empty append();
    a writer that never receives data publishes nothing and costs
    nothing.

    The published parquet is the source result set AS-IS, encryption
    applied by the storage engine and nothing else (the owner's
    four-point contract, BR v0.3.1 R-007).
    """

    def __init__(
        self,
        settings: dict[str, Any],
        source: str,
        table: str,
        load_date: date,
        run_id: str | None = None,
    ) -> None:
        """Resolve paths, key label and stats. Nothing is created here:
        the storage writer and the EncryptionKey material resolve at the
        first non-empty append(), so the PT-048 loud missing-key refusal
        keeps its exact timing."""
        self.settings: dict[str, Any] = settings
        self.source = source
        self.table = table.lower()
        self.load_date = load_date

        # PT-030: optional run context so publish lines carry run_id=/table=
        # like every other per-table component line. Falls back to the
        # bare module logger when no run_id is supplied (legacy callers,
        # tests) - those lines render run_id=- exactly as before.
        if run_id:
            self._log: Any = get_run_logger(
                "dpl.writer", run_id=run_id, table=self.table
            )
        else:
            self._log = log

        self.scratch_root = Path(str(settings["paths"]["scratch_root"]))
        self.landing_root = str(settings["paths"]["landing_root"])
        self.dest_dir = landing_dir(self.landing_root, load_date, source) / self.table

        self._stack: ExitStack | None = None
        self._sw: StorageWriter | None = None
        # PT-048: day-key label + material, resolved at the first
        # non-empty append(); memory-only, session-local, never logged.
        self._key_name: str = stg_keys.key_name(source)
        self._key_material: str | None = None
        self._closed = False
        self._rows_read = 0
        self._start_wall = time.time()
        # leave-nothing bookkeeping (owner ruling 2026-12-05): landing
        # folders existing before this writer started; any folder the
        # write CREATED must vanish again if the table never publishes
        self._existed_landing_dirs: set[Path] = self._snapshot_landing_tree()

        # heterogeneous stats bag: values are bool/int/float/str/None
        self.stats: dict[str, Any] = {
            "name": self.table,
            "rows_read": 0,
            "rows_written": 0,
            "published": False,
            "output_dir": None,
            "parts": 0,
            "start_time": _utc_now_iso(),
            "end_time": None,
            "duration_sec": 0.0,
            "compression": str(
                settings.get("writer", {}).get("compression", "zstd")
            ).lower(),
        }

    # ------------------------------------------------------------- streaming
    def append(self, df: pl.DataFrame) -> None:
        """Stream one batch into the storage writer. Empty frames are ignored."""
        if self._closed:
            raise RuntimeError(
                f"ParquetWriter for {self.source}.{self.table} already closed"
            )
        if df.height == 0:
            return

        try:
            sw = self._sw
            if sw is None:
                sw = self._open_storage()
            # AS-IS: the batch goes to the storage engine untouched - no
            # tagging, no SQL, no transformation of any kind (T-011 B-007).
            # pyarrow ships no type stubs, so the Arrow conversion boundary
            # is Any, narrowed with per-line pyright ignores (house
            # precedent: the strict-zone boundary rule, 2026-11-25).
            table: Any = df.to_arrow()  # pyright: ignore[reportUnknownVariableType]
            for record_batch in table.to_batches():  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                if record_batch.num_rows > 0:  # pyright: ignore[reportUnknownMemberType]
                    sw.append_arrow(record_batch)
                    self._rows_read += int(record_batch.num_rows)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        except Exception:
            self._teardown_streams()  # no dangling scratch on failure
            raise

    def close(self) -> dict[str, Any]:
        """Close the storage writer: verified publish. -> stats.

        Failure semantics (all pinned by tests):
        - verification failure: StgVerificationError, parts purged by
          storage, landing left clean (verified data or nothing);
        - zero rows: publishes nothing, plain stats;
        - any exception: leaves-no-new-folders (see class docstring).
        """
        if self._closed:
            return self.stats
        self._closed = True

        try:
            if self._sw is None:
                self._log.info(
                    "%s.%s: zero rows, nothing published", self.source, self.table
                )
                return _finish(self.stats, self._start_wall)

            sw_stats = self._sw.close()
            self._sw = None
            self.stats["rows_read"] = self._rows_read

            # ---- assemble the stats shape from the storage half ---------
            if sw_stats["published"]:
                self.stats["published"] = True
                self.stats["verification_passed"] = True
                self.stats["output_dir"] = sw_stats["output_dir"]
                self.stats["parts"] = sw_stats["parts"]
                self.stats["rows_written"] = sw_stats.get(
                    "rows_written", self._rows_read
                )

                total_mb = (
                    sum(
                        p.stat().st_size
                        for p in self.dest_dir.glob(f"{self.table}-*.parquet")
                    )
                    / 1024**2
                )
                self._log.info(
                    "%s.%s published: %d rows read, %d rows written, "
                    "%d part(s), %.1f MB, verified",
                    self.source,
                    self.table,
                    self._rows_read,
                    self.stats["rows_written"],
                    self.stats["parts"],
                    total_mb,
                )
            else:
                # storage published nothing (should be impossible with
                # rows staged, but honest stats anyway)
                self.stats["published"] = False

            return _finish(self.stats, self._start_wall)

        except StorageVerificationError as exc:
            # storage already purged its scratch parts and left the
            # destination clean; wrap in the stg flavour so the
            # extractors' message contract is unchanged
            raise StgVerificationError(
                f"{self.source}.{self.table}: post-publish verification "
                f"failed ({exc}) - parts purged, staging clean"
            ) from exc
        finally:
            # leave-nothing (owner ruling): remove landing dirs this
            # write created that finished empty; pre-existing untouched
            self._leave_nothing()
            # the storage writer, if still open (exception mid-stream),
            # is torn down here; its scratch is swept by its own
            # release. Nothing dangles.
            self._teardown_streams()

    # ---------------------------------------------------------- context manager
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
        mark closed, tear down the storage writer and scratch. Never swallows."""
        if not self._closed:
            self._closed = True
            self._leave_nothing()
            self._teardown_streams()
        return False

    # -------------------------------------------------------------- internals
    def _open_storage(self) -> StorageWriter:
        """Resolve the day key and open the storage writer (first append).

        PT-048: loud refusal (R-12) when the bin holds no key for this
        connection and load_date - never a silent plaintext write. The
        material is memory-only, registered into StorageWriter via its
        EncryptionKey; never logged, never echoed. Returns the open
        writer so the caller's narrowing survives (strict zone).
        """
        self._key_material = stg_keys.get(self.source, self.load_date)

        writer_cfg: dict[str, Any] = self.settings.get("writer", {})
        duck_cfg: dict[str, Any] = self.settings.get("duckdb", {})
        key = EncryptionKey(
            label=self._key_name,
            material=self._key_material or "",
        )
        self._stack = ExitStack()
        sw: StorageWriter = self._stack.enter_context(
            StorageWriter(
                self.dest_dir,
                name_prefix=self.table,
                key=key,
                compression=str(self.stats["compression"]),
                compression_level=writer_cfg.get("compression_level"),
                max_part_mb=int(writer_cfg.get("max_file_mb", 512)),
                order_sql="",  # AS-IS: no sort (T-011 B-007)
                scratch_root=self.scratch_root,
                memory_limit=duck_cfg.get("memory_limit"),
                threads=duck_cfg.get("threads"),
                run_id=None,  # stg's own logger already scopes the run
            )
        )
        self._sw = sw
        return sw

    def _snapshot_landing_tree(self) -> set[Path]:
        """Folders that already existed under landing before this write.

        Cheap walk guarded by landing_root existing at all; used by
        _leave_nothing to remove only dirs THIS writer caused.
        """
        root = Path(self.landing_root)
        if not root.exists():
            return set()
        try:
            return {p for p in root.rglob("*") if p.is_dir()}
        except OSError:
            return set()

    def _leave_nothing(self) -> None:
        """Remove empty landing dirs this writer created (owner ruling).

        Called on every terminal path (success-with-nothing-published,
        failure, abandonment). rmdir-if-empty only: a dir holding
        files - pre-existing data or a foreign artifact - is never
        touched, and removal stops at the first non-empty ancestor.
        """
        root = Path(self.landing_root)
        if not root.exists():
            return
        for path in sorted(
            (p for p in root.rglob("*") if p.is_dir()),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            if path in self._existed_landing_dirs:
                continue
            try:
                path.rmdir()  # succeeds only when empty
            except OSError:
                continue  # non-empty (or race); leave it
        # rmdir the root itself if we emptied it and it didn't exist before
        if (
            root not in self._existed_landing_dirs
            and root.exists()
            and not any(root.iterdir())
        ):
            try:
                root.rmdir()
            except OSError:
                pass

    def _teardown_streams(self) -> None:
        """Best-effort teardown of the open storage writer + scratch.

        Never masks a primary error: teardown failures are swallowed by
        design (the storage writer's own close/release already purged
        unverified parts on any failure path).
        """
        stack = self._stack
        self._stack = None
        self._sw = None
        if stack is not None:
            try:
                stack.close()
            except Exception:  # noqa: BLE001, S110 - best-effort teardown; must not mask a primary error, nothing to log
                pass


def _finish(stats: dict[str, Any], start_wall: float) -> dict[str, Any]:
    """Stamp end_time/duration onto the stats bag and return it."""
    stats["end_time"] = _utc_now_iso()
    stats["duration_sec"] = round(time.time() - start_wall, 2)
    return stats


def write_table(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    source: str,
    table: str,
    load_date: date,
    batches: Iterable[pl.DataFrame],
    run_id: str | None = None,
) -> dict[str, Any]:
    """One-shot facade over ParquetWriter: stream, publish. -> stats.

    Thin glue ONLY - all logic lives in ParquetWriter. `batches` is drained
    fully; pass a fresh generator per call (a retry is simply a new call).
    `cfg` is accepted for signature compatibility (the transform/dedup/sort
    specs it once carried are GONE with T-011 B-007 - stg stores as-is).
    """
    # PT-046 C3: bound BEFORE the block (static-strictness). close()
    # always assigns, so the guard is the honest regression tripwire
    # (same pattern as oracle_to_stg's wstats), never a live path.
    stats: dict[str, Any] | None = None
    with ParquetWriter(
        settings,
        source=source,
        table=table,
        load_date=load_date,
        run_id=run_id,
    ) as w:
        for df in batches:
            w.append(df)
        stats = w.close()
    if stats is None:
        raise RuntimeError(
            "internal error: writer returned no stats - close() was not called?"
        )
    return stats
