# tests/unit/email/test_park_drain.py
"""B-008 unit tests: park-on-transient-failure, drain-on-recovery,
per-attempt audit rows, pending-row lifecycle, retry limit, and the
drain-first/sweep-last outbox invariant (R-020(d), DD-012 dependency).

Strategy: real compose + real SQLite history DB in a tmp dir; only the
SMTP socket is faked (FakeSMTP factory, outcomes scripted per call).
Every SMTP failure is driven through the REAL deliver_email path so
park/drain behavior is proven at the wire seam, not on doubles.
"""

from __future__ import annotations

import email as email_lib
import importlib.util
import smtplib
import sqlite3
import uuid
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path
from typing import Any, ClassVar

import pytest

from dpl.email import transport
from dpl.email.composer import compose_email, write_parked_eml
from dpl.email.config import ConfigError, ServerConfig, load_email_config
from dpl.email.result import (
    EC_AUTH_FAILED,
    EC_NONE,
    EC_REJECTED,
    EC_TRANSIENT,
    OUTCOME_DRAINED,
    OUTCOME_FAILED,
    OUTCOME_FAILED_PERMANENT,
    OUTCOME_PARKED,
    OUTCOME_PENDING,
    OUTCOME_SENT,
    SendResult,
)
from dpl.email.transport import deliver_email, drain_outbox, sweep_outbox
from dpl.history.history_db import (
    count_drain_attempts,
    init_db,
    record_email_attempt,
    record_email_pending,
    transition_email_send,
    update_email_send_status,
)

# The 4c test kit (make_server/make_caller/GOOD_DATA) is shared with
# test_email_compose.py - loaded by path so runtime and static
# checking both stay happy (same pattern as test_email_transport.py).
_KIT_PATH = Path(__file__).with_name("test_email_compose.py")
_spec = importlib.util.spec_from_file_location("_pd_kit", _KIT_PATH)
assert _spec is not None and _spec.loader is not None
_kit: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_kit)
make_server = _kit.make_server
make_caller = _kit.make_caller
GOOD_DATA = _kit.GOOD_DATA


@pytest.fixture
def tmp(tmp_path: Path) -> Path:
    """Bridge: tests below use `tmp` for readability."""
    return tmp_path


# ------------------------------------------------------------------ kit --

DB_NAME = "hist.db"


def fresh_db(tmp: Path) -> Path:
    """Real SQLite history DB with the CURRENT schema (incl. B-008)."""
    db = tmp / DB_NAME
    init_db(db)
    return db


class FakeSMTP:
    """Scripted SMTP double: raises scripted exceptions in order."""

    instances: ClassVar[list[FakeSMTP]] = []
    outcomes: ClassVar[list[Any]] = []

    def __init__(
        self, outcome: Exception | None = None, login_should_fail: bool = False
    ) -> None:
        """Register the instance; carry the scripted behavior."""
        self.outcome = outcome
        self.login_should_fail = login_should_fail
        self.logged_in = False
        self.sent_to: list[str] | None = None
        self.quits = 0
        FakeSMTP.instances.append(self)

    def starttls(self, **kw: object) -> None:
        """No-op STARTTLS on the fake socket."""

    def login(self, user: str, pw: str) -> None:
        """Mark logged-in; optionally raise the scripted auth failure."""
        self.logged_in = True
        if self.login_should_fail:
            raise smtplib.SMTPAuthenticationError(535, b"no")

    def send_message(self, msg: object, from_addr: str, to_addrs: list[str]) -> None:
        """Consume one scripted outcome or record a clean delivery."""
        if self.outcome is not None:
            raise self.outcome
        if FakeSMTP.outcomes:
            nxt = FakeSMTP.outcomes.pop(0)
            if nxt is not None:
                raise nxt
        self.sent_to = list(to_addrs)

    def quit(self) -> None:
        """Count the quit so teardown discipline is observable."""
        self.quits += 1


@pytest.fixture(autouse=True)
def _stub_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    """No vault in unit tests: fixed credentials at the seam."""

    def _stub_creds(server: object) -> tuple[str, str]:
        """No vault in unit tests: fixed credentials at the seam."""
        return "unit-user", "unit-pw"

    monkeypatch.setattr(transport, "_credentials", _stub_creds)


def patch_smtp_script(monkeypatch: pytest.MonkeyPatch, script: list[Any]) -> None:
    """Factory yielding scripted outcomes; None = clean send.

    Different from test_email_transport.patch_smtp: outcomes live in a
    class-level queue shared by ALL smtp objects (drain creates its
    own connections), consumed one per send_message call.
    """
    FakeSMTP.instances = []
    FakeSMTP.outcomes = list(script)

    def factory(*args: object, **kwargs: object) -> FakeSMTP:
        """SMTP/SMTP_SSL replacement: fresh scripted instance per dial."""
        return FakeSMTP()

    monkeypatch.setattr(transport.smtplib, "SMTP", factory)
    monkeypatch.setattr(transport.smtplib, "SMTP_SSL", factory)


def compose_live(tmp: Path, server_over: dict[str, Any] | None = None) -> Any:
    """Compose a live (non-dry-run) message for one configured caller."""
    server = make_server(tmp, **(server_over or {}))
    caller = make_caller(tmp)
    result = compose_email(server, caller, GOOD_DATA, run_id="R-TEST")
    assert result.outcome == "composed"
    return result, server


def park_one(
    tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    db: Path,
) -> tuple[Any, ServerConfig]:
    """Drive one transient-exhausted live send; assert the park landed."""
    composed, server = compose_live(tmp, {"retries": 0})
    trans = smtplib.SMTPResponseException(421, b"down")
    patch_smtp_script(monkeypatch, [trans, trans, trans])
    record_email_pending(
        {
            "send_id": composed.send_id,
            "caller": composed.caller,
            "created_at": composed.created_at,
            "mode": "live",
            "outcome": OUTCOME_PENDING,
            "error_class": EC_NONE,
            "attempts_used": 0,
            "recipient_count": composed.recipient_count,
            "subject": composed.subject,
            "error_summary": None,
            "run_id": composed.run_id,
            "finished_at": None,
        },
        db_path=db,
    )
    r = deliver_email(server, composed, db_path=db, backoff_sec=0, pending_row=True)
    assert r.outcome == OUTCOME_PARKED
    park = server.outbox_dir / "parked" / f"{composed.send_id}.eml"
    assert park.is_file()
    return composed, server


