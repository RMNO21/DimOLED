#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/dimoled"
BIN_DIR="$HOME/.local/bin"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/dimoled"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$CONFIG_DIR" "$SYSTEMD_DIR" "$DESKTOP_DIR"

cp "$SCRIPT_DIR/dimoled.py" "$INSTALL_DIR/dimoled.py"
chmod +x "$INSTALL_DIR/dimoled.py"

cat > "$BIN_DIR/dimoled" <<EOF
#!/usr/bin/env bash
exec /usr/bin/python3 "$INSTALL_DIR/dimoled.py" "\$@"
EOF
chmod +x "$BIN_DIR/dimoled"

if [[ ! -f "$CONFIG_DIR/config.ini" ]]; then
    cp "$SCRIPT_DIR/config.example.ini" "$CONFIG_DIR/config.ini"
    echo "Created default config at $CONFIG_DIR/config.ini"
else
    echo "Keeping existing config at $CONFIG_DIR/config.ini"
fi

cat > "$SYSTEMD_DIR/dimoled.service" <<EOF
[Unit]
Description=DimOLED - Zero-Flicker OLED Burn-In Protection Daemon
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 $INSTALL_DIR/dimoled.py --daemon
Restart=always
RestartSec=3s

[Install]
WantedBy=graphical-session.target default.target
EOF

cat > "$DESKTOP_DIR/dimoled.desktop" <<EOF
[Desktop Entry]
Name=DimOLED Settings
Comment=Configure OLED burn-in protection and desktop hardening
Exec=$BIN_DIR/dimoled --settings
Icon=preferences-desktop-display
Terminal=false
Type=Application
Categories=Settings;Utility;
EOF

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable --now dimoled.service || true
    echo "Installed and started systemd user service: dimoled.service"
fi

echo
echo "DimOLED for Linux installed successfully!"
echo "  CLI:      $BIN_DIR/dimoled --audit"
echo "  Harden:   $BIN_DIR/dimoled --harden"
echo "  Settings: $BIN_DIR/dimoled --settings"
echo "  Config:   $CONFIG_DIR/config.ini"
