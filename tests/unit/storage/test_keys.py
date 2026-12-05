"""EncryptionKey value-object proofs (R-007, DD-003, NFR-002, AC-010 side).

Pins the security-bearing properties of the ONE object key material
may travel in:
  - repr redaction: material NEVER renders — the leak surface is repr
  - equality compares material but does not print it
  - frozen: no mutation after construction (an engine-registered key
    cannot be swapped in flight)
  - hashable: keys can sit in sets/maps (label->key dictionaries)
  - construction refusals: malformed label/material never reach an
    engine session (R-013, named, material never echoed)

Offline: pure imports + tmp_path only.
"""

from __future__ import annotations

import dataclasses

import pytest

from dpl.storage import EncryptionKey
from dpl.storage.errors import EncryptionKeyError

_MATERIAL = "K" * 32  # same shape as PT-048 material: 32 characters


class TestRedaction:
    """NFR-002 (security-critical): key material NEVER renders —
    repr, str, common containers, or exception text — while the label
    stays printable."""

    def test_repr_redacts_material(self) -> None:
        """repr shows the label + a <redacted> marker, never material."""
        key = EncryptionKey(label="stg.hr", material=_MATERIAL)
        rendered = repr(key)
        assert _MATERIAL not in rendered, "repr LEAKED key material"
        assert "<redacted>" in rendered
        assert "stg.hr" in rendered  # the label is safe to print

    def test_str_matches_repr(self) -> None:
        """dataclass str delegates to repr: redaction rides along."""
        key = EncryptionKey(label="stg.hr", material=_MATERIAL)
        assert _MATERIAL not in str(key)
        assert repr(key) == str(key)  # dataclass str delegates to repr

    def test_no_material_in_common_containers(self) -> None:
        """repr-leak surface includes containers — dicts, lists, f-strings."""
        key = EncryptionKey(label="stg.hr", material=_MATERIAL)
        assert _MATERIAL not in repr({"key": key})
        assert _MATERIAL not in repr([key])
        assert _MATERIAL not in f"writer using {key}"

    def test_traceback_and_exception_chain_never_carries_material(self) -> None:
        """Errors raised WITH a key in context must not echo it (NFR-002)."""
        key = EncryptionKey(label="stg.hr", material=_MATERIAL)
        try:
            raise EncryptionKeyError(f"registration refused for {key}")
        except EncryptionKeyError as exc:
            assert _MATERIAL not in str(exc)


class TestValueSemantics:
    """Dataclass semantics the consumers rely on: equality for
    round-trip verification, frozen for in-flight immutability,
    hashability for the DD-006 label->key map."""

    def test_equality_compares_both_fields(self) -> None:
        """Equal iff label AND material match (tests must be able to
        verify key equality; distinct labels are distinct keys)."""
        a = EncryptionKey(label="stg.hr", material=_MATERIAL)
        b = EncryptionKey(label="stg.hr", material=_MATERIAL)
        c = EncryptionKey(label="stg.ad", material=_MATERIAL)
        assert a == b
        assert a != c

    def test_frozen_no_mutation_after_construction(self) -> None:
        """A handed-over key cannot be mutated in flight after the
        engine registers it (frozen dataclass)."""
        key = EncryptionKey(label="stg.hr", material=_MATERIAL)
        with pytest.raises(dataclasses.FrozenInstanceError):
            key.material = "X" * 32  # type: ignore[misc]

    def test_hashable_for_label_maps(self) -> None:
        """Keys sit in sets/maps (frozen fields hash); the DD-006
        reader contract shape {label: key} works."""
        a = EncryptionKey(label="stg.hr", material=_MATERIAL)
        b = EncryptionKey(label="stg.hr", material=_MATERIAL)
        assert hash(a) == hash(b)
        assert len({a, b}) == 1
        # the DD-006 reader contract shape: label -> key map
        assert {"stg.hr": a}["stg.hr"] == b


class TestConstructionRefusals:
    """Malformed keys refuse BY NAME at construction (R-013) and the
    refusal never echoes the supplied material (NFR-002)."""

    @pytest.mark.parametrize(
        "label",
        ["", "   ", None, 7],
        ids=["empty", "whitespace", "none", "non-string"],
    )
    def test_bad_label_refused(self, label: object) -> None:
        """Empty/None/non-string labels refuse as EncryptionKeyError
        naming 'label'; material never echoed."""
        with pytest.raises(EncryptionKeyError) as ei:
            EncryptionKey(label=label, material=_MATERIAL)  # type: ignore[arg-type]
        assert "label" in str(ei.value)
        assert _MATERIAL not in str(ei.value)

    @pytest.mark.parametrize(
        "material",
        ["", "   ", None, 7],
        ids=["empty", "whitespace", "none", "non-string"],
    )
    def test_bad_material_refused_without_echo(self, material: object) -> None:
        """Empty/None/non-string materials refuse; the refusal states
        the material is 'never echoed' — and never echoes it."""
        with pytest.raises(EncryptionKeyError) as ei:
            EncryptionKey(label="stg.hr", material=material)  # type: ignore[arg-type]
        assert "material" in str(ei.value)
        assert "never echoed" in str(ei.value)


def test_normal_use() -> None:
    """Sanity: the everyday construction stg will do in B-006."""
    key = EncryptionKey(label="stg.hr", material=_MATERIAL)
    assert key.label == "stg.hr"
    assert key.material == _MATERIAL
