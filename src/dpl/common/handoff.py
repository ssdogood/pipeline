# dpl/common/handoff.py
"""T-006 handoff contract — the ONE naming/grammar rule for .ready markers.

The stg→trf boundary (T-006, owner rulings T6-01…T6-15, 2026-12-12):
stg emits one POSITIVE `.ready` marker per successfully extracted table;
the trf side (T-001) conforms to this contract and consumes the markers.
This module is the contract itself — pure path/grammar rules shared by
every stage WITHOUT stages importing each other (C38: the kernel is pure;
the IO lives stage-side in dpl/stg/lib/handoff.py).

Frozen marker grammar (DD §Interfaces & Changes, T6-11/T6-12):

    <conn>.<dpl-table-id>.<timestamp>.ready

  - <conn>            OPAQUE — connection names are not charset-validated
                      and may contain dots; the contract imposes NOTHING.
  - <dpl-table-id>    DPL_TABLE_ID_PATTERN: ^[a-z][a-z0-9_]*$, max 64
                      chars — guaranteed dot-free (the load-bearing
                      invariant that makes the grammar unambiguous).
  - <timestamp>        UTC basic form %Y%m%dT%H%M%SZ — exactly
                      \\d{8}T\\d{6}Z, fixed width, dot-free.

Because the last two components are dot-free and fixed-format, the
right-anchored parse is unambiguous by construction: <conn> is everything
before the second-to-last dot, whatever it contains (T6-12). The safety
net proving this (round-trip parse over arbitrary conn strings, including
dotted ones) lives in tests/unit/common/test_handoff.py — it is the
proof T-001's reader inherits.

Handoff folders (T6-04/T6-05/T6-14): under the machine-local logging
root — <log_dir>/handoff/<run_id>/<handoff>/ — where <handoff> is drawn
from the CLOSED vocabulary HANDOFF_DIRS = {stg-trf, trf-dwh}. The stage
side passes dpl.logging's LOG_DIR here, so the DPL_LOG_DIR override moves
markers and logs together (AC-007). The path functions take their roots as
PARAMETERS on purpose: the kernel stays pure (no env access, no IO —
C38 doctrine); wiring is the stage's job.

Pure module: stdlib only (pathlib/re), no I/O, no execution.
Born pyright-strict (ratchet convention, 2026-11-25).
"""

from __future__ import annotations

import re
from pathlib import Path

__func_msg__ = {
    "name": "handoff contract",
    "invocation": "",
    "category": "schema",
    "purpose": (
        "the stg→trf handoff contract (T-006): marker naming grammar\n"
        "   (<conn>.<dpl-table-id>.<timestamp>.ready), DPL TABLE ID\n"
        "   validation, right-anchored parse, and handoff folder path\n"
        "   derivation (pure; the stage side supplies the roots)."
    ),
}

#: DPL TABLE ID grammar (T6-11): lowercase-first, then lowercase/digits/
#: underscore; leading underscore is REFUSED (house reserves it for private
#: names). Max length DPL_TABLE_ID_MAX_LEN. The pattern guarantees the ID
#: component is dot-free — the invariant the whole grammar hangs on.
DPL_TABLE_ID_PATTERN: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]*$")

#: Maximum length of a DPL TABLE ID (T6-11; generous against Oracle's
#: 128-byte identifiers, filesystem-safe, unambiguous in a marker name).
DPL_TABLE_ID_MAX_LEN: int = 64

#: The marker timestamp grammar: UTC basic form %Y%m%dT%H%M%SZ — exactly
#: eight digits, 'T', six digits, 'Z'. Fixed width; dot-free.
_MARKER_TS_PATTERN: re.Pattern[str] = re.compile(r"^\d{8}T\d{6}Z$")

#: The closed handoff-folder vocabulary (T6-14). NOT the DB stage
#: vocabulary {stg, trf, dwh} — the two words mean different things; the
#: API parameter is named `handoff` to keep them apart.
HANDOFF_DIRS: frozenset[str] = frozenset({"stg-trf", "trf-dwh"})

_MARKER_SUFFIX: str = ".ready"

#: Path segments that are never a valid run_id (empty, or traversal).
_NON_SEGMENTS: frozenset[str] = frozenset({"", ".", ".."})


