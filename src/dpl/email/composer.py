# dpl/email/composer.py
"""Message composition: MIME assembly, gates, dry-run outbox (stage 4c).

Responsibilities (and nothing else):
  - render the caller's template with reserved keys stamped at the
    compose-time clock tick (send_id, generated_at, caller)
  - build the MIME message through email.message.EmailMessage ONLY -
    no string-built headers anywhere
  - SUBJECT: comes from the merged data key 'subject' (a scalar like
    any other), then sanitized - every control char/newline replaced
    before it touches a header (header injection impossible by
    construction)
  - BCC: envelope-only. Addresses ride in envelope_recipients; the
    message headers carry To/Cc but never Bcc
  - ATTACHMENTS: existence, extension whitelist and total-size cap all
    enforced BEFORE any content is read and before any socket exists.
    One bad attachment fails the WHOLE send - no silent partial
    reports (agreed 'fail loudly' ruling)
  - DRY-RUN: terminal - writes the complete message as <send_id>.eml
    into the outbox dir (openable in any mail client), logs a masked
    summary, returns outcome=dry_run
  - LIVE: returns outcome=composed with the message attached; the
    transport stage (4d) finalizes to sent and records history

finished_at doctrine (ratified 2026-11-11): every TERMINAL outcome
stamped at resolution - dry_run successes and all compose failures
get finished_at=now_utc_z(); a live composed result keeps None
because it is not terminal yet (transport stamps it).

compose_email NEVER raises: every fault, including internal bugs,
becomes a failed SendResult (failure-isolation rule).
"""

from __future__ import annotations

import html
import mimetypes
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

from dpl.common.paths import get_project_root
from dpl.common.timefmt import now_utc_z
from dpl.email.config import CallerConfig, ServerConfig
from dpl.email.result import (
    EC_BAD_ATTACHMENT,
    EC_BAD_SUBJECT,
    EC_BAD_TEMPLATE,
    EC_INTERNAL,
    EC_NONE,
    EC_OUTBOX,
    OUTCOME_COMPOSED,
    OUTCOME_DRY_RUN,
    OUTCOME_FAILED,
    SendResult,
)
from dpl.email.template import (
    PLACEHOLDER_RE,
    TemplateError,
    render_template,
    stamp_reserved,
)
from dpl.logging import get_run_logger

log = get_run_logger("dpl.email.compose")

PROJECT_ROOT = get_project_root()
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class _Fault(Exception):
    """Internal only: carries an error_class + summary to the boundary."""

    def __init__(self, error_class: str, summary: str) -> None:
        """Store the classified error class alongside the message."""
        super().__init__(summary)
        self.error_class = error_class
        self.summary = summary


def _new_send_id() -> str:
    """Fresh send id: S- prefix + 12 hex chars (log-safe, unique enough)."""
    return f"S-{uuid.uuid4().hex[:12]}"


def _sanitize_subject(value: object) -> str:
    """Plain-text-forever rule for subjects: control chars and newlines
    become spaces, runs collapse, ends trim. Injection impossible."""
    text = re.sub(_CONTROL_RE, " ", str(value))
    return re.sub(r" {2,}", " ", text).strip()


def _resolve_path(path_str: str) -> Path:
    """Resolve relative paths against the project root."""
    p = Path(path_str)
    return p if p.is_absolute() else PROJECT_ROOT / p


def _gather_attachments(caller: CallerConfig, server: ServerConfig) -> list[Path]:
    """Validate every attachment BEFORE reading anything; one fault
    aborts the whole send (fail-loudly, no partial reports)."""
    paths: list[Path] = []
    total = 0
    cap_bytes = int(server.max_attach_mb * 1024 * 1024)
    for raw in caller.attachments:
        p = _resolve_path(raw)
        if not p.is_file():
            raise _Fault(
                EC_BAD_ATTACHMENT, f"attachment not found: {raw!r} (resolved {p})"
            )
        ext = p.suffix.lower().lstrip(".")
        if ext not in server.attach_extensions:
            raise _Fault(
                EC_BAD_ATTACHMENT,
                f"attachment {p.name!r}: extension {ext!r} is not in "
                f"the whitelist {tuple(server.attach_extensions)}",
            )
        size = p.stat().st_size
        total += size
        if total > cap_bytes:
            raise _Fault(
                EC_BAD_ATTACHMENT,
                f"attachments exceed the configured cap "
                f"{server.max_attach_mb} MB "
                f"({total} bytes with {p.name!r})",
            )
        paths.append(p)
    return paths


