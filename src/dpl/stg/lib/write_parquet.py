# dpl/stg/lib/write_parquet.py
"""Parquet writer: DuckDB staging, cleansing, sorting — dpl.storage publish.

Adapter architecture (T-003 B-006, DD-005 "thin adapter"):
this module OWNS stg's business doctrine — spec parsing/validation,
cleansing, dedup, sort — and DELEGATES all parquet mechanics (part
splitting, atomic publish, read-back verification, stale-part
clearing) to dpl.storage.StorageWriter, the single proven
implementation. ParquetWriter here is stg's composer, not a fork.

Pipeline per table:
    1. Stage Polars batches into a stg-owned DuckDB table `_stage`
       (spills to scratch beyond duckdb.memory_limit). Each batch is
       tagged with `_stage_seq`, a monotonically increasing
       arrival-order integer.
    2. Cleanse: uppercase + whitespace collapse on VARCHAR columns
       only; optional per-table dedup via QUALIFY row_number() ordered
       by _stage_seq (earliest arrival wins - deterministic); the
       result set is the ASSEMBLED frame that stg hands downstream.
    3. Stream the assembled (cleanse+dedup+sorted) relation into a
       dpl.storage.StorageWriter in Arrow record batches — stg's SQL
       output order IS the order StorageWriter stages, so sorted
       tables stay globally sorted across part seams (storage's
       staging concatenates in arrival order, its two-pass splitter
       slices that order).
    4. StorageWriter does parts/publish/verify/purge: verified data or
       nothing ever reaches landing (R-005/R-006 — verified upstream
       of publish, an improvement on the old move-then-verify posture).

Dedup modes (parsed by lib.common.parse_dedup_spec):
    none    -> no dedup (dedup_columns omitted, or scalar 'none')
    all     -> dedup on every column (scalar 'all'; warned on wide tables)
    include -> dedup on the listed columns only
    exclude -> dedup on every column EXCEPT those listed ('-col' entries)

Sort spec (parsed by lib.common.parse_sort_spec):
    [(column, 'asc'|'desc'), ...] - position = precedence. Ties are broken
    by arrival order (_stage_seq): sorts are stable.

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
    duckdb.budget_percent, duckdb.max_sessions,
    duckdb.spill_per_session, duckdb.threads     (T-008: the stg session
                                                  is BOUNDED by the policy;
                                                  the retired memory_limit
                                                  knob is gone)
    writer.compression, writer.compression_level (forwarded to storage)
    writer.max_file_mb                           (-> max_part_mb)
    writer.keep_scratch_on_success               (stg session scratch only:
                                                   storage's own scratch is
                                                   always swept; the moved
                                                   parts live in landing, so
                                                   nothing investigable is
                                                   lost — owner-ruled 2026-12-05)

Guarantees (unchanged surface, all pinned by tests):
    - `write_table` signature FROZEN (extractors untouched by B-006
      except the additive DD-007 `compression` stats forward)
    - Nothing appears in landing unless all parts verified
    - Tables with zero rows publish nothing (stats.published = False)
    - dedup/sort column names are matched case-insensitively; unknown
      names fail loudly in every mode
    - `_stage_seq` never appears in published parquet
    - Multi-part tables read back globally sorted when sort is active
    - failed/zero-row/purged writes leave NO new empty landing dirs

Logging: dpl/logging - "dpl.writer" under the central dpl tree.

Strict-mode note: stg siblings this module calls (lib.common.contract,
connectors.session_pool, dpl.logging) are outside the strict zone, so
their unannotated returns are narrowed with explicit cast()/Any locals
at the seam — the zone stays honest without dragging annotation work
into those legacy modules (boundary rule, operator-agreed 2026-11-25).
"""

from __future__ import annotations

import functools
import shutil
import time
import uuid
import warnings
from collections.abc import Iterable
from contextlib import ExitStack
from datetime import UTC, date, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

import duckdb
import polars as pl

from dpl.budget import resolve_policy
from dpl.budget.gate import SessionGate, attach_abandonment_backstop
from dpl.budget.policy import format_memory_bytes
from dpl.common.contract import landing_dir, parse_dedup_spec  # pyright: ignore[reportUnknownVariableType] - legacy module outside the strict zone, narrowed at use sites
from dpl.connectors.session_pool import classify_error
from dpl.logging import get_run_logger
from dpl.secrets import stg_keys
from dpl.storage import EncryptionKey, StorageVerificationError, StorageWriter

