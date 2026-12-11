# dpl/email/transport.py
"""SMTP transport with error classification and retry (stage 4d).

The last mile: turns a composed message into an actual SMTP
transaction, classifies failures as transient or non-transient,
retries transients per config (default 2, linear backoff
backoff_sec * attempt), writes the history row through
history_db.record_email_send(), and NEVER raises - every failure
lands in a SendResult.

Error classification map (ORDER MATTERS - see classify_error):
  1. SMTPAuthenticationError          -> auth_failed, no retry
  2. SMTPSenderRefused / SMTPRecipientsRefused / SMTPDataError /
     SMTPHeloError                    -> rejected, no retry (5xx)
  3. SMTPResponseException 4xx        -> transient, retried
  4. any other SMTPResponseException  -> rejected, no retry (5xx)
  5. SMTPConnectError / ConnectionResetError / TimeoutError
                                     -> transient, retried
  6. OSError (ECONNRESET/EPIPE/ETIMEDOUT and, conservatively,
     everything else)               -> transient, retried
  7. anything unrecognized            -> internal_error, no retry

  NOTE: ALL smtplib exceptions derive from OSError (CPython defines
  SMTPException(OSError)). The specific branches MUST precede the
  generic OSError branch or permanent 5xx refusals would be retried
  (the bug test_5xx_response_is_rejected caught in review).

auth_scheme honored at the wire: 'basic' -> credentials resolved
then smtp.login(); 'none' -> NO vault fetch, NO LOGIN command.
Credential doctrine (asymmetric rule, ratified 2026-11-11):
  - PASSWORD: vault ONLY, via password_ref. A literal 'password:'
    key in YAML is a load-time error (config validation) - the vault
    is the only password path there will ever be.
  - USERNAME: vault via username_ref when set, otherwise the literal
    'username:' key from config (public config by nature). Exactly
    one of the two must exist - config enforces it; the guard in
    _credentials is loud defense-in-depth.

mode: plain emits exactly ONE WARNING per send (pre-loop, ratified),
fixed wording - a retried send never stacks warning lines.

finished_at doctrine (ratified 2026-11-11): stamped now_utc_z() at
EVERY terminal resolution - sent, failed-after-retries, and
pre-transport faults (vault outage, incomplete compose). Together
with created_at it makes retry cost queryable: finished_at minus
created_at on a history row is the total time the send spent.

History row written on EVERY terminal outcome; a DB failure is
logged loud and swallowed - the send outcome stands (failure
isolation, FR-17).

Tests patch smtplib classes; this module stays stdlib-pure.
"""

from __future__ import annotations

import email.parser
import email.policy
import errno
import smtplib
import ssl
import time
import uuid
from email.message import EmailMessage
from pathlib import Path

from dpl.common.timefmt import now_utc_z
from dpl.email.composer import FAILED_SUBDIR, PARKED_SUBDIR, write_parked_eml
from dpl.email.config import ServerConfig
from dpl.email.result import (
    EC_AUTH_FAILED,
    EC_INTERNAL,
    EC_NONE,
    EC_REJECTED,
    EC_TRANSIENT,
    OUTCOME_DRAINED,
    OUTCOME_FAILED,
    OUTCOME_FAILED_PERMANENT,
    OUTCOME_PARKED,
    OUTCOME_SENT,
    SendResult,
)
from dpl.history.history_db import (
    count_drain_attempts,
    record_email_attempt,
    record_email_send,
    transition_email_send,
    update_email_send_status,
)
from dpl.logging import get_run_logger

log = get_run_logger("dpl.email.transport")

PLAIN_WARN = "sending over an unencrypted connection (mode: plain)"


# --------------------------------------------------------------------------
# error classification
# --------------------------------------------------------------------------


class TransportFailure(Exception):
    """Carries classification + detail up to the retry loop."""

    def __init__(self, error_class: str, summary: str, transient: bool) -> None:
        """Classified failure: error class, masked summary, retry flag."""
        super().__init__(summary)
        self.error_class = error_class
        self.summary = summary
        self.transient = transient


