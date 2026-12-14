# tests/unit/budget/test_gate.py
"""T-008 B-003 — the machine-wide turnstile, born strict.

Proves the BR requirements that live in dpl/budget/gate.py:
  - R-003: the live-session count never exceeds the cap, every waiting
    requester eventually obtains a session (starve-free), work is never
    dropped;
  - R-004 (the mechanism's cross-process half): two PROCESSES never hold
    the same slot (OS-lock exclusion, proven with real child processes);
  - the in-process bitmap is the thread-exclusion authority (OS locks are
    owner-transparent same-process - proven directly);
  - crash safety: a process killed while holding a slot releases it for
    everyone (kernel semantics);
  - both platform lock branches are exercised on every platform (the
    non-native branch via a faked module in sys.modules - the coverage
    trick used for total_system_memory_bytes).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import IO

import pytest

from dpl.budget import gate as gate_mod
from dpl.budget.gate import SessionGate

# ------------------------------------------------------------ validation ---


@pytest.mark.parametrize("bad", [0, -1, True, False, "8", None, 2.0])
def test_session_gate_refuses_bad_cap(bad: object, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_sessions"):
        SessionGate(tmp_path, bad)  # type: ignore[arg-type]


def test_gate_dir_and_cap_exposed(tmp_path: Path) -> None:
    g = SessionGate(tmp_path, 3)
    assert g.max_sessions == 3
    assert (tmp_path / gate_mod.GATE_DIR_NAME).is_dir()


# ------------------------------------------------------- thread exclusion ---
def test_threads_never_exceed_the_cap(tmp_path: Path) -> None:
    cap = 2
    g = SessionGate(tmp_path, cap)
    live = 0
    peak = 0
    peak_lock = threading.Lock()
    errors: list[BaseException] = []

    def worker() -> None:
        nonlocal live, peak
        try:
            for _ in range(5):
                slot = g.acquire()
                with peak_lock:
                    live += 1
                    peak = max(peak, live)
                assert 0 <= slot < cap
                with peak_lock:
                    live -= 1
                g.release(slot)
        except Exception as exc:  # noqa: BLE001 - test sentinel
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    assert not errors
    assert peak <= cap
    assert peak >= 1  # the gate actually admitted someone


def test_bitmap_blocks_the_same_slot_within_one_process(tmp_path: Path) -> None:
    # cap=1: a second acquirer (another thread) must WAIT, not share the slot
    g = SessionGate(tmp_path, 1)
    first = g.acquire()
    proceeded = threading.Event()

    def second() -> None:
        g.acquire()
        proceeded.set()

    t = threading.Thread(target=second)
    t.start()
    assert not proceeded.wait(timeout=0.3), "second acquirer must block"
    g.release(first)
    assert proceeded.wait(timeout=10)
    t.join(timeout=10)
    assert not t.is_alive()


def test_admit_releases_on_exception(tmp_path: Path) -> None:
    g = SessionGate(tmp_path, 1)
    with pytest.raises(RuntimeError), g.admit():
        raise RuntimeError("boom")
    # the slot is free again: a fresh acquire succeeds immediately
    slot = g.acquire()
    assert slot == 0
    g.release(slot)


def test_release_unknown_and_double_release_are_noops(tmp_path: Path) -> None:
    g = SessionGate(tmp_path, 2)
    slot = g.acquire()
    g.release(slot)
    g.release(slot)  # double release: swallowed, not raised
    g.release(99)  # unknown slot: swallowed, not raised
    again = g.acquire()
    assert 0 <= again < 2
    g.release(again)


# ----------------------------------------------------- cross-process (R-004) ---
_CHILD_ACQUIRE_HOLD = (
    "import sys\n"
    "from dpl.budget.gate import SessionGate\n"
    "g = SessionGate(sys.argv[1], int(sys.argv[2]))\n"
    "slot = g.acquire()\n"
    "print(slot, flush=True)\n"
    "sys.stdin.readline()\n"  # parent releases by closing stdin
    "g.release(slot)\n"
)

_CHILD_ACQUIRE_CRASH = (
    "import os, sys\n"
    "from dpl.budget.gate import SessionGate\n"
    "g = SessionGate(sys.argv[1], int(sys.argv[2]))\n"
    "g.acquire()\n"
    "os._exit(137)\n"
)


def _spawn(code: str, scratch: Path, cap: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", code, str(scratch), str(cap)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )


def test_two_processes_never_hold_the_same_slot(tmp_path: Path) -> None:
    cap = 2
    p1 = _spawn(_CHILD_ACQUIRE_HOLD, tmp_path, cap)
    assert p1.stdin is not None and p1.stdout is not None
    slot1 = int(p1.stdout.readline().decode().strip())
    p2 = _spawn(_CHILD_ACQUIRE_HOLD, tmp_path, cap)
    assert p2.stdin is not None and p2.stdout is not None
    slot2 = int(p2.stdout.readline().decode().strip())
    # p1 still holds its slot (stdin open): the OS lock must give p2 a DIFFERENT one
    assert slot1 != slot2
    p1.stdin.close()
    p2.stdin.close()
    assert p1.wait(timeout=15) == 0
    assert p2.wait(timeout=15) == 0


def test_crashed_process_releases_its_slot(tmp_path: Path) -> None:
    cap = 1
    child = _spawn(_CHILD_ACQUIRE_CRASH, tmp_path, cap)
    assert child.wait(timeout=15) == 137
    # the kernel released the child's lock: the parent takes ALL slots now
    done = threading.Event()

    def take_all() -> None:
        for _ in range(cap):
            SessionGate(tmp_path, cap).acquire()
        done.set()

    t = threading.Thread(target=take_all)
    t.start()
    assert done.wait(timeout=10), "a crashed holder must not block the gate"
    t.join(timeout=10)


# ------------------------------------------------- platform lock branches ---
# BOTH fake-module tests run on EVERY platform: together they cover both
# branches' bodies everywhere (the coverage trick used for
# total_system_memory_bytes), so gate.py is 100% on macOS AND on the
# Windows office box.


def _open_slot_file(path: Path):
    """Create-and-open a lock file the way the gate does (O_CREAT)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    return os.fdopen(fd, "rb+", buffering=0)


