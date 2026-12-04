#!/usr/bin/env bash
#
# run_offline_tests.sh - the GREEN SCRIPT.
#
# Gates machine trust for the pipeline tree. A machine's copy of the
# tree is trusted only after this script exits 0:
#
#   Step 1: platform check (informational; no binaries exist since the
#           SOPS+Age retirement - T-002 B-012, J-039. Fernet is pure
#           Python, nothing to checksum-verify.)
#   Step 2: run the full offline test suite (zero network: pytest tests/)
#
# Exits nonzero on ANY failure, with a message naming what to fix.
# Works on macOS, RHEL, and Windows Git-Bash - platform auto-detected.
#
# Usage:   ./run_offline_tests.sh          (from the project root)
# Success: "GREEN - this machine's tree is certified" + exit 0

set -u  # unset variables are errors (not -e: we handle failures ourselves
        # so we can print WHAT failed before exiting)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$SCRIPT_DIR/bin"

fail() {
    echo ""
    echo "RED - certification FAILED: $1"
    echo "Fix the issue above and re-run ./run_offline_tests.sh"
    exit 1
}

echo "=== pass_mgr green script - machine certification ==="
echo ""

# --------------------------------------------------------------------------
# Step 1: platform identification (informational only)
# --------------------------------------------------------------------------
# Retired with SOPS+Age (T-002 B-012): there are no pinned binaries to
# checksum-verify. Fernet is baked into the Python environment, so the
# suite itself is the only gate that matters.

KERNEL="$(uname -s)"

case "$KERNEL" in
    Darwin*)
        PLATFORM_LABEL="macOS" ;;
    Linux*)
        PLATFORM_LABEL="Linux (RHEL)" ;;
    MINGW*|MSYS*|CYGWIN*)
        PLATFORM_LABEL="Windows (Git-Bash)" ;;
    *)
        PLATFORM_LABEL="unknown ($KERNEL)" ;;
esac

echo "[1/2] Platform: $PLATFORM_LABEL (kernel: $KERNEL; Fernet-only tree, B-012)"
echo ""

# --------------------------------------------------------------------------
# Step 2: run the offline test suite
# --------------------------------------------------------------------------
# The suite is hermetic: tmp_path worlds, throwaway keys, zero network.
# It runs wherever pytest is on PATH - activate your dpl environment first
# (conda activate dpl) if pytest is not global.

cd "$SCRIPT_DIR"

echo "[2/2] Running offline test suite:"
pytest tests/ -v
STATUS=$?

if [ $STATUS -ne 0 ]; then
    fail "test suite is RED - see failures above."
fi

# --------------------------------------------------------------------------
# Certified - one honest banner (Fernet-only is the only mode since B-012)
# --------------------------------------------------------------------------
echo ""
echo "=================================================="
echo " GREEN - this machine's tree is certified:"
echo "   full offline suite passing, zero network used."
echo " Fernet-only vault (SOPS+Age retired, T-002 B-012)."
echo " Trust this copy for extraction work."
echo "=================================================="
exit 0