def classify_error(exc: Exception) -> TransportFailure:
    """Map any exception to (error_class, transient?). Tested directly.

    Branch order is load-bearing: smtplib exceptions ARE OSErrors, so
    every specific SMTP branch must fire before the generic OSError
    fallback."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return TransportFailure(
            EC_AUTH_FAILED, f"authentication refused: {exc}", transient=False
        )
    if isinstance(
        exc,
        (
            smtplib.SMTPSenderRefused,
            smtplib.SMTPRecipientsRefused,
            smtplib.SMTPDataError,
            smtplib.SMTPHeloError,
        ),
    ):
        return TransportFailure(EC_REJECTED, f"server rejected: {exc}", transient=False)
    if isinstance(exc, smtplib.SMTPResponseException) and 400 <= exc.smtp_code < 500:
        return TransportFailure(
            EC_TRANSIENT,
            f"temporary server condition ({exc.smtp_code})",
            transient=True,
        )
    if isinstance(exc, smtplib.SMTPResponseException):
        # reached only with a 5xx-class code (subclasses matched above):
        # a permanent refusal - retrying wastes attempts and annoys the
        # relay
        return TransportFailure(
            EC_REJECTED, f"server refused ({exc.smtp_code})", transient=False
        )
    if isinstance(exc, (smtplib.SMTPConnectError, ConnectionResetError, TimeoutError)):
        return TransportFailure(
            EC_TRANSIENT, f"network/connection error: {exc}", transient=True
        )
    if isinstance(exc, OSError):
        if exc.errno in (errno.ECONNRESET, errno.EPIPE, errno.ETIMEDOUT):
            return TransportFailure(
                EC_TRANSIENT,
                f"network error (errno {exc.errno}): {exc}",
                transient=True,
            )
        return TransportFailure(EC_TRANSIENT, f"os-level error: {exc}", transient=True)
    return TransportFailure(
        EC_INTERNAL, f"unexpected transport error: {exc}", transient=False
    )


# --------------------------------------------------------------------------
# credential resolution (vault for secrets, literal for public login)
# --------------------------------------------------------------------------


def _credentials(server: ServerConfig) -> tuple[str, str]:
    """Resolve credentials for auth_scheme 'basic'.

    PASSWORD: always via pass_mgr using server.password_ref - the
    ONLY path (a literal 'password:' key in YAML is a load-time
    error in config validation; that will never change).

    USERNAME: from the vault when username_ref is set; otherwise the
    literal 'username:' from config (public by nature, ratified
    2026-11-11). Config validation guarantees exactly one of the two
    exists; the guards below are loud defense-in-depth.

    auth_scheme 'none': no vault fetch at all, no LOGIN command -
    returns ("", "").

    A vault outage is NOT an auth failure (the relay is innocent) and
    NOT transient (retrying in 30s won't fix the vault): classified
    internal_error with a pointed summary."""
    if server.auth_scheme != "basic":
        return "", ""
    if server.password_ref is None:
        # config validation should make this unreachable; loud anyway
        raise TransportFailure(
            EC_INTERNAL,
            "auth_scheme 'basic' but password_ref missing from config",
            transient=False,
        )
    from dpl import secrets as pass_mgr  # local import: keeps cold-start light

    try:
        pw = pass_mgr.get_secret(server.password_ref)
    except Exception as exc:
        raise TransportFailure(
            EC_INTERNAL, f"password fetch from vault failed: {exc}", transient=False
        ) from exc

    user_ref = server.username_ref
    if user_ref is not None:
        try:
            user = pass_mgr.get_secret(user_ref)
        except Exception as exc:
            raise TransportFailure(
                EC_INTERNAL, f"username fetch from vault failed: {exc}", transient=False
            ) from exc
    else:
        user = server.username or ""
        if not user:
            # config validation should make this unreachable; loud anyway
            raise TransportFailure(
                EC_INTERNAL,
                "auth_scheme 'basic' but neither 'username_ref' nor a "
                "literal 'username' present in config",
                transient=False,
            )
    return user, pw


# --------------------------------------------------------------------------
# one attempt: connect, (login), send
# --------------------------------------------------------------------------


def _send_once(
    server: ServerConfig,
    user: str,
    pw: str,
    msg: EmailMessage,
    recipients: tuple[str, ...],
) -> None:
    """One full attempt. Raises on failure (classified upstream).
    The plain-mode WARNING lives in deliver_email (once per send),
    NOT here - retries must not stack warning lines."""
    smtp: smtplib.SMTP
    if server.mode == "ssl":
        smtp = smtplib.SMTP_SSL(
            host=server.host,
            port=server.port,
            timeout=server.timeout_sec,
            context=ssl.create_default_context(),
        )
    elif server.mode == "starttls":
        smtp = smtplib.SMTP(
            host=server.host, port=server.port, timeout=server.timeout_sec
        )
        smtp.starttls(context=ssl.create_default_context())
    else:  # plain - validated at load
        smtp = smtplib.SMTP(
            host=server.host, port=server.port, timeout=server.timeout_sec
        )
    try:
        if server.auth_scheme == "basic":
            smtp.login(user, pw)
        smtp.send_message(msg, from_addr=server.sender, to_addrs=list(recipients))
    finally:
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError) as exc:
            # a quit failure after a clean send is noise, but never silent
            log.debug("smtp.quit() ignored after send: %s", exc)


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------


def _record_attempt(
    send_id: str,
    stage: str,
    error_class: str,
    summary: str | None,
    db_path: Path | None,
) -> None:
    """One email_attempts row per SMTP attempt (B-008 audit trail).

    Isolation wall applies: a DB failure is logged and swallowed - it
    must never mask or alter the send outcome. Success rows carry
    error_class='none'/summary=None so the full timeline exists.
    """
    try:
        record_email_attempt(
            {
                "attempt_id": f"A-{uuid.uuid4().hex[:12]}",
                "send_id": send_id,
                "attempted_at": now_utc_z(),
                "stage": stage,
                "error_class": error_class,
                "error_summary": summary,
            },
            db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001 - isolation wall
        log.error(
            "attempt-row write failed (send_id=%s stage=%s): %s",
            send_id,
            stage,
            exc,
        )


def _park(composed: SendResult, server: ServerConfig, subdir: str) -> Path | None:
    """Park the composed message as .eml in parked/ or failed/.

    Stamps the temporary X-dpl-Envelope-To header first (full envelope
    incl. Bcc - drain strips it before any SMTP transaction), then uses
    the shared outbox mechanics. A park failure returns None and never
    masks the send outcome.
    """
    msg = composed.message
    if msg is None:
        return None
    if msg.get("X-dpl-Envelope-To") is None:
        msg["X-dpl-Envelope-To"] = ", ".join(composed.envelope_recipients)
    return write_parked_eml(msg, composed.send_id, server.outbox_dir, subdir)


def _persist_terminal(
    result: SendResult, db_path: Path | None, pending_row: bool
) -> SendResult:
    """Persist the terminal outcome honoring the B-008 lifecycle.

    pending_row=True: UPDATE the pre-transport pending row; if no row
    matched (or the update faulted), fall back to the legacy terminal
    INSERT so the outcome is never lost. pending_row=False: legacy
    single terminal INSERT (direct callers, existing tests).
    """
    if pending_row:
        try:
            moved = update_email_send_status(
                result.send_id,
                outcome=result.outcome,
                error_class=result.error_class,
                attempts_used=result.attempts_used,
                error_summary=result.error_summary,
                finished_at=result.finished_at or now_utc_z(),
                db_path=db_path,
            )
            if moved:
                return result
            log.debug(
                "no pending row for send_id=%s - legacy terminal INSERT",
                result.send_id,
            )
        except Exception as exc:  # noqa: BLE001 - isolation wall
            log.error(
                "pending-row update failed (send_id=%s): %s - "
                "falling back to terminal INSERT",
                result.send_id,
                exc,
            )
    return write_history(result, db_path)


def deliver_email(
    server: ServerConfig,
    composed: SendResult,
    db_path: Path | None = None,
    backoff_sec: float = 30.0,
    pending_row: bool = False,
) -> SendResult:
    """Finalize a composed SendResult into a terminal one. Never raises.

    B-008 additions (owner rulings, 2026-12-06):
      - one email_attempts row per SMTP attempt (success included)
      - transient-exhausted live send PARKS: .eml into <outbox>/parked/,
        history row outcome='parked' - drain retries later
      - permanent refusal (5xx/auth/unknown) goes DIRECTLY to
        <outbox>/failed/, outcome='failed' - never retried
      - pending_row=True: the caller pre-inserted a pending
        email_sends row; terminal resolution UPDATEs it (legacy
        INSERT is the fallback so history is never lost)

    Unchanged: plain-mode single WARNING, linear-backoff retry loop,
    finished_at at every terminal resolution, history row on every
    terminal outcome, never-raises boundary.
    """
    if composed.message is None or not composed.envelope_recipients:
        return _finalize(
            composed,
            EC_INTERNAL,
            "deliver_email received an incomplete compose "
            "result (message or recipients missing)",
            attempts=0,
            db_path=db_path,
            pending_row=pending_row,
        )

    try:
        user, pw = _credentials(server)
    except TransportFailure as tf:
        # config/credential fault: terminal, permanent. The artifact is
        # parked to failed/ for the operator (never retried).
        _park(composed, server, FAILED_SUBDIR)
        return _finalize(
            composed,
            tf.error_class,
            tf.summary,
            attempts=0,
            db_path=db_path,
            pending_row=pending_row,
        )

    if server.mode == "plain":
        log.warning("%s", PLAIN_WARN)  # exactly once per send

    max_attempts = server.retries + 1  # first try + retries
    attempts = 0
    last: TransportFailure | None = None
    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        try:
            assert composed.message is not None
            _send_once(server, user, pw, composed.message, composed.envelope_recipients)
            _record_attempt(composed.send_id, "send", EC_NONE, None, db_path)
            return _persist_terminal(
                SendResult(
                    send_id=composed.send_id,
                    caller=composed.caller,
                    created_at=composed.created_at,
                    mode=composed.mode,
                    outcome=OUTCOME_SENT,
                    error_class=EC_NONE,
                    attempts_used=attempts,
                    recipient_count=composed.recipient_count,
                    subject=composed.subject,
                    error_summary=None,
                    run_id=composed.run_id,
                    message=None,
                    envelope_recipients=composed.envelope_recipients,
                    finished_at=now_utc_z(),
                ),  # terminal: sent
                db_path,
                pending_row,
            )
        except Exception as exc:  # noqa: BLE001 - never-raises boundary
            last = classify_error(exc)
            _record_attempt(
                composed.send_id, "send", last.error_class, last.summary, db_path
            )
            log.warning(
                "send attempt %d/%d failed (caller=%s, send_id=%s, class=%s): %s",
                attempt,
                max_attempts,
                composed.caller,
                composed.send_id,
                last.error_class,
                last.summary,
            )
            if not last.transient or attempt == max_attempts:
                break
            time.sleep(backoff_sec * attempt)

    assert last is not None
    # B-008 terminal-failure split (owner ruling):
    #   transient-exhausted -> parked/ (retryable by drain), outcome
    #   'parked'; permanent -> failed/ immediately, outcome 'failed'.
    if last.transient:
        park_path = _park(composed, server, PARKED_SUBDIR)
        summary = last.summary
        if park_path is None:
            summary = f"{last.summary} [park write FAILED - message lost]"
        return _persist_terminal(
            SendResult(
                send_id=composed.send_id,
                caller=composed.caller,
                created_at=composed.created_at,
                mode=composed.mode,
                outcome=OUTCOME_PARKED,
                error_class=last.error_class,
                attempts_used=attempts,
                recipient_count=composed.recipient_count,
                subject=composed.subject,
                error_summary=summary,
                run_id=composed.run_id,
                message=None,
                envelope_recipients=composed.envelope_recipients,
                finished_at=now_utc_z(),
            ),  # terminal: parked (drain may revive it)
            db_path,
            pending_row,
        )
    _park(composed, server, FAILED_SUBDIR)
    return _persist_terminal(
        SendResult(
            send_id=composed.send_id,
            caller=composed.caller,
            created_at=composed.created_at,
            mode=composed.mode,
            outcome=OUTCOME_FAILED,
            error_class=last.error_class,
            attempts_used=attempts,
            recipient_count=composed.recipient_count,
            subject=composed.subject,
            error_summary=last.summary,
            run_id=composed.run_id,
            message=None,
            envelope_recipients=composed.envelope_recipients,
            finished_at=now_utc_z(),
        ),  # terminal: failed (permanent - artifact in failed/)
        db_path,
        pending_row,
    )


# --------------------------------------------------------------------------
# B-008 drain + sweep (opportunistic, on the next successful send)
# --------------------------------------------------------------------------


def _transition(
    send_id: str,
    to_outcome: str,
    error_class: str,
    summary: str | None,
    db_path: Path | None,
) -> None:
    """Isolated lifecycle transition parked -> drained/failed_permanent."""
    try:
        transition_email_send(
            send_id,
            from_outcome="parked",
            to_outcome=to_outcome,
            error_class=error_class,
            error_summary=summary,
            finished_at=now_utc_z(),
            db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001 - isolation wall
        log.error(
            "lifecycle transition failed (send_id=%s -> %s): %s",
            send_id,
            to_outcome,
            exc,
        )


def _move_to_failed(path: Path, server: ServerConfig) -> bool:
    """Move a park into failed/ (terminal, never retried). Best effort:
    on failure the .eml stays parked (a stuck park is visible; a lost
    one is not)."""
    try:
        dest_dir = server.outbox_dir / FAILED_SUBDIR
        dest_dir.mkdir(parents=True, exist_ok=True)
        path.rename(dest_dir / path.name)
        return True
    except OSError as exc:
        log.error("could not move %s to failed/ (%s) - left parked", path, exc)
        return False


def _load_parked(path: Path) -> tuple[EmailMessage | None, tuple[str, ...]]:
    """Parse a parked .eml back into (message, full envelope).

    Uses policy.default so the parsed object is a true EmailMessage
    (the _send_once parameter type). Strips X-dpl-Envelope-To (the
    envelope recovery header) BEFORE the message is ever handed to
    SMTP - Bcc stays envelope-only on the wire, exactly as at first
    send. Unparseable/corrupt parks return (None, ()) and are
    quarantined by the caller.
    """
    try:
        with path.open("rb") as fh:
            msg = email.parser.BytesParser(policy=email.policy.default).parse(fh)
        env = msg.get("X-dpl-Envelope-To")
        del msg["X-dpl-Envelope-To"]
        recipients = tuple(a.strip() for a in (env or "").split(",") if a.strip())
        if not recipients:
            raise ValueError("X-dpl-Envelope-To header missing/empty")
        return msg, recipients
    except (OSError, ValueError, TypeError) as exc:
        log.error("parked .eml unparseable (%s): %s", path, exc)
        return None, ()


def _notify_export_drained(send_id: str, db_path: Path | None) -> None:
    """B-010 drain hook: close the exports audit loop (never raises).

    A drained send MAY belong to a data export (DD-012 decoupled
    audit); the exports row citing this send_id gains drained_at.
    Non-export sends have no such row - mark_export_drained returns
    False and nothing else happens. Failures are logged and swallowed:
    the email DELIVERY is already terminal-success at this point, and
    a history hiccup must not unwind it.
    """
    from dpl.history.history_db import mark_export_drained

    try:
        if mark_export_drained(send_id, db_path=db_path):
            log.info("export audit row drained-at stamped (send_id=%s)", send_id)
    except Exception as exc:  # noqa: BLE001 - isolation wall after terminal success
        log.warning(
            "export drain-hook failed (send_id=%s): %s - the email was "
            "delivered; only the exports-row stamp was skipped",
            send_id,
            exc,
        )


def drain_outbox(
    server: ServerConfig,
    db_path: Path | None = None,
) -> dict[str, int]:
    """Re-send every parked .eml whose retry budget remains. Never raises.

    Drain rules (B-008 owner rulings):
      - history counts the drain attempts (count_drain_attempts);
        a park whose count has reached server.park_retry_limit moves
        to failed/ with outcome failed_permanent - no external state
      - count unreadable (-1): the park is SKIPPED this cycle - never
        guess the budget
      - success: history transition parked->drained, .eml deleted
      - transient failure: attempt row is written, park stays for the
        next drain
      - permanent failure at drain time: moved to failed/, transition
        parked->failed_permanent immediately
      - one park's failure never stops the others
      - credential/config faults are CYCLE-level (G1-HEALTH-001):
        credentials resolve once per drain; if resolution fails the
        cycle aborts loudly and ALL parks stay in place for the next
        drain - never retired one park at a time
      - B-010: on a DRAINED send the export-audit hook fires - the
        exports row citing this send_id (if any) gains drained_at;
        non-export emails simply have no exports row (hook is a no-op)
    """
    summary = {"attempted": 0, "drained": 0, "left": 0, "expired": 0, "skipped": 0}
    parked_dir = server.outbox_dir / PARKED_SUBDIR
    if not parked_dir.is_dir():
        return summary
    try:
        parks = sorted(parked_dir.glob("*.eml"))
    except OSError as exc:
        log.error("cannot list parked dir %s: %s", parked_dir, exc)
        return summary

    # Credentials resolve ONCE per drain cycle (G1-HEALTH-001): a vault/
    # config outage during an opportunistic drain must not retire the
    # whole parked queue one park at a time — that contradicted this
    # function's own skip-don't-destroy doctrine. On resolution
    # failure the cycle aborts LOUDLY, every park stays in place, and
    # the next drain retries as usual. Resolved here, INSIDE the
    # never-raises boundary, so the caller's own flow is unaffected.
    try:
        drain_user, drain_pw = _credentials(server)
    except Exception as exc:  # noqa: BLE001 - never-raises boundary
        log.error(
            "drain aborted: credentials unavailable (%s) - all %d parked "
            "email(s) left in place; retry after the credential source "
            "recovers",
            exc,
            len(parks),
        )
        summary["skipped"] += len(parks)
        return summary

    for path in parks:
        send_id = path.stem
        prior = count_drain_attempts(send_id, db_path=db_path)
        if prior < 0:
            summary["skipped"] += 1
            continue
        if prior >= server.park_retry_limit:
            _record_attempt(
                send_id,
                "drain",
                EC_TRANSIENT,
                f"retry limit {server.park_retry_limit} reached - moved to failed/",
                db_path,
            )
            if _move_to_failed(path, server):
                _transition(
                    send_id,
                    OUTCOME_FAILED_PERMANENT,
                    EC_TRANSIENT,
                    f"park retry limit ({server.park_retry_limit}) reached",
                    db_path,
                )
                summary["expired"] += 1
            else:
                summary["skipped"] += 1
            continue

        msg, recipients = _load_parked(path)
        if msg is None:
            _record_attempt(
                send_id, "drain", EC_INTERNAL, "unparseable park - quarantined", db_path
            )
            if _move_to_failed(path, server):
                _transition(
                    send_id,
                    OUTCOME_FAILED_PERMANENT,
                    EC_INTERNAL,
                    "parked .eml unparseable - quarantined to failed/",
                    db_path,
                )
                summary["expired"] += 1
            continue

        summary["attempted"] += 1
        try:
            _send_once(server, drain_user, drain_pw, msg, recipients)
        except Exception as exc:  # noqa: BLE001 - never-raises boundary
            tf = classify_error(exc)
            _record_attempt(send_id, "drain", tf.error_class, tf.summary, db_path)
            log.warning(
                "drain attempt failed (send_id=%s, class=%s): %s",
                send_id,
                tf.error_class,
                tf.summary,
            )
            if tf.transient:
                summary["left"] += 1  # park stays for the next drain
                continue
            if _move_to_failed(path, server):
                _transition(
                    send_id,
                    OUTCOME_FAILED_PERMANENT,
                    tf.error_class,
                    tf.summary,
                    db_path,
                )
                summary["expired"] += 1
            continue
        _record_attempt(send_id, "drain", EC_NONE, None, db_path)
        _transition(send_id, OUTCOME_DRAINED, EC_NONE, None, db_path)
        _notify_export_drained(send_id, db_path)
        try:
            path.unlink()
            log.info("drained: %s", path)
        except OSError as exc:
            # Delivered but the artifact could not be removed: loud,
            # and the row is already 'drained' so a later drain will
            # quarantine it as unparseable-or-orphaned. Known residual
            # (duplicate-delivery risk ~0: rename/unlink failing after
            # a successful socket send is a disk-level anomaly).
            log.error(
                "drained send_id=%s but could not unlink %s: %s", send_id, path, exc
            )
        summary["drained"] += 1
    return summary


def sweep_outbox(
    server: ServerConfig,
    db_path: Path | None = None,
) -> dict[str, int]:
    """Drain-first/sweep-last outbox maintenance (B-008, DD-012).

    1. drain parked/ (drain_outbox - every rule above applies)
    2. if ANY park remains, the sweep is BLOCKED this cycle (IP:
       pending-audit blocks sweep) - parked mail is audit material;
       the parent dir's dry-run drops wait for the next clean cycle
    3. else remove dry-run .eml in the PARENT outbox dir older than
       server.outbox_retention_days (mtime-gated; failed/ is a
       permanent record and is never swept)

    Never raises; returns the drain summary plus 'swept' count.
    """
    result = drain_outbox(server, db_path)
    swept = 0
    blocked = result["left"] + result["skipped"] > 0
    if blocked:
        log.info(
            "outbox sweep blocked: %d park(s) still pending - "
            "dry-run drops are retained until the next clean cycle",
            result["left"] + result["skipped"],
        )
        return {**result, "swept": 0}
    cutoff = time.time() - server.outbox_retention_days * 86400
    try:
        for path in server.outbox_dir.glob("*.eml"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    swept += 1
            except OSError as exc:
                log.warning("sweep could not remove %s: %s", path, exc)
    except OSError as exc:
        log.error("sweep cannot list %s: %s", server.outbox_dir, exc)
    return {**result, "swept": swept}


# --------------------------------------------------------------------------
# history write (failure-isolated) + pre-transport finalize
# --------------------------------------------------------------------------


def write_history(result: SendResult, db_path: Path | None) -> SendResult:
    """Record the terminal outcome; never let DB issues corrupt it."""
    try:
        record_email_send(result.to_history_row(), db_path=db_path)
    except Exception as exc:  # noqa: BLE001 - isolation wall, by design
        log.error(
            "HISTORY WRITE FAILED for send_id=%s outcome=%s: %s "
            "(send outcome stands; history is incomplete)",
            result.send_id,
            result.outcome,
            exc,
        )
    return result


def _finalize(
    composed: SendResult,
    error_class: str,
    summary: str,
    attempts: int,
    db_path: Path | None,
    pending_row: bool = False,
) -> SendResult:
    """Terminal failed result for a pre-transport fault; finished_at
    stamped here too (every terminal outcome is a history outcome)."""
    return _persist_terminal(
        SendResult(
            send_id=composed.send_id,
            caller=composed.caller,
            created_at=composed.created_at,
            mode=composed.mode,
            outcome=OUTCOME_FAILED,
            error_class=error_class,
            attempts_used=attempts,
            recipient_count=composed.recipient_count,
            subject=composed.subject,
            error_summary=summary,
            run_id=composed.run_id,
            message=None,
            envelope_recipients=composed.envelope_recipients,
            finished_at=now_utc_z(),
        ),  # terminal: pre-transport
        db_path,
        pending_row,
    )


__all__ = [
    "deliver_email",
    "classify_error",
    "TransportFailure",
    "PLAIN_WARN",
    "write_history",
    "drain_outbox",
    "sweep_outbox",
]
