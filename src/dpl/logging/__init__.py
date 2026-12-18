"""dpl.logging — run-scoped and ops-scoped log streams (T-002 B-010).

Root logging service per the facade-and-constructor pattern (BR R-008/
R-009/R-017/R-018, DD A-13/A-14). One package owns: config loading
(dictConfig via logging.yaml), UtcFormatter, the base dpl logger tree,
and the DYNAMIC run-context layer added per run:

    logs/
      runs/<run_id>/            <- created per run by configure_run_context
        run.log                 <- master: everything, chronological
        wrapper.log             <- "dpl.wrapper*" + dpl.session_pool lane
                                   verdicts (owner ruling T-009 OQ-001)
        stg.log                 <- "dpl.stg*" records only
        (trf.log / dwh.log appear when those stages exist — file only
         materializes when the stage emits its first record)
      ops/ops.log               <- unified non-run activity stream
      dpl_errors.log            <- error-level from EVERYTHING (runs+ops)
      dpl_pipeline.log          <- NON-run activity only (owner ruling
                                   T-009 OQ-004: run-scoped records live
                                   in the run sinks, never here)

Design decisions (owner-approved, scratchpad A-13/A-14; 2026-12-01):
- Run folders keyed by RUN ID (confirmed to exist; emails/history DB
  cross-reference it 1:1 — a failure email maps to exactly one folder).
- Master + per-area files: human opens run.log for the story, dives
  into stg.log for one area's deep dive. Retention rotates whole
  folders, not per-file policies.
- Ops stream unified (vault ops, maintenance, preflight…): sporadic
  low-volume activity belongs in ONE chronological place.
- Errors stay cross-cutting: the alerting surface sees run AND ops
  failures alike.
- Area files get handlers at run-config time; each handler's addFilter
  keeps only its area's records. Empty stages never materialize files
  (logging.FileHandler opens lazily on first emit).

Stdlib note (OQ-004, verified): `import logging` inside this package
resolves to stdlib (absolute imports); the import-graph test forbids
`from dpl import logging` elsewhere.

Moved from dpl/lib/logger.py at T-002 B-010 (verbatim core); the run-
context and ops layers are the batch's new code, per DD §4.
"""

from __future__ import annotations

from dpl.logging.core import (
    CONTEXT_DEFAULTS,
    LOG_DIR,
    ROOT_LOGGER_NAME,
    UtcFormatter,
    get_run_logger,
    setup_logging,
)
from dpl.logging.run_context import (
    DEFAULT_RUN_LOG_DAYS,
    OPS_LOG_PATH,
    attach_ops_stream,
    attach_run_context,
    configure_ops_logging,
    configure_run_context,
    prune_old_run_logs,
    teardown_run_context,
)

__all__ = [
    "CONTEXT_DEFAULTS",
    "LOG_DIR",
    "ROOT_LOGGER_NAME",
    "UtcFormatter",
    "get_run_logger",
    "setup_logging",
    "DEFAULT_RUN_LOG_DAYS",
    "OPS_LOG_PATH",
    "configure_ops_logging",
    "attach_ops_stream",
    "attach_run_context",
    "configure_run_context",
    "prune_old_run_logs",
    "teardown_run_context",
]
