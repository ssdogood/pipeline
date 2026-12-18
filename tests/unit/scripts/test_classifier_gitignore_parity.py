# tests/unit/scripts/test_classifier_gitignore_parity.py
"""T-010 B-007 (J-061): the release classifier's live-env vocabulary
parity guard.

The observation this armours against: ``LIVE_ENV_FOLDERS`` in
scripts/build_release.py hardcodes the live-env words .gitignore protects;
if .gitignore ever gains a FOURTH live-env word, the classifier must
follow — and nothing guarded that. This test makes the drift impossible:

  * the parity check parses the REPO's real .gitignore mechanically
    (config/<word>/ entries — no hardcoded copy inside the test) and
    asserts equality with the classifier's frozenset;
  * the injection test proves the detector works: a synthetic .gitignore
    carrying a fourth word (staging) yields a mismatch the parity
    assertion would catch.

Import mechanism (T-010-IP-001): importlib spec-from-file-location —
``scripts/`` is not an importable package; the existing
test_build_release_classifier.py uses the same seam.

Born pyright-STRICT (ratchet: new files join the strict list same batch).
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "build_release.py"
_GITIGNORE = _REPO / ".gitignore"


def _load_build_release() -> types.ModuleType:
    """Load scripts/build_release.py by path (scripts is not a package)."""
    name = "dpl_build_release_t010_parity"
    spec = importlib.util.spec_from_file_location(name, _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _live_env_words(text: str) -> set[str]:
    """The literal config/<word>/ entries a .gitignore protects.

    Mechanical parse: an entry shaped ``config/<word>/`` where <word> is
    a single literal segment (no globs, no slashes). Comments and the
    ``config/*/...`` family patterns never qualify.
    """
    words: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("config/") and line.endswith("/"):
            word = line[len("config/") : -1]
            if word and "*" not in word and "/" not in word:
                words.add(word)
    return words


class TestClassifierGitignoreParity:
    def test_classifier_vocabulary_matches_gitignore(self) -> None:
        """THE guard: the classifier's frozenset IS the .gitignore's
        protected config/ words — drift in either direction fails here."""
        mod = _load_build_release()
        assert set(mod.LIVE_ENV_FOLDERS) == _live_env_words(
            _GITIGNORE.read_text(encoding="utf-8")
        )

    def test_injected_fourth_word_is_detected(self) -> None:
        """The detector proof (IP Test Plan B-007): a .gitignore carrying
        a fourth live-env word yields a mismatch the parity assertion
        would catch — the guard is mechanical, not vigilance."""
        fake = _GITIGNORE.read_text(encoding="utf-8") + "\nconfig/staging/\n"
        words = _live_env_words(fake)
        assert "staging" in words
        mod = _load_build_release()
        assert set(mod.LIVE_ENV_FOLDERS) != words, (
            "the parity check must NOTICE a fourth .gitignore word"
        )

    def test_parser_ignores_glob_and_comment_lines(self) -> None:
        """The parse is conservative: glob families and comments never
        masquerade as protected words."""
        fake = (
            "# config/development/\n"
            "config/*/stg/backups/*\n"
            "config/development/\n"
            "config/nested/thing/\n"
        )
        assert _live_env_words(fake) == {"development"}
