#!/usr/bin/env bash
# One-time setup: enable passwordless in-app USB formatting for MusicSaver.
#
#   sudo ./scripts/install_permissions.sh
#
# Installs a root-owned copy of format_usb.sh to /usr/local/libexec and adds a
# sudoers rule so the desktop user can run ONLY that helper without a password.
# Re-run any time; revoke by deleting /etc/sudoers.d/musicsaver.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPER_SRC="$SCRIPT_DIR/format_usb.sh"
HELPER_DST="/usr/local/libexec/musicsaver-format-usb"
SUDOERS_FILE="/etc/sudoers.d/musicsaver"

if [[ ! -f "$HELPER_SRC" ]]; then
  echo "Helper not found: $HELPER_SRC" >&2
  exit 1
fi

TARGET_USER="${SUDO_USER:-}"
if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
  # Fall back to the owner of the MusicSaver project directory.
  TARGET_USER="$(stat -c '%U' "$SCRIPT_DIR/.." 2>/dev/null || true)"
fi
if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
  echo "Could not determine the desktop user. Run via sudo from that user's session." >&2
  exit 1
fi

# Root-owned helper outside any user-writable directory.
install -d -m 0755 /usr/local/libexec
install -o root -g root -m 0755 "$HELPER_SRC" "$HELPER_DST"

# Validate the sudoers snippet before installing it.
tmp="$(mktemp)"
cat > "$tmp" <<EOF
# MusicSaver: allow $TARGET_USER to format USB drives for the 2011 Acura TSX.
# Installed by scripts/install_permissions.sh. Delete this file to revoke.
$TARGET_USER ALL=(root) NOPASSWD: $HELPER_DST
EOF
visudo -cf "$tmp" >/dev/null
install -o root -g root -m 0440 "$tmp" "$SUDOERS_FILE"
rm -f "$tmp"

echo
echo "Installed helper : $HELPER_DST"
echo "Installed rule   : $SUDOERS_FILE  (user: $TARGET_USER)"
echo
echo "Verify with:"
echo "  sudo -n -l $HELPER_DST"
echo
echo "The MusicSaver web app can now format USB drives without a password prompt."
echo "Start the app from a normal terminal (NOT the sandboxed agent shell):"
echo "  ./run.sh"