def test_posix_lock_primitives_real_flock(tmp_path: Path) -> None:
    if os.name == "nt":  # pragma: no cover - the Windows box runs the fakes
        pytest.skip("real-flock test is POSIX-native")
    fh1 = _open_slot_file(tmp_path / "slot.lock")
    try:
        assert gate_mod._posix_try_lock(fh1) is True  # pyright: ignore[reportPrivateUsage]
        gate_mod._posix_unlock(fh1)  # pyright: ignore[reportPrivateUsage]
        assert gate_mod._posix_try_lock(fh1) is True  # pyright: ignore[reportPrivateUsage]
        gate_mod._posix_unlock(fh1)  # pyright: ignore[reportPrivateUsage]
    finally:
        fh1.close()


def test_nt_lock_primitives_via_fake_msvcrt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[int, int, int]] = []

    class _FakeMsvcrt(types.ModuleType):
        LK_NBLCK = 2
        LK_UNLCK = 4

        def locking(self, fd: int, mode: int, length: int) -> None:
            calls.append((fd, mode, length))
            if mode == _FakeMsvcrt.LK_NBLCK and len(calls) > 1:
                raise OSError(13, "locked")  # second attempt: held

    monkeypatch.setitem(sys.modules, "msvcrt", _FakeMsvcrt("msvcrt"))
    fh = _open_slot_file(tmp_path / "slot.lock")
    try:
        assert gate_mod._nt_try_lock(fh) is True  # pyright: ignore[reportPrivateUsage]
        assert gate_mod._nt_try_lock(fh) is False  # fake reports contention  # pyright: ignore[reportPrivateUsage]
        gate_mod._nt_unlock(fh)  # pyright: ignore[reportPrivateUsage]
    finally:
        fh.close()
    assert calls


