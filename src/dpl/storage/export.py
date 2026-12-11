"""dpl.storage.export — the operator export entry point (T-003 B-010).

The CONTROL PLANE of data export (DD-012 gate + runner; the B-009 writer
is the data plane). Everything an operator needs lives behind ONE call:

    export_dataset(table, layer="stg", load_date=None, dest_dir=..., ...)

Runner responsibilities (owner's a-e ruling, 2026-12-07):
  a. log the export start
  b. insert the exports audit row as PENDING (before the email attempt)
  c. do the job: resolve the landing location + vault day key, stream the
     source dataset through the export writer (fresh one-time password,
     printed once on the console), and attempt the audit email
  d. update the audit row to terminal (sent | parked | failed)
  e. log the email status line

Layering doctrine (owner ground-rule ruling, 2026-12-07): the writer
stays vault-blind and config-blind; THIS module is the sanctioned
reader of both (settings via dpl.env, key material via dpl.secrets
stg_keys) - the vault path already exercised nightly by stg.

The gate (R-020, DD-012): DEFAULT-DENY. resolve_export_gate() reads
storage.export_enabled / storage.export_notify_recipients through the
knob-registry-validated settings loader; the gate must be PASSED to the
runner (an unwired gate is refused - nothing silent). Enabling without
recipients is refused by name. There is no suppression key by design
(non-suppressibility, schema-audit tested).

Decoupling (DD-012 rev 2): a mail failure NEVER fails the export -
publish proceeds, the alert is never lost (bounded retries then park
live inside dpl.email; drain updates the row via mark_export_drained).
The audit row is written pending-FIRST so the durable record exists
before anything else can go wrong.

DD-011 rev 2 invariant: the one-time password never leaves the writer's
console banner - not the email, not the DB row, not any log line.
"""

from __future__ import annotations

import getpass
import hashlib
import socket
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from dpl.logging import get_run_logger
from dpl.storage.errors import SpecInvalid
from dpl.storage.reader import ParquetReader
from dpl.storage.writer import StorageWriter

__func_msg__ = {
    "name": "storage_export",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "Operator export entry point of dpl.storage:\n"
        "   gated (default-deny, settings-blessed), audited\n"
        "   (pending-first DB row + exactly-one email + log lines),\n"
        "   vault-fed (day key via stg_keys) - streaming a landing\n"
        "   dataset into a password-protected parquet export whose\n"
        "   one-time key prints once on the console"
    ),
}

log = get_run_logger("dpl.storage.export")

#: legal layers (landing layout + key resolution are stg-shaped today;
#: trf joins when its landing layer exists - refused by name for now)
_LAYERS = ("stg",)


class ExportGate:
    """Validated, opaque gate value handed by resolve_export_gate().

    Carries exactly what the runner needs: enabled flag + recipients.
    Constructed ONLY by the resolver (no public constructor surface);
    the runner refuses export work without one, so an ungated export
    cannot exist.
    """

    __slots__ = ("enabled", "recipients")

    def __init__(self, *, enabled: bool, recipients: tuple[str, ...]) -> None:
        """Stamp the validated pair (resolver-internal use)."""
        self.enabled = enabled
        self.recipients = recipients


def resolve_export_gate(
    settings_file: str | Path | None = None,
) -> ExportGate:
    """Read the export gate from settings (the sanctioned dpl.env path).

    Default-DENY: absent section / false / unreadable -> disabled. The
    knob registry + schema loader already refuse unknown keys, wrong
    types and misspellings loudly; the cross-knob rule (enabled REQUIRES
    recipients) is enforced HERE by name.
    """
    from dpl.env.environment import resolve_environment
    from dpl.env.loader import load_settings

    env = resolve_environment()
    path = (
        Path(settings_file)
        if settings_file is not None
        else env.folder / "settings.yaml"
    )
    settings: dict[str, Any] | None = load_settings(str(path))
    section: dict[str, Any] = (settings or {}).get("storage", {})
    enabled = bool(section.get("export_enabled", False))
    recipients_raw: list[Any] = list(section.get("export_notify_recipients") or [])
    recipients = tuple(str(r) for r in recipients_raw)
    if enabled and not recipients:
        raise SpecInvalid(
            f"export gate refused: storage.export_enabled is true but "
            f"storage.export_notify_recipients is empty/absent in {path}; "
            "an export cannot be enabled without its audit recipients "
            "(R-020, DD-012) - set export_notify_recipients and retry"
        )
    return ExportGate(enabled=enabled, recipients=recipients)


