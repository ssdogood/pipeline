# tests/unit/test_run_context.py
"""T-007 (J-069): the run-context lifecycle contract (R-005/R-006).

teardown_run_context was exported but never called until T-007 adopted
it in the wrapper flow (owner ruling T007-BR-001). These tests pin the
contract the adoption relies on:

  * attach_run_context attaches master + per-area handlers;
  * re-attach for the same run_id is idempotent (no duplication);
  * teardown_run_context detaches and closes EXACTLY this run's
    handlers - other handlers untouched;
  * teardown of an unknown/already-torn-down run_id is a safe no-op.

Unique run_ids per test keep the suite order-independent; every test
tears down what it attached (finally), so nothing accumulates.
"""

from __future__ import annotations

import logging
import uuid

from dpl.logging import attach_run_context, teardown_run_context
from dpl.logging.run_context import RUN_AREA_PREFIXES

#: master handler + one per area prefix
HANDLERS_PER_RUN = 1 + len(RUN_AREA_PREFIXES)


def _run_id() -> str:
    return f"t007-{uuid.uuid4().hex[:8]}"


def _tagged(run_id: str) -> list[logging.Handler]:
    return [
        h
        for h in logging.getLogger("dpl").handlers
        if getattr(h, "_dpl_run_id", None) == run_id
    ]


def test_attach_attaches_master_plus_area_handlers() -> None:
    run_id = _run_id()
    try:
        attach_run_context(run_id)
        assert len(_tagged(run_id)) == HANDLERS_PER_RUN
    finally:
        teardown_run_context(run_id)
    assert _tagged(run_id) == []


def test_attach_is_idempotent_per_run_id() -> None:
    """R-006: re-attaching for the same run does not duplicate handlers."""
    run_id = _run_id()
    try:
        attach_run_context(run_id)
        attach_run_context(run_id)
        attach_run_context(run_id)
        assert len(_tagged(run_id)) == HANDLERS_PER_RUN
    finally:
        teardown_run_context(run_id)
    assert _tagged(run_id) == []


def test_teardown_detaches_exactly_this_run_leaving_others() -> None:
    """R-005: two live runs; tearing one down leaves the other intact."""
    run_a, run_b = _run_id(), _run_id()
    untouched_before = [
        h for h in logging.getLogger("dpl").handlers if not hasattr(h, "_dpl_run_id")
    ]
    try:
        attach_run_context(run_a)
        attach_run_context(run_b)
        assert len(_tagged(run_a)) == HANDLERS_PER_RUN
        assert len(_tagged(run_b)) == HANDLERS_PER_RUN

        teardown_run_context(run_a)
        assert _tagged(run_a) == []
        assert len(_tagged(run_b)) == HANDLERS_PER_RUN

        teardown_run_context(run_b)
        assert _tagged(run_b) == []
    finally:
        teardown_run_context(run_a)
        teardown_run_context(run_b)
    untouched_after = [
        h for h in logging.getLogger("dpl").handlers if not hasattr(h, "_dpl_run_id")
    ]
    assert untouched_after == untouched_before


def test_teardown_closes_the_handlers() -> None:
    """R-005 'close': after teardown the run's handlers are closed."""
    run_id = _run_id()
    attach_run_context(run_id)
    handlers = list(_tagged(run_id))
    assert handlers
    # the delay handlers materialise on first emit - probe one so the
    # close assertion is meaningful (a never-opened stream is None too)
    logging.getLogger(f"dpl.wrapper.{run_id}").error("t007 close probe")
    teardown_run_context(run_id)
    for h in handlers:
        assert isinstance(h, logging.FileHandler)
        assert h.stream is None, "teardown must CLOSE the handler, not just detach"


def test_teardown_unknown_run_id_is_a_safe_noop() -> None:
    """R-005: tearing down a run that was never attached (or already
    torn down) changes nothing and raises nothing."""
    run_id = _run_id()
    before = list(logging.getLogger("dpl").handlers)
    teardown_run_context(run_id)  # must not raise
    assert list(logging.getLogger("dpl").handlers) == before