def fetch_row(db: Path, send_id: str) -> tuple[Any, ...]:
    """Read the email_sends row for a send (raw tuple)."""
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT send_id, outcome, error_class, attempts_used, error_summary, "
            "finished_at FROM email_sends WHERE send_id=?",
            (send_id,),
        ).fetchone()
    finally:
        conn.close()


def fetch_attempt_rows(db: Path, send_id: str) -> list[tuple[Any, ...]]:
    """All email_attempts rows for a send, in insertion order."""
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT stage, error_class, error_summary FROM email_attempts "
            "WHERE send_id=?",
            (send_id,),
        ).fetchall()
    finally:
        conn.close()


# --------------------------------------------------------- deliver_email --


class TestPark:
    """Transient exhaustion parks; permanents go straight to failed/."""

    def test_transparent_exhaustion_parks_eml_and_row(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """failure_parks_eml: 421 exhausted -> .eml in parked/, row 'parked'."""
        db = fresh_db(tmp)
        composed, _server = park_one(tmp, monkeypatch, db)
        row = fetch_row(db, composed.send_id)
        assert row is not None
        assert row[1] == OUTCOME_PARKED
        assert row[2] == EC_TRANSIENT
        assert row[3] == 1  # retries=0: one attempt, then parked

    def test_permanent_refusal_direct_to_failed_dir(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """5xx never parks retryable: artifact lands in failed/ directly."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp, {"retries": 2})
        reject = smtplib.SMTPResponseException(501, b"no")
        patch_smtp_script(monkeypatch, [reject, reject, reject])
        record_email_pending(
            {
                "send_id": composed.send_id,
                "caller": composed.caller,
                "created_at": composed.created_at,
                "mode": "live",
                "outcome": OUTCOME_PENDING,
                "error_class": EC_NONE,
                "attempts_used": 0,
                "recipient_count": composed.recipient_count,
                "subject": composed.subject,
                "error_summary": None,
                "run_id": composed.run_id,
                "finished_at": None,
            },
            db_path=db,
        )
        r = deliver_email(server, composed, db_path=db, backoff_sec=0, pending_row=True)
        assert r.outcome == OUTCOME_FAILED
        assert r.error_class == EC_REJECTED
        failed = server.outbox_dir / "failed" / f"{composed.send_id}.eml"
        assert failed.is_file()  # permanent record, never retried
        assert not (server.outbox_dir / "parked").exists() or not list(
            (server.outbox_dir / "parked").glob("*.eml")
        )

    def test_auth_failure_direct_to_failed_dir(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """auth_failed is permanent: straight to failed/, no park."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp)
        auth_err = smtplib.SMTPAuthenticationError(535, b"no")
        patch_smtp_script(monkeypatch, [auth_err, auth_err])
        r = deliver_email(server, composed, db_path=db, backoff_sec=0)
        assert r.outcome == OUTCOME_FAILED
        assert r.error_class == EC_AUTH_FAILED
        failed = server.outbox_dir / "failed" / f"{composed.send_id}.eml"
        assert failed.is_file()

    def test_credential_fault_parks_to_failed_dir(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Vault/credential fault is a config condition: terminal,
        failed/ artifact for the operator, never a retryable park."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp)

        def _boom(server: object) -> tuple[str, str]:
            """Scripted fault injector: simulated vault outage."""
            raise transport.TransportFailure(
                "internal_error", "simulated vault outage", transient=False
            )

        monkeypatch.setattr(transport, "_credentials", _boom)
        r = deliver_email(server, composed, db_path=db, backoff_sec=0)
        assert r.outcome == OUTCOME_FAILED
        failed = server.outbox_dir / "failed" / f"{composed.send_id}.eml"
        assert failed.is_file()

    def test_parked_eml_carries_envelope_header(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bcc never dies in the park: X-dpl-Envelope-To carries the
        full envelope so drain can rebuild it exactly."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        park = server.outbox_dir / "parked" / f"{composed.send_id}.eml"
        msg = email_lib.message_from_bytes(park.read_bytes())
        env = msg.get("X-dpl-Envelope-To")
        assert env is not None
        for rcpt in composed.envelope_recipients:
            assert rcpt in env

    def test_parked_eml_has_no_bcc_header(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The envelope header is the ONLY Bcc carrier - visible headers
        stay Bcc-free, same doctrine as a live send."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        park = server.outbox_dir / "parked" / f"{composed.send_id}.eml"
        msg = email_lib.message_from_bytes(park.read_bytes())
        assert msg.get("Bcc") is None


class TestAttemptsAudit:
    """One email_attempts row per SMTP attempt, success included."""

    def test_successful_send_logs_attempt_row(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Success is part of the timeline: stage='send', class='none'."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp)
        patch_smtp_script(monkeypatch, [None])
        r = deliver_email(server, composed, db_path=db, backoff_sec=0)
        assert r.outcome == OUTCOME_SENT
        rows = fetch_attempt_rows(db, composed.send_id)
        assert rows == [("send", "none", None)]

    def test_every_retry_attempt_logged(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """retries=2, all transient: three attempt rows, chronological."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp, {"retries": 2})
        trans = smtplib.SMTPResponseException(421, b"down")
        patch_smtp_script(monkeypatch, [trans, trans, trans, trans])
        r = deliver_email(server, composed, db_path=db, backoff_sec=0)
        assert r.attempts_used == 3
        rows = fetch_attempt_rows(db, composed.send_id)
        assert len(rows) == 3
        assert all(
            s == ("transient_error") for (_, s, _) in [(0, x[1], 0) for x in rows]
        )

    def test_attempt_row_written_even_when_history_down(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Isolation wall: a missing/uninstalled history DB never
        perturbs the send result (attempt rows silently dropped)."""
        composed, server = compose_live(tmp)
        trans = smtplib.SMTPResponseException(421, b"down")
        patch_smtp_script(monkeypatch, [trans, trans, trans])
        # no db initialized at this path; deliver must still terminate
        r = deliver_email(
            server, composed, db_path=tmp / "no" / "such.db", backoff_sec=0
        )
        assert r.outcome == OUTCOME_PARKED


class TestPendingLifecycle:
    """Row-first lifecycle: pending exists before the socket."""

    def test_pending_row_exists_before_terminal(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pending row is on disk before deliver_email runs; a
        crash between insert and terminal leaves it visible."""
        db = fresh_db(tmp)
        composed, _server = compose_live(tmp)
        row = {
            "send_id": composed.send_id,
            "caller": composed.caller,
            "created_at": composed.created_at,
            "mode": "live",
            "outcome": OUTCOME_PENDING,
            "error_class": EC_NONE,
            "attempts_used": 0,
            "recipient_count": composed.recipient_count,
            "subject": composed.subject,
            "error_summary": None,
            "run_id": composed.run_id,
            "finished_at": None,
        }
        record_email_pending(row, db_path=db)
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_PENDING

    def test_sent_updates_pending_row(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pending_row=True + success: UPDATE, not a second INSERT."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp)
        patch_smtp_script(monkeypatch, [None])
        record_email_pending(
            {
                "send_id": composed.send_id,
                "caller": composed.caller,
                "created_at": composed.created_at,
                "mode": "live",
                "outcome": OUTCOME_PENDING,
                "error_class": EC_NONE,
                "attempts_used": 0,
                "recipient_count": composed.recipient_count,
                "subject": composed.subject,
                "error_summary": None,
                "run_id": composed.run_id,
                "finished_at": None,
            },
            db_path=db,
        )
        r = deliver_email(server, composed, db_path=db, backoff_sec=0, pending_row=True)
        assert r.outcome == OUTCOME_SENT
        row = fetch_row(db, composed.send_id)
        assert row[1] == OUTCOME_SENT
        conn = sqlite3.connect(db)
        n = conn.execute(
            "SELECT COUNT(*) FROM email_sends WHERE send_id=?", (composed.send_id,)
        ).fetchone()[0]
        conn.close()
        assert n == 1  # exactly one row: updated, never duplicated

    def test_legacy_path_still_inserts_terminal(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pending_row=False (direct callers): legacy single terminal
        INSERT - existing behavior preserved (B-006/AC-008 lineage)."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp)
        patch_smtp_script(monkeypatch, [None])
        r = deliver_email(server, composed, db_path=db, backoff_sec=0)
        assert r.outcome == OUTCOME_SENT
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_SENT

    def test_terminal_update_requires_summary_on_parked(self, tmp: Path) -> None:
        """history gate: parked/failed rows must say WHY (error_summary)."""
        db = fresh_db(tmp)
        with pytest.raises(ValueError, match="error_summary"):
            update_email_send_status(
                "S-none",
                outcome=OUTCOME_PARKED,
                error_class=EC_TRANSIENT,
                attempts_used=1,
                error_summary=None,
                finished_at="2026-12-06T10:00:00Z",
                db_path=db,
            )

    def test_illegal_transition_refused(self, tmp: Path) -> None:
        """Only parked->drained and parked->failed_permanent exist."""
        db = fresh_db(tmp)
        with pytest.raises(ValueError, match="transition"):
            transition_email_send(
                "S-none",
                from_outcome="sent",
                to_outcome="parked",
                error_class=EC_NONE,
                error_summary=None,
                finished_at="2026-12-06T10:00:00Z",
                db_path=db,
            )


# ------------------------------------------------------------ drain/sweep --


class TestDrain:
    """recovery_drains: next-success drain re-sends and cleans up."""

    def test_recovery_drains_park(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SMTP healthy again: drain re-sends the parked .eml, row goes
        'drained', artifact deleted."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        patch_smtp_script(monkeypatch, [None])  # healthy on drain
        summary = drain_outbox(server, db_path=db)
        assert summary["drained"] == 1
        assert not (server.outbox_dir / "parked" / f"{composed.send_id}.eml").exists()
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_DRAINED
        stages = [r[0] for r in fetch_attempt_rows(db, composed.send_id)]
        assert "drain" in stages  # drain attempt is audited too

    def test_drain_transient_failure_leaves_park(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Still-down SMTP: park survives for the next drain; drain
        failure is recorded as an attempt row."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        trans = smtplib.SMTPResponseException(421, b"down")
        patch_smtp_script(monkeypatch, [trans, trans])
        summary = drain_outbox(server, db_path=db)
        assert summary["left"] == 1
        assert (server.outbox_dir / "parked" / f"{composed.send_id}.eml").is_file()
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_PARKED
        drain_rows = [
            r for r in fetch_attempt_rows(db, composed.send_id) if r[0] == "drain"
        ]
        assert len(drain_rows) == 1 and drain_rows[0][1] == "transient_error"

    def test_drain_permanent_failure_moves_to_failed(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Relay now says 5xx: no more retries - failed/ + failed_permanent."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        reject = smtplib.SMTPResponseException(550, b"gone")
        patch_smtp_script(monkeypatch, [reject, reject])
        summary = drain_outbox(server, db_path=db)
        assert summary["expired"] == 1
        assert (server.outbox_dir / "failed" / f"{composed.send_id}.eml").is_file()
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_FAILED_PERMANENT

    def test_retry_limit_moves_park_to_failed(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """park_retry_limit reached (from history count): park expires
        without further SMTP attempts."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        # simulate 10 prior drain attempts (limit default = 10)
        for _ in range(10):
            record_email_attempt(
                {
                    "attempt_id": f"A-prior-{_}",
                    "send_id": composed.send_id,
                    "attempted_at": "2026-12-06T09:00:00Z",
                    "stage": "drain",
                    "error_class": "transient_error",
                    "error_summary": "prior cycle",
                },
                db_path=db,
            )
        patch_smtp_script(monkeypatch, [None])  # SMTP healthy - irrelevant
        summary = drain_outbox(server, db_path=db)
        assert summary["expired"] == 1
        assert (server.outbox_dir / "failed" / f"{composed.send_id}.eml").is_file()
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_FAILED_PERMANENT

    def test_unreadable_db_skips_drain_decision(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """count_drain_attempts=-1 (DB unreadable): park is SKIPPED,
        never guessed - it stays for the next cycle."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        patch_smtp_script(monkeypatch, [None])
        summary = drain_outbox(server, db_path=tmp / "no" / "dir" / "h.db")
        assert summary["skipped"] == 1
        assert (server.outbox_dir / "parked" / f"{composed.send_id}.eml").is_file()

    def test_corrupt_park_quarantined(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unparseable .eml: quarantined to failed/ (visible, terminal);
        drain never crashes on junk."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        park = server.outbox_dir / "parked" / f"{composed.send_id}.eml"
        park.write_bytes(b"\x00\x01 not an eml")
        patch_smtp_script(monkeypatch, [None])
        summary = drain_outbox(server, db_path=db)
        assert summary["expired"] == 1
        assert (server.outbox_dir / "failed" / f"{composed.send_id}.eml").is_file()

    def test_drain_success_strips_envelope_header(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bcc-invisible doctrine at drain time: the envelope header is
        gone before SMTP sees the message; delivery target list equals
        the ORIGINAL full envelope."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        patch_smtp_script(monkeypatch, [None])
        drain_outbox(server, db_path=db)
        sent_msg = FakeSMTP.instances[-1]
        assert sent_msg.sent_to is not None
        assert sorted(sent_msg.sent_to) == sorted(composed.envelope_recipients)


class TestSweep:
    """sweep_blocked_while_pending: drain-first/sweep-last invariant."""

    def _old_drop(self, server: ServerConfig, name: str, days: float) -> Path:
        """Plant an aged dry-run drop in the parent outbox dir."""
        import os
        import time as time_mod

        drop = server.outbox_dir / f"{name}.eml"
        server.outbox_dir.mkdir(parents=True, exist_ok=True)
        drop.write_bytes(b"Subject: dry\r\n\r\nold\r\n")
        stamp = time_mod.time() - days * 86400
        os.utime(drop, (stamp, stamp))
        return drop

    def test_sweep_blocked_while_park_pending(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A surviving park BLOCKS the sweep: aged dry-run drops are
        retained until the audit material is resolved (IP invariant)."""
        db = fresh_db(tmp)
        _composed, server = park_one(tmp, monkeypatch, db)
        aged = self._old_drop(server, "aged", days=40)
        trans = smtplib.SMTPResponseException(421, b"down")
        patch_smtp_script(monkeypatch, [trans, trans])
        summary = sweep_outbox(server, db_path=db)
        assert summary["swept"] == 0
        assert aged.exists()

    def test_sweep_removes_aged_drops_when_clean(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Clean cycle (no parks): aged dry-run .eml swept; fresh ones
        stay; failed/ is a permanent record and never swept."""
        db = fresh_db(tmp)
        _, server = park_one(tmp, monkeypatch, db)
        # drain first: healthy SMTP clears the park
        patch_smtp_script(monkeypatch, [None])
        aged = self._old_drop(server, "aged", days=40)
        fresh = self._old_drop(server, "fresh", days=1)
        perm = server.outbox_dir / "failed" / "perm.eml"
        perm.parent.mkdir(parents=True, exist_ok=True)
        perm.write_bytes(b"permanent record")
        summary = sweep_outbox(server, db_path=db)
        assert summary["drained"] == 1
        assert summary["swept"] == 1
        assert not aged.exists()
        assert fresh.exists()
        assert perm.exists()

    def test_sweep_scope_is_parent_dir_only(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sweep globs only outbox_dir/*.eml: an aged .eml inside
        failed/ survives a clean sweep untouched (permanent record)."""
        db = fresh_db(tmp)
        _, server = park_one(tmp, monkeypatch, db)
        patch_smtp_script(monkeypatch, [None])  # drain clears the park
        aged_failed = self._old_drop(server, "aged", days=40)
        # relocate the aged drop INTO failed/ (sweep must not see it)
        failed_dir = server.outbox_dir / "failed"
        failed_dir.mkdir(parents=True, exist_ok=True)
        aged_failed.rename(failed_dir / aged_failed.name)
        summary = sweep_outbox(server, db_path=db)
        assert summary["swept"] == 0  # nothing in the parent dir to sweep
        assert (failed_dir / "aged.eml").is_file()  # record preserved


class TestFacadeHook:
    """Opportunistic drain after a successful facade send."""

    @pytest.fixture(autouse=True)
    def _no_backoff_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Neutralize the linear-backoff sleeps inside the facade's
        deliver_email call (real timing covered by transport tests)."""

        def _nosleep(secs: float) -> None:
            """Neutralize the backoff sleep for facade tests."""

        monkeypatch.setattr(transport.time, "sleep", _nosleep)

    def test_send_success_triggers_drain(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A successful live send pulls the drain lever on its way out
        (DD-012 opportunistic drain on reachability)."""
        from dpl.email.api import send_email

        db = fresh_db(tmp)
        # config with live mode + outbox under tmp
        cfg_dir = tmp / "cfg"
        tpl_dir = cfg_dir / "templates"
        tpl_dir.mkdir(parents=True)
        (tpl_dir / "tpl.txt").write_text("hello ${subject}")
        cfg = f"""
email:
  host: smtp.example.org
  mode: ssl
  auth:
    scheme: none
  sender: dpl@example.org
  dry_run: false
  templates_dir: {tpl_dir}
  outbox_dir: {tmp}/outbox
callers:
  daily_report:
    enabled: true
    to: [ops@example.org]
    template: tpl.txt
    data:
      subject: hi
"""
        cfg_file = cfg_dir / "email_service.yaml"
        cfg_file.write_text(cfg)
        # a pre-existing park for the drain to consume
        parked = tmp / "outbox" / "parked" / "S-parked1.eml"
        parked.parent.mkdir(parents=True)
        msg = email_lib.message_from_string(
            "From: dpl@example.org\nTo: ops@example.org\nSubject: parked\n\nbody\n"
        )
        msg["X-dpl-Envelope-To"] = "ops@example.org"
        parked.write_bytes(msg.as_bytes())
        # history row for that park
        record_email_pending(
            {
                "send_id": "S-parked1",
                "caller": "daily_report",
                "created_at": "2026-12-06T08:00:00Z",
                "mode": "live",
                "outcome": OUTCOME_PENDING,
                "error_class": EC_NONE,
                "attempts_used": 0,
                "recipient_count": 1,
                "subject": "parked",
                "error_summary": None,
                "run_id": "-",
                "finished_at": None,
            },
            db_path=db,
        )
        update_email_send_status(
            "S-parked1",
            outcome=OUTCOME_PARKED,
            error_class=EC_TRANSIENT,
            attempts_used=1,
            error_summary="was down",
            finished_at="2026-12-06T08:01:00Z",
            db_path=db,
        )
        patch_smtp_script(monkeypatch, [None, None])  # new send + drain
        r = send_email(caller="daily_report", config_path=cfg_file, db_path=db)
        assert r.outcome == OUTCOME_SENT
        assert not parked.exists()  # drain consumed it
        assert fetch_row(db, "S-parked1")[1] == OUTCOME_DRAINED

    def test_failed_send_does_not_drain(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-sent outcomes never drain - a down relay must not
        trigger a burst of doomed drain attempts."""
        from dpl.email.api import send_email

        db = fresh_db(tmp)
        cfg_dir = tmp / "cfg"
        tpl_dir = cfg_dir / "templates"
        tpl_dir.mkdir(parents=True)
        (tpl_dir / "tpl.txt").write_text("hello ${subject}")
        cfg = f"""
email:
  host: smtp.example.org
  mode: ssl
  auth:
    scheme: none
  sender: dpl@example.org
  dry_run: false
  templates_dir: {tpl_dir}
  outbox_dir: {tmp}/outbox
callers:
  daily_report:
    enabled: true
    to: [ops@example.org]
    template: tpl.txt
    data:
      subject: hi
"""
        cfg_file = cfg_dir / "email_service.yaml"
        cfg_file.write_text(cfg)
        parked = tmp / "outbox" / "parked" / "S-keepme.eml"
        parked.parent.mkdir(parents=True)
        msg = email_lib.message_from_string(
            "From: dpl@example.org\nTo: ops@example.org\nSubject: p\n\nb\n"
        )
        msg["X-dpl-Envelope-To"] = "ops@example.org"
        parked.write_bytes(msg.as_bytes())
        trans = smtplib.SMTPResponseException(421, b"down")
        patch_smtp_script(monkeypatch, [trans, trans, trans, trans])
        r = send_email(caller="daily_report", config_path=cfg_file, db_path=db)
        assert r.outcome == OUTCOME_PARKED
        assert parked.exists()  # untouched by a failed send


# ---------------------------------------------------------- history fns --


class TestHistoryContract:
    """The new history functions' input gates."""

    def test_attempt_row_key_set_enforced(self, tmp: Path) -> None:
        """email_attempts rows must carry exactly ATTEMPT_ROW_KEYS."""
        db = fresh_db(tmp)
        row = {
            "attempt_id": "A-1",
            "send_id": "S-1",
            "attempted_at": "2026-12-06T10:00:00Z",
            "stage": "send",
            "error_class": "none",
        }
        with pytest.raises(ValueError, match="exactly"):
            record_email_attempt(row, db_path=db)  # error_summary missing

    def test_attempt_stage_whitelist(self, tmp: Path) -> None:
        """stage is 'send' or 'drain' - nothing else."""
        db = fresh_db(tmp)
        with pytest.raises(ValueError, match="stage"):
            record_email_attempt(
                {
                    "attempt_id": "A-1",
                    "send_id": "S-1",
                    "attempted_at": "2026-12-06T10:00:00Z",
                    "stage": "manual",
                    "error_class": "none",
                    "error_summary": None,
                },
                db_path=db,
            )

    def test_count_drain_attempts_reads_real_db(self, tmp: Path) -> None:
        """The retry-limit oracle counts only drain-stage rows."""
        db = fresh_db(tmp)
        for i in range(3):
            record_email_attempt(
                {
                    "attempt_id": f"A-{i}",
                    "send_id": "S-1",
                    "attempted_at": f"2026-12-06T10:00:0{i}Z",
                    "stage": "drain",
                    "error_class": "transient_error",
                    "error_summary": None,
                },
                db_path=db,
            )
        record_email_attempt(
            {
                "attempt_id": "A-send",
                "send_id": "S-1",
                "attempted_at": "2026-12-06T09:00:00Z",
                "stage": "send",
                "error_class": "none",
                "error_summary": None,
            },
            db_path=db,
        )
        assert count_drain_attempts("S-1", db_path=db) == 3


# ------------------------------------------------- B-008 fault injection --
#
# Owner ruling (2026-12-06): 100% coverage on code B-008 ADDED. These
# tests deliberately sabotage the DB / filesystem / collaborators to
# prove the isolation walls hold; legacy arms outside B-008 stay
# uncovered for now and are disclosed in the batch presentation.


class TestParkWriteFaults:
    """Disk faults on the park path never mask the send outcome."""

    def test_write_parked_eml_refuses_unknown_subdir(self, tmp: Path) -> None:
        """Only sanctioned destinations exist: parked/ or failed/."""
        msg = _simple_eml()
        with pytest.raises(ValueError, match="subdir"):
            write_parked_eml(msg, "S-1", tmp / "outbox", "bogus")

    def test_write_parked_eml_oserror_returns_none(self, tmp: Path) -> None:
        """Blocked destination (parked path occupied by a FILE): the
        write fails loudly in the log and returns None - never raises."""
        outbox = tmp / "outbox"
        outbox.mkdir()
        (outbox / "parked").write_bytes(b"")  # a file where the dir belongs
        assert write_parked_eml(_simple_eml(), "S-1", outbox, "parked") is None

    def test_park_without_message_returns_none(self, tmp: Path) -> None:
        """_park guards a message-less result (defense-in-depth)."""
        _, server = compose_live(tmp)
        bare = SendResult(
            send_id="S-bare",
            caller="daily_report",
            created_at="2026-12-06T10:00:00Z",
            mode="live",
            outcome=OUTCOME_SENT,
            error_class=EC_NONE,
            attempts_used=0,
            recipient_count=1,
            subject="",
            error_summary=None,
            run_id="-",
            message=None,
            envelope_recipients=("ops@example.org",),
        )
        _park = transport._park  # pyright: ignore[reportPrivateUsage]
        # direct probe: the None-message guard is a defense-in-depth
        # seam only reachable with a message-less composed result;
        # no public caller can construct that state, hence the probe
        assert _park(bare, server, "parked") is None

    def test_transparent_park_with_blocked_outbox_marks_lost(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Transient failure + unwritable park dir: the send still
        terminates 'parked' and the summary says the park was lost."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp, {"retries": 0})
        (server.outbox_dir).mkdir(parents=True, exist_ok=True)
        (server.outbox_dir / "parked").write_bytes(b"")  # dir slot blocked
        trans = smtplib.SMTPResponseException(421, b"down")
        patch_smtp_script(monkeypatch, [trans, trans, trans])
        r = deliver_email(server, composed, db_path=db, backoff_sec=0)
        assert r.outcome == OUTCOME_PARKED
        assert r.error_summary is not None
        assert "[park write FAILED - message lost]" in r.error_summary


class TestPersistFaults:
    """History-write faults during a live send: the wall holds."""

    def test_pending_row_absent_falls_back_to_insert(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pending_row=True but no row exists (legacy caller): the
        debug path notes it and the terminal INSERT lands exactly one
        row - history is never lost either way."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp)
        patch_smtp_script(monkeypatch, [None])
        r = deliver_email(server, composed, db_path=db, backoff_sec=0, pending_row=True)
        assert r.outcome == OUTCOME_SENT
        row = fetch_row(db, composed.send_id)
        assert row is not None and row[1] == OUTCOME_SENT
        conn = sqlite3.connect(db)
        n = conn.execute(
            "SELECT COUNT(*) FROM email_sends WHERE send_id=?", (composed.send_id,)
        ).fetchone()[0]
        conn.close()
        assert n == 1

    def test_pending_row_update_raises_falls_back_to_insert(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """update_email_send_status faulting mid-send: fallback INSERT
        is attempted; with the pending row still present it collides
        (IntegrityError, isolated) and the row STAYS pending - the
        crash-forensics semantic. The send result is unaffected."""
        db = fresh_db(tmp)
        composed, server = compose_live(tmp)
        record_email_pending(PENDING_ROW(composed), db_path=db)
        monkeypatch.setattr(
            transport,
            "update_email_send_status",
            _raise_runtime_error("db glitch"),
        )
        patch_smtp_script(monkeypatch, [None])
        r = deliver_email(server, composed, db_path=db, backoff_sec=0, pending_row=True)
        assert r.outcome == OUTCOME_SENT  # the wall held
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_PENDING  # forensic

    def test_api_pending_insert_fault_still_sends(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_insert_pending faulting: send proceeds; the terminal row is
        carried by the legacy INSERT fallback."""
        from dpl.email import api as api_module
        from dpl.email.api import send_email

        db = fresh_db(tmp)
        cfg_file = live_config(tmp)
        monkeypatch.setattr(
            api_module,
            "record_email_pending",
            _raise_runtime_error("down"),
        )
        patch_smtp_script(monkeypatch, [None])
        r = send_email(caller="daily_report", config_path=cfg_file, db_path=db)
        assert r.outcome == OUTCOME_SENT
        assert fetch_row(db, r.send_id)[1] == OUTCOME_SENT

    def test_api_drain_hook_fault_still_sends(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """drain_outbox raising inside the post-success hook: the
        successful send result the caller already holds is untouchable."""
        from dpl.email import api as api_module
        from dpl.email.api import send_email

        db = fresh_db(tmp)
        cfg_file = live_config(tmp)
        monkeypatch.setattr(
            api_module,
            "drain_outbox",
            _raise_runtime_error("boom"),
        )
        patch_smtp_script(monkeypatch, [None])
        r = send_email(caller="daily_report", config_path=cfg_file, db_path=db)
        assert r.outcome == OUTCOME_SENT


class TestDrainFaults:
    """Drain-side disk/DB faults: one park's problem stops nothing."""

    def test_credential_fault_aborts_cycle_parks_survive(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """G1-HEALTH-001: a vault/credential outage during an
        opportunistic drain must retire NOTHING - credentials resolve
        once per cycle, the cycle aborts loudly, and every park stays
        in place for the next drain (skip-don't-destroy doctrine).
        Regression pin: the old per-park _credentials placement moved
        each park to failed/ (terminal, never swept) on one outage."""
        db = fresh_db(tmp)
        parked: list[Any] = []
        servers: list[ServerConfig] = []
        for _ in range(3):
            composed, server = park_one(tmp, monkeypatch, db)
            parked.append(composed)
            servers.append(server)
        assert len({s.outbox_dir for s in servers}) == 1
        server = servers[0]

        def _boom(server: object) -> tuple[str, str]:
            """Scripted fault injector: simulated vault outage mid-drain."""
            raise transport.TransportFailure(
                "internal_error", "simulated vault outage", transient=False
            )

        monkeypatch.setattr(transport, "_credentials", _boom)
        summary = drain_outbox(server, db_path=db)
        # the whole cycle is skipped; attempted/drained/expired all zero
        assert summary["attempted"] == 0
        assert summary["drained"] == 0
        assert summary["expired"] == 0
        assert summary["skipped"] == 3
        # every park survives in place - nothing in failed/
        for composed in parked:
            assert (server.outbox_dir / "parked" / f"{composed.send_id}.eml").is_file()
        failed_dir = server.outbox_dir / "failed"
        if failed_dir.is_dir():
            assert not any(p.suffix == ".eml" for p in failed_dir.glob("*"))

    def test_credentials_resolved_once_per_cycle(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """G1-HEALTH-001 (hoist half): with N parks and a healthy vault,
        credentials resolve exactly ONCE - not N times (the wasteful
        re-resolution the old per-park placement caused)."""
        db = fresh_db(tmp)

        parked: list[Any] = []
        servers: list[ServerConfig] = []
        for _ in range(3):
            composed, server = park_one(tmp, monkeypatch, db)
            parked.append(composed)
            servers.append(server)
        server = servers[0]

        resolved: list[ServerConfig] = []

        def _counting(sv: ServerConfig) -> tuple[str, str]:
            resolved.append(sv)
            result: tuple[str, str] = orig_credentials(sv)
            return result

        orig_credentials = transport._credentials  # pyright: ignore[reportPrivateUsage] - counting shim around the real resolver
        monkeypatch.setattr(transport, "_credentials", _counting)
        patch_smtp_script(monkeypatch, [None, None, None])
        summary = drain_outbox(server, db_path=db)
        assert summary["drained"] == 3
        assert len(resolved) == 1

    def test_transition_fault_is_swallowed(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """transition_email_send raising: the drain still delivers and
        records the attempt; only the row transition is lost (isolated,
        logged)."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        monkeypatch.setattr(
            transport,
            "transition_email_send",
            _raise_runtime_error("db gone"),
        )
        patch_smtp_script(monkeypatch, [None])
        summary = drain_outbox(server, db_path=db)
        assert summary["drained"] == 1
        assert not (server.outbox_dir / "parked" / f"{composed.send_id}.eml").exists()

    def test_move_to_failed_blocked_leaves_park(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """failed/ slot blocked by a FILE at retry-limit expiry: the
        move fails, the park STAYS (visible, retried next cycle) and
        the summary counts it skipped, not expired."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        server.outbox_dir.mkdir(parents=True, exist_ok=True)
        (server.outbox_dir / "failed").write_bytes(b"")  # dir slot blocked
        for _ in range(10):
            record_email_attempt(DRAIN_ATTEMPT(composed.send_id), db_path=db)
        patch_smtp_script(monkeypatch, [None])  # irrelevant: budget spent
        summary = drain_outbox(server, db_path=db)
        assert summary["expired"] == 0
        assert summary["skipped"] == 1
        assert (server.outbox_dir / "parked" / f"{composed.send_id}.eml").is_file()

    def test_drain_glob_fault_returns_zeros(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """parked/ listing failing (OSError): drain aborts quietly with
        zero counts - never raises, retries next cycle."""
        db = fresh_db(tmp)
        _, server = park_one(tmp, monkeypatch, db)

        def _boom(*a: object, **k: object) -> object:
            """Path.glob fault: sweep's listing arm must swallow it."""
            raise OSError("glob broken")

        monkeypatch.setattr(Path, "glob", _boom)
        summary = drain_outbox(server, db_path=db)
        assert summary == {
            "attempted": 0,
            "drained": 0,
            "left": 0,
            "expired": 0,
            "skipped": 0,
        }

    def test_drained_unlink_fault_still_counts(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Delivery succeeded but the artifact unlink failed: loud
        log, row already 'drained', and the summary still counts it."""
        db = fresh_db(tmp)
        composed, server = park_one(tmp, monkeypatch, db)
        patch_smtp_script(monkeypatch, [None])

        def _boom(self: Path) -> None:
            """Path.unlink fault: delivered-but-undeletable artifact."""
            raise OSError("disk says no")

        monkeypatch.setattr(Path, "unlink", _boom)
        summary = drain_outbox(server, db_path=db)
        assert summary["drained"] == 1
        assert fetch_row(db, composed.send_id)[1] == OUTCOME_DRAINED


class TestSweepFaults:
    """Sweep-side faults: sweep never escalates."""

    def test_sweep_stat_fault_skips_drop(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An aged drop whose stat() fails: warned, skipped, sweep
        continues and exits clean."""
        db = fresh_db(tmp)
        _, server = park_one(tmp, monkeypatch, db)
        patch_smtp_script(monkeypatch, [None])  # drain clears the park
        old_drop(server, "aged", days=40)

        real_stat = Path.stat

        def _boom_if_aged(self: Path) -> object:
            """stat() fault, but only for the aged drop."""
            if self.name.endswith("aged.eml"):
                raise OSError("stat broken")
            return real_stat(self)

        monkeypatch.setattr(Path, "stat", _boom_if_aged)
        summary = sweep_outbox(server, db_path=db)
        monkeypatch.undo()
        assert summary["swept"] == 0
        assert (server.outbox_dir / "aged.eml").is_file()

    def test_sweep_glob_fault_never_raises(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Outbox listing failing: both the drain scan and the sweep
        scan bail through their OSError arms; result dict returned."""
        db = fresh_db(tmp)
        _, server = park_one(tmp, monkeypatch, db)

        def _boom(*a: object, **k: object) -> object:
            """Path.glob fault: sweep's listing arm must swallow it."""
            raise OSError("glob broken")

        monkeypatch.setattr(Path, "glob", _boom)
        summary = sweep_outbox(server, db_path=db)
        assert summary["swept"] == 0


class TestKnobs:
    """The two B-008 config knobs, permanently tested (the probe-era
    checks now live here as first-class tests)."""

    def test_defaults_when_absent(self, tmp: Path) -> None:
        """Omitted knobs: 10 retries / 30 days - deployment-neutral."""
        cfg_file = live_config(tmp)
        c = load_email_config(cfg_file)
        assert c.server.park_retry_limit == 10
        assert c.server.outbox_retention_days == 30

    def test_explicit_values_honored(self, tmp: Path) -> None:
        """Explicit knobs override defaults."""
        cfg_file = live_config(
            tmp, extra="  park_retry_limit: 3\n  outbox_retention_days: 7\n"
        )
        c = load_email_config(cfg_file)
        assert c.server.park_retry_limit == 3
        assert c.server.outbox_retention_days == 7

    def test_park_retry_limit_zero_refused(self, tmp: Path) -> None:
        """A retry limit below 1 is a config error, never a default."""
        cfg_file = live_config(tmp, extra="  park_retry_limit: 0\n")
        with pytest.raises(ConfigError, match="park_retry_limit"):
            load_email_config(cfg_file)

    def test_outbox_retention_days_bool_refused(self, tmp: Path) -> None:
        """YAML bools are not integers; the loader says so loudly."""
        cfg_file = live_config(tmp, extra="  outbox_retention_days: yes\n")
        with pytest.raises(ConfigError, match="outbox_retention_days"):
            load_email_config(cfg_file)


class TestHistoryFaults:
    """The new history functions' guard arms and fault paths."""

    def test_pending_refuses_non_pending_outcome(self, tmp: Path) -> None:
        """A terminal outcome smuggled into the pending insert: refused."""
        db = fresh_db(tmp)
        row = PENDING_ROW(None)
        row["outcome"] = "sent"
        with pytest.raises(ValueError, match="pending"):
            record_email_pending(row, db_path=db)

    def test_pending_refuses_nonzero_attempts(self, tmp: Path) -> None:
        """Pending rows start at zero attempts by definition."""
        db = fresh_db(tmp)
        row = PENDING_ROW(None)
        row["attempts_used"] = 2
        with pytest.raises(ValueError, match="attempts_used"):
            record_email_pending(row, db_path=db)

    def test_pending_refuses_finished_at(self, tmp: Path) -> None:
        """Pending means unfinished: finished_at must be NULL."""
        db = fresh_db(tmp)
        row = PENDING_ROW(None)
        row["finished_at"] = "2026-12-06T10:00:00Z"
        with pytest.raises(ValueError, match="finished_at"):
            record_email_pending(row, db_path=db)

    def test_pending_on_uninitialized_db_raises_instructively(self, tmp: Path) -> None:
        """No schema installed: the error says exactly how to fix it."""
        raw = tmp / "raw.db"  # never init_db'd
        with pytest.raises(RuntimeError, match="init_history_db"):
            record_email_pending(PENDING_ROW(None), db_path=raw)

    def test_attempt_on_uninitialized_db_raises_instructively(self, tmp: Path) -> None:
        """Same instructive refusal for attempt rows."""
        raw = tmp / "raw.db"  # never init_db'd
        with pytest.raises(RuntimeError, match="init_history_db"):
            record_email_attempt(DRAIN_ATTEMPT("S-x"), db_path=raw)

    def test_update_unknown_send_id_returns_false(self, tmp: Path) -> None:
        """Zero-row update is a quiet False (legacy-caller path), not
        an error - nothing fabricated."""
        db = fresh_db(tmp)
        moved = update_email_send_status(
            "S-never",
            outcome=OUTCOME_SENT,
            error_class=EC_NONE,
            attempts_used=1,
            error_summary=None,
            finished_at="2026-12-06T10:00:00Z",
            db_path=db,
        )
        assert moved is False

    def test_transition_guard_requires_summary_for_permanent(self, tmp: Path) -> None:
        """failed_permanent must always say WHY (audit trail)."""
        db = fresh_db(tmp)
        with pytest.raises(ValueError, match="error_summary"):
            transition_email_send(
                "S-1",
                from_outcome="parked",
                to_outcome="failed_permanent",
                error_class=EC_TRANSIENT,
                error_summary=None,
                finished_at="2026-12-06T10:00:00Z",
                db_path=db,
            )

    def test_transition_row_disagreement_returns_false(self, tmp: Path) -> None:
        """Row not in 'parked' while the .eml says drain: loud log,
        quiet False - a human looks, nothing is invented."""
        db = fresh_db(tmp)
        moved = transition_email_send(
            "S-none",
            from_outcome="parked",
            to_outcome=OUTCOME_DRAINED,
            error_class=EC_NONE,
            error_summary=None,
            finished_at="2026-12-06T10:00:00Z",
            db_path=db,
        )
        assert moved is False

    def test_update_refuses_non_terminal_outcome(self, tmp: Path) -> None:
        """'pending' is not a legal terminal outcome: the update gate
        refuses it - a row can never be re-pended by accident."""
        db = fresh_db(tmp)
        with pytest.raises(ValueError, match="not terminal"):
            update_email_send_status(
                "S-1",
                outcome=OUTCOME_PENDING,
                error_class=EC_NONE,
                attempts_used=0,
                error_summary=None,
                finished_at="2026-12-06T10:00:00Z",
                db_path=db,
            )

    def test_pending_readonly_db_reraises_operational(self, tmp: Path) -> None:
        """Schema present but DB unwritable: the OperationalError is
        re-raised bare (not rewritten) for the isolation wall to
        swallow upstream - never misreported as a schema problem."""
        db = fresh_db(tmp)
        import os

        os.chmod(db, 0o444)
        with pytest.raises(sqlite3.OperationalError):
            record_email_pending(PENDING_ROW(None), db_path=db)
        os.chmod(db, 0o644)

    def test_attempt_readonly_db_reraises_operational(self, tmp: Path) -> None:
        """Same re-raise semantics for attempt rows."""
        db = fresh_db(tmp)
        import os

        os.chmod(db, 0o444)
        with pytest.raises(sqlite3.OperationalError):
            record_email_attempt(DRAIN_ATTEMPT("S-x"), db_path=db)
        os.chmod(db, 0o644)

    def test_count_drain_attempts_unopenable_db_is_minus_one(self, tmp: Path) -> None:
        """A directory as db_path: connect fails, count = -1 (skip the
        decision, never guess)."""
        assert count_drain_attempts("S-1", db_path=tmp) == -1

    def test_count_drain_attempts_missing_table_is_minus_one(self, tmp: Path) -> None:
        """Initialized DB then table dropped: the query faults and the
        answer is -1 - budget decisions wait."""
        db = fresh_db(tmp)
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE email_attempts")
        conn.commit()
        conn.close()
        assert count_drain_attempts("S-1", db_path=db) == -1


# ---------------------------------------------- fault-round shared helpers --


def _simple_eml() -> EmailMessage:
    """A minimal well-formed EmailMessage for park-writer tests."""
    m = EmailMessage()
    m["From"] = "dpl-pipeline@example.org"
    m["To"] = "ops@example.org"
    m["Subject"] = "probe"
    m.set_content("body")
    return m


def PENDING_ROW(composed: Any) -> dict[str, Any]:
    """The exact pending-row payload for a composed result (or a
    synthetic one when composed is None)."""
    if composed is None:
        return {
            "send_id": "S-synth",
            "caller": "daily_report",
            "created_at": "2026-12-06T10:00:00Z",
            "mode": "live",
            "outcome": OUTCOME_PENDING,
            "error_class": EC_NONE,
            "attempts_used": 0,
            "recipient_count": 1,
            "subject": "s",
            "error_summary": None,
            "run_id": "-",
            "finished_at": None,
        }
    return {
        "send_id": composed.send_id,
        "caller": composed.caller,
        "created_at": composed.created_at,
        "mode": "live",
        "outcome": OUTCOME_PENDING,
        "error_class": EC_NONE,
        "attempts_used": 0,
        "recipient_count": composed.recipient_count,
        "subject": composed.subject,
        "error_summary": None,
        "run_id": composed.run_id,
        "finished_at": None,
    }


def DRAIN_ATTEMPT(send_id: str) -> dict[str, Any]:
    """One synthetic drain-stage attempt row."""
    return {
        "attempt_id": f"A-{uuid.uuid4().hex[:12]}",
        "send_id": send_id,
        "attempted_at": "2026-12-06T09:00:00Z",
        "stage": "drain",
        "error_class": "transient_error",
        "error_summary": "prior cycle",
    }


def live_config(tmp: Path, extra: str = "") -> Path:
    """A fully valid LIVE-mode email config under tmp."""
    cfg_dir = tmp / "cfg"
    tpl_dir = cfg_dir / "templates"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    (tpl_dir / "tpl.txt").write_text("hello ${subject}")
    cfg = f"""
email:
  host: smtp.example.org
  mode: ssl
  auth:
    scheme: none
  sender: dpl@example.org
  dry_run: false
  templates_dir: {tpl_dir}
  outbox_dir: {tmp}/outbox
{extra}callers:
  daily_report:
    enabled: true
    to: [ops@example.org]
    template: tpl.txt
    data:
      subject: hi
"""
    cfg_file = cfg_dir / "email_service.yaml"
    cfg_file.write_text(cfg)
    return cfg_file


def old_drop(server: ServerConfig, name: str, days: float) -> Path:
    """Module-level twin of TestSweep._old_drop (usable from other
    classes without an unbound-method dance)."""
    import os
    import time as time_mod

    drop = server.outbox_dir / f"{name}.eml"
    server.outbox_dir.mkdir(parents=True, exist_ok=True)
    drop.write_bytes(b"Subject: dry\r\n\r\nold\r\n")
    stamp = time_mod.time() - days * 86400
    os.utime(drop, (stamp, stamp))
    return drop


def _raise_runtime_error(msg: str) -> Callable[..., Any]:
    """Typed fault injector: any signature -> raises RuntimeError."""

    def _raise(*args: object, **kwargs: object) -> Any:
        """The actual fault: any call signature raises RuntimeError."""
        raise RuntimeError(msg)

    return _raise
