#!/usr/bin/env bash
#
# vault.sh - in-memory vault operations for pass_mgr (Fernet-only, B-012).
#
# Usage (PT-040 4a - NO environment argument; discovery reads
#        config/environment.yaml):
#   ./vault.sh list                     # print secret names (never values)
#   ./vault.sh scan  [--dry-run]        # sync vault to match config files
#
# Policies enforced:
#   - decrypted plaintext exists only in memory, never written to disk
#   - values are never echoed, printed, or logged
#   - atomic replacement of the vault file (Fernet is the sole vault
#     mechanism since T-002 B-012; J-039 retired SOPS+Age)
#   - verification round-trip before the old vault is replaced

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

CANDIDATES=()
if [ -n "${CONDA_PREFIX:-}" ] && [ -x "$CONDA_PREFIX/bin/python" ]; then
    CANDIDATES+=("$CONDA_PREFIX/bin/python")
fi
if command -v pytest >/dev/null 2>&1; then
    CANDIDATES+=("$(dirname "$(command -v pytest)")/python")
fi
CANDIDATES+=("$(command -v python3)")

PYTHON_BIN=""
for cand in "${CANDIDATES[@]}"; do
    if [ -x "$cand" ] && "$cand" -c "import yaml" 2>/dev/null; then
        PYTHON_BIN="$cand"
        break
    fi
done

if [ -z "$PYTHON_BIN" ]; then
    echo ""
    echo "VAULT ERROR: no Python found with PyYAML installed."
    echo "Fix:  conda install -n dpl pyyaml"
    echo "Then re-run this command."
    echo ""
    exit 1
fi

# T-002 B-008 moved vault_ops into the dpl package; the shell hands
# off to the module by path (PYTHONPATH includes src/ so the package
# imports resolve exactly as the tests see them).
export PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
exec "$PYTHON_BIN" "$SCRIPT_DIR/src/dpl/ops/operational/vault_ops.py" "$@"