# dpl/budget/gate.py
"""T-008 — the machine-wide turnstile: at most N live DuckDB sessions.

The admission-control half of the aggregate bound (BR R-003/R-004, DD-003):
a SessionGate holds ``max_sessions`` slot files under
``<scratch_root>/budget_gate/``; a session may only exist while it holds
its slot. The COUNT is the guarantee - the per-session memory limits
(derived in dpl.budget.policy) then divide a fixed pie.

Two exclusion layers, because neither alone is sufficient:

  1. OS file locks (POSIX ``fcntl.flock`` / Windows ``msvcrt.locking``)
     give CROSS-PROCESS exclusion - two DPL processes on one machine can
     never hold the same slot. Crash safety comes free: the OS releases
     locks when a process dies (no stale-counter repair, unlike a SQLite
     counter row - DD-003's rejected alternative).
  2. A process-wide slot bitmap (``_HELD``) gives THREAD exclusion. The
     bitmap - not the OS - is the in-process authority BY DESIGN:
     deterministic, no fd churn, and independent of platform lock
     subtleties (flock(2) treats each open file description independently,
     so same-process fds DO conflict; msvcrt locks are per-handle -
     semantics this design chooses not to depend on). The OS layer's job
     is cross-process exclusion only (Vivas T-008-DOC-003).

Fairness: acquirers scan slots ROUND-ROBIN from a rotating start index,
and waiters poll with jittered backoff - every waiting requester eventually
obtains a session while sessions keep being released (starve-free, R-003).

NOT re-entrant: a thread must not acquire while it already holds every
slot (self-deadlock by construction - the bitmap skips its own slots and
there is nothing left to take). The session seams acquire once per session
and release at close; nesting is not a use case.

Slot files are coordination-only (C44 doctrine: coordination signals are
not records) - empty, no retention obligation, created on demand.

Born pyright-strict (ratchet convention, 2026-11-25).
"""

from __future__ import annotations

import os
import random
import threading
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import IO, BinaryIO, cast

__func_msg__ = {
    "name": "session gate",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "the machine-wide DuckDB session turnstile (T-008):\n"
        "   1. slot-file admission (OS locks cross-process, bitmap in-process),\n"
        "   2. round-robin + jittered-backoff waiting (starve-free),\n"
        "   3. crash-safe release (OS lock semantics)"
    ),
}

#: Directory name under scratch_root holding the slot files.
GATE_DIR_NAME = "budget_gate"

# ---------------------------------------------------------- platform locks ---
# The platform branches are plain functions selected through _DISPATCH at
# CALL time (not import time), so each branch's body is exercisable on
# the other platform by faking the module (sys.modules) - the coverage
# trick used for total_system_memory_bytes' Windows path.


_LockFn = Callable[[IO[bytes]], bool]
_UnlockFn = Callable[[IO[bytes]], None]
_LockFn3 = Callable[[int, int, int], object]


def _canonical_scratch_root(scratch_root: Path | str) -> Path:
    """Absolute scratch root: RELATIVE spellings anchor at the project
    root (dpl.common.paths), never at the cwd - so a relative
    'data/scratch' and its absolute twin resolve to ONE gate directory
    (B-004: the stg and storage seams must share one turnstile)."""
    root = Path(scratch_root).expanduser()
    if not root.is_absolute():
        from dpl.common.paths import get_project_root

        root = get_project_root() / root
    return root


def _posix_try_lock(fh: IO[bytes]) -> bool:
    """fcntl.flock non-blocking exclusive lock; False when held elsewhere."""
    import fcntl

    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _posix_unlock(fh: IO[bytes]) -> None:
    import fcntl

    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _nt_try_lock(fh: IO[bytes]) -> bool:
    """msvcrt byte-range non-blocking lock; False when held elsewhere."""
    import msvcrt

    # msvcrt is Windows-only and absent from the cross-platform stub
    # surface: getattr keeps the checkers quiet on every platform (the
    # house pattern from total_system_memory_bytes' windll path).
    locking = cast("_LockFn3", getattr(msvcrt, "locking", None))
    nb = getattr(msvcrt, "LK_NBLCK", 0)
    try:
        locking(fh.fileno(), nb, 1)
        return True
    except OSError:
        return False


