# DimOLED for Linux

Universal, zero-flicker OLED burn-in protection daemon and desktop hardening CLI for Linux (GNOME/Wayland, KDE Plasma, wlroots/Hyprland/Sway, and X11).

## Features

- **Separate Idle Timeouts** for AC power and Battery (`/sys/class/power_supply`).
- **Zero-Flicker Hardware Dimming** down to **1%** with smooth cubic fade transitions (`sysfs`, `brightnessctl`, or `ddcutil` fallback).
- **Stage-2 Display Blank / DPMS Off** after an extended idle window so pixels completely power off.
- **Media-Safe Audio Detection** via MPRIS (`playerctl`), ALSA kernel PCM status (`/proc/asound`), PulseAudio (`pactl`), and PipeWire (`pw-dump`), with a silence hold-down window to prevent flickering during pauses.
- **Optional Continuous Ambient Light Auto-Brightness** (Stevens' Power Law perceptual curve) for laptops with Linux IIO light sensors (e.g. ASUS Zenbook OLED).
- **OLED Desktop Audit & Harden** (`--audit` / `--harden`): checks and configures GNOME dark mode, dock auto-hide, pure `#000000` background, screen blank delay, desktop icons, and detects conflicting brightness daemons.
- **GTK4 Settings UI** (`--settings`) using system PyGObject (no extra `pip` packages required).
- **Shared Config Schema** compatible with Windows `DimOLED` `config.ini`.

## Installation

```bash
chmod +x linux/install.sh linux/uninstall.sh linux/dimoled.py
./linux/install.sh
```

## Usage

```bash
# Audit your system and desktop for OLED burn-in risks
dimoled --audit

# Apply recommended GNOME OLED protection settings (dark mode, auto-hide dock, #000000 bg, etc.)
dimoled --harden

# Open the GTK4 Settings UI
dimoled --settings

# Check running daemon status
dimoled --status

# Manually dim / restore
dimoled --dim-now
dimoled --restore --level 50
```

## Configuration

Config is stored at `~/.config/dimoled/config.ini` and **hot-reloaded automatically** by the daemon when edited.

## Uninstall

```bash
./linux/uninstall.sh
```
