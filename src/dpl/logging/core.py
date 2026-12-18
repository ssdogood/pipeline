# dpl/logging/core.py
"""
Centralized logging for the data pipeline (dpl), configured via dictConfig.

Location: PROJECT_ROOT/src/dpl/logging/core.py (moved from dpl/lib/logger.py at T-002 B-010, verbatim core)
Logs:      PROJECT_ROOT/logs/ (override with DPL_LOG_DIR env var)

Logger tree (children inherit handlers automatically via propagation):
    dpl              <- configured here: console + rotating file + error file
      dpl.wrapper    <- wrapper/run.py, update_history.py, profiles.py
      dpl.stg...     <- extractors, connectors, writers (stg areas)
      dpl.secrets    <- vault/stg_keys
      dpl.history    <- history_db
      dpl.email      <- email service
      dpl.ops...     <- operational/one_time scripts
    Run-context handlers (run.log + per-area files under logs/runs/<id>/)
    attach DYNAMICALLY per run via dpl.logging.run_context.

    T-009 B-003 (J-075, owner rulings OQ-001/OQ-004): while a run-context
    handler is attached, records are run-scoped - dpl_pipeline.log carries
    NON-run activity only (RunContextFilter), and the session-pool lane
    verdicts join wrapper.log (WRAPPER_EXTRA_LOGGERS in run_context).

Run-context fields: every log line carries %(run_id)s and %(table)s.
Formatter defaults render them as '-' for plain loggers; the extractor
wraps its per-table scope in a LoggerAdapter (get_run_logger) that
injects the real values, so `grep` on table/run_id isolates one table's
story across a fault-tolerant run.

Usage:
    from dpl.logging import setup_logging, get_run_logger

    setup_logging()                          # once, at process start
    log = get_run_logger("dpl.schema")       # component adapter
    tlog = get_run_logger("dpl.oracle_to_stg", run_id=run_id, table=table)

"""

from __future__ import annotations

import logging
import logging.config
import os
import time
from pathlib import Path

import yaml

from dpl.common.paths import get_project_root

# get_project_root() derives the repo root from the package location - not from path depth.
PROJECT_ROOT = get_project_root()
LOG_DIR = Path(os.environ.get("DPL_LOG_DIR", PROJECT_ROOT / "logs"))
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "logging.yaml"

# Fields injected by LoggerAdapter in run scopes; defaults make them
# safe for every plain logger that shares the format string.
CONTEXT_DEFAULTS = {"run_id": "-", "table": "-"}

# T-010 B-003 (J-077): the ONE format contract, as constants - the
# built-in fallback and the run-context handlers share them (the live
# config/logging.yaml keeps its mirrored copy; the keep-in-sync rule and
# test_logger_utc.py's parity test pin the pair).
STANDARD_FORMAT = (
    "%(asctime)s | tid=%(thread)d | %(name)s | %(funcName)s | "
    "%(levelname)-8s | run_id=%(run_id)s | table=%(table)s | %(message)s"
)
STANDARD_DATEFMT = "%Y-%m-%dT%H:%M:%SZ"


def standard_formatter() -> logging.Formatter:
    """The ONE formatter contract (T-010 B-003, DD-003).

    Built from the module constants - NO new format string, no new
    formatter class. Consumers that must render identically to the base
    `file` handler (the run-context handlers, T-010 B-003/J-077) call
    this instead of hand-rolling a format.
    """
    return UtcFormatter(
        fmt=STANDARD_FORMAT, datefmt=STANDARD_DATEFMT, defaults=CONTEXT_DEFAULTS
    )


ROOT_LOGGER_NAME = "dpl"


class UtcFormatter(logging.Formatter):
    """Formatter whose asctime renders in UTC (doctrine: rev2 timestamps).

    logging.Formatter defaults to LOCAL time via time.localtime().
    The dpl timestamp doctrine is ISO-8601 UTC, literal Z suffix, no
    fractional seconds - identical to common/timefmt.py. Setting the
    converter at CLASS level plus the Z-bearing datefmt yields exactly
    that. Scoped to formatters our config names explicitly; third-party
    loggers in the same process keep their own rendering (no global
    monkeypatch, no surprises we do not own).
    """

    converter = time.gmtime


