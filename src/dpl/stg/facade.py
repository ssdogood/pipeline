"""dpl.stg.facade — the ONLY public surface of the extraction stage.

Contract (T-002 DD-002 / BR R-005): wrapper and any other stage import
stg functionality from HERE and nowhere else inside dpl.stg. The internals
(lib modules, extractors, the inner wrapper) are free to import each other
within the stage; outsiders cross this facade only.

Surface today (populated at B-006; grown as callers legitimately need
more — each addition is a deliberate, reviewed decision):

  CONNECTORS                      — the connector registry (run.py consults
                                    it to discover registered pipes)
  build_plan / format_plan / validate_global_extraction /
  validate_pipe_connections / validate_dpl_table_ids — extraction
                                    concurrency planning and validation
                                    (from extraction_config)
  write_ready_marker / prune_run_folder — the T-006 handoff writer seam
                                    (from stg.lib.handoff)
  jobs_from_plan / run_jobs        — the stg-inner folder scheduler (from
                                    the stg wrapper)

Anything not exported here is stg-internal.
"""

from __future__ import annotations

from dpl.stg.lib.connector_routes import CONNECTORS
from dpl.stg.lib.extraction_config import (
    build_plan,
    duckdb_memory_worst_case_warning,
    format_plan,
    validate_dpl_table_ids,
    validate_global_extraction,
    validate_pipe_connections,
)
from dpl.stg.lib.handoff import prune_run_folder, write_ready_marker
from dpl.stg.lib.layout import prune_old_landing, prune_old_runs
from dpl.stg.lib.missed_days import missed_day_payload, missed_days_json
from dpl.stg.lib.registry import load_schema_master, reconcile_pending
from dpl.stg.wrapper.folder_runner import jobs_from_plan, run_jobs

__all__ = [
    "CONNECTORS",
    "build_plan",
    "duckdb_memory_worst_case_warning",
    "format_plan",
    "validate_dpl_table_ids",
    "validate_global_extraction",
    "validate_pipe_connections",
    "jobs_from_plan",
    "run_jobs",
    "prune_old_landing",
    "prune_old_runs",
    "load_schema_master",
    "reconcile_pending",
    "missed_day_payload",
    "missed_days_json",
    "write_ready_marker",
    "prune_run_folder",
]
