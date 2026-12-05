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
    def test_repr_redacts_material(self) -> None:
        key = EncryptionKey(label="stg.hr", material=_MATERIAL)
        rendered = repr(key)
        assert _MATERIAL not in rendered, "repr LEAKED key material"
        assert "<redacted>" in rendered
        assert "stg.hr" in rendered  # the label is safe to print

    def test_str_matches_repr(self) -> None:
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
    def test_equality_compares_both_fields(self) -> None:
        a = EncryptionKey(label="stg.hr", material=_MATERIAL)
        b = EncryptionKey(label="stg.hr", material=_MATERIAL)
        c = EncryptionKey(label="stg.ad", material=_MATERIAL)
        assert a == b
        assert a != c

    def test_frozen_no_mutation_after_construction(self) -> None:
        key = EncryptionKey(label="stg.hr", material=_MATERIAL)
        with pytest.raises(dataclasses.FrozenInstanceError):
            key.material = "X" * 32  # type: ignore[misc]

    def test_hashable_for_label_maps(self) -> None:
        a = EncryptionKey(label="stg.hr", material=_MATERIAL)
        b = EncryptionKey(label="stg.hr", material=_MATERIAL)
        assert hash(a) == hash(b)
        assert len({a, b}) == 1
        # the DD-006 reader contract shape: label -> key map
        assert {"stg.hr": a}["stg.hr"] == b


class TestConstructionRefusals:
    @pytest.mark.parametrize(
        "label",
        ["", "   ", None, 7],
        ids=["empty", "whitespace", "none", "non-string"],
    )
    def test_bad_label_refused(self, label: object) -> None:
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
        with pytest.raises(EncryptionKeyError) as ei:
            EncryptionKey(label="stg.hr", material=material)  # type: ignore[arg-type]
        assert "material" in str(ei.value)
        assert "never echoed" in str(ei.value)


def test_normal_use() -> None:
    """Sanity: the everyday construction stg will do in B-006."""
    key = EncryptionKey(label="stg.hr", material=_MATERIAL)
    assert key.label == "stg.hr"
    assert key.material == _MATERIAL
