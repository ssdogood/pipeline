# dpl/connectors/session_pool.py (moved from stg/lib/session_pool.py, T-002 B-006b)
"""Long-lived per-folder sessions, error classification, configurable retry.

Phase 2 of the parallel-extraction design (design v3, LOCKED). Absorbs and
upgrades the retry loop that lived in extractors:

  BEFORE (oracle_to_stg.extract_table):   one fresh connection per ATTEMPT,
      1 hardcoded retry, 0.5s fixed backoff, hardcoded retryable substrings.
  AFTER (this module, wired in Phase 4):  one long-lived connection per
      FOLDER (lazy open, reused across tables), retries/backoff configurable
      per connection (validated by extraction_config), and a session
      health gate: only SESSION-CLASS failures reset + retry the table;
      data-class failures mark the table failed and move on - today's
      semantics, unchanged.

Error classification - REVIEW TABLE (the table the operator signs off on):

    SESSION-CLASS (transport broke -> reset connection, retry same table):
        ORA-03113  end-of-file on communication channel
        ORA-03114  not connected to ORACLE
        ORA-03135  connection lost contact            (added vs v0.2)
        ORA-12170  TNS: connect timeout occurred
        ORA-12541  TNS: no listener
        ORA-12571  TNS: packet writer failed          (added vs v0.2)
        DPI-1080   oracledb: network connection was lost
        type match: ConnectionError family (reset/refused/aborted),
                    TimeoutError, EOFError
        substring : Network, Timeout, Timed out, Broken pipe,
                    End-of-file, ConnectionReset, ConnectionRefused,
                    LDAPSocketReceiveError, LDAPSocketSendError,
                    LDAPSocketOpenError

    DATA-CLASS (table is the problem -> NO retry, table fails, siblings
    continue): everything else - SQL/syntax errors, missing table/view,
    permission errors, cast errors, schema drift - and ALL UNKNOWN ERRORS.
    Deliberate: an unpredicted error at 2 a.m. must not become a silent
    retry storm; it fails one table loudly, exactly as today.

Everything here is offline-testable: factories inject connectors, sleepers
inject the clock. No module-level driver imports.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Any, Self

from dpl.logging import get_run_logger

__func_msg__ = {
    "name": "session pool",
    "invocation": "",
    "category": "extraction",
    "purpose": (
        "Long-lived per-folder sessions with error classification:\n"
        "   1. one connection per folder, lazily opened, reused across tables,\n"
        "   2. retries and backoff configurable per connection,\n"
        "   3. retryable errors classified, not hardcoded substrings"
    ),
}

log = get_run_logger("dpl.session_pool")

# --- classification -----------------------------------------------------------
# Substring list absorbs extractors' RETRYABLE_ERRORS verbatim (backward-
# compatible superset) plus the reviewed additions. String matching is
# required: oracledb raises DatabaseError for transport drops too - the
# ORA-/DPI- code in the message is the only discriminator.
SESSION_CLASS_SUBSTRINGS = (
    # Oracle transport / TNS
    "ORA-03113",  # end-of-file on communication channel
    "ORA-03114",  # not connected to ORACLE
    "ORA-03135",  # connection lost contact
    "ORA-12170",  # TNS: connect timeout
    "ORA-12541",  # TNS: no listener
    "ORA-12571",  # TNS: packet writer failed
    "DPI-1080",  # network connection was lost (thin-mode drop)
    "DPY-4011",  # database or network closed the connection
    "DPY-4033",  # database closed the connection because the connection's idle time
    # generic transport (matches yesterday's RETRYABLE_ERRORS set)
    "ConnectionReset",
    "ConnectionRefused",
    "Network",
    "Timeout",
    "Timed out",
    "Broken pipe",
    "End-of-file",
    # ldap3 socket layer
    "LDAPSocketReceiveError",
    "LDAPSocketSendError",
    "LDAPSocketOpenError",
)

# Exceptions whose TYPE alone means transport. ConnectionError covers
# ConnectionResetError/ConnectionRefusedError/ConnectionAbortedError.
# Deliberately NOT OSError (disk-full is a data-class problem).
SESSION_CLASS_TYPES = (
    ConnectionError,
    TimeoutError,
    EOFError,
)


def classify_error(exc: BaseException) -> str:
    """'session' (transport broke: reset+retry may help) or 'data'.

    Default, transport-only classifier (B-006b): session_pool must not
    import stg vocabulary. Callers with domain-specific retryable errors
    inject an extended classifier through the ``classify`` parameter;
    this function is the composition base for such extensions.
    """
    if isinstance(exc, SESSION_CLASS_TYPES):
        return "session"
    msg = str(exc).replace("\n", " ")
    for needle in SESSION_CLASS_SUBSTRINGS:
        if needle in msg:
            return "session"
    return "data"


# --- FolderSession -------------------------------------------------------------


class FolderSession:
    """One long-lived connection shared by a folder's tables.

    The connector's own context manager owns open/close discipline (the
    architectural boundary: session_pool never imports drivers) - we hold
    it OPEN between tables, which is the entire point. Lazy: no connection
    until the first open(), so folders queued behind the parallelism cap
    hold nothing. reset() closes best-effort and drops the reference; the
    next open() reconnects. close() = reset(); as a context manager the
    session ALWAYS releases its connection on exit, even if the table
    loop exploded mid-run.

    connect_factory: zero-arg callable returning the connector's context
    manager (e.g. partial(oracle_connect.connect, cfg, "ora_db")). Wire the
    keepalive through the factory (see oracle_connect.connect expire_time).

    T-004 session survival (DD-001/DD-002): the session tracks when its
    connection last completed work (_last_used, monotonic clock -
    injectable for tests). ensure_fresh() runs before every new table
    EXCEPT the lane's first (a never-used session has no idle gap - and
    a lane stuck at the parallelism cap holds nothing by laziness).
    Verdicts, in order:
      1. IDLE-GAP (primary): gap > idle_recycle_minutes -> swap now.
         0 (unbounded sentinel, the default here) disables this arm.
      2. PROBE (safety net): probe_fn(conn) is the CONNECTOR-SUPPLIED
         ONE-ARG callable - the session hands it its LIVE connection at
         call time, so a connector closure can never bind stale across
         swaps (the SQL literal and its bounded call_timeout live in the
         connector - DD-008; session_pool never sees SQL). Returns ->
         alive. Raises -> swap now. None (default) disables this arm: a
         connection family without a probe concept, or the knob turned
         off (corporate-policy escape hatch), skips it.
    A swap = reset() (bounded best-effort close; a corpse is never
    waited on) + open() (fresh connect) - DD-004: single slot, the
    pool never holds two usable handles. Every verdict logs (DD-005).
    """

    def __init__(
        self,
        connect_factory: Callable[[], AbstractContextManager[Any]],
        label: str = "-",
        *,
        clock: Callable[[], float] = time.monotonic,
        idle_recycle_minutes: int = 0,
        probe_fn: Callable[[Any], None] | None = None,
    ) -> None:
        self._factory = connect_factory
        # Public like conn/opens/recycles: run_with_retry (a module
        # function, not the class) logs the lane label under strict
        # pyright - protected access across the module boundary is a
        # reportPrivateUsage error, and this attribute is pure identity.
        self.label = label
        self._clock = clock
        self._idle_recycle_seconds: float | None = (
            float(idle_recycle_minutes) * 60.0 if idle_recycle_minutes else None
        )
        self._probe_fn = probe_fn
        self._cm: AbstractContextManager[Any] | None = None
        self.conn: Any = None
        self.opens = 0
        # None = never used: exempt from idle-gap checks (first use has
        # no gap by definition).
        self._last_used: float | None = None
        self.recycles = 0  # DD-005 observability: countable from logs/tests

    # ------------------------------------------------------------- lifecycle
    def open(self) -> Any:
        """Return the live connection, opening it if this is first use."""
        if self.conn is not None:
            return self.conn
        log.info("[%s] opening session (open #%d)", self.label, self.opens + 1)
        self._cm = self._factory()
        self.conn = self._cm.__enter__()
        self.opens += 1
        return self.conn

    def mark_used(self) -> None:
        """Stamp the monotonic clock after a table's attempt completes.

        Called by the lane worker whether the attempt succeeded or
        failed: a failed attempt still proves the clock should restart
        (the retry loop resets+reopens the session itself).
        """
        self._last_used = self._clock()

    # ------------------------------------------------------ T-004 freshness
    def ensure_fresh(self) -> Any:
        """Pre-fetch freshness gate (DD-001/DD-002). Return a live conn.

        Cheap when everything is healthy: one clock read when the
        idle arm is armed, one probe round trip when enabled. Any
        'stale'/'dead' verdict performs reset()+reopen NOW - the swap
        that converts a mid-fetch session kill (Dec-10's DPY-4011/
        4033 pattern, ~10-15 min/run of retry+re-extract waste) into a
        zero-cost pre-fetch event. Never raises on a verdict; only an
        OPEN failure propagates (run_with_retry's connect-retry owns
        that path exactly as today).
        """
        # First use: no idle gap exists; lazy open proceeds untouched.
        if self.conn is None:
            return self.open()

        # Arm 1 - DD-001 primary: measured idle gap beyond threshold.
        # A session that SAT through a partner lane's 15-29-min giant
        # fetch is the observed kill pattern; swap it before it can
        # inherit the next table. 0/unset = arm disabled (sentinel).
        if (
            self._idle_recycle_seconds is not None
            and self._last_used is not None
            and (idle := self._clock() - self._last_used) > self._idle_recycle_seconds
        ):
            log.info(
                "[%s] idle %.1f min > %.0f min - recycling session "
                "(open #%d becomes #%d after reopen)",
                self.label,
                idle / 60.0,
                self._idle_recycle_seconds / 60.0,
                self.opens,
                self.opens + 1,
            )
            self._swap()
            return self.conn

        # Arm 2 - DD-002 safety net: connector-supplied probe, knob-
        # gated. ONE-ARG: the session passes its LIVE handle, so the
        # probe always resolves the current connection - a connector
        # cannot bind a stale one across swaps (Review B-002 F1).
        # Alive -> return; any raise (probe maps its own timeouts to
        # exceptions - DD-008) -> swap. Disabled arm (probe_fn None)
        # is invisible here: zero SQL, zero round trips.
        if self._probe_fn is not None:
            try:
                self._probe_fn(self.conn)
            except Exception as exc:  # noqa: BLE001 - a probe verdict IS the signal; the swap is the story
                log.info(
                    # T-009 B-003 (J-075, owner ruling 2026-12-14):
                    # the verdict NAMES the exception type - an anonymous
                    # "'NoneType' object has..." fragment told the office
                    # nothing about what fired.
                    "[%s] liveness probe failed - replacing session "
                    "(open #%d becomes #%d after reopen): %s: %s",
                    self.label,
                    self.opens,
                    self.opens + 1,
                    type(exc).__name__,
                    str(exc)[:200],
                )
                self._swap()
        return self.conn

    def _swap(self) -> None:
        """Best-effort close, then reopen into the same slot (DD-004).

        reset() never waits on a corpse (a hanging close on a killed
        transport must not stall the lane - NFR-1); the stale handle
        is dereferenced by the single-slot reopen. The pool NEVER
        holds two usable handles; an abandoned socket is unreferenced
        OS state, not a dispatchable session.
        """
        self.reset()
        self.open()
        self.recycles += 1

    def reset(self) -> None:
        """Best-effort close, then forget. Next open() reconnects.

        Best-effort on purpose: by the time we reset, the transport is
        usually already dead - a secondary error while closing a corpse
        must never mask why we are here.
        """
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - teardown of a possibly-dead transport; the triggering failure is the story, not this
                log.debug(
                    "[%s] close during reset raised (ignored): %s", self.label, exc
                )
        self._cm = None
        self.conn = None

    def close(self) -> None:
        self.reset()

    # ------------------------------------------------------ context manager
    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        self.close()
        return False


# --- retry loop -----------------------------------------------------------------


def run_with_retry(
    session: FolderSession,
    attempt_fn: Callable[[Any], Any],
    retries: int = 2,
    backoff_seconds: int = 5,
    classify: Callable[[BaseException], str] = classify_error,
    sleeper: Callable[[float], None] = time.sleep,
    pre_attempt: Callable[[FolderSession], Any] | None = None,
) -> tuple[Any, int]:
    """Run attempt_fn(conn); on session-class failure reset + retry.

    attempt_fn MUST be fresh per call (new writer, new generator) - the
    write_parquet contract: "a retry is simply a new call".

    pre_attempt (T-004): optional gate invoked before EACH attempt; it
    returns the connection to use (default None -> session.open(),
    today's exact behavior). The freshness gate passes ensure_fresh
    here on attempt 1; subsequent attempts after a reset+backoff keep
    session.open() (a freshly-reset session needs no gate, and the
    gate's own swap must not eat retry attempts).

    Returns (result, attempts). RAISES the last exception when:
      - the error is data-class (no retry, attempts == 1), or
      - session-class but retries exhausted (attempts == retries + 1).
    The caller records the failure in the manifest, exactly as today.

    A failure of session.open() itself (server momentarily down) is
    naturally session-class (ConnectionRefusedError family) and retried
    by the same loop - connect attempts count as attempts.
    """
    attempts = 0
    while True:
        attempts += 1
        try:
            conn = (
                pre_attempt(session)
                if attempts == 1 and pre_attempt
                else session.open()
            )
            return attempt_fn(conn), attempts
        except Exception as exc:
            if classify(exc) != "session":
                raise
            if attempts > retries:
                log.error(
                    "[%s] session-class failure persisted after %d attempt(s): %s",
                    session.label,
                    attempts,
                    exc,
                )
                raise
            log.warning(
                "[%s] session-class failure (attempt %d/%d), "
                "resetting session and retrying in %ss: %s",
                session.label,
                attempts,
                retries + 1,
                backoff_seconds,
                str(exc)[:300],
            )
            session.reset()
            if backoff_seconds:
                sleeper(backoff_seconds)


# --- folder table-worker ---------------------------------------------------------


def run_folder_tables(
    folder_label: str,
    # Callable[..., Any]: the true contract is documented above (one
    # arg, the connection); the looser annotation avoids the checker's
    # lambda/closure inference limitation. Tests enforce the real shape.
    tasks: list[tuple[str, Callable[..., Any]]],
    connect_factory: Callable[[], AbstractContextManager[Any]],
    table_concurrency: int = 1,
    retries: int = 2,
    backoff_seconds: int = 5,
    classify: Callable[[BaseException], str] = classify_error,
    sleeper: Callable[[float], None] = time.sleep,
    # T-004 session survival (DD-001/DD-002): pre-fetch freshness gate.
    # Defaults are zero-effect (arm disabled) so AD/introspection call
    # sites keep today's exact behavior without touching them.
    idle_recycle_minutes: int = 0,
    probe_factory: Callable[[], Callable[[Any], None]] | None = None,
    clock: Callable[[], float] = time.monotonic,
    # T-010 B-001 (J-082): the marker moment moves INTO the lane. The
    # callback fires inside the worker the instant a task's publish
    # verifies, so per-table signals (the .ready markers) are observable
    # DURING the run, never batched at connection-end (T-006 BR R-001).
    # Default None = zero effect for every existing caller.
    on_table_done: Callable[[str, Any], None] | None = None,
) -> list[dict[str, Any]]:
    """Serve one folder's table queue with 1-2 long-lived sessions.

    The 'checkout lanes' of the parallel-extraction design: each lane
    owns its own FolderSession (own health gate, own retries); tables
    are pulled from ONE shared queue, so a slow table never blocks the
    next - a free lane simply takes it. At table_concurrency=1 this is
    a plain single-session serial loop. Ceiling is 2 (enforced upstream
    by extraction_config validation - not re-checked here).

    tasks: [(table_name, task_fn)] in CONFIG ORDER; task_fn(conn) must
    be fresh-per-call (new writer, new generator - the write_parquet
    retry contract) and returns a result dict or raises.

    on_table_done(name, result): T-010 B-001 (J-082) - invoked INSIDE the
    worker lane the moment a task's publish verifies (ok outcomes only;
    failures never call it - truthful absence). This is where the extractors
    emit their .ready markers, so markers are observable per-table DURING
    the run. A raising callback is logged, collected, and re-raised after
    the join (outcomes stay truthful).

    Returns one outcome dict per task, IN INPUT ORDER regardless of
    completion order (manifest order is equivalence-sacred):
        {"name", "status": "ok"|"failed",
         "result",        # task_fn's return value (None on failure)
         "error",         # str(exc)[:500] on failure, else None
         "attempts"}      # attempts made incl. the failing one

    attempts on the failure path counts task_fn invocations; if the
    very connect failed on every attempt, it floors at 1 (an attempt
    was still made - the connect).
    """
    if not tasks:
        return []

    n_workers = max(1, min(table_concurrency, len(tasks)))

    # shared queue: an index pointer under a lock - cheapest possible
    # dispatch, and order of PICKUP never matters because outcomes are
    # written back by original index.
    pos = {"next": 0}
    qlock = threading.Lock()

    def next_index() -> int | None:
        with qlock:
            i = pos["next"]
            pos["next"] += 1
            return i if i < len(tasks) else None

    outcomes: list[dict[str, Any] | None] = [None] * len(tasks)
    # T-010 B-001: callback EXCEPTIONS are collected, never swallowed -
    # the outcomes stay truthful (the table DID publish) and the first
    # exception is re-raised on the caller's thread after the join, which
    # preserves the pre-fix propagation semantics of an emit failure.
    # BaseException (KeyboardInterrupt/SystemExit) intentionally propagates
    # uncaught - it is not a task failure to collect (T-010-IMPL-001).
    callback_errors: list[Exception] = []

    def worker(worker_id: int) -> None:
        session = FolderSession(
            connect_factory,
            label=f"{folder_label}/lane{worker_id}",
            clock=clock,
            idle_recycle_minutes=idle_recycle_minutes,
            probe_fn=probe_factory() if probe_factory is not None else None,
        )
        try:
            while True:
                idx = next_index()
                if idx is None:
                    return
                name, task_fn = tasks[idx]
                calls = {"n": 0}

                def counted(
                    conn: Any,
                    _fn: Callable[..., Any] = task_fn,
                    _calls: dict[str, int] = calls,
                ) -> Any:
                    _calls["n"] += 1
                    return _fn(conn)

                try:
                    # T-004: freshness gate BEFORE the first attempt;
                    # a stale/dead session is swapped here, so the task
                    # starts on a live connection at attempts=1. An
                    # open() failure inside the gate is a ConnectionError
                    # - session-class, run_with_retry's connect-retry
                    # owns it exactly as today.
                    result, attempts = run_with_retry(
                        session,
                        counted,
                        retries=retries,
                        backoff_seconds=backoff_seconds,
                        classify=classify,
                        sleeper=sleeper,
                        pre_attempt=FolderSession.ensure_fresh,
                    )
                    session.mark_used()
                    if on_table_done is not None:
                        # THE marker moment (T-010 B-001): invoked here,
                        # in-lane, the instant the task's publish verifies.
                        try:
                            on_table_done(name, result)
                        except Exception as exc:  # noqa: BLE001 - collected, re-raised after join
                            log.error(
                                "[%s] on_table_done raised for table '%s': %s",
                                folder_label,
                                name,
                                exc,
                            )
                            callback_errors.append(exc)
                    outcomes[idx] = {
                        "name": name,
                        "status": "ok",
                        "result": result,
                        "error": None,
                        "attempts": attempts,
                    }
                except Exception as exc:  # noqa: BLE001 - lane isolation: record the failure, keep serving the queue
                    session.mark_used()
                    log.warning(
                        "[%s] table '%s' failed after %d attempt(s) - continuing queue",
                        folder_label,
                        name,
                        max(calls["n"], 1),
                    )
                    outcomes[idx] = {
                        "name": name,
                        "status": "failed",
                        "result": None,
                        "error": str(exc)[:500],
                        "attempts": max(calls["n"], 1),
                    }
        finally:
            session.close()  # guaranteed lane shutdown

    threads = [
        threading.Thread(target=worker, args=(w,), name=f"dpl-{folder_label}-lane{w}")
        for w in range(n_workers)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # T-010 B-001: a raising callback fails the run loudly, after the join
    # (outcomes were already recorded truthfully inside the lanes).
    if callback_errors:
        raise callback_errors[0]

    # all slots filled unless tasks was mutated concurrently - it is not
    return [o for o in outcomes]  # type: ignore[return-value]