class RunContextFilter(logging.Filter):
    """T-009 B-003 (J-075, owner ruling OQ-004): dpl_pipeline.log carries
    NON-run activity only.

    While a run-context handler (tagged ``_dpl_run_id`` by
    run_context.attach_run_context) is attached to the "dpl" logger, the
    emitted records are run-scoped: they belong to the run's sinks
    (run.log + per-area files), not to the process-level pipeline log.
    The filter reads the LIVE handler list - no separate state to keep in
    sync with attach/teardown.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        root = logging.getLogger(ROOT_LOGGER_NAME)
        return not any(getattr(h, "_dpl_run_id", None) for h in root.handlers)


def _load_config(path: Path = DEFAULT_CONFIG_PATH) -> dict:
    """Load logging config from YAML; fall back to built-in defaults if missing."""
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    return _default_config()


def _default_config() -> dict:
    """Fallback config mirroring config/logging.yaml."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "standard": {
                "()": "dpl.logging.core.UtcFormatter",
                "format": STANDARD_FORMAT,
                "datefmt": STANDARD_DATEFMT,
                "defaults": CONTEXT_DEFAULTS,
            },
        },
        "filters": {
            "run_context": {
                "()": "dpl.logging.core.RunContextFilter",
            },
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                # C1-CONF-006 ≡ C1-SEC-002: the fallback must mirror the
                # deployed config/logging.yaml (console WARNING) - one
                # level, pinned by test_logger_utc.py's parity test.
                "level": "WARNING",
                "formatter": "standard",
                "stream": "ext://sys.stdout",
            },
            "file": {
                "class": "logging.handlers.RotatingFileHandler",
                "level": "DEBUG",
                "formatter": "standard",
                "filename": str(LOG_DIR / "dpl_pipeline.log"),
                "maxBytes": 5242880,  # 5 MB
                "backupCount": 30,
                "encoding": "utf-8",
                # T-009 B-003 (J-075, owner ruling OQ-004): run-scoped
                # records live in the run sinks, never here
                "filters": ["run_context"],
            },
            "errors": {
                "class": "logging.handlers.RotatingFileHandler",
                "level": "ERROR",
                "formatter": "standard",
                "filename": str(LOG_DIR / "dpl_errors.log"),
                "maxBytes": 5242880,
                "backupCount": 30,
                "encoding": "utf-8",
            },
        },
        "loggers": {
            ROOT_LOGGER_NAME: {
                "handlers": ["console", "file", "errors"],
                "level": "DEBUG",
                "propagate": False,  # children propagate HERE; stop at dpl
            },
        },
        "root": {
            "handlers": ["console"],
            "level": "WARNING",
        },
    }


def setup_logging(config_path: Path | None = None) -> None:
    """Configure the dpl logger tree. Call once at process start.

    Safe to call again (e.g. when a module re-initializes logging):
    dictConfig replaces the configuration rather than duplicating handlers.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    config = _load_config(Path(config_path) if config_path else DEFAULT_CONFIG_PATH)
    # Ensure parent dirs exist for any file handlers declared in YAML
    # Anchor relative handler filenames to LOG_DIR (the YAML stays portable),
    # and ensure parent dirs exist for any file handlers declared anywhere.
    for handler in config.get("handlers", {}).values():
        filename = handler.get("filename")
        if not filename:
            continue
        p = Path(filename)
        if not p.is_absolute():
            p = LOG_DIR / p.name
            handler["filename"] = str(p)
        p.parent.mkdir(parents=True, exist_ok=True)
    logging.config.dictConfig(config)


def get_run_logger(
    name: str = ROOT_LOGGER_NAME, run_id: str = "-", table: str = "-"
) -> logging.LoggerAdapter[logging.Logger]:
    """
    Run-scoped logger adapter: injects run_id and table into every record
    emitted through it, guaranteeing the formatter's context fields exist
    (dictConfig formatter `defaults` alone proved unreliable).

    `name` selects the component logger ("dpl.ora", "dpl.schema",
    "dpl.writer", "dpl.oracle_to_stg", ...). Children of "dpl" inherit its
    handlers via propagation, so no per-child handler wiring is needed.
    Defaults to the "dpl" root itself.

    Use for the extractor's per-table loop (and anywhere a dynamic scope
    changes mid-run). Create a FRESH adapter per table when tables are
    processed in parallel - the adapter instance is what carries context.
    """
    logger = logging.getLogger(name)
    return logging.LoggerAdapter(logger, {"run_id": run_id, "table": table})