def test_posix_lock_primitives_via_fake_fcntl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Runs on EVERY platform (both branches stay 100% everywhere)."""
    state = {"locked": False}

    class _FakeFcntl(types.ModuleType):
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        def flock(self, fd: int, op: int) -> None:
            if op == _FakeFcntl.LOCK_EX | _FakeFcntl.LOCK_NB and state["locked"]:
                raise OSError(35, "would block")
            if op == _FakeFcntl.LOCK_UN:
                state["locked"] = False
            else:
                state["locked"] = True

    monkeypatch.setitem(sys.modules, "fcntl", _FakeFcntl("fcntl"))
    fh = _open_slot_file(tmp_path / "slot.lock")
    try:
        assert gate_mod._posix_try_lock(fh) is True  # pyright: ignore[reportPrivateUsage]
        assert gate_mod._posix_try_lock(fh) is False  # pyright: ignore[reportPrivateUsage]
        gate_mod._posix_unlock(fh)  # pyright: ignore[reportPrivateUsage]
        assert gate_mod._posix_try_lock(fh) is True  # pyright: ignore[reportPrivateUsage]
    finally:
        fh.close()


def test_round_robin_rotation_is_deterministic(tmp_path: Path) -> None:
    """The IP's fairness promise, deterministically: with one slot free at
    a time, sequential acquisitions ALTERNATE slots (the rotating start
    index) - no slot is permanently favoured (T-008-TEST-002)."""
    g = SessionGate(tmp_path, 2)
    seen: list[int] = []
    for _ in range(4):
        slot = g.acquire()
        seen.append(slot)
        g.release(slot)
    assert seen == [0, 1, 0, 1]


def test_waiters_never_permanently_starve(tmp_path: Path) -> None:
    """R-003's starve-free guarantee, observed: while a holder cycles
    slots, EVERY waiting thread eventually obtains one within a bounded
    wait (T-008-TEST-002)."""
    g = SessionGate(tmp_path, 1)
    stop = threading.Event()

    def holder() -> None:
        while not stop.is_set():
            slot = g.acquire()
            g.release(slot)

    h = threading.Thread(target=holder)
    h.start()
    obtained: list[int] = []
    obtained_lock = threading.Lock()

    def waiter() -> None:
        slot = g.acquire()
        with obtained_lock:
            obtained.append(slot)
        g.release(slot)

    waiters = [threading.Thread(target=waiter) for _ in range(3)]
    for w in waiters:
        w.start()
    for w in waiters:
        w.join(timeout=15)
        assert not w.is_alive(), "a waiter permanently starved"
    stop.set()
    h.join(timeout=10)
    assert len(obtained) == 3


def test_peak_high_water_tracks_concurrency(tmp_path: Path) -> None:
    """R-008's third element (Vivas T-008-TEST-004): the gate records the
    OBSERVED peak of concurrently held slots - a high-water mark that
    persists after release (per-process; machine-wide is the sum across
    co-running processes, per OG/RB)."""
    from dpl.budget import observed_peak

    assert observed_peak(tmp_path) == 0
    g = SessionGate(tmp_path, 2)
    a = g.acquire()
    assert observed_peak(tmp_path) == 1
    b = g.acquire()
    assert observed_peak(tmp_path) == 2
    g.release(a)
    g.release(b)
    # high-water persists: releasing does not rewrite history
    assert observed_peak(tmp_path) == 2


def test_relative_and_absolute_spellings_share_one_turnstile(
    tmp_path: Path,
) -> None:
    """B-004 wiring invariant: a RELATIVE scratch_root anchors at the
    project root, so the stg seam (settings spelling) and the engine seam
    (house_scratch_root spelling) resolve to ONE registry key - one
    turnstile per machine, whatever spelling each seam was handed."""
    from dpl.common.paths import get_project_root

    key = str(get_project_root() / "data/scratch" / gate_mod.GATE_DIR_NAME)
    g_rel = SessionGate("data/scratch", 2)
    g_abs = SessionGate(get_project_root() / "data/scratch", 2)
    assert g_rel.max_sessions == 2
    a = g_rel.acquire()
    b: int | None = None
    try:
        b = g_abs.acquire()  # same registry: the bitmap gives a DIFFERENT slot
        assert {a, b} == {0, 1}
        assert gate_mod._HELD.get(key) == {0, 1}  # pyright: ignore[reportPrivateUsage]
    finally:
        g_rel.release(a)
        if b is not None:
            g_abs.release(b)


def test_scan_skips_an_os_locked_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The _scan path where a slot is held by ANOTHER process: the failed
    attempt closes its handle and moves on (the in-process coverage for
    the OS-contention branch, which the subprocess tests exercise out of
    process)."""
    calls = {"n": 0}
    real = gate_mod._os_try_lock  # pyright: ignore[reportPrivateUsage]

    def flaky(fh: IO[bytes]) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            return False  # simulate a slot held by another process
        return real(fh)

    monkeypatch.setattr(gate_mod, "_os_try_lock", flaky)
    g = SessionGate(tmp_path, 1)
    slot = g.acquire()
    assert slot == 0
    g.release(slot)


def test_dispatch_follows_the_platform(tmp_path: Path) -> None:
    # _os_try_lock/_os_unlock route through _DISPATCH[os.name]; the gate
    # tests above already exercised the native branch end-to-end - this
    # pins the dispatch table itself.
    assert set(gate_mod._DISPATCH) == {"nt", "posix"}  # pyright: ignore[reportPrivateUsage]
    g = SessionGate(tmp_path, 1)
    slot = g.acquire()
    g.release(slot)
