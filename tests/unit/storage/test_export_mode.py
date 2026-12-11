"""dpl.storage export mode tests — B-009 (DD-011 rev. 2, R-019).

Proves the export contract end to end:
- export=True publishes PASSWORD-PROTECTED parquet that round-trips
  with the key captured from the one-time stdout delivery
- the key is printed exactly once, to stdout, and NEVER through the
  logging framework (no key material may enter any log channel,
  NFR-002)
- unencrypted export is refused by name (no override flag exists)
- a caller-supplied key in export mode is refused by name (export
  owns keygen; a caller key would print to console — vault doctrine)
- two exports produce DISTINCT keys (one-time per export, never reused)
- zero-row export publishes nothing and prints no key (the key exists
  only in service of published bytes)

The B-010 gate (settings, audit email, exports DB row) is NOT here by
design — this batch proves the mode; the next batch closes the gate.
"""

from __future__ import annotations

import io
import logging
import traceback
from contextlib import redirect_stdout
from pathlib import Path

import polars as pl
import pytest

from dpl.storage import (
    EncryptionKey,
    EncryptionKeyError,
    ParquetReader,
    StorageWriter,
)


def _capture_key(stdout_text: str) -> str:
    """Extract the delivered key from the EXPORT KEY banner."""
    lines = stdout_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "===== EXPORT KEY =====":
            key_line = lines[i + 2]
            assert key_line.startswith("key:"), key_line
            return key_line.split("key:", 1)[1].strip()
    raise AssertionError(f"no EXPORT KEY banner in stdout: {stdout_text!r}")


def test_capture_key_parser_self_proof() -> None:
    """The banner extractor has teeth: stdout without a banner raises
    (covers the parser's refusal path, not just its happy path)."""
    with pytest.raises(AssertionError, match="no EXPORT KEY banner"):
        _capture_key("published fine, no banner here")


def _export_frame() -> pl.DataFrame:
    """Small deterministic frame: a VARCHAR column (verification hash
    target) plus an integer column."""
    return pl.DataFrame(
        {
            "employee_name": ["ada", "grace", "linus", "guido"],
            "employee_id": [101, 202, 303, 404],
        }
    )


def _do_export(tmp_path: Path) -> tuple[dict[str, object], str]:
    """Run one export; return (stats, delivered_key)."""
    dest = tmp_path / "exports" / "hr_sample"
    buf = io.StringIO()
    stats: dict[str, object] = {}
    with (
        redirect_stdout(buf),
        StorageWriter(
            dest,
            export=True,
            scratch_root=tmp_path / "scratch",
        ) as writer,
    ):
        writer.append(_export_frame())
        stats = writer.close()
    return stats, _capture_key(buf.getvalue())


def test_export_roundtrip_decrypts_with_printed_key(tmp_path: Path) -> None:
    """The published file decrypts with the stdout-delivered key only."""
    stats, key = _do_export(tmp_path)

    assert stats["published"] is True
    assert stats["export"] is True
    assert stats["encrypted"] is True
    assert stats["format"] == "parquet"
    assert stats["rows_written"] == 4

    dest = Path(str(stats["output_dir"]))
    parts = sorted(dest.glob("data-*.parquet"))
    assert len(parts) == 1

    # read back through the reader, exactly as an analyst would
    analyst_key = EncryptionKey(label="dpl.export", material=key)
    frame = ParquetReader(location=str(dest), key=analyst_key).read()
    assert frame.height == 4
    assert set(frame.columns) == {"employee_name", "employee_id"}
    assert frame["employee_name"].to_list() == ["ada", "grace", "linus", "guido"]

    # and the file WITHOUT the key is a named refusal — ciphertext,
    # no silent plaintext fallback
    with pytest.raises(Exception) as excinfo:
        ParquetReader(location=str(dest)).read()
    assert "key" in str(excinfo.value).lower()


