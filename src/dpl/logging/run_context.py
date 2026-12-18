"""dpl.logging.run_context — the per-run and ops log layers (T-002 B-010).

NEW code (not a move): implements the owner-approved log layout
(scratchpad A-13/A-14):

    logs/runs/<run_id>/run.log        master (every record, chronological)
    logs/runs/<run_id>/wrapper.log    "dpl.wrapper*" + dpl.session_pool
                                       (owner ruling T-009 OQ-001: the lane
                                       verdicts are wrapper-level activity)
    logs/runs/<run_id>/stg.log        "dpl.stg*" only
    logs/runs/<run_id>/(trf|dwh).log  when those stages emit
    logs/ops/ops.log                  unified non-run activity
    logs/dpl_errors.log               error-level from everything (base config)

attach_run_context(run_id) must be called AFTER setup_logging() and AFTER
the run ID exists (both wrapper flow and manual extractor CLIs create the
run id post-startup — hence a function, not dictConfig). Handlers attach
to the ROOT "dpl" logger so every child's propagated record lands in all
run files; per-area handlers keep only their area's records via filter.

File handlers open LAZILY (first emit), so a stage that never runs never
materializes a file — lazy-creation, consistent with the email-composer
doctrine.
"""

from __future__ import annotations

import logging
from pathlib import Path

from dpl.logging.core import LOG_DIR, standard_formatter

# Areas that get their own per-run file today. trf/dwh join this tuple
# when they first emit records (add here at T-001 time).
RUN_AREA_PREFIXES = ("wrapper", "stg", "trf", "dwh")

#: Owner ruling 2026-12-16 (T-009, OQ-001): the session-pool lane verdicts
#: are wrapper-level activity for the operator - wrapper.log carries them
#: alongside the dpl.wrapper* records (single emit site; routing extended
#: here, not at the emit).
WRAPPER_EXTRA_LOGGERS: tuple[str, ...] = ("dpl.session_pool",)

OPS_LOG_PATH = LOG_DIR / "ops" / "ops.log"


class _AreaFilter(logging.Filter):
    """Keep only records whose logger name starts with the area prefix.

    ``extra_loggers`` names additional FULL logger names that join the
    area file verbatim (T-009 B-003: dpl.session_pool verdicts join
    wrapper.log per owner ruling OQ-001).
    """

    def __init__(self, prefix: str, extra_loggers: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._prefix = f"dpl.{prefix}"
        self._extra = frozenset(extra_loggers)

    def filter(self, record: logging.LogRecord) -> bool:
        return (
            record.name == self._prefix
            or record.name.startswith(self._prefix + ".")
            or record.name in self._extra
        )


def _make_run_file_handler(
    run_dir: Path,
    name: str,
    *,
    area: str | None = None,
    extra_loggers: tuple[str, ...] = (),
    level: int = logging.DEBUG,
) -> logging.Handler:
    # delay=True: the file materializes only when the area first EMITS a
    # record — a stage that never runs leaves no empty file behind.
    handler = logging.FileHandler(run_dir / f"{name}.log", encoding="utf-8", delay=True)
    handler.setLevel(level)
    # T-010 B-003 (J-077, DD-003): the run-scoped files carry the SAME
    # formatted record as the base file handler — one formatter contract
    # (core.standard_formatter), sourced, never hand-rolled. Before this
    # the handlers were born WITHOUT a formatter (Python default
    # %(message)s): the per-run master documented as "everything,
    # chronological" carried no timestamps.
    handler.setFormatter(standard_formatter())
    if area is not None:
        handler.addFilter(_AreaFilter(area, extra_loggers))
    return handler


def attach_run_context(run_id: str) -> Path:
    """Create logs/runs/<run_id>/ and attach run-scoped handlers.

    Returns the run directory. Idempotent per run_id: re-attaching for the
    same run (e.g. re-invocation) does not duplicate handlers.
    """
    root = logging.getLogger("dpl")
    run_dir = LOG_DIR / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    already = any(getattr(h, "_dpl_run_id", None) == run_id for h in root.handlers)
    if already:
        return run_dir

    master = _make_run_file_handler(run_dir, "run")
    master._dpl_run_id = run_id  # type: ignore[attr-defined]
    root.addHandler(master)

    for area in RUN_AREA_PREFIXES:
        extra = WRAPPER_EXTRA_LOGGERS if area == "wrapper" else ()
        h = _make_run_file_handler(run_dir, area, area=area, extra_loggers=extra)
        h._dpl_run_id = run_id  # type: ignore[attr-defined]
        root.addHandler(h)

    return run_dir


def teardown_run_context(run_id: str) -> None:
    """Detach and close this run's handlers.

    The wrapper run flow calls this via try/finally around the post-attach
    body of main() (T-007, owner ruling T007-BR-001): EVERY exit path -
    normal exits, the early config refusals, KeyboardInterrupt - tears the
    run's handlers down, so they never accumulate. Teardown of an unknown
    or already-torn-down run_id is a safe no-op (only handlers tagged with
    THIS run_id are removed; console/base handlers are untouched)."""
    root = logging.getLogger("dpl")
    keep: list[logging.Handler] = []
    for h in root.handlers:
        if getattr(h, "_dpl_run_id", None) == run_id:
            h.close()
        else:
            keep.append(h)
    root.handlers = keep


def attach_ops_stream() -> Path:
    """Attach the unified ops stream (non-run activity).

    Attached at ops-module import time? No — explicitly, by ops CLIs
    (vault_ops, check_timestamps, one_time tools) at process start, after
    setup_logging(). Console handler still exists from base config; ops
    records ALSO land in dpl_errors.log at ERROR+ via the base errors
    handler.
    """
    OPS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("dpl")
    if any(
        isinstance(h, logging.FileHandler) and h.baseFilename == str(OPS_LOG_PATH)
        for h in root.handlers
    ):
        return OPS_LOG_PATH
    handler = logging.FileHandler(OPS_LOG_PATH, encoding="utf-8", delay=True)
    handler.setLevel(logging.INFO)
    handler.addFilter(_AreaFilter("ops"))
    root.addHandler(handler)
    return OPS_LOG_PATH


# Public names per the package __init__ (compat aliases for the DD's
# vocabulary; configure_* spellings used by callers)
configure_run_context = attach_run_context
configure_ops_logging = attach_ops_stream
