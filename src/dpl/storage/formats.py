"""dpl.storage.formats — writer format registry (T-003 B-009, R-019).

The registry seam of the storage family (DD-011 rev. 2): every output
format the writer can produce is DECLARED here as a capability record —
extension, COPY-options ownership, what it supports (key? parts?
compression?) and its verification method. The writer's orchestration
stays format-blind: it consults the registry declaratively, and a new
format is a registry entry + its encoder behaviour, with ZERO change
to the atomic publish choreography (the same seam philosophy as the
engine adapter — orchestration is constant, encoders are the
variability).

Rev. 2 scope (owner design-improvement session 2026-12-06): `parquet`
ships NOW; csv is DEFERRED — export is password-protected parquet
only, and a future password-zipped-csv plugs in as a new registry
entry when a real need appears. The SEAM is the deliverable: the
registry-extension test registers a synthetic third format and proves
the writer orchestration runs it untouched.

Doctrine notes carried from the family contract:
- capabilities are DECLARED DATA, not scattered ifs: the writer's
  refusals (key-in-export, parts/compression applicability) fire from
  these fields, keeping the orchestrator honest (DD-011 rationale).
- verification METHOD is declared per format: parquet verifies by a
  fresh-session read-back with the footer key (writer._verify_parts);
  a future format must state how IT proves the published bytes.
- the registry never touches the engine: COPY-options assembly lives
  in the writer, which knows the DuckDB dialect (engine seam, R-012);
  the registry only gates WHAT the writer may assemble.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from dpl.storage.errors import SpecInvalid

__func_msg__ = {
    "name": "storage_formats",
    "invocation": "",
    "category": "storage",
    "purpose": (
        "Format registry of the dpl.storage writer service:\n"
        "   each output format is a declared capability record\n"
        "   (extension, key/parts/compression support, verification\n"
        "   method); the writer stays format-blind and consults this\n"
        "   registry declaratively - new formats plug in without any\n"
        "   change to the atomic publish orchestration"
    ),
}


@dataclass(frozen=True)
class FormatEncoder:
    """One format's declared capabilities (R-019, DD-011 rev. 2).

    Frozen by design: capability drift mid-writer-life would fork the
    orchestrator's decisions — a format's declaration is as immutable
    as an interface. The writer reads these fields declaratively; it
    never guesses (``supports_key=False`` means key-use REFUSED, not
    key-ignored).
    """

    name: str
    extension: str
    supports_key: bool
    supports_parts: bool
    supports_compression: bool
    #: how this format proves published bytes are good (declared,
    #: operator-readable; parquet = fresh-session footer-key read-back)
    verify_method: str
    #: optional per-format constructor shim for registered encoders
    #: that need one (reserved for future formats; parquet needs none)
    encoder_hook: Callable[[], object] | None = None


#: The shipped parquet entry (B-009). Extension includes the dot; the
#: writer derives part names as {prefix}-NNNN{extension}.
PARQUET_ENCODER = FormatEncoder(
    name="parquet",
    extension=".parquet",
    supports_key=True,
    supports_parts=True,
    supports_compression=True,
    verify_method="fresh-session read-back: row count + footer/ciphertext decode (writer._verify_parts)",
)

#: The registry itself: name -> declared capabilities. csv is absent
#: BY DESIGN (DD-011 rev. 2: csv deferred; export is password-
#: protected parquet only). Absence is a refusal, never a fallback.
FORMAT_REGISTRY: dict[str, FormatEncoder] = {"parquet": PARQUET_ENCODER}


def get_encoder(format_name: str) -> FormatEncoder:
    """Fetch a format's capability record; refuse unknowns BY NAME.

    An unknown format is a caller-input error (SpecInvalid), raised
    before any I/O: the refusal names the requested format and the
    formats that ARE registered, so the operator can fix the
    declaration in one look.
    """
    encoder = FORMAT_REGISTRY.get(format_name)
    if encoder is None:
        raise SpecInvalid(
            f"StorageWriter refused: unknown output format "
            f"{format_name!r}; registered formats: "
            f"{sorted(FORMAT_REGISTRY)}. csv is deferred by design "
            "(DD-011 rev. 2: export is password-protected parquet "
            "only); register a new format via FORMAT_REGISTRY only "
            "with its own capability record."
        )
    return encoder


def register_format(encoder: FormatEncoder) -> None:
    """Register a new format encoder (the B-009 seam, R-019).

    Third formats (a future password-zipped-csv, xlsx, json, ...)
    enter through THIS door: declare capabilities, get writer support
    with zero orchestration change. Re-registering an existing name is
    refused (SpecInvalid) — one format, one declaration, no drift.
    """
    if encoder.name in FORMAT_REGISTRY:
        raise SpecInvalid(
            f"format {encoder.name!r} is already registered; "
            "re-registration would fork the orchestrator's "
            "capability decisions - extend the existing record "
            "or pick a new name"
        )
    FORMAT_REGISTRY[encoder.name] = encoder
