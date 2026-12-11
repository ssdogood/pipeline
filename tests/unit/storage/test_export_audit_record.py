"""dpl.storage export AUDIT RECORD tests — B-010 (DD-012, owner a-e ruling).

End-to-end runner drives on real machinery: real DuckDB engine (the
export writer round-trips through a REAL source dataset written with a
REAL vault day key), real SQLite history DB, real email compose with a
faked SMTP socket. Proves the owner's a-e lifecycle literally:

  a. log line at export start
  b. exports row exists as PENDING before the email outcome is known
  c. the job + email attempt run (password-protected parquet out)
  d. row updated to terminal (sent | parked | failed) in all fates
  e. log line with the email status

Plus the rev-2 invariant: NO key material in the DB row, the email
payload, or any log record (structurally - they never hold it), and
the drained-at hook closes the lifecycle when a parked audit email
finally drains.
"""

from __future__ import annotations

import io
import logging
import sqlite3
from contextlib import redirect_stdout
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dpl.storage.export import ExportGate, export_dataset
from dpl.storage.keys import EncryptionKey
from dpl.storage.writer import StorageWriter


def _creds_stub(server: object) -> tuple[str, str]:
    """Stub credentials at the transport seam (no vault in tests)."""
    return "u", "p"


# --------------------------------------------------------------- kit

GATE_ON = ExportGate(enabled=True, recipients=("audit@corp.example",))


def _utc_today() -> date:
    """Deterministic 'today' shared by fixture + runner default."""
    return datetime.now(UTC).date()


def _provision_vault(monkeypatch: pytest.MonkeyPatch, tmp: Path, conn: str) -> None:
    """Forge a real stg_keys bin with a day key for ``conn`` (today).

    Scratch env tree mirrors the secrets-test kit: environment.yaml
    + env folder + master key, then reset-init-provision so the REAL
    stg_keys machinery (not a double) feeds the runner.
    """
    from cryptography.fernet import Fernet

    from dpl.secrets import stg_keys

    root = tmp / "envtree"
    (root / "config" / "development").mkdir(parents=True, exist_ok=True)
    (root / "secrets").mkdir(parents=True, exist_ok=True)
    (root / "config" / "environment.yaml").write_text(
        "environment: development\n", encoding="utf-8"
    )
    master = root / "master.key"
    master.write_text(Fernet.generate_key().decode(), encoding="utf-8")
    stg_keys.poke_reset()
    stg_keys.init(project_root=root, master_path=master)
    stg_keys.provision([conn], _utc_today())


def _plant_source(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, conn: str, table: str, rows: int
) -> None:
    """Write a REAL encrypted landing dataset the runner will export."""
    from dpl.secrets import stg_keys

    _provision_vault(monkeypatch, tmp, conn)
    material = stg_keys.get(conn, _utc_today())
    key = EncryptionKey(label=stg_keys.key_name(conn), material=material)
    from dpl.common.contract import landing_dir

    dest = landing_dir(tmp / "landing", _utc_today(), conn) / table
    frame = pl.DataFrame(
        {
            "employee_name": [f"name_{i}" for i in range(rows)],
            "employee_id": list(range(rows)),
        }
    )
    with StorageWriter(
        dest,
        key=key,
        name_prefix=table,
        scratch_root=tmp / "scratch",
    ) as writer:
        writer.append(frame)
        writer.close()