def _nt_unlock(fh: IO[bytes]) -> None:
    import msvcrt

    locking = cast("_LockFn3", getattr(msvcrt, "locking", None))
    un = getattr(msvcrt, "LK_UNLCK", 0)
    fh.seek(0)
    locking(fh.fileno(), un, 1)


_DISPATCH: dict[str, tuple[_LockFn, _UnlockFn]] = {
    "nt": (_nt_try_lock, _nt_unlock),
    "posix": (_posix_try_lock, _posix_unlock),
}


def _os_try_lock(fh: IO[bytes]) -> bool:
    """Platform-selected non-blocking lock attempt."""
    lock_fn = _DISPATCH[os.name][0]
    return lock_fn(fh)


def _os_unlock(fh: IO[bytes]) -> None:
    """Platform-selected unlock."""
    unlock_fn = _DISPATCH[os.name][1]
    unlock_fn(fh)


# ------------------------------------------------- process-wide slot state ---
# One bitmap + one handle registry per gate-dir path, guarded by a single
# lock. The bitmap (not the OS) is the in-process authority BY DESIGN:
# deterministic, no fd churn, platform-lock-semantics-independent (the
# OS layer's job is cross-process exclusion only; T-008-DOC-003).
_STATE_LOCK = threading.Lock()
_HELD: dict[str, set[int]] = {}
_HANDLES: dict[str, dict[int, BinaryIO]] = {}
#: Per-gate-dir high-water mark of CONCURRENTLY held slots (T-008 B-005,
#: Vivas T-008-TEST-004: R-008's third element — the OBSERVED peak. The
#: stg seam builds fresh SessionGate instances per call, so the mark lives
#: HERE (module-level, keyed by the canonical gate dir), not on an
#: instance. Per-process semantics: each process logs its OWN peak;
#: machine-wide is the sum across co-running processes (a true machine-wide
#: observed peak would need coordination state T-008 keeps out of the gate).
_PEAK: dict[str, int] = {}


def observed_peak(scratch_root: Path | str) -> int:
    """The high-water mark of concurrently held slots for one gate dir.

    Per-process (this module's registry); 0 when no session was ever held
    under this spelling. The key canonicalises exactly like SessionGate's
    (relative spellings anchor at the project root), so every seam reading
    the same machine sees ONE number.
    """
    key = str(_canonical_scratch_root(scratch_root) / GATE_DIR_NAME)
    with _STATE_LOCK:
        return _PEAK.get(key, 0)


# Backoff: exponential to a ceiling, plus jitter so competing waiters do
# not convoy on the same release.
_WAIT_BASE_S = 0.001
_WAIT_CEILING_S = 0.02


