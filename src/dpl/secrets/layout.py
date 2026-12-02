"""dpl.secrets.layout — secrets/ tree preflight (T-002 B-007b).

Refuses to run when secrets/ contains unexpected entries. Domain
owner: the secrets package guards its own tree (owner ruling
2026-12-02, dissolution flag ??(3)).
Moved verbatim from dpl/lib/common.py at T-002 B-007b dissolution;
no logic edits. See Tracker/items/T-002/b007-dissolution-table.md.
"""

from __future__ import annotations

import fnmatch

from dpl.env.loader import SECRET_DIR

ALLOWED_SECRET_FILES = frozenset({"secrets.fernet.bin", "secrets.sops.yaml"})
ALLOWED_SECRET_FILES_PATTERN = "stg_keys-*.bin"
ALLOWED_SECRET_DIRS = frozenset({"backups", "logs"})


def validate_secrets_layout() -> None:
    """Refuse to run when secrets/ contains unexpected entries.

    Passwords live ONLY in the vaults. Hidden files (macOS .DS_Store,
    the tool's transient .tmp files) are ignored; everything else that
    is not the two vault files, a PT-048 staging-key bin
    (stg_keys-<env>.bin), or backups//logs/ raises, naming the
    offenders. Raises ValueError; called by the extractors at startup.
    """
    if not SECRET_DIR.is_dir():
        raise ValueError(f"secrets directory not found: {SECRET_DIR}")
    offenders = []
    for entry in sorted(SECRET_DIR.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            if entry.name not in ALLOWED_SECRET_DIRS:
                offenders.append(entry.name + "/")
        elif entry.name not in ALLOWED_SECRET_FILES and not fnmatch.fnmatch(
            entry.name, ALLOWED_SECRET_FILES_PATTERN
        ):
            offenders.append(entry.name)
    if offenders:
        raise ValueError(
            f"secrets/ contains unexpected entries: {offenders}. Only the "
            f"vault files (secrets.fernet.bin, secrets.sops.yaml), the "
            f"staging key bin (stg_keys-<env>.bin, PT-048), and the "
            f"machine-managed dirs (backups/, logs/) may exist there. "
            f"Passwords now live in the vault - add or rotate them with: "
            f"./vault.sh scan <env>. Delete legacy plaintext password "
            f"files by hand once their secrets are vaulted."
        )