__func_msg__ = {
    "name": "parquet writer",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "Parquet writer - DuckDB staging, cleansing, atomic publish:\n"
        "   1. stage Polars batches into DuckDB (arrival-order tagged),\n"
        "   2. cleanse and optional dedup (earliest arrival wins),\n"
        "   3. optional sort then stream into dpl.storage for atomic,\n"
        "   4. verified publish to the layer flow"
    ),
}

#: module logger: get_run_logger is outside the strict zone (legacy
#: module) — typed Any at the seam so strict mode stays honest here.
log: Any = get_run_logger("dpl.writer")

WIDE_TABLE_WARNING_COLS = 10  # warn when 'all'-mode dedup sees more columns

#: rows per Arrow record batch when streaming stg's assembled relation
#: into StorageWriter (memory-bound bridging; storage re-buffers its
#: own staging, this only bounds the bridge transfer)
_STREAM_BATCH_ROWS = 50_000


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


# ------------------------------------------------------------------ helpers
def _quote_ident(name: str) -> str:
    """SQL double-quoted identifier (embedded " escaped as "")."""
    return '"' + name.replace('"', '""') + '"'


def _utc_now_iso() -> str:
    """UTC wall-clock timestamp for the stats bag (ISO-8601, seconds)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: id(con) -> (gate, slot), released by ParquetWriter._release (B-004).
#: The gate STATE is module-level in dpl.budget.gate keyed by the canonical
#: gate directory, so stg and storage sessions share ONE turnstile; the
#: instance stored here is only the acquire-side handle.
_SESSION_SLOTS: dict[int, tuple[SessionGate, int]] = {}


def _abandon_slot(key: int) -> None:
    """T-010 B-010 (R-011) backstop callback: pop the registry entry and
    release the slot. Captures only the int key - never the connection."""
    entry = _SESSION_SLOTS.pop(key, None)
    if entry is not None:
        gate, slot = entry
        gate.release(slot)


def _release_gate_slot(con: duckdb.DuckDBPyConnection | None) -> None:
    """Release this session's gate slot; unknown/absent is a safe no-op."""
    if con is None:
        return
    entry = _SESSION_SLOTS.pop(id(con), None)
    if entry is not None:
        gate, slot = entry
        gate.release(slot)


def _duckdb_session(
    settings: dict[str, Any], scratch_root: Path
) -> duckdb.DuckDBPyConnection:
    """Fresh in-memory DuckDB session, BOUNDED by the T-008 policy.

    T-008 B-004: the per-session memory limit and spill ceiling are the
    DERIVED policy values (duckdb.budget_percent / max_sessions /
    spill_per_session); the retired memory_limit knob is gone. The session
    is admitted through the machine-wide SessionGate - the same turnstile
    the storage engine seam uses (canonical key = project-anchored gate
    directory) - and the slot is released by ParquetWriter._release.
    """
    policy = resolve_policy(settings)
    gate = SessionGate(scratch_root, policy.max_sessions)
    slot = gate.acquire()
    con: duckdb.DuckDBPyConnection | None = None
    try:
        con = duckdb.connect()
        con.execute(
            f"SET memory_limit='{format_memory_bytes(policy.per_session_bytes)}'"
        )
        con.execute(
            "SET max_temp_directory_size='"
            f"{format_memory_bytes(policy.spill_per_session_bytes)}'"
        )
        thr = settings.get("duckdb", {}).get("threads")
        if thr:
            con.execute(f"SET threads={int(thr)}")

        spill_dir = scratch_root / "duckdb_spill"
        spill_dir.mkdir(parents=True, exist_ok=True)
        con.execute(f"SET temp_directory='{spill_dir.as_posix()}'")
    except BaseException:
        if con is not None:
            con.close()
        gate.release(slot)
        raise
    _key = id(con)
    _SESSION_SLOTS[_key] = (gate, slot)
    # T-010 B-010 (R-011/DD-009): the GC abandonment backstop - the
    # slot is released when the last reference to the session disappears,
    # WITHOUT vigilance (abandonment, worker death, teardown crash).
    attach_abandonment_backstop(con, functools.partial(_abandon_slot, _key))
    return con