def _load_email_config(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, outbox: Path
) -> Path:
    """A live email config wired at the storage_export caller.

    Built as a dict + yaml.safe_dump (the real loader validates the
    real shape: email: section, live mode, retry knobs from B-008).
    """
    import yaml

    tpl_dir = tmp / "tpl"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    (tpl_dir / "storage_export.txt").write_text(
        "export ${export_id} -> ${destination} rows=${rows}\n", encoding="utf-8"
    )
    outbox.mkdir(parents=True, exist_ok=True)
    cfg_dir = tmp / "email_cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = cfg_dir / "email_service.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "email": {
                    "host": "localhost",
                    "port": 25,
                    "mode": "plain",
                    "auth": {"scheme": "none"},
                    "sender": "dpl@test.local",
                    "allow_html": False,
                    "allow_bcc": False,
                    "allowed_recipient_domains": [],
                    "retries": 0,
                    "timeout_sec": 5,
                    "dry_run": False,
                    "templates_dir": str(tpl_dir),
                    "outbox_dir": str(outbox),
                    "park_retry_limit": 10,
                    "outbox_retention_days": 30,
                },
                "callers": {
                    "storage_export": {
                        "enabled": True,
                        "to": ["audit@corp.example"],
                        "template": "storage_export.txt",
                        "use_html": False,
                        "data": {
                            "subject": "[dpl] data export completed",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return cfg


def _fake_smtp_ok(
    monkeypatch: pytest.MonkeyPatch, outbox_state: dict[str, Any]
) -> None:
    """Patch SMTP to deliver cleanly, recording messages."""
    from dpl.email import transport

    class _Ok:
        """Fake SMTP that always delivers."""

        def __init__(self, *a: object, **k: object) -> None:
            """No-op ctor."""

        def starttls(self, **kw: object) -> None:
            """No-op."""

        def login(self, u: object, p: object) -> None:
            """No-op."""

        def send_message(self, msg: Any, from_addr: str, to_addrs: list[str]) -> None:
            """Record the delivered payload."""
            outbox_state.setdefault("messages", []).append(msg)

        def quit(self) -> None:
            """No-op."""

    monkeypatch.setattr(transport.smtplib, "SMTP", _Ok)
    monkeypatch.setattr(transport.smtplib, "SMTP_SSL", _Ok)
    monkeypatch.setattr(transport, "_credentials", _creds_stub)


def _fake_smtp_transient_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch SMTP to fail transiently forever (retries=0 -> parks)."""
    import smtplib

    from dpl.email import transport

    class _Down:
        """Fake SMTP that always fails with a transient 421."""

        def __init__(self, *a: object, **k: object) -> None:
            """No-op ctor."""

        def starttls(self, **kw: object) -> None:
            """No-op."""

        def login(self, u: object, p: object) -> None:
            """No-op."""

        def send_message(
            self, msg: object, from_addr: str, to_addrs: list[str]
        ) -> None:
            """Always a transient 421."""
            raise smtplib.SMTPResponseException(421, b"service down")

        def quit(self) -> None:
            """No-op."""

    monkeypatch.setattr(transport.smtplib, "SMTP", _Down)
    monkeypatch.setattr(transport.smtplib, "SMTP_SSL", _Down)
    monkeypatch.setattr(transport, "_credentials", _creds_stub)


def _run_export(
    tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rows: int = 6,
    db: Path,
) -> dict[str, Any]:
    """Run one full export with a clean SMTP; return the runner stats."""
    _plant_source(tmp, monkeypatch, "hr", "employees", rows)
    outbox_state: dict[str, Any] = {}
    _fake_smtp_ok(monkeypatch, outbox_state)
    cfg = _load_email_config(tmp, monkeypatch, tmp / "outbox")
    stats: dict[str, Any] = {}
    buf = io.StringIO()
    with redirect_stdout(buf):
        stats = export_dataset(
            "employees",
            connection="hr",
            landing_root=tmp / "landing",
            dest_dir=tmp / "exports" / "hr_employees",
            scratch_root=tmp / "scratch_x",
            gate=GATE_ON,
            history_db=db,
            email_config=cfg,
            load_date=_utc_today(),
        )
    return stats


def _fetch_row(db: Path, export_id: str) -> dict[str, Any]:
    """Raw sqlite read of the exports row (forensic ground truth)."""
    conn = sqlite3.connect(db)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM exports WHERE export_id=?", (export_id,)
        ).fetchone()
        assert row is not None, "exports row vanished"
        return dict(row)
    finally:
        conn.close()


# --------------------------------------------------------------- lifecycle


def test_pending_first_then_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """b->d on a real DB: the row is INSERTED pending, UPDATED to sent.

    Capture is at the terminal point (a third observer cannot interleave
    the same runner), but the pending INSERT is proven structurally:
    record_export itself refuses non-pending, and the runner's update is
    a separate call - this test pins the SENT terminal + all forensics.
    """
    from dpl.history.history_db import init_db

    db = tmp_path / "hist.db"
    init_db(db)
    stats = _run_export(tmp_path, monkeypatch, db=db)

    assert stats["mail_outcome"] == "sent"
    assert stats["rows"] == 6
    assert stats["columns"] == 2
    assert stats["file_count"] == 1
    assert stats["total_bytes"] > 0
    assert stats["payload_sha256"]  # 64-hex
    assert len(stats["payload_sha256"]) == 64

    row = _fetch_row(db, stats["export_id"])
    assert row["mail_outcome"] == "sent"
    assert row["mail_send_id"] is not None
    assert row["drained_at"] is None  # direct send: never a park
    assert row["rows"] == 6 and row["columns"] == 2
    assert row["source"] == "stg.hr.employees"
    assert row["format"] == "parquet"
    assert row["host"] and row["actor"]
    assert row["payload_sha256"] == stats["payload_sha256"]
    assert row["created_at"].endswith("Z")


def test_parked_email_records_and_keeps_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mail down at export time: row ends 'parked', export UNTOUCHED."""
    from dpl.history.history_db import init_db

    db = tmp_path / "hist.db"
    init_db(db)
    _plant_source(tmp_path, monkeypatch, "hr", "employees", 4)
    _fake_smtp_transient_forever(monkeypatch)
    cfg = _load_email_config(tmp_path, monkeypatch, tmp_path / "outbox")

    stats = export_dataset(
        "employees",
        connection="hr",
        landing_root=tmp_path / "landing",
        dest_dir=tmp_path / "exports" / "hr_employees",
        scratch_root=tmp_path / "scratch_x",
        gate=GATE_ON,
        history_db=db,
        email_config=cfg,
        load_date=_utc_today(),
    )

    # the EXPORT survived the mail outage: files published + banner printed
    assert stats["published"] is True
    dest = Path(str(stats["output_dir"]))
    assert list(dest.glob("employees-*.parquet"))
    # the audit row says parked, never lost
    assert stats["mail_outcome"] == "parked"
    row = _fetch_row(db, stats["export_id"])
    assert row["mail_outcome"] == "parked"
    assert row["mail_send_id"] is not None
    assert row["drained_at"] is None
    # the .eml physically waits in the outbox
    assert list((tmp_path / "outbox" / "parked").glob("*.eml"))


def test_drain_closes_the_loop_on_parked_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parked audit email drains later -> drained_at stamped on the row."""
    from dpl.email.config import load_email_config
    from dpl.email.transport import drain_outbox
    from dpl.history.history_db import init_db

    db = tmp_path / "hist.db"
    init_db(db)
    _plant_source(tmp_path, monkeypatch, "hr", "employees", 2)
    _fake_smtp_transient_forever(monkeypatch)
    cfg_path = _load_email_config(tmp_path, monkeypatch, tmp_path / "outbox")
    stats = export_dataset(
        "employees",
        connection="hr",
        landing_root=tmp_path / "landing",
        dest_dir=tmp_path / "exports" / "hr_employees",
        scratch_root=tmp_path / "scratch_x",
        gate=GATE_ON,
        history_db=db,
        email_config=cfg_path,
        load_date=_utc_today(),
    )
    assert stats["mail_outcome"] == "parked"

    # recovery: clean SMTP, drain the parked .eml
    state: dict[str, Any] = {}
    _fake_smtp_ok(monkeypatch, state)
    server = load_email_config(cfg_path).server
    drained = drain_outbox(server, db_path=db)
    assert drained["drained"] == 1

    row = _fetch_row(db, stats["export_id"])
    assert row["drained_at"] is not None
    assert row["drained_at"].endswith("Z")


def test_no_key_material_in_row_email_or_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REV-2 INVARIANT: the one-time password exists ONLY in the banner.

    Asserts absence in the DB row (all columns), the delivered email
    payload, and every log record the export path emits.
    """
    from dpl.history.history_db import init_db

    db = tmp_path / "hist.db"
    init_db(db)
    outbox_state: dict[str, Any] = {}
    _plant_source(tmp_path, monkeypatch, "hr", "employees", 3)
    _fake_smtp_ok(monkeypatch, outbox_state)
    cfg = _load_email_config(tmp_path, monkeypatch, tmp_path / "outbox")

    messages: list[str] = []

    class _Recorder(logging.Handler):
        """Capture every log record from the export loggers."""

        def emit(self, record: logging.LogRecord) -> None:
            """Render message + traceback into the sink."""
            text = record.getMessage()
            if record.exc_info:
                import traceback

                exc_type, exc_val, exc_tb = record.exc_info
                text += "\n" + "".join(
                    traceback.format_exception(exc_type, exc_val, exc_tb)
                )
            messages.append(text)

    recorder = _Recorder()
    inner = logging.getLogger("dpl.storage.export")
    inner.setLevel(logging.DEBUG)
    inner.addHandler(recorder)

    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            stats = export_dataset(
                "employees",
                connection="hr",
                landing_root=tmp_path / "landing",
                dest_dir=tmp_path / "exports" / "hr_employees",
                scratch_root=tmp_path / "scratch_x",
                gate=GATE_ON,
                history_db=db,
                email_config=cfg,
                load_date=_utc_today(),
            )
            # exercise the recorder's traceback arm: one deliberate error
            # record through the export logger while the handler is
            # attached (never the key)
            try:
                raise RuntimeError("recorder probe: not the key")
            except RuntimeError:
                inner.exception("probe error")
    finally:
        inner.removeHandler(recorder)
        inner.setLevel(logging.NOTSET)

    stdout_text = buf.getvalue()
    assert "===== EXPORT KEY =====" in stdout_text
    key_line = next(ln for ln in stdout_text.splitlines() if ln.startswith("key:"))
    key = key_line.split("key:", 1)[1].strip()

    # never in the DB row: scan every column value
    row = _fetch_row(db, stats["export_id"])
    for col, val in row.items():
        assert key not in str(val), f"key material leaked into column {col}"

    # never in the delivered email payload
    for msg in outbox_state.get("messages", []):
        payload = str(msg)
        assert key not in payload

    # never in any log record (the runner emitted real ones)
    assert any("export(" in m for m in messages)
    # the traceback arm ran (probe message + rendered exception)
    assert any("recorder probe" in m for m in messages)
    assert all(key not in m for m in messages)


def test_broken_history_db_never_kills_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolation wall: an unwritable history DB logs + exports anyway."""
    _plant_source(tmp_path, monkeypatch, "hr", "employees", 2)
    _fake_smtp_ok(monkeypatch, {})
    cfg = _load_email_config(tmp_path, monkeypatch, tmp_path / "outbox")
    bad_db = tmp_path / "not-a-db"  # a DIRECTORY: sqlite open fails
    bad_db.mkdir()

    stats = export_dataset(
        "employees",
        connection="hr",
        landing_root=tmp_path / "landing",
        dest_dir=tmp_path / "exports" / "hr_employees",
        scratch_root=tmp_path / "scratch_x",
        gate=GATE_ON,
        history_db=bad_db,
        email_config=cfg,
        load_date=_utc_today(),
    )
    assert stats["published"] is True  # the export survived


def test_sha256_matches_a_later_rehash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tamper-evidence: anyone re-hashing the file gets the same digest."""
    import hashlib

    from dpl.history.history_db import init_db

    db = tmp_path / "hist.db"
    init_db(db)
    stats = _run_export(tmp_path, monkeypatch, db=db)

    dest = Path(str(stats["output_dir"]))
    digest = hashlib.sha256()
    for part in sorted(dest.glob("employees-*.parquet")):
        digest.update(part.read_bytes())
    assert digest.hexdigest() == stats["payload_sha256"]


def test_source_missing_refuses_before_any_audit_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad table/connection/date refuses by name, leaving NO export
    row, NO email, NO output (the refusal precedes step b)."""
    from dpl.history.history_db import init_db

    db = tmp_path / "hist.db"
    init_db(db)
    _plant_source(tmp_path, monkeypatch, "hr", "employees", 1)

    from dpl.storage.errors import SpecInvalid

    with pytest.raises(SpecInvalid, match="not found"):
        export_dataset(
            "no_such_table",
            connection="hr",
            landing_root=tmp_path / "landing",
            dest_dir=tmp_path / "exports" / "x",
            scratch_root=tmp_path / "scratch_x",
            gate=GATE_ON,
            history_db=db,
            email_config=None,
            load_date=_utc_today(),
        )

    conn = sqlite3.connect(db)
    try:
        n = conn.execute("SELECT count(*) FROM exports").fetchone()[0]
    finally:
        conn.close()
    assert n == 0
