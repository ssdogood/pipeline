"""dpl.storage.keys — the caller-declared encryption key object (R-007, DD-003).

``EncryptionKey`` is the ONLY form in which key material enters this
package. Callers resolve material from whatever store they own (stg
uses the PT-048 Fernet vault exactly as today) and hand over this
object; the package is vault-blind by design — it never imports
dpl.secrets and never acquires keys itself.

Redaction rule (NFR-002): key material exists in memory only, for the
shortest practical lifetime. It never appears in logs, stats, or
error messages — ``__repr__`` therefore shows the label and a redacted
marker, never the material. The label is safe to print: it is what
engines register and manifests may stamp (PT-048 precedent: labels are
pure strings, nothing parses them).

Note the deliberate asymmetry: ``__eq__`` DOES compare material
(dataclass default; callers and tests must be able to verify key
equality), but ``__repr__`` does NOT render it. Equality is computed
on demand; repr is what leaks.

Frozen: a key object handed to a writer/reader cannot be mutated in
flight after the engine registers it (hashability rides along —
frozen dataclasses hash their fields, so keys can sit in sets/maps).
"""

from __future__ import annotations

from dataclasses import dataclass

from dpl.storage.errors import EncryptionKeyError

_REDACTED = "<redacted>"


@dataclass(frozen=True)
class EncryptionKey:
    """Caller-declared parquet encryption key: label + material.

    label:    the external name engines register under (what manifests
              may stamp) — e.g. "stg.hr". A pure label; nothing parses it.
    material: the actual key bytes/characters. MEMORY-ONLY: never
              logged, never persisted, never rendered by repr.
    """

    label: str
    material: str

    def __post_init__(self) -> None:
        """Validate at construction: a malformed key never reaches a session.

        Refuse-by-name (R-013, EncryptionKeyError) on an empty/non-str
        label or material. The material itself is never echoed - only
        its defect is named (NFR-002).
        """
        # Refuse-by-name at construction: a malformed key object never
        # reaches an engine session (R-013, EncryptionKeyError). The
        # material itself is never echoed — only its defect is named.
        if not isinstance(self.label, str) or not self.label.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise EncryptionKeyError(
                "EncryptionKey refused: label must be a non-empty string "
                "(got "
                f"{self.label!r}); supply the engine-registration label, "
                "e.g. EncryptionKey(label='stg.hr', material=...)"
            )
        if not isinstance(self.material, str) or not self.material.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise EncryptionKeyError(
                "EncryptionKey refused: material must be a non-empty "
                "string (e.g. a 32-character AES-256 key); key material "
                "is memory-only and is never echoed in error messages"
            )

    def __repr__(self) -> str:
        """Label visible (safe to log), material REDACTED (NFR-002)."""
        return f"EncryptionKey(label={self.label!r}, material={_REDACTED})"