def _column_types(
    con: duckdb.DuckDBPyConnection, table: str = "_stage"
) -> list[tuple[str, str]]:
    """[(column_name, UPPER(type)), ...] for the named table."""
    desc = con.execute(f"DESCRIBE {table}").fetchall()
    return [(str(r[0]), str(r[1]).upper()) for r in desc]


def _resolve_dedup_columns(
    columns: list[tuple[str, str]], parsed: dict[str, Any]
) -> list[str] | None:
    """Turn a parsed dedup spec into the final partition column list.

    Returns None when mode is 'none'. Validates that every referenced
    column (directly listed or excluded) exists in the result set -
    unknown names fail loudly in BOTH modes, since a typo'd exclusion is
    just as dangerous as a typo'd inclusion (it silently widens or
    mis-targets the dedup key).

    Raises ValueError naming the missing columns and what was available.
    """
    mode: str = parsed["mode"]
    if mode == "none":
        return None

    available = [name.lower() for name, _typ in columns]

    if mode == "all":
        if len(available) > WIDE_TABLE_WARNING_COLS:
            log.warning(
                "dedup on ALL %d columns of a wide table: any single-column "
                "difference prevents deduplication and performance may suffer. "
                "Consider an exclusion list instead.",
                len(available),
            )
        return available

    spec_cols: list[str] = list(parsed["columns"])

    if mode == "include":
        missing = [c for c in spec_cols if c not in available]
        if missing:
            raise ValueError(
                f"dedup_columns not in result set: {missing}. "
                f"Available columns: {sorted(available)}"
            )
        return spec_cols

    # exclude mode: complement of the excluded columns
    missing = [c for c in spec_cols if c not in available]
    if missing:
        raise ValueError(
            f"dedup_columns (exclusions) not in result set: {missing}. "
            f"Available columns: {sorted(available)}"
        )
    keep = [c for c in available if c not in set(spec_cols)]
    if not keep:
        raise ValueError(
            "dedup_columns excludes every column of the result set - "
            "there would be no dedup key left."
        )
    return keep


def _validate_sort_columns(
    sort_spec: list[tuple[str, str]], columns: list[tuple[str, str]]
) -> None:
    """Every sort column must exist in the result set. Loud failure."""
    available = {name.lower() for name, _typ in columns}
    missing = [c for c, _d in sort_spec if c not in available]
    if missing:
        raise ValueError(
            f"sort_order columns not in result set: {missing}. "
            f"Available columns: {sorted(available)}"
        )


def _order_by_clause(
    sort_spec: list[tuple[str, str]], columns: list[tuple[str, str]]
) -> str:
    """Build the ORDER BY clause for a table's sort spec.

    Returns '' when there is no sort (no ORDER BY at all - untouched
    tables keep their unsorted behavior). With a sort, the user keys are
    rendered in spec order (ASC/DESC from the spec) followed by an
    implicit '"_stage_seq" ASC' tiebreak: equal keys keep arrival order,
    making the sort stable and part contents reproducible.

    `columns` is the result set of the SELECT being ordered - used to
    validate that the tiebreak column is available.
    """
    if not sort_spec:
        return ""

    _validate_sort_columns(sort_spec, columns)

    terms = [
        f"{_quote_ident(c)} {'DESC' if d == 'desc' else 'ASC'}" for c, d in sort_spec
    ]
    available = {name.lower() for name, _typ in columns}
    if "_stage_seq" in available:
        terms.append('"_stage_seq" ASC')  # stable-sort tiebreak
    return "ORDER BY " + ", ".join(terms)