def _validated_cap(value: object) -> int:
    """Runtime validation for untyped callers (settings can carry anything).

    Takes ``object`` on purpose: the declared ``int`` parameter of
    SessionGate would let the type checkers prove the isinstance
    unnecessary - the validation exists for the RUNTIME, and the house
    pattern (knob validation) validates through an object-typed seam.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"SessionGate: max_sessions must be an int >= 1, got {value!r}"
        )
    if value < 1:
        raise ValueError(f"SessionGate: max_sessions must be >= 1, got {value!r}")
    return value


class SessionGate:
    """Machine-wide turnstile: at most ``max_sessions`` live sessions.

    Args:
        scratch_root: the transient working area; slot files live under
            ``<scratch_root>/budget_gate/``.
        max_sessions: the cap (>= 1). Template value 8 comes from the
            policy layer (dpl.budget.policy), never from here.

    Raises:
        ValueError: when ``max_sessions`` is not an int >= 1.
    """

    def __init__(self, scratch_root: Path | str, max_sessions: int) -> None:
        self._dir = _canonical_scratch_root(scratch_root) / GATE_DIR_NAME
        self._cap = _validated_cap(max_sessions)
        # the registry key is the CANONICAL directory: every seam in the
        # process shares one turnstile per machine, whatever spelling of
        # paths.scratch_root each seam was handed (B-004 wiring)
        self._key = str(self._dir)
        self._rotate = 0
        self._dir.mkdir(parents=True, exist_ok=True)

    @property
    def max_sessions(self) -> int:
        """The cap this gate admits (read-only view for callers/logging)."""
        return self._cap

    def held_count(self) -> int:
        """Slots THIS process currently holds (the in-process bitmap view).

        T-010 B-010 (R-011): observability for the release guarantee —
        the armour test (test_gate_release_armor.py) and any future
        health surface read this instead of reaching into module globals.
        """
        return len(_HELD.get(self._key, set()))

    def acquire(self) -> int:
        """Block until a slot is free; return its index (0..cap-1).

        Round-robin scan from a rotating start index; waiters poll with
        jittered backoff. NOT re-entrant (module docstring). The backoff
        sleep happens OUTSIDE the state lock - holding it while waiting
        would starve every release() in the process (the scan is a brief
        critical section; the wait is not).
        """
        attempts = 0
        while True:
            index = self._scan()
            if index is not None:
                return index
            attempts += 1
            delay = min(_WAIT_CEILING_S, _WAIT_BASE_S * 2 ** min(attempts, 8))
            time.sleep(delay + random.random() * _WAIT_BASE_S)

    def _scan(self) -> int | None:
        """One round-robin pass under the state lock; None when all busy."""
        with _STATE_LOCK:
            held = _HELD.setdefault(self._key, set())
            handles = _HANDLES.setdefault(self._key, {})
            for offset in range(self._cap):
                index = (self._rotate + offset) % self._cap
                if index in held:
                    continue  # bitmap: this process already holds it
                handle = self._open_slot(index)
                if _os_try_lock(handle):
                    held.add(index)
                    handles[index] = handle
                    self._rotate = (index + 1) % self._cap
                    key = self._key
                    _PEAK[key] = max(_PEAK.get(key, 0), len(held))
                    return index
                handle.close()  # held by another process: try the next
            return None

    def release(self, slot: int) -> None:
        """Free a slot; safe on an unknown or already-released slot (no-op).

        The OS lock is released first, then the handle closed - a crash
        between the two is impossible from Python's view (both are
        in-memory operations on this thread's state), and a process crash
        anywhere releases the OS lock for everyone (kernel semantics).
        """
        with _STATE_LOCK:
            handle = _HANDLES.get(self._key, {}).pop(slot, None)
            _HELD.get(self._key, set()).discard(slot)
        if handle is not None:
            try:
                _os_unlock(handle)
            finally:
                handle.close()

    def admit(self) -> _Admission:
        """Acquire a slot for the duration of the block; release on exit."""
        return _Admission(self)

    def _open_slot(self, index: int) -> BinaryIO:
        """Open (creating on demand) the lock file for one slot."""
        path = self._dir / f"slot-{index}.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        return os.fdopen(fd, "rb+", buffering=0)


def attach_abandonment_backstop(con: object, on_abandon: Callable[[], None]) -> None:
    """T-010 B-010 (R-011/DD-009): the GC-driven release backstop.

    CPython's reference counting makes this effectively deterministic: when
    the LAST reference to ``con`` disappears (abandonment, a worker thread
    dying on BaseException, a teardown crash), ``on_abandon`` fires and the
    gate slot is released — MODULE-GLOBAL held state can no longer strand a
    bit against the owner's will. The explicit close path remains primary
    (release is idempotent); this backstop covers exactly the abandonment
    class close cannot see.

    ``on_abandon`` must NOT capture ``con`` itself (that would keep the
    object alive and defeat the backstop): capture the gate, slot and
    plain int keys instead.
    """
    try:
        weakref.finalize(con, on_abandon)
    except TypeError:
        # A non-weakrefable object: the explicit close path remains the
        # sole release owner (a platform fact, not an error).
        pass


class _Admission:
    """The context manager returned by SessionGate.admit().

    Hand-rolled instead of @contextlib.contextmanager, which the current
    typeshed marks deprecated (both checkers flag it).
    """

    __slots__ = ("_gate", "_slot")

    def __init__(self, gate: SessionGate) -> None:
        self._gate = gate
        self._slot: int | None = None

    def __enter__(self) -> None:
        self._slot = self._gate.acquire()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        slot = self._slot
        self._slot = None
        if slot is not None:
            self._gate.release(slot)