def _build_message(
    server: ServerConfig,
    caller: CallerConfig,
    subject: str,
    body: str,
    html_body: str | None,
    attachments: list[Path],
) -> EmailMessage:
    """Build the EmailMessage: headers, bodies, Bcc handling."""
    msg = EmailMessage()
    msg["From"] = server.sender
    msg["To"] = ", ".join(caller.to)
    if caller.cc:
        msg["Cc"] = ", ".join(caller.cc)
    # NOTE: no Bcc header, ever - BCC rides in the envelope only.
    msg["Subject"] = subject
    msg["Date"] = format_datetime(datetime.now(UTC), usegmt=True)
    msg["Auto-Submitted"] = "auto-generated"  # RFC 3834
    msg["X-dpl-Send-ID"] = "<filled by caller>"  # replaced below
    msg.set_content(body, subtype="plain", charset="utf-8")
    if html_body is not None:
        # multipart/alternative: plain twin LAST in preference, both
        # in one envelope. Clients that render HTML show the styled
        # view; everything else falls back to plain invisibly.
        msg.add_alternative(html_body, subtype="html", charset="utf-8")
    for p in attachments:
        ctype, _ = mimetypes.guess_type(p.name)
        maintype, _, subtype = (ctype or "application/octet-stream").partition("/")
        with open(p, "rb") as fh:
            payload = fh.read()
        msg.add_attachment(
            payload,
            maintype=maintype,
            subtype=subtype or "octet-stream",
            filename=p.name,
        )
    return msg


def _write_outbox(msg: EmailMessage, send_id: str, outbox_dir: Path) -> None:
    """Write a dry-run .eml artifact into the outbox.

    Raises _Fault(EC_OUTBOX) on OSError (destination unwritable) — the
    compose boundary catches it and converts it to a terminal failed
    SendResult (compose_email never raises outward).
    """
    try:
        outbox_dir.mkdir(parents=True, exist_ok=True)
        dest = outbox_dir / f"{send_id}.eml"
        with open(dest, "wb") as fh:
            fh.write(msg.as_bytes())
        log.info("dry-run: message written to %s", dest)
    except OSError as exc:
        raise _Fault(
            EC_OUTBOX, f"cannot write dry-run .eml to {outbox_dir}: {exc}"
        ) from exc


PARKED_SUBDIR = "parked"
FAILED_SUBDIR = "failed"


def _parked_subdir(outbox_dir: Path, subdir: str) -> Path:
    """Sanctioned park destinations: <outbox>/parked and <outbox>/failed
    (B-008 owner ruling). Reuses the dry-run outbox mechanics; only the
    destination subdir differs."""
    dest = outbox_dir / subdir
    dest.mkdir(parents=True, exist_ok=True)
    return dest


def write_parked_eml(
    msg: EmailMessage,
    send_id: str,
    outbox_dir: Path,
    subdir: str,
) -> Path | None:
    """Write one .eml into parked/ or failed/ (B-008).

    Reuses the exact _write_outbox mechanics (mkdir parents, wb write,
    OSError -> EC_OUTBOX fault). The message carries a temporary
    X-dpl-Envelope-To header holding the FULL envelope (To+Cc+Bcc);
    drain strips it before any SMTP transaction, so the no-Bcc-in-
    visible-headers doctrine is preserved on the wire while the parked
    artifact on the same trust domain as logs keeps envelope fidelity.

    Returns the written path; None when the write failed (the caller
    decides whether parking is load-bearing - a park failure during a
    transport failure never masks the send result).
    """
    if subdir not in (PARKED_SUBDIR, FAILED_SUBDIR):
        raise ValueError(
            f"write_parked_eml: subdir must be {PARKED_SUBDIR!r} or "
            f"{FAILED_SUBDIR!r}, got {subdir!r}"
        )
    try:
        dest = _parked_subdir(outbox_dir, subdir) / f"{send_id}.eml"
        with open(dest, "wb") as fh:
            fh.write(msg.as_bytes())
        log.info("parked: message written to %s", dest)
        return dest
    except OSError as exc:
        log.error(
            "cannot write parked .eml for send_id=%s to %s/%s: %s "
            "(send outcome unchanged; park lost)",
            send_id,
            outbox_dir,
            subdir,
            exc,
        )
        return None