def _build_cleanse_sql(
    con: duckdb.DuckDBPyConnection, cfg: dict[str, Any], parsed: dict[str, Any]
) -> str:
    """Build the cleansing SELECT over _stage.

    Two layers, innermost to outermost:
      1. transforms (uppercase / collapse_whitespace on VARCHAR columns
         only) over ALL staged columns, _stage_seq included
      2. dedup: QUALIFY row_number() over the resolved key columns
         ORDER BY _stage_seq - earliest arrival wins, deterministically.

    _stage_seq is KEPT in the output of this SQL (the assembled
    relation carries it) - it is needed as the sort tiebreak and is
    dropped by the write-time projection below (never published).
    """
    transforms: dict[str, Any] = cfg.get("transforms", {})
    upper = bool(transforms.get("uppercase"))
    collapse = bool(transforms.get("collapse_whitespace"))

    columns = _column_types(con)  # includes _stage_seq
    varchars = {name for name, typ in columns if typ == "VARCHAR"}

    exprs: list[str] = []
    for name, _typ in columns:
        q = _quote_ident(name)
        if name in varchars and upper:
            q = f"upper({q})"
        if name in varchars and collapse:
            q = f"trim(regexp_replace({q}, '[[:space:]]+', ' ', 'g'))"
        exprs.append(f"{q} AS {_quote_ident(name)}")

    sql = f"SELECT {', '.join(exprs)} FROM _stage"

    # visible columns = result set WITHOUT the internal _stage_seq; dedup
    # keys are resolved against these (an 'all'-mode key must never
    # include the sequencing column)
    visible = [(n, t) for n, t in columns if n != "_stage_seq"]

    dedup_cols = _resolve_dedup_columns(visible, parsed)
    if dedup_cols:
        partition = ", ".join(_quote_ident(c) for c in dedup_cols)
        sql = (
            f"SELECT * FROM ({sql}) "
            f"QUALIFY row_number() OVER (PARTITION BY {partition} "
            f"ORDER BY _stage_seq) = 1"
        )

    return sql


