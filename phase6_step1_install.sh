#!/usr/bin/env bash
set -euo pipefail
SRC_DIR="${SRC_DIR:-/home/jordan/Documents/SystemBuild}"
DEST_DIR="${DEST_DIR:-/usr/local/sbin/phase6}"
[ "$(id -u)" -eq 0 ] || { echo "must run as root"; exit 1; }
mkdir -p "$DEST_DIR"
for f in phase6_apply.sh phase6_diag.sh phase6_guardrail_test.sh; do
    [ -f "$SRC_DIR/$f" ] || { echo "missing $f"; exit 1; }
    bash -n "$SRC_DIR/$f"
    install -o root -g root -m 0755 "$SRC_DIR/$f" "$DEST_DIR/$f"
    echo "installed $DEST_DIR/$f"
done
# daemon + tests are consumed from the working tree by apply; also stage daemon
install -o root -g root -m 0644 "$SRC_DIR/media_assistant.py" "$DEST_DIR/media_assistant.py"
echo "installed $DEST_DIR/media_assistant.py"
echo "Phase 6 step1 install complete."
