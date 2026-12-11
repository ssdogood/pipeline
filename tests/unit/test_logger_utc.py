"""Timestamp doctrine on the LOG plane: asctime must render UTC-Z.

The dpl doctrine (rev2) is ISO-8601 UTC, literal Z suffix, no
fractional seconds. common/timefmt.py already enforces it for history
rows and email timestamps; these tests pin the LOG plane, which
logging.Formatter would otherwise render in naive LOCAL time.

Three surfaces, one truth:
  1. the UtcFormatter class renders canonical UTC-Z
  2. the built-in fallback config (_default_config) uses it
  3. config/logging.yaml (the file ops actually deploys) uses it

Surface 3 reads the real YAML from the repo so a future hand-edit
that silently reverts to local time fails a test, not a 3 AM debug
session.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

import yaml

from dpl.logging.core import UtcFormatter, _default_config

_DATEFMT = "%Y-%m-%dT%H:%M:%SZ"
_CANONICAL = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_TOLERANCE_SEC = 2  # format() may straddle a second boundary vs gmtime()


def _probe_record() -> logging.LogRecord:
    return logging.LogRecord(
        name="dpl.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="probe",
        args=(),
        exc_info=None,
        func="test_asctime",
    )


def test_utc_formatter_renders_canonical_z() -> None:
    f = UtcFormatter("%(asctime)s | %(message)s", datefmt=_DATEFMT)
    out = f.format(_probe_record())
    assert _CANONICAL.fullmatch(out.split(" | ")[0]), out
    # and it agrees with real UTC now (not localtime), within rollover
    stamped = datetime.strptime(out.split(" | ")[0], _DATEFMT)
    now = datetime.now(UTC).replace(tzinfo=None)
    assert abs((stamped - now).total_seconds()) <= _TOLERANCE_SEC, out


def test_fallback_config_uses_utc_formatter() -> None:
    std = _default_config()["formatters"]["standard"]
    assert std["()"] == "dpl.logging.core.UtcFormatter"
    assert std["datefmt"] == _DATEFMT


def test_deployed_yaml_uses_utc_formatter() -> None:
    cfg = yaml.safe_load(Path("config/logging.yaml").read_text(encoding="utf-8"))
    std = cfg["formatters"]["standard"]
    assert std["()"] == "dpl.logging.core.UtcFormatter"
    assert std["datefmt"] == _DATEFMT


def test_thread_id_field_in_fallback_config() -> None:
    fmt = _default_config()["formatters"]["standard"]["format"]
    assert "tid=%(thread)d" in fmt


def test_thread_id_field_in_deployed_yaml() -> None:
    cfg = yaml.safe_load(Path("config/logging.yaml").read_text(encoding="utf-8"))
    fmt = cfg["formatters"]["standard"]["format"]
    assert "tid=%(thread)d" in fmt


def test_tid_renders_on_real_record_and_matches_current_thread() -> None:
    f = UtcFormatter(
        "%(asctime)s | tid=%(thread)d | %(name)s | %(levelname)-8s | "
        "run_id=%(run_id)s | table=%(table)s | %(message)s",
        datefmt=_DATEFMT,
    )
    rec = _probe_record()
    rec.run_id = "-"  # bare record lacks the adapter context fields
    rec.table = "-"
    out = f.format(rec)
    m = re.search(r"tid=(\d+)", out)
    assert m, out
    assert int(m.group(1)) == threading.get_ident()


def test_fallback_console_level_matches_deployed_yaml() -> None:
    """C1-CONF-006 ≡ C1-SEC-002: one console level, two sources of truth.

    The fallback (_default_config) and the deployed config/logging.yaml
    must never drift apart again; whichever level ops chooses, both move
    together or this test fails.
    """
    fb = _default_config()["handlers"]["console"]["level"]
    cfg = yaml.safe_load(Path("config/logging.yaml").read_text(encoding="utf-8"))
    assert fb == cfg["handlers"]["console"]["level"], (fb, cfg)