# ----------------------------------------------------------------- public API
class ParquetWriter:
    """Streaming Parquet writer: append() batches, close() publishes atomically.

    Adapter over dpl.storage.StorageWriter (DD-005, born B-006): stg
    owns the staging session, cleanse/dedup/sort SQL and the stats
    vocabulary; storage owns part-splitting, atomic publish, read-back
    verification and purge. Construction validates the dedup + sort
    specs immediately (typos fail before any I/O). The stg session,
    scratch dir and _stage table are created lazily on the first
    non-empty append(); a writer that never receives data publishes
    nothing and costs nothing.

    Every appended batch is tagged with `_stage_seq` (arrival order,
    monotonic across batches). It drives deterministic dedup ("earliest
    arrival wins"), the stable-sort tiebreak, and never reaches the
    published parquet.
    """

    def __init__(
        self,
        settings: dict[str, Any],
        source: str,
        table: str,
        load_date: date,
        transforms: dict[str, Any] | None = None,
        dedup_columns: Any = None,
        sort_spec: list[tuple[str, str]] | None = None,
        run_id: str | None = None,
    ) -> None:
        """Validate specs eagerly; resolve paths, key label and stats.

        Nothing is created here: the stg session is lazy (first
        non-empty append()), and the EncryptionKey material resolves
        at the same moment the old writer did (first session), so the
        PT-048 loud missing-key refusal keeps its exact timing.
        """
        self.settings: dict[str, Any] = settings
        self.cfg: dict[str, Any] = {"transforms": transforms or {}}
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

        # Fail fast on malformed dedup specs - BEFORE any connection or I/O
        if isinstance(dedup_columns, dict) and "mode" in dedup_columns:
            self.parsed: dict[str, Any] = dedup_columns
        else:
            # parse_dedup_spec (lib.common.contract) is outside the strict
            # zone - narrow its inferred return at the seam
            parsed_any = cast("dict[str, Any]", parse_dedup_spec(dedup_columns))
            self.parsed = parsed_any
        self.dedup_active: bool = self.parsed["mode"] != "none"

        # Parsed sort spec from table_rules: [(column, 'asc'|'desc'), ...].
        # Structure already validated by the loader; column EXISTENCE is
        # checked here against the actual result set (this layer alone
        # sees it - same rule as dedup columns).
        self.sort_spec: list[tuple[str, str]] = list(sort_spec or [])
        self.sort_active: bool = bool(self.sort_spec)

        self._keep_scratch = bool(
            settings.get("writer", {}).get("keep_scratch_on_success", False)
        )

        self.scratch_root = Path(str(settings["paths"]["scratch_root"]))
        self.landing_root = str(settings["paths"]["landing_root"])
        self.tmp_dir = (
            self.scratch_root / f"tmp_{source}_{self.table}_{uuid.uuid4().hex[:8]}"
        )
        self.dest_dir = landing_dir(self.landing_root, load_date, source) / self.table

        self._con: duckdb.DuckDBPyConnection | None = None
        # PT-048: day-key label + material, resolved at first session
        # creation (append()); memory-only, session-local, never logged.
        self._key_name: str = stg_keys.key_name(source)
        self._key_material: str | None = None
        self._have_stage = False
        self._closed = False
        self._rows_read = 0
        self._rows_staged = 0  # cumulative counter for _stage_seq
        self._start_wall = time.time()
        # leave-nothing bookkeeping (owner ruling 2026-12-05): landing
        # folders existing before this writer started; any folder the
        # write CREATED must vanish again if the table never publishes
        self._existed_landing_dirs: set[Path] = self._snapshot_landing_tree()

        # heterogeneous stats bag: values are bool/int/float/str/None
        self.stats: dict[str, Any] = {
            "name": self.table,
            "dedup": self.dedup_active,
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
        if self.dedup_active:
            self.stats["dedup_mode"] = self.parsed["mode"]
        if self.sort_active:
            self.stats["sort_columns"] = [c for c, _d in self.sort_spec]

    # ------------------------------------------------------------- streaming
    def append(self, df: pl.DataFrame) -> None:
        """Stage one batch into _stage. Empty frames are ignored."""
        if self._closed:
            raise RuntimeError(
                f"ParquetWriter for {self.source}.{self.table} already closed"
            )
        if df.height == 0:
            return

        # tag arrival order: monotonic across all batches of this writer
        df = df.with_row_index("_stage_seq", offset=self._rows_staged)
        self._rows_staged += df.height

        try:
            if self._con is None:
                self.tmp_dir.mkdir(parents=True, exist_ok=True)
                self._con = _duckdb_session(self.settings, self.scratch_root)
                self._resolve_and_register_key()
            if not self._have_stage:
                self._con.execute("CREATE TABLE _stage AS SELECT * FROM df LIMIT 0")
                self._have_stage = True
            self._con.execute("INSERT INTO _stage SELECT * FROM df")
            self._rows_read += df.height
        except Exception:
            self._release(keep=False)  # no dangling DuckDB locks on failure
            raise

    def close(self) -> dict[str, Any]:
        """Cleanse, dedup, sort, stream into storage, verified publish. -> stats.

        Failure semantics (all pinned by tests):
        - verification failure: StgVerificationError, parts purged by
          storage, landing left clean (verified data or nothing);
        - zero rows: publishes nothing, plain stats;
        - any exception: leaves-no-new-folders (see class docstring).
        """
        if self._closed:
            return self.stats
        self._closed = True

        sw: StorageWriter | None = None
        try:
            if self._con is None:
                self._log.info(
                    "%s.%s: zero rows, nothing published", self.source, self.table
                )
                return _finish(self.stats, self._start_wall)

            clean_sql = _build_cleanse_sql(self._con, self.cfg, self.parsed)
            # the assembled relation retains _stage_seq (sort tiebreak);
            # the write-time projection below drops it
            self._con.execute(f"CREATE TABLE _clean AS {clean_sql}")
            self.stats["rows_read"] = self._rows_read
            row = self._con.execute("SELECT count(*) FROM _clean").fetchone()
            # count(*) always yields exactly one row; guard satisfies the
            # tuple | None signature of fetchone()
            self.stats["rows_written"] = row[0] if row is not None else 0

            clean_cols = _column_types(self._con, "_clean")
            visible = [(n, t) for n, t in clean_cols if n != "_stage_seq"]

            if self.dedup_active:
                self.stats["duplicates_removed"] = (
                    self._rows_read - self.stats["rows_written"]
                )
                # snapshot the RESOLVED partition set against the published
                # schema (visible only - never _stage_seq)
                self.stats["dedup_columns"] = _resolve_dedup_columns(
                    visible, self.parsed
                )

            # sort: validated against the real result set; applied to
            # the assembled relation streamed into storage below
            order_by = _order_by_clause(self.sort_spec, visible)

            # write-time projection: everything except _stage_seq
            select_list = ", ".join(_quote_ident(n) for n, _t in visible)
            from_sql = f"SELECT {select_list} FROM _clean"
            relation_sql = f"{from_sql} {order_by}".strip()

            # ---- stream the assembled relation into StorageWriter -------
            writer_cfg: dict[str, Any] = self.settings.get("writer", {})
            duck_cfg: dict[str, Any] = self.settings.get("duckdb", {})
            key = EncryptionKey(
                label=self._key_name,
                material=self._key_material or "",
            )
            with ExitStack() as stack:
                sw = stack.enter_context(
                    StorageWriter(
                        self.dest_dir,
                        name_prefix=self.table,
                        key=key,
                        compression=str(self.stats["compression"]),
                        compression_level=writer_cfg.get("compression_level"),
                        max_part_mb=int(writer_cfg.get("max_file_mb", 512)),
                        order_sql=order_by,
                        scratch_root=self.scratch_root,
                        memory_limit=duck_cfg.get("memory_limit"),
                        threads=duck_cfg.get("threads"),
                        run_id=None,  # stg's own logger already scopes the run
                    )
                )
                rel = self._con.sql(relation_sql)
                with warnings.catch_warnings():
                    # DuckDB 2.x deprecates fetch_record_batch in favour of
                    # to_arrow_reader; we stay on the compatible API
                    warnings.simplefilter("ignore", DeprecationWarning)
                    reader = rel.fetch_record_batch(_STREAM_BATCH_ROWS)
                    for record_batch in reader:
                        if record_batch.num_rows > 0:
                            sw.append_arrow(record_batch)
                sw_stats = sw.close()
                sw = None  # closed cleanly inside the stack
            del sw

            # ---- assemble the legacy stats shape from both halves ------
            if sw_stats["published"]:
                self.stats["published"] = True
                self.stats["verification_passed"] = True
                self.stats["output_dir"] = sw_stats["output_dir"]
                self.stats["parts"] = sw_stats["parts"]

                total_mb = (
                    sum(
                        p.stat().st_size
                        for p in self.dest_dir.glob(f"{self.table}-*.parquet")
                    )
                    / 1024**2
                )
                self._log.info(
                    "%s.%s published: %d rows read, %d rows written, "
                    "%d part(s)%s, %.1f MB, verified",
                    self.source,
                    self.table,
                    self._rows_read,
                    self.stats["rows_written"],
                    self.stats["parts"],
                    ", sorted" if self.sort_active else "",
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
            # stg session scratch: honour keep_scratch_on_success ONLY
            # on the success path (this finally runs after an early
            # return with published=True); failures always sweep.
            # The StorageWriter, if still open (exception mid-stream),
            # is torn down by its own context or by GC; its scratch is
            # swept by its __exit__/release. Nothing dangles.
            self._release(keep=self._keep_scratch and bool(self.stats.get("published")))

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
        mark closed, tear down session and scratch. Never swallows."""
        if not self._closed:
            self._closed = True
            self._leave_nothing()
            self._release(keep=False)
        return False

    # -------------------------------------------------------------- internals
    def _resolve_and_register_key(self) -> None:
        """PT-048: resolve + hold the day key for this write.

        Loud refusal (R-12) when the bin holds no key for this
        connection and load_date - never a silent plaintext write.
        The material is memory-only, registered into StorageWriter via
        its EncryptionKey below; never logged, never echoed.
        """
        self._key_material = stg_keys.get(self.source, self.load_date)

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

    def _release(self, keep: bool) -> None:
        """Close the DuckDB session; remove scratch unless told to keep it."""
        if self._con is not None:
            try:
                _release_gate_slot(self._con)
                self._con.close()
            except Exception:  # noqa: BLE001, S110 - best-effort teardown close; must not mask a primary error, nothing to log
                pass
            self._con = None
        if not keep and self.tmp_dir.exists():
            shutil.rmtree(self.tmp_dir, ignore_errors=True)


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
    dedup_columns: Any = None,
    sort_spec: list[tuple[str, str]] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """One-shot facade over ParquetWriter: stage, cleanse, publish. -> stats.

    Thin glue ONLY - all logic lives in ParquetWriter. `batches` is drained
    fully; pass a fresh generator per call (a retry is simply a new call).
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
        transforms=cast("dict[str, Any] | None", cfg.get("transforms")),
        dedup_columns=dedup_columns,
        sort_spec=sort_spec,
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
