# dpl/email/result.py
"""Structured, never-raises send result.

THE currency of the email service: every public operation returns a
SendResult instead of raising (failure-isolation rule: an email
problem can never perturb the caller's run status). The composer and
transport fill these; callers read them and act (or ignore).

Field set intentionally mirrors the history_db.email_sends schema
(one module owns the concern - history_db - but the shapes must stay
in lockstep, enforced by tests comparing against
EMAIL_SEND_ROW_KEYS). `message` and `envelope_recipients` are
transport-stage extras: never persisted, never part of the row.

Timestamp doctrine (FR-20 + finished_at ratification, 2026-11-11):
  - created_at: composition time (= first-attempt start)
  - finished_at: terminal-resolution time (sent / failed / dry_run);
    None while the send is only composed. finished_at - created_at on
    a history row is the total retry cost; attempts_used says how
    many tries that cost bought.

Outcome/error taxonomy: small and explicit so history queries are
machine-filterable (the promoted error_class rationale). Compose
classes since 4c; transport classes since 4d; facade classes
(bad_caller, bad_config) since the acceptance slice - a typo'd
caller name and a config fault are the two most likely integration
mistakes, and each deserves its own filterable class.
"""

from __future__ import annotations

from dataclasses import dataclass
from email.message import EmailMessage

from dpl.history.history_db import EMAIL_SEND_ROW_KEYS

# outcomes -------------------------------------------------------------
OUTCOME_COMPOSED = "composed"  # ready; transport stage will finalize
OUTCOME_SENT = "sent"  # terminal: delivered to the server
OUTCOME_DRY_RUN = "dry_run"  # terminal: composed, logged, .eml
OUTCOME_FAILED = "failed"  # terminal: did not (and will not) send
OUTCOME_SKIPPED = "skipped_disabled"  # terminal: caller toggle is off
# B-008 park/drain lifecycle outcomes (email_sends rows carry these
# too; TERMINAL_EMAIL_OUTCOMES in history_db is the authoritative list):
OUTCOME_PENDING = "pending"  # row exists, transport not yet attempted
OUTCOME_PARKED = "parked"  # live send failed transiently; .eml in parked/
OUTCOME_DRAINED = "drained"  # a parked send was re-delivered by drain
OUTCOME_FAILED_PERMANENT = (
    "failed_permanent"  # retry limit hit: .eml moved to failed/, terminal
)

# error classes ---------------------------------------------------------
EC_NONE = "none"
EC_BAD_TEMPLATE = "bad_template_data"
EC_BAD_SUBJECT = "bad_subject"
EC_BAD_ATTACHMENT = "bad_attachment"
EC_OUTBOX = "outbox_write_failed"
EC_INTERNAL = "internal_error"
EC_DISABLED = "disabled"
# transport classes (stage 4d):
EC_AUTH_FAILED = "auth_failed"  # credentials refused; never retried
EC_REJECTED = "rejected"  # permanent 5xx; never retried
EC_TRANSIENT = "transient_error"  # network/4xx; retried per config
# facade classes (acceptance slice):
EC_BAD_CALLER = "bad_caller"  # caller name not in config
EC_BAD_CONFIG = "bad_config"  # config fault surfaced at call time


@dataclass(frozen=True)
class SendResult:
    """One send attempt's full story. Immutable once created."""

    send_id: str
    caller: str
    created_at: str  # ISO-8601 UTC with Z (FR-20)
    mode: str  # "live" | "dry_run"
    outcome: str  # OUTCOME_* constant
    error_class: str  # EC_* constant
    attempts_used: int
    recipient_count: int
    subject: str  # "" when composition failed early
    error_summary: str | None
    run_id: str  # pipeline run context, "-" if none
    message: EmailMessage | None  # present when outcome=COMPOSED
    envelope_recipients: tuple[str, ...]  # To+CC+BCC; BCC never in headers
    finished_at: str | None = None  # terminal time; None until resolved

    def ok(self) -> bool:
        """True when nothing needs attention (sent or dry-run or
        composed-ready). Disabled is NOT ok() - the caller asked for
        a send and did not get one, even though it is by design."""
        return self.outcome in (OUTCOME_SENT, OUTCOME_DRY_RUN, OUTCOME_COMPOSED)

    def to_history_row(self) -> dict[str, object]:
        """The exact row record_email_send() accepts - nothing more,
        nothing less (transport extras excluded by construction)."""
        return {
            "send_id": self.send_id,
            "caller": self.caller,
            "created_at": self.created_at,
            "mode": self.mode,
            "outcome": self.outcome,
            "error_class": self.error_class,
            "attempts_used": self.attempts_used,
            "recipient_count": self.recipient_count,
            "subject": self.subject,
            "error_summary": self.error_summary,
            "run_id": self.run_id,
            "finished_at": self.finished_at,
        }

    @staticmethod
    def row_keys() -> frozenset[str]:
        """The schema contract this result must satisfy."""
        return frozenset(EMAIL_SEND_ROW_KEYS)


__all__ = [
    "SendResult",
    "OUTCOME_COMPOSED",
    "OUTCOME_SENT",
    "OUTCOME_DRY_RUN",
    "OUTCOME_FAILED",
    "OUTCOME_SKIPPED",
    "OUTCOME_PENDING",
    "OUTCOME_PARKED",
    "OUTCOME_DRAINED",
    "OUTCOME_FAILED_PERMANENT",
    "EC_NONE",
    "EC_BAD_TEMPLATE",
    "EC_BAD_SUBJECT",
    "EC_BAD_ATTACHMENT",
    "EC_OUTBOX",
    "EC_INTERNAL",
    "EC_DISABLED",
    "EC_AUTH_FAILED",
    "EC_REJECTED",
    "EC_TRANSIENT",
    "EC_BAD_CALLER",
    "EC_BAD_CONFIG",
]