def compose_email(
    server: ServerConfig,
    caller: CallerConfig,
    data: Mapping[str, object] | None,
    run_id: str = "-",
) -> SendResult:
    """Compose one email for one caller. Never raises.

    data merges OVER the caller config's static `data` (call-time wins).
    The merged mapping must carry a scalar 'subject'; all ${placeholders}
    the template declares must resolve. Returns OUTCOME_COMPOSED (live)
    or OUTCOME_DRY_RUN (+ .eml in the outbox), or OUTCOME_FAILED with
    a precise error_class. finished_at is stamped on every terminal
    outcome here; a live composed result carries finished_at=None.
    """
    send_id = _new_send_id()
    created_at = now_utc_z()
    recipient_count = len(caller.to) + len(caller.cc) + len(caller.bcc)
    mode = "dry_run" if server.dry_run else "live"

    def fail(error_class: str, summary: str) -> SendResult:
        """Log + build the terminal failed compose result (never raises)."""
        log.warning(
            "compose failed (caller=%s, send_id=%s): %s", caller.name, send_id, summary
        )
        return SendResult(
            send_id=send_id,
            caller=caller.name,
            created_at=created_at,
            mode=mode,
            outcome=OUTCOME_FAILED,
            error_class=error_class,
            attempts_used=0,
            recipient_count=recipient_count,
            subject="",
            error_summary=summary,
            run_id=run_id,
            message=None,
            envelope_recipients=(),
            finished_at=now_utc_z(),
        )  # compose failure IS terminal

    try:
        if data is None:
            data = {}  # no call-time values: caller config data only
        elif not isinstance(data, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance] - runtime defense-in-depth for untyped callers; statically always-Mapping by design
            # defense-in-depth on a public API (G1-HEALTH-002): without
            # this guard a non-Mapping lands in the broad boundary as
            # 'unexpected TypeError' instead of this precise fault
            raise _Fault(
                EC_INTERNAL,
                "data must be a mapping (key -> value) or None; got "
                f"{type(data).__name__} - fix the caller's send call",
            )
        merged: dict[str, object] = {**caller.data, **data}
        reserved = stamp_reserved(caller.name, send_id, created_at)

        template_text = caller.template_path.read_text(encoding="utf-8")
        body = render_template(template_text, merged, reserved)
        html_body: str | None = None
        if caller.use_html:
            twin = caller.template_path.with_suffix(".html")
            if twin.exists():
                # Values re-rendered ESCAPED for the HTML view: a data
                # value like '<script>' displays as text, never
                # executes. Template markup stays raw (it IS the view).
                # Uniform, mechanical, never conditional - 'smart'
                # escaping is where vulnerabilities come from.
                html_body = render_template(
                    twin.read_text(encoding="utf-8"),
                    {k: html.escape(str(v)) for k, v in merged.items()},
                    {k: html.escape(v) for k, v in reserved.items()},
                )
            else:
                # Soft fallback (ratified): cosmetic twin missing must
                # never silence a send - especially not run_failed.
                log.warning(
                    "caller=%s wants html but twin %s missing - sending plain fallback",
                    caller.name,
                    twin.name,
                )

        if "subject" not in merged:
            raise _Fault(
                EC_BAD_SUBJECT,
                "merged data must carry a 'subject' value "
                "(add it to the caller config 'data' or the "
                "send call)",
            )
        subject = _sanitize_subject(merged["subject"])
        if not subject:
            raise _Fault(EC_BAD_SUBJECT, "subject is empty after sanitizing")

        attachments = _gather_attachments(caller, server)
        msg = _build_message(server, caller, subject, body, html_body, attachments)
        del msg["X-dpl-Send-ID"]  # placeholder replaced atomically
        msg["X-dpl-Send-ID"] = send_id
        envelope = tuple(caller.to) + tuple(caller.cc) + tuple(caller.bcc)

        if server.dry_run:
            _write_outbox(msg, send_id, server.outbox_dir)
            log.info(
                "dry-run complete: caller=%s send_id=%s recipients=%d subject=%r",
                caller.name,
                send_id,
                recipient_count,
                subject,
            )
            return SendResult(
                send_id=send_id,
                caller=caller.name,
                created_at=created_at,
                mode=mode,
                outcome=OUTCOME_DRY_RUN,
                error_class=EC_NONE,
                attempts_used=1,
                recipient_count=recipient_count,
                subject=subject,
                error_summary=None,
                run_id=run_id,
                message=None,
                envelope_recipients=envelope,
                finished_at=now_utc_z(),
            )  # dry-run IS terminal

        log.info(
            "composed: caller=%s send_id=%s recipients=%d attachments=%d",
            caller.name,
            send_id,
            recipient_count,
            len(attachments),
        )
        return SendResult(
            send_id=send_id,
            caller=caller.name,
            created_at=created_at,
            mode=mode,
            outcome=OUTCOME_COMPOSED,
            error_class=EC_NONE,
            attempts_used=0,
            recipient_count=recipient_count,
            subject=subject,
            error_summary=None,
            run_id=run_id,
            message=msg,
            envelope_recipients=envelope,
            finished_at=None,
        )  # not terminal until transport

    except _Fault as fault:
        return fail(fault.error_class, fault.summary)
    except TemplateError as exc:
        detail = "; ".join(str(exc).split("; "))[:300]
        return fail(EC_BAD_TEMPLATE, detail)
    except OSError as exc:
        return fail(EC_BAD_TEMPLATE, f"template unreadable at compose time: {exc}")
    except Exception as exc:  # broad by design: never-raises boundary
        log.exception("internal compose error (send_id=%s)", send_id)
        return fail(EC_INTERNAL, f"unexpected {type(exc).__name__}: {exc}")


def extract_placeholders(text: str) -> tuple[str, ...]:
    """Convenience for tests/tools: ordered unique placeholders in a
    template text (same grammar as config.py's loader)."""
    seen: list[str] = []
    for ph in PLACEHOLDER_RE.findall(text):
        if ph not in seen:
            seen.append(ph)
    return tuple(seen)


__all__ = [
    "compose_email",
    "extract_placeholders",
    "write_parked_eml",
]
