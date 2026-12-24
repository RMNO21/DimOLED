#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/dimoled"
BIN_DIR="$HOME/.local/bin"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now dimoled.service 2>/dev/null || true
    rm -f "$SYSTEMD_DIR/dimoled.service"
    systemctl --user daemon-reload 2>/dev/null || true
fi

rm -rf "$INSTALL_DIR"
rm -f "$BIN_DIR/dimoled" "$DESKTOP_DIR/dimoled.desktop"

echo "DimOLED for Linux uninstalled."
echo "Config kept at ${XDG_CONFIG_HOME:-$HOME/.config}/dimoled/config.ini (delete manually if desired)."
