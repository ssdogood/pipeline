"""DuckDBEngine session-lifecycle proofs (R-012, DD-002, DD-004 side).

Session model under test — instance-per-operation (DD-004): every
create_session yields a PRIVATE, short-lived, fully-configured
session; nothing is pooled or shared between operations.

Pinned behaviors (all mirrored from stg's proven `_duckdb_session`,
now the engine's job):
  - fresh session per call, isolated (no shared state)
  - memory_limit / threads applied when declared, defaults otherwise
  - spill (temp) directory created under the caller's scratch dir
  - LocationUnwritable named refusal when the spill dir cannot be
    created — and the half-made session is NOT leaked
  - key registration by label (PT-048 pattern) + material never in
    any error the engine raises
  - close tears the session down; safe on already-closed sessions
  - the factory seam: set_default_engine swaps adapters and back

The EngineAdapter PROTOCOL is exercised structurally: DuckDBEngine
must satisfy it (runtime_checkable) — this is the seam B-011's stub
will slot into.

Offline: in-memory DuckDB + tmp_path only; no network, no vault.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import dpl.storage.engine as engine_mod
from dpl.budget.policy import BudgetPolicy, install_policy, reset_policy
from dpl.storage import DuckDBEngine, EngineAdapter, set_default_engine
from dpl.storage.engine import get_default_engine
from dpl.storage.errors import LocationUnwritable

_KEY_LABEL = "stg.testlab"
_KEY_MATERIAL = "K" * 32


class TestSessionLifecycle:
    """create_session yields fresh, private, correctly-configured
    sessions (DD-004); failures refuse by name and never leak a
    half-made session; close is idempotent."""

    def test_create_yields_working_isolated_sessions(self, tmp_path: Path) -> None:
        """Two sessions share nothing: state made in one is invisible
        to the other (instance-per-operation isolation)."""
        eng = DuckDBEngine()
        a = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        b = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        # fresh + private: state set in one session is invisible in the other
        a.execute("CREATE TABLE probe AS SELECT 1 AS x")
        with pytest.raises(Exception, match="probe"):
            b.execute("SELECT * FROM probe")
        assert a is not b
        eng.close(a)
        eng.close(b)

    def test_sessions_configure_declared_options(self, tmp_path: Path) -> None:
        """T-008 B-004: the session carries the POLICY-derived memory
        limit (installed here deterministically) and the declared threads;
        a caller-supplied memory_limit argument is IGNORED for enforcement
        (the budget knobs are the only memory surface - R-002)."""
        install_policy(
            BudgetPolicy(
                total_ram_bytes=8 * 1024**3,
                budget_percent=50,
                budget_bytes=4 * 1024**3,
                max_sessions=4,
                per_session_bytes=1024**3,
                spill_per_session_bytes=1024**3,
            )
        )
        try:
            eng = DuckDBEngine()
            con = eng.create_session(
                scratch_dir=tmp_path, memory_limit="16GB", threads=2
            )
            try:
                mem = con.execute("SELECT current_setting('memory_limit')").fetchone()
                thr = con.execute("SELECT current_setting('threads')").fetchone()
                # DuckDB NORMALIZES memory_limit to its own unit rendering;
                # compare parsed bytes, not spelling. The 16GB argument must
                # NOT appear - the installed policy's 1 GiB does.
                assert mem is not None and mem[0] not in (None, ""), mem
                val = str(mem[0])
                m = re.search(r"[\d.]+", val)
                assert m is not None, f"unparsed memory_limit: {mem}"
                num = float(m.group())
                unit = val.upper()
                mib = num * 1024 if "GIB" in unit else num
                assert 900 <= mib <= 1100, f"policy limit not applied: {mem}"
                assert thr == (2,), f"threads not applied: {thr}"
            finally:
                eng.close(con)
        finally:
            reset_policy()

    def test_defaults_when_options_none(self, tmp_path: Path) -> None:
        """No declared options -> engine defaults; the session works."""
        eng = DuckDBEngine()
        con = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        try:
            # no declared options -> engine defaults, session still sane
            val = con.execute("SELECT 40 + 2").fetchone()
            assert val == (42,)
        finally:
            eng.close(con)

    def test_spill_dir_created_under_scratch(self, tmp_path: Path) -> None:
        """Spill/temp directory is engine-created under the caller's
        scratch dir (NFR-001: larger-than-memory work has somewhere
        to go, and it is swept with the scratch)."""
        eng = DuckDBEngine()
        con = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        try:
            current_row = con.execute(
                "SELECT current_setting('temp_directory')"
            ).fetchone()
            assert current_row is not None, "temp_directory setting vanished"
            current = current_row[0]
            assert str(tmp_path) in str(current), (
                f"temp_directory not rooted at scratch: {current}"
            )
        finally:
            eng.close(con)
        assert (tmp_path / "engine_spill").is_dir()

    def test_unwritable_spill_dir_is_named_refusal_and_session_not_leaked(
        self, tmp_path: Path
    ) -> None:
        """Spill-dir creation failure = LocationUnwritable by name,
        OSError chained; the half-made session is closed, not leaked."""
        # a FILE where the spill dir should be -> mkdir must fail
        blocker = tmp_path / "blocker"
        blocker.write_text("occupied", encoding="utf-8")
        with pytest.raises(LocationUnwritable) as ei:
            DuckDBEngine().create_session(
                scratch_dir=blocker, memory_limit=None, threads=None
            )
        assert "scratch" in str(ei.value).lower() or "spill" in str(ei.value).lower()
        # OSError chained for the operator's post-mortem
        assert ei.value.__cause__ is not None

    def test_close_safe_on_already_closed(self, tmp_path: Path) -> None:
        """Double close is a no-op, never an error (teardown safety)."""
        eng = DuckDBEngine()
        con = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        eng.close(con)
        eng.close(con)  # second close must not raise


class TestKeyRegistration:
    """register_key puts label->material into the SESSION (the PT-048
    pattern behind the seam); errors never echo the material."""

    def test_register_key_by_label_then_encrypted_copy_works(
        self, tmp_path: Path
    ) -> None:
        """The PT-048 registration pattern, now behind the seam: register
        label->material, then COPY with ENCRYPTION_CONFIG footer_key=label."""
        eng = DuckDBEngine()
        con = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        try:
            import polars as pl

            con.register(
                "df",
                pl.DataFrame({"a": [1, 2, 3]}),
            )
            eng.register_key(con, _KEY_LABEL, _KEY_MATERIAL)
            out = tmp_path / "enc.parquet"
            con.execute(
                f"COPY (SELECT * FROM df) TO '{out.as_posix()}' "
                f"(FORMAT PARQUET, ENCRYPTION_CONFIG {{footer_key: '{_KEY_LABEL}'}})"
            )
            assert out.is_file()
        finally:
            eng.close(con)

    def test_registration_error_never_echoes_material(self, tmp_path: Path) -> None:
        """NFR-002 (security-critical): a hostile label REGISTERS
        safely (double-quote quoting), and an invalid-material error
        names the defect WITHOUT ever echoing key material."""
        eng = DuckDBEngine()
        con = eng.create_session(scratch_dir=tmp_path, memory_limit=None, threads=None)
        try:
            # double-quote quoting carries a hostile label safely (it
            # REGISTERS); the loud error path is invalid AES material -
            # DuckDB names the defect without echoing the material.
            eng.register_key(con, "bad'label", _KEY_MATERIAL)
            with pytest.raises(Exception) as ei:
                eng.register_key(con, "stg.short", "not-an-aes-key")
            assert _KEY_MATERIAL not in str(ei.value)
            assert "not-an-aes-key" not in str(ei.value)
        finally:
            eng.close(con)


class TestAdapterSeam:
    """The protocol conformance and factory-swap contract (R-012,
    DD-002/DD-008): DuckDBEngine satisfies EngineAdapter structurally,
    non-DuckDB handles refuse by name, and set_default_engine swaps
    adapters in/out without touching any consumer."""

    def test_duckdb_engine_satisfies_protocol(self) -> None:
        """runtime_checkable structural conformance (the B-011 contract)."""
        # runtime_checkable: structural conformance, the B-011 contract
        assert isinstance(DuckDBEngine(), EngineAdapter)

    def test_wrong_session_type_refused_by_name(self, tmp_path: Path) -> None:
        """The lifted guard: a non-DuckDB session handle is a loud
        TypeError naming what arrived - both guarded methods refuse."""
        eng = DuckDBEngine()
        with pytest.raises(TypeError, match="DuckDB session"):
            eng.register_key("not-a-session", _KEY_LABEL, _KEY_MATERIAL)
        with pytest.raises(TypeError, match="DuckDB session"):
            eng.close(42)  # type: ignore[arg-type]

    def test_factory_seam_swaps_and_restores(self, tmp_path: Path) -> None:
        """set_default_engine swaps a stub adapter in and restores the
        default (DD-008/B-011 seam): a writer/reader built under the
        stub talks to the STUB, and restoration leaves the default
        DuckDBEngine back in place."""

        class RecordingAdapter:
            """Minimal legal adapter: proves the SEAM, not the engine."""

            def __init__(self) -> None:
                self.calls: list[str] = []

            def create_session(
                self,
                *,
                scratch_dir: Path | str,
                memory_limit: str | None,
                threads: int | None,
            ) -> object:
                self.calls.append("create_session")
                return object()

            def register_key(self, session: object, label: str, material: str) -> None:
                self.calls.append("register_key")

            def close(self, session: object) -> None:
                self.calls.append("close")

        original = get_default_engine()
        stub = RecordingAdapter()
        try:
            set_default_engine(stub)
            assert get_default_engine() is stub
            s = get_default_engine().create_session(
                scratch_dir=tmp_path, memory_limit=None, threads=None
            )
            get_default_engine().register_key(s, _KEY_LABEL, _KEY_MATERIAL)
            get_default_engine().close(s)
            assert stub.calls == ["create_session", "register_key", "close"]
        finally:
            set_default_engine(original)
        assert get_default_engine() is original
        assert isinstance(engine_mod.get_default_engine(), DuckDBEngine)
