# dpl/stg/lib/handoff.py
"""Stage-side handoff IO: marker emission + run-folder pruning (T-006 B-003).

The CONTRACT (naming grammar, DPL TABLE ID validation, handoff vocabulary)
lives pure in dpl/common/handoff.py - ONE rule, one home (T6-01). This
module is the IO arm the extractor family calls at the publish-verified
moment:

  - emit_table_marker(run_id, conn, dpl_table_id) -> the ONE call the
    extractors make per successfully extracted table (T6-09: the truthful
    "work is truly done" moment; failed/paused/skipped emit nothing -
    truthful absence);
  - write_ready_marker(directory, filename)      -> the atomic primitive
    (unique tmp in the target dir + os.replace; zero-byte; house modes
    700/600 enforced at creation, umask-independent - T6-15);
  - prune_run_folder(run_id)                      -> removes the run's
    handoff folder (wired at run close in B-004; T6-05: cleanup at close,
    ONE generation ever).

The marker root derives from the LOGGING root: dpl_logging.LOG_DIR is read
at CALL time (attribute access on the dpl.logging module), so the
DPL_LOG_DIR override moves markers and logs together (AC-007). Path
derivation is the pure contract's job (handoff_root / run_handoff_dir /
handoff_dir); this module adds only the clock (marker_ts) and the
filesystem effects. Stage-internal: extractors import it directly; the
facade re-exports the two seam functions the wrapper needs.

Pure-contract imports only (dpl.common.handoff) + stdlib + the logging
module attribute - no config interpretation, no IO beyond the marker
files themselves.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

import dpl.logging as dpl_logging
from dpl.common.handoff import (
    handoff_dir,
    handoff_root,
    marker_filename,
    parse_marker_filename,
    run_handoff_dir,
)

__func_msg__ = {
    "name": "stg handoff writer",
    "invocation": "",
    "category": "extraction",
    "purpose": (
        "stage-side handoff IO (T-006 B-003): atomic .ready marker\n"
        "   emission per successfully extracted table + run-folder\n"
        "   pruning at run close. The naming grammar lives pure in\n"
        "   dpl/common/handoff.py (one rule, one home)."
    ),
}


def marker_ts() -> str:
    """The marker timestamp: UTC basic form %Y%m%dT%H%M%SZ.

    The grammar's fixed tail (\\d{8}T\\d{6}Z). The clock is a side
    effect, so it lives HERE (stage side), never in the pure kernel
    (C38 doctrine). Call-time: each emission stamps its own moment.

    Returns:
        The UTC stamp string, sortable and dot-free by construction.
    """
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def marker_dir(run_id: str) -> Path:
    """The stg-trf handoff folder for one run - path only, no creation.

    ``<LOG_DIR>/handoff/<run_id>/stg-trf`` via the PURE contract's path
    derivation. LOG_DIR is read at CALL time (attribute access on
    dpl.logging), so monkeypatching the override - or the DPL_LOG_DIR
    env before import - moves markers and logs together (AC-007). The
    run_id single-segment guard (traversal refusal) comes from the
    contract's run_handoff_dir.

    Args:
        run_id: the existing pipeline run identity (one per logical run).

    Returns:
        The handoff folder path (may not exist yet - the writer creates
        it).
    """
    return handoff_dir(handoff_root(dpl_logging.LOG_DIR), run_id, "stg-trf")


def write_ready_marker(directory: Path, filename: str) -> Path:
    """Atomically write ONE zero-byte .ready marker.

    The atomicity contract (T6-09/C32): a unique temporary file is
    created IN THE TARGET DIRECTORY (same directory = same volume, so
    the rename can never cross filesystems), then os.replace'd onto the
    final name - atomic on POSIX, zero-byte content, and a reader never
    sees a torn marker. House modes (dirs 700 / files 600) are enforced
    AT CREATION, umask-independent (T6-15: the IO arm does not trust its
    caller's umask). A failed emission removes its own tmp and re-raises
    - no debris, ever (fail loud, leave nothing).

    Args:
        directory: the target handoff folder (created if missing).
        filename: the marker basename (the contract's marker_filename
            output - validated upstream, never re-guessed here).

    Returns:
        The final marker path.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)  # house mode at creation (T6-15)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{filename}.", suffix=".tmp")
    try:
        os.close(fd)
        os.chmod(tmp, 0o600)  # house mode at creation (T6-15)
        os.replace(tmp, directory / filename)
    except BaseException:
        # A failed emission leaves NOTHING behind (the tmp is removed,
        # the exception re-raised with its original context).
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return directory / filename


def _same_id_markers(directory: Path, conn: str, dpl_table_id: object) -> list[Path]:
    """Existing markers in ``directory`` whose identity is (conn, dpl_table_id).

    Identity matching is PARSE-based, never glob-based: the conn component
    is opaque (T6-12) and may contain glob metacharacters, so every
    entry is parsed through the contract and compared on the parsed
    components. Malformed entries (crash debris) are skipped, never
    removed - they are not this table's markers to judge.
    """
    if not directory.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(directory.iterdir()):
        try:
            parsed_conn, parsed_id, _ts = parse_marker_filename(entry.name)
        except ValueError:
            continue
        if parsed_conn == conn and parsed_id == dpl_table_id:
            found.append(entry)
    return found


def emit_table_marker(run_id: str, conn: str, dpl_table_id: object) -> Path:
    """The extractor seam: assemble + write ONE marker for one table.

    Assembly goes through the CONTRACT (marker_filename validates the
    conn non-emptiness, the DPL TABLE ID grammar, and the timestamp
    grammar - a malformed name can never be born). Before the write,
    any PRE-EXISTING markers of the SAME identity (conn, dpl_table_id)
    in the run's folder are removed - so a re-emission under the same
    run_id converges to exactly ONE marker per identity (AC-006: no
    duplicates, no orphans; the timestamp in the name is metadata, the
    identity is the pair). The write itself is atomic (tmp + rename).

    Args:
        run_id: the existing pipeline run identity (single segment).
        conn: the connection (feed) name - opaque per T6-12, non-empty.
        dpl_table_id: the table's DPL TABLE ID (grammar-validated by
            the contract; a missing/malformed value raises, loudly).

    Returns:
        The final marker path.
    """
    name = marker_filename(conn, dpl_table_id, marker_ts())
    directory = marker_dir(run_id)
    for stale in _same_id_markers(directory, conn, dpl_table_id):
        stale.unlink()
    return write_ready_marker(directory, name)


def prune_run_folder(run_id: str) -> None:
    """Remove the run's handoff folder entirely (``<LOG_DIR>/handoff/<run_id>``).

    T6-05: cleanup happens at RUN CLOSE (the wrapper's exit funnel, B-004)
    - ONE generation ever; markers are live-coordination signals, and the
    history DB + manifests are the post-run sources of truth. An absent
    folder is a no-op (pruning what isn't there changes nothing). A crash
    means no cleanup ran - the debris is the deferred ops sweep's signal,
    not a correctness issue.

    Args:
        run_id: the existing pipeline run identity (single segment; the
            contract's traversal guard applies).
    """
    target = run_handoff_dir(handoff_root(dpl_logging.LOG_DIR), run_id)
    if target.exists():
        shutil.rmtree(target)