def _utc_now_z() -> str:
    """Canonical UTC-'Z' timestamp (history rows enforce the format)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_over_parts(dest_dir: Path, pattern: str) -> str:
    """Tamper-evidence fingerprint: SHA-256 over the published parts.

    Deterministic order (sorted names), chunked read; hashes the FILES
    as published - later, anyone can re-run sha256 over a copy and
    match or refute that it came from this export. Never content-aware
    beyond that: no parsing, no decryption.
    """
    digest = hashlib.sha256()
    for part in sorted(dest_dir.glob(pattern)):
        with open(part, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def export_dataset(
    table: str,
    *,
    connection: str,
    layer: str = "stg",
    load_date: date | None = None,
    landing_root: Path | str,
    dest_dir: Path | str,
    scratch_root: Path | str,
    gate: ExportGate,
    name_prefix: str | None = None,
    run_id: str | None = None,
    history_db: Path | str | None = None,
    email_config: Path | str | None = None,
) -> dict[str, Any]:
    """The operator export: gate -> audit row -> stream -> email -> update.

    Reads the landing dataset ``landing_root/<date>/<connection>/<table>``
    for ``load_date`` (default: today) using the VAULT day key of
    ``connection`` (stg_keys, the nightly-proven path - connection is
    the key owner, exactly as stg names it), streams it through
    StorageWriter's export mode (fresh one-time password, printed once
    to the console by the writer), then runs the a-e audit lifecycle.

    Named refusals (all before any I/O):
    - SpecInvalid: gate not enabled (default-DENY)
    - SpecInvalid: unknown layer (stg only today)
    - The writer's own export-mode refusals still apply downstream.

    Returns the writer's stats bag, enriched with export_id and
    mail_outcome. Failures inside the audit apparatus (row write,
    email attempt, status update) are LOGGED and never fatal to the
    export (isolation wall, same doctrine as the email service).
    """
    if not gate.enabled:
        raise SpecInvalid(
            "export refused: storage.export_enabled is absent/false in "
            "settings (DEFAULT-DENY, R-020/DD-012); enable it AND set "
            "storage.export_notify_recipients to export data"
        )
    if layer not in _LAYERS:
        raise SpecInvalid(
            f"export refused: unknown layer {layer!r}; legal layers: "
            f"{list(_LAYERS)} (trf joins when its landing layer exists)"
        )

    from dpl.common.contract import landing_dir
    from dpl.history.history_db import (
        record_export,
        update_export_status,
    )
    from dpl.secrets import stg_keys

    day = load_date or datetime.now(UTC).date()
    prefix = name_prefix or table
    export_id = uuid.uuid4().hex
    source = f"{layer}.{connection}.{table}"

    # resolve the SOURCE dataset (landing layout) + its vault day key
    src_dir = landing_dir(landing_root, day, connection) / table
    if not src_dir.is_dir():
        raise SpecInvalid(
            f"export refused: source dataset not found: {src_dir} "
            f"(check table/connection/load_date)"
        )
    dest = Path(dest_dir)
    stats: dict[str, Any] = {}

    # vault read FIRST: the same loud StgKeyNotFoundError stg hears on
    # a missing day key - BEFORE the pending row, so no phantom export
    # row is left behind when the source key cannot be resolved
    key_label = stg_keys.key_name(connection)
    key_material = stg_keys.get(connection, day)
    from dpl.storage.keys import EncryptionKey

    read_key = EncryptionKey(label=key_label, material=key_material)

    # (a) log line: export starting
    log.info(
        "export(%s): starting -> %s (source=%s date=%s)",
        export_id,
        dest,
        source,
        day.isoformat(),
    )

    # (b) audit row, PENDING, before the job (never lost)
    row_stamp = _utc_now_z()
    pending_row = {
        "export_id": export_id,
        "created_at": row_stamp,
        "run_id": run_id,
        "host": socket.gethostname(),
        "actor": getpass.getuser(),
        "source": source,
        "destination": str(dest),
        "format": "parquet",
        "rows": 0,
        "columns": 0,
        "file_count": 0,
        "total_bytes": 0,
        "payload_sha256": "",
        "mail_outcome": "pending",
        "mail_send_id": None,
        "drained_at": None,
    }
    try:
        record_export(pending_row, db_path=history_db)
    except Exception as exc:  # noqa: BLE001 - isolation wall: the audit row must not kill a legal export
        log.error(
            "export(%s): audit row write FAILED (%s) - export continues, "
            "row update will also be skipped",
            export_id,
            exc,
        )
        pending_row = {}  # sentinel: skip the terminal update too

    # (c) the job itself: read source -> writer export mode
    frame = ParquetReader(location=str(src_dir), key=read_key).read()
    written: dict[str, Any] = {}
    with StorageWriter(
        dest,
        export=True,
        name_prefix=prefix,
        scratch_root=scratch_root,
        run_id=run_id,
    ) as writer:
        writer.append(frame)
        written = writer.close()

    # enrich stats with forensics the writer does not know
    parts = sorted(dest.glob(f"{prefix}-*.parquet"))
    stats = dict(written)
    stats.update(
        export_id=export_id,
        rows=written.get("rows_written", 0),
        columns=frame.width,
        file_count=len(parts),
        total_bytes=sum(p.stat().st_size for p in parts),
        payload_sha256=_sha256_over_parts(dest, f"{prefix}-*.parquet"),
        mail_outcome="failed",
    )

    # update the pending row with the real forensic numbers + attempt mail
    if pending_row:
        try:
            from dpl.history.history_db import open_db as _open_db

            conn = _open_db(Path(str(history_db)))
            try:
                conn.execute(
                    "UPDATE exports SET rows=?, columns=?, file_count=?, "
                    "total_bytes=?, payload_sha256=? WHERE export_id=?",
                    (
                        stats["rows"],
                        stats["columns"],
                        stats["file_count"],
                        stats["total_bytes"],
                        stats["payload_sha256"],
                        export_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - isolation wall
            log.error("export(%s): audit row enrich FAILED (%s)", export_id, exc)

    # (c, part 2) the audit email - never fatal to the export
    mail_outcome = "failed"
    send_id: str | None = None
    try:
        from dpl.email.api import send_email

        result = send_email(
            "storage_export",
            data={
                "subject": "[dpl] data export completed",
                "export_id": export_id,
                "source": source,
                "destination": str(dest),
                "rows": stats["rows"],
                "columns": stats["columns"],
                "file_count": stats["file_count"],
                "total_bytes": stats["total_bytes"],
                "timestamp": row_stamp,
            },
            run_id=run_id or "-",
            config_path=email_config,
            db_path=Path(history_db) if history_db else None,
        )
        send_id = result.send_id
        outcome = result.outcome
        # map the email vocabulary to the exports vocabulary
        if outcome in ("sent", "drained"):
            mail_outcome = "sent"
        elif outcome == "parked":
            mail_outcome = "parked"
        else:  # failed | failed_permanent | dry_run | skipped_disabled
            mail_outcome = "failed"
    except Exception as exc:  # noqa: BLE001 - never-raises boundary, belt+braces
        log.error("export(%s): audit email attempt FAILED (%s)", export_id, exc)
    stats["mail_outcome"] = mail_outcome

    # (d) update the audit row to terminal
    if pending_row:
        try:
            update_export_status(
                export_id,
                mail_outcome,
                mail_send_id=send_id,
                db_path=history_db,
            )
        except Exception as exc:  # noqa: BLE001 - isolation wall
            log.error(
                "export(%s): audit row terminal update FAILED (%s)",
                export_id,
                exc,
            )

    # (e) log line: email status
    log.info(
        "export(%s): audit email %s (send_id=%s)",
        export_id,
        mail_outcome,
        send_id or "-",
    )
    return stats