def is_dpl_table_id(value: object) -> bool:
    """Return True when ``value`` is a valid DPL TABLE ID.

    A DPL TABLE ID (C37a, T6-11) is the pipeline's stable per-table
    identity: lowercase-first, then lowercase letters, digits and
    underscores; at most DPL_TABLE_ID_MAX_LEN characters. Leading
    underscore, uppercase, hyphens, dots, whitespace and over-length
    values are all invalid.

    Args:
        value: the candidate identity (any type — non-str is invalid).

    Returns:
        True when ``value`` is a str matching the grammar within the
        length cap; False otherwise. A predicate, never a raise: the
        config validator (B-002) turns False into the loud refusal.
    """
    if not isinstance(value, str):
        return False
    if len(value) > DPL_TABLE_ID_MAX_LEN:
        return False
    # fullmatch, NOT match: Python's `$` also matches immediately before a
    # trailing newline, so a value like "acct\n" would slip through `match`
    # (G1-HEALTH-001). fullmatch makes the anchor semantics whole-string.
    return DPL_TABLE_ID_PATTERN.fullmatch(value) is not None


def marker_filename(conn: str, dpl_table_id: object, ts: str) -> str:
    """Build the ONE marker file name for a completed table.

    Grammar (frozen for T-001): ``<conn>.<dpl-table-id>.<ts>.ready``.
    The ``<conn>`` component is OPAQUE — anything non-empty, dots
    included; the ID and timestamp components are validated against the
    frozen grammar so a malformed name can never be born. The ID
    parameter is typed ``object`` on purpose: like every house validator
    (is_dpl_table_id, _require_nonempty_str) it accepts ANY value and
    refuses the malformed loudly — the declared type is a convenience
    for well-typed callers, the runtime check is what guards the world.

    Args:
        conn: the connection (feed) name — opaque, non-empty.
        dpl_table_id: the table's DPL TABLE ID (grammar-enforced).
        ts: the emission timestamp, UTC basic form (grammar-enforced).

    Returns:
        The marker file name (basename only — the folder comes from the
        path functions below).

    Raises:
        ValueError: naming any offending component when conn is not a
            non-empty str, the ID fails the grammar, or ts fails the
            timestamp grammar.
    """
    _require_nonempty_str(conn, "marker name: <conn>")
    if not is_dpl_table_id(dpl_table_id):
        raise ValueError(
            f"marker name: <dpl-table-id> must match "
            f"{DPL_TABLE_ID_PATTERN.pattern} (max "
            f"{DPL_TABLE_ID_MAX_LEN} chars), got {dpl_table_id!r}"
        )
    _require_ts(ts, "marker name: <timestamp>")
    return f"{conn}.{dpl_table_id}.{ts}{_MARKER_SUFFIX}"


def parse_marker_filename(name: object) -> tuple[str, str, str]:
    """Parse a marker file name right-anchored (the T6-12 safety net).

    The right-anchored rule: the trailing ``.ready`` and the fixed-width,
    dot-free timestamp are the fixed tail; the dot-free DPL TABLE ID is
    the middle component; therefore ``<conn>`` is everything before the
    second-to-last dot — whatever it contains, dots included. Unambiguous
    by construction because the ID grammar guarantees no dot.

    Args:
        name: a marker file basename (any type).

    Returns:
        The ``(conn, dpl_table_id, ts)`` triple.

    Raises:
        ValueError: naming the offending component when the name does not
            match the frozen grammar (wrong/missing suffix, too few
            components, bad ID, bad timestamp, empty conn).
    """
    if not isinstance(name, str) or not name.endswith(_MARKER_SUFFIX):
        raise ValueError(f"marker name {name!r} does not end with {_MARKER_SUFFIX!r}")
    body = name[: -len(_MARKER_SUFFIX)]
    parts = body.rsplit(".", 2)
    if len(parts) != 3:
        raise ValueError(
            f"marker name {name!r} does not carry the grammar "
            f"<conn>.<dpl-table-id>.<timestamp>{_MARKER_SUFFIX}"
        )
    conn, dpl_table_id, ts = parts
    if conn == "":
        raise ValueError(f"marker name {name!r}: empty <conn> component")
    if not is_dpl_table_id(dpl_table_id):
        raise ValueError(
            f"marker name {name!r}: <dpl-table-id> {dpl_table_id!r} fails "
            f"the grammar {DPL_TABLE_ID_PATTERN.pattern}"
        )
    # fullmatch, not match — the trailing-newline anchor trap (G1-HEALTH-001)
    # applies to the reader half exactly as to the writer half; the Reviewer
    # live-proved the asymmetry ("c.t1.20261212T213045Z\n.ready" parsed).
    if _MARKER_TS_PATTERN.fullmatch(ts) is None:
        raise ValueError(
            f"marker name {name!r}: <timestamp> {ts!r} is not UTC basic "
            f"form %Y%m%dT%H%M%SZ"
        )
    return conn, dpl_table_id, ts