def test_export_key_printed_once_never_logged(
    tmp_path: Path,
) -> None:
    """Exactly ONE banner, on stdout; zero key material in any log record.

    caplog never sees the writer's run-logger (it does not propagate to
    pytest's root logger), so this attaches a direct recorder to the
    writer's own logger - a stronger NFR-002 proof than an empty caplog
    would be.
    """
    dest = tmp_path / "exports" / "audit_probe"
    buf = io.StringIO()
    messages: list[str] = []

    def _emit(record: logging.LogRecord, sink: list[str]) -> None:
        """Render one record into the sink: message + traceback if the
        record carries active exception info.

        record.exc_text is only populated AFTER a Formatter.format() has
        run - reading it raw here would silently drop tracebacks, so
        the exception info is rendered explicitly instead.
        """
        text = record.getMessage()
        if record.exc_info:
            exc_type, exc_val, exc_tb = record.exc_info
            text += "\n" + "".join(
                traceback.format_exception(exc_type, exc_val, exc_tb)
            )
        sink.append(text)

    class _Recorder(logging.Handler):
        """Captures every message the writer's logger emits."""

        def emit(self, record: logging.LogRecord) -> None:
            """Delegate to _emit (message + traceback if any)."""
            _emit(record, messages)

    recorder = _Recorder()
    # get_run_logger("dpl.storage.writer") is a LoggerAdapter over the
    # stdlib logger of the SAME name (children of "dpl" inherit its
    # handlers); attach the recorder to that stdlib logger directly
    inner = logging.getLogger("dpl.storage.writer")
    # unconfigured loggers sit at effective WARNING; unmask the INFO
    # record the writer emits, but only for this logger - the recorder
    # handler stays scoped to the test
    inner.setLevel(logging.DEBUG)
    inner.addHandler(recorder)
    try:
        with (
            redirect_stdout(buf),
            StorageWriter(
                dest,
                export=True,
                scratch_root=tmp_path / "scratch",
            ) as writer,
        ):
            writer.append(_export_frame())
            writer.close()
            # the traceback arm of the recorder must be exercised too:
            # emit one deliberate error record THROUGH the writer's
            # logger (never the key) while the recorder is attached
            try:
                raise RuntimeError("recorder probe: not the key")
            except RuntimeError:
                inner.exception("probe error")
    finally:
        inner.removeHandler(recorder)
        inner.setLevel(logging.NOTSET)

    stdout_text = buf.getvalue()
    assert stdout_text.count("===== EXPORT KEY =====") == 1

    key = _capture_key(stdout_text)
    # the delivered key must appear in the banner exactly once
    assert stdout_text.count(key) == 1

    # the writer DID log during the export (recorder heard real events)...
    assert any("published" in m for m in messages)
    # the traceback arm carried the probe error record...
    assert any("recorder probe" in m for m in messages)
    # ...but neither messages nor tracebacks ever carried the key (NFR-002)
    assert all(key not in m for m in messages)


def test_unencrypted_export_refused(tmp_path: Path) -> None:
    """export=True with format='parquet' is the ONLY export shape; there
    is no plaintext export path. The refusal fires from the registry's
    declared capabilities: a synthetic no-key format + export=True is
    refused by name."""
    from dpl.storage.formats import FormatEncoder, register_format

    register_format(
        FormatEncoder(
            name="test_plain",
            extension=".plain",
            supports_key=False,
            supports_parts=False,
            supports_compression=False,
            verify_method="synthetic - none",
        )
    )
    try:
        with pytest.raises(EncryptionKeyError) as excinfo:
            StorageWriter(
                tmp_path / "exports" / "plain",
                format="test_plain",
                export=True,
                scratch_root=tmp_path / "scratch",
            )
        assert "parquet-only" in str(excinfo.value)
    finally:
        from dpl.storage.formats import FORMAT_REGISTRY

        del FORMAT_REGISTRY["test_plain"]


def test_caller_key_in_export_refused(tmp_path: Path) -> None:
    """Export mode owns key generation; a caller key is refused by name."""
    with pytest.raises(EncryptionKeyError) as excinfo:
        StorageWriter(
            tmp_path / "exports" / "with_key",
            export=True,
            key=EncryptionKey(label="stg.hr", material="0" * 64),
            scratch_root=tmp_path / "scratch",
        )
    assert "one-time key" in str(excinfo.value)


def test_two_exports_distinct_keys(tmp_path: Path) -> None:
    """One-time keys are per-export: two exports never share a key."""
    _stats_a, key_a = _do_export(tmp_path / "first")
    _stats_b, key_b = _do_export(tmp_path / "second")
    assert key_a != key_b
    assert len(key_a) == 32  # 32-char AES-256 key string (engine-required length)


def test_zero_row_export_publishes_nothing_and_prints_no_key(
    tmp_path: Path,
) -> None:
    """A data-less export costs nothing: no files, no banner, plain stats."""
    dest = tmp_path / "exports" / "empty"
    buf = io.StringIO()
    stats: dict[str, object] = {}
    with (
        redirect_stdout(buf),
        StorageWriter(
            dest,
            export=True,
            scratch_root=tmp_path / "scratch",
        ) as writer,
    ):
        writer.append(pl.DataFrame(schema={"employee_name": pl.String}))
        stats = writer.close()

    assert stats["published"] is False
    assert stats["rows_written"] == 0
    assert not dest.exists() or not list(dest.iterdir())
    assert "===== EXPORT KEY =====" not in buf.getvalue()