def handoff_root(log_dir: Path) -> Path:
    """Derive the handoff root from the logging root (pure path join).

    ``<log_dir>/handoff`` — the stage side passes dpl.logging's LOG_DIR,
    so the DPL_LOG_DIR override moves markers and logs together (AC-007).
    The kernel takes the root as a parameter on purpose: no env access,
    no IO (C38 purity doctrine).

    Args:
        log_dir: the logging root (e.g. PROJECT_ROOT/logs).

    Returns:
        The handoff root path (not created here — creation is the
        writer's job, stage-side).
    """
    return Path(log_dir) / "handoff"


def run_handoff_dir(handoff_root_dir: Path, run_id: str) -> Path:
    """Derive one run's handoff folder (``<handoff_root>/<run_id>``).

    The run_id is the EXISTING pipeline run identity (T6-06): one per
    logical run spanning stg→trf→dwh, cross-referencing the history DB
    ``runs`` row and the ``logs/runs/<run_id>/`` log folder. It must be
    a single path segment — empty/traversal values are refused, so a
    run_id can never escape its root.

    Args:
        handoff_root_dir: the handoff root (from handoff_root()).
        run_id: the run identity (single segment).

    Returns:
        The run's handoff folder path.

    Raises:
        ValueError: when run_id is not a non-empty single path segment.
    """
    _require_segment(run_id, "run_id")
    return Path(handoff_root_dir) / run_id


def handoff_dir(handoff_root_dir: Path, run_id: str, handoff: str) -> Path:
    """Derive one stage-handoff folder (``<root>/<run_id>/<handoff>``).

    The ``handoff`` argument is drawn from the CLOSED vocabulary
    HANDOFF_DIRS = {stg-trf, trf-dwh} — NOT the DB stage vocabulary
    {stg, trf, dwh}; the parameter is named ``handoff`` so implementers
    never confuse the two (T6-14).

    Args:
        handoff_root_dir: the handoff root (from handoff_root()).
        run_id: the run identity (single segment).
        handoff: the handoff folder name (closed vocabulary).

    Returns:
        The stage-handoff folder path.

    Raises:
        ValueError: when handoff is outside the closed vocabulary, or
            run_id is not a single path segment.
    """
    _require_in_vocab(handoff, HANDOFF_DIRS, "handoff folder")
    return run_handoff_dir(handoff_root_dir=handoff_root_dir, run_id=run_id) / handoff


def _require_nonempty_str(value: object, what: str) -> None:
    """Raise unless ``value`` is a non-empty str (boundary validation).

    The ``object`` parameter type is deliberate: the runtime check must
    be real for ANY caller (pyright strict honours the declared types,
    the guard honours the world).
    """
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{what} must be a non-empty string, got {value!r}")


def _require_ts(value: object, what: str) -> None:
    """Raise unless ``value`` matches the frozen timestamp grammar.

    fullmatch, not match — the trailing-newline anchor trap (G1-HEALTH-001)
    applies to the timestamp grammar exactly as to the ID grammar.
    """
    if not isinstance(value, str) or _MARKER_TS_PATTERN.fullmatch(value) is None:
        raise ValueError(
            f"{what} must be UTC basic form %Y%m%dT%H%M%SZ "
            f"(\\d{{8}}T\\d{{6}}Z), got {value!r}"
        )


def _require_in_vocab(value: object, vocab: frozenset[str], what: str) -> None:
    """Raise unless ``value`` is a str inside the closed vocabulary."""
    if not isinstance(value, str) or value not in vocab:
        raise ValueError(
            f"{what} {value!r} is outside the closed vocabulary {sorted(vocab)}"
        )


def _require_segment(value: object, what: str) -> None:
    """Raise unless ``value`` is a non-empty single path segment.

    Self-contained on purpose: the isinstance check narrows ``value`` to
    str for the Path call below, and the refusal message names the
    segment rule (the test suite matches it).
    """
    if (
        not isinstance(value, str)
        or value in _NON_SEGMENTS
        or Path(value).name != value
    ):
        raise ValueError(
            f"{what} {value!r} must be a non-empty single path segment "
            f"(no '/', no '.', no '..')"
        )
