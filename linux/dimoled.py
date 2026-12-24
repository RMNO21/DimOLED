#!/usr/bin/env python3
"""
DimOLED for Linux - Universal Zero-Flicker OLED Burn-In Protection Suite
------------------------------------------------------------------------
Cross-desktop daemon and CLI utility for protecting OLED/QD-OLED/WOLED
displays on Linux (GNOME, KDE Plasma, wlroots/Hyprland/Sway, X11).

Features:
  1. Hardware Idle Dimming (separate AC / Battery timeouts, dim down to 1%).
  2. Zero-flicker smooth brightness transitions via brightnessctl, sysfs, or ddcutil.
  3. Media-Safe Audio Detection (PipeWire/wpctl, PulseAudio/pactl, MPRIS/playerctl)
     with configurable silence hold-down to prevent flickering during pauses.
  4. Optional Continuous Ambient Light Auto-Brightness (Stevens' Power Law curve)
     when an IIO ambient light sensor (e.g. ASUS Zenbook OLED) is available.
  5. Optional Stage-2 Pure Black (#000000) / DPMS Blank protection after extended idle.
  6. Desktop OLED Audit & Harden (--audit / --harden) for GNOME settings:
     dark mode, auto-hide dock, pure black wallpaper, idle-delay, desktop icons,
     and conflicting brightness daemon detection.
  7. Optional GTK4/Libadwaita dark Settings UI (--settings).
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dimoled"
CONFIG_FILE = CONFIG_DIR / "config.ini"
STATUS_FILE = CONFIG_DIR / "status.json"
SYSTEMD_USER_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"
AUTOSTART_SERVICE = SYSTEMD_USER_DIR / "dimoled.service"

# Known conflicting brightness services on laptops
CONFLICTING_SERVICES = [
    "zenbook-smooth-brightness.service",
    "clightd.service",
    "gammastep.service",
]


@dataclass
class Config:
    # Shared with Windows DimOLED config.ini
    timeout_battery_min: int = 5
    timeout_ac_min: int = 10
    dim_brightness: int = 1
    start_with_os: int = 1
    enabled: int = 1
    ignore_when_audio_playing: int = 1

    # Linux-specific OLED protection options
    blank_after_dim_min: int = 5        # 0 disables stage-2 blackout/DPMS
    smooth_fade: int = 1                # 1 = smooth micro-stepping, 0 = instant jump
    auto_brightness: int = 1            # 1 = continuous ALS auto-brightness if sensor exists
    als_min_pct: float = 12.0
    als_max_pct: float = 100.0
    als_max_lux: float = 1200.0
    als_gamma: float = 0.85
    audio_hold_sec: int = 15            # Keep awake for N seconds after audio stops
    min_safe_brightness_pct: int = 1    # Floor during dimming (1..50)
    max_cap_brightness_pct: int = 100   # Optional max brightness cap for OLED longevity
    manual_log_step_ratio: float = 1.22 # Multiplicative ratio per manual key press
    manual_log_intercept: int = 1       # 1 = override linear key steps with logarithmic steps (via evdev)

    # Mapping to INI keys
    @classmethod
    def from_file(cls, path: Path = CONFIG_FILE) -> "Config":
        cfg = cls()
        if not path.exists():
            return cfg
        try:
            for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith(";") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                cfg._apply_kv(key, val)
        except Exception:
            pass
        cfg.clamp()
        return cfg

    def _apply_kv(self, key: str, val: str) -> None:
        int_map = {
            "TimeoutBatteryMin": "timeout_battery_min",
            "TimeoutAcMin": "timeout_ac_min",
            "DimBrightness": "dim_brightness",
            "StartWithWindows": "start_with_os",
            "StartWithOS": "start_with_os",
            "Enabled": "enabled",
            "IgnoreWhenAudioPlaying": "ignore_when_audio_playing",
            "BlankAfterDimMin": "blank_after_dim_min",
            "SmoothFade": "smooth_fade",
            "AutoBrightness": "auto_brightness",
            "AudioHoldSec": "audio_hold_sec",
            "MinSafeBrightnessPct": "min_safe_brightness_pct",
            "MaxCapBrightnessPct": "max_cap_brightness_pct",
            "ManualLogIntercept": "manual_log_intercept",
        }
        float_map = {
            "AlsMinPct": "als_min_pct",
            "AlsMaxPct": "als_max_pct",
            "AlsMaxLux": "als_max_lux",
            "AlsGamma": "als_gamma",
            "ManualLogStepRatio": "manual_log_step_ratio",
        }
        if key in int_map:
            try:
                setattr(self, int_map[key], int(float(val)))
            except ValueError:
                pass
        elif key in float_map:
            try:
                setattr(self, float_map[key], float(val))
            except ValueError:
                pass

    def clamp(self) -> None:
        self.timeout_battery_min = max(1, min(240, self.timeout_battery_min))
        self.timeout_ac_min = max(1, min(240, self.timeout_ac_min))
        self.dim_brightness = max(1, min(80, self.dim_brightness))
        self.start_with_os = 1 if self.start_with_os else 0
        self.enabled = 1 if self.enabled else 0
        self.ignore_when_audio_playing = 1 if self.ignore_when_audio_playing else 0
        self.blank_after_dim_min = max(0, min(240, self.blank_after_dim_min))
        self.smooth_fade = 1 if self.smooth_fade else 0
        self.auto_brightness = 1 if self.auto_brightness else 0
        self.audio_hold_sec = max(0, min(120, self.audio_hold_sec))
        self.min_safe_brightness_pct = max(1, min(50, self.min_safe_brightness_pct))
        self.max_cap_brightness_pct = max(20, min(100, self.max_cap_brightness_pct))
        self.als_min_pct = max(1.0, min(50.0, self.als_min_pct))
        self.als_max_pct = max(self.als_min_pct + 5.0, min(100.0, self.als_max_pct))
        self.als_max_lux = max(50.0, min(10000.0, self.als_max_lux))
        self.als_gamma = max(0.3, min(2.0, self.als_gamma))
        self.manual_log_step_ratio = max(1.05, min(2.0, self.manual_log_step_ratio))
        self.manual_log_intercept = 1 if self.manual_log_intercept else 0

    def save(self, path: Path = CONFIG_FILE) -> None:
        self.clamp()
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# DimOLED Configuration (compatible with Windows DimOLED config.ini)",
            f"TimeoutBatteryMin={self.timeout_battery_min}",
            f"TimeoutAcMin={self.timeout_ac_min}",
            f"DimBrightness={self.dim_brightness}",
            f"StartWithOS={self.start_with_os}",
            f"Enabled={self.enabled}",
            f"IgnoreWhenAudioPlaying={self.ignore_when_audio_playing}",
            "",
            "# Linux OLED Protection Extensions",
            f"BlankAfterDimMin={self.blank_after_dim_min}",
            f"SmoothFade={self.smooth_fade}",
            f"AutoBrightness={self.auto_brightness}",
            f"AudioHoldSec={self.audio_hold_sec}",
            f"MinSafeBrightnessPct={self.min_safe_brightness_pct}",
            f"MaxCapBrightnessPct={self.max_cap_brightness_pct}",
            f"AlsMinPct={self.als_min_pct}",
            f"AlsMaxPct={self.als_max_pct}",
            f"AlsMaxLux={self.als_max_lux}",
            f"AlsGamma={self.als_gamma}",
            f"ManualLogStepRatio={self.manual_log_step_ratio}",
            f"ManualLogIntercept={self.manual_log_intercept}",
            "",
        ]
        path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Hardware Backends: Backlight, ALS, Power, Idle, Audio
# ---------------------------------------------------------------------------

def _run_cmd(cmd: List[str], timeout: float = 2.0) -> Tuple[int, str]:
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout.strip()
    except Exception:
        return 1, ""


class BacklightController:
    """Controls physical display brightness via sysfs/brightnessctl or ddcutil."""

    def __init__(self) -> None:
        self.backend = "none"
        self.device_path: Optional[Path] = None
        self.max_raw: int = 100
        self.has_brightnessctl = shutil.which("brightnessctl") is not None
        self.has_ddcutil = shutil.which("ddcutil") is not None
        self._detect()

    def _detect(self) -> None:
        candidates = sorted(Path("/sys/class/backlight").glob("*")) if Path("/sys/class/backlight").exists() else []
        # Prefer intel_backlight / amdgpu_bl* / nvidia_* over acpi_video
        preferred = sorted(
            candidates,
            key=lambda p: (1 if "acpi_video" in p.name else 0, p.name),
        )
        for p in preferred:
            max_file = p / "max_brightness"
            cur_file = p / "brightness"
            if max_file.exists() and cur_file.exists():
                try:
                    m = int(max_file.read_text(encoding="utf-8").strip())
                    if m > 0:
                        self.device_path = p
                        self.max_raw = m
                        self.backend = "brightnessctl" if self.has_brightnessctl else "sysfs"
                        return
                except Exception:
                    continue
        if self.has_ddcutil:
            self.backend = "ddcutil"
            self.max_raw = 100

    def get_raw(self) -> int:
        if self.device_path is not None:
            try:
                return int((self.device_path / "brightness").read_text(encoding="utf-8").strip())
            except Exception:
                pass
        if self.backend == "ddcutil":
            rc, out = _run_cmd(["ddcutil", "getvcp", "10", "--brief"], timeout=3.0)
            if rc == 0 and out:
                parts = out.split()
                if len(parts) >= 4 and parts[3].isdigit():
                    return int(parts[3])
        return round(self.max_raw * 0.5)

    def get_pct(self) -> float:
        if self.max_raw <= 0:
            return 50.0
        return max(0.0, min(100.0, (self.get_raw() / self.max_raw) * 100.0))

    def set_raw(self, val: int) -> bool:
        val = max(0, min(self.max_raw, int(val)))
        if self.device_path is not None:
            # Prefer direct sysfs write (zero process spawn overhead) if writable
            cur_file = self.device_path / "brightness"
            if os.access(cur_file, os.W_OK):
                try:
                    cur_file.write_text(str(val), encoding="utf-8")
                    return True
                except Exception:
                    pass
            if self.has_brightnessctl:
                rc, _ = _run_cmd(["brightnessctl", "-q", "-d", self.device_path.name, "set", str(val)])
                return rc == 0
        if self.backend == "ddcutil":
            pct = max(0, min(100, round((val / max(1, self.max_raw)) * 100)))
            rc, _ = _run_cmd(["ddcutil", "setvcp", "10", str(pct), "--noverify"], timeout=3.0)
            return rc == 0
        return False

    def set_pct(self, pct: float) -> bool:
        pct = max(0.0, min(100.0, pct))
        raw = round((pct / 100.0) * self.max_raw)
        # Never go completely 0 via backlight unless caller intends blanking
        if pct > 0 and raw == 0 and self.max_raw > 0:
            raw = 1
        return self.set_raw(raw)

    def blank_display(self) -> bool:
        """Turns display off (DPMS / compositor / GNOME screen blank)."""
        # Try GNOME Shell ScreenSaver SetActive
        rc, _ = _run_cmd([
            "gdbus", "call", "--session",
            "--dest", "org.gnome.ScreenSaver",
            "--object-path", "/org/gnome/ScreenSaver",
            "--method", "org.gnome.ScreenSaver.SetActive", "true",
        ])
        if rc == 0:
            return True
        if shutil.which("hyprctl"):
            rc, _ = _run_cmd(["hyprctl", "dispatch", "dpms", "off"])
            if rc == 0:
                return True
        if shutil.which("swaymsg"):
            rc, _ = _run_cmd(["swaymsg", "output * dpms off"])
            if rc == 0:
                return True
        if shutil.which("xset") and os.environ.get("DISPLAY"):
            rc, _ = _run_cmd(["xset", "dpms", "force", "off"])
            if rc == 0:
                return True
        return False


class AmbientLightSensor:
    """Reads ambient lux from Linux IIO HID/ACPI light sensors if available."""

    def __init__(self) -> None:
        self.raw_path: Optional[Path] = None
        self.scale_path: Optional[Path] = None
        self.input_path: Optional[Path] = None
        self._detect()

    def _detect(self) -> None:
        for dev in sorted(glob.glob("/sys/bus/iio/devices/iio:device*")):
            p = Path(dev)
            inp = p / "in_illuminance_input"
            raw = p / "in_illuminance_raw"
            scale = p / "in_illuminance_scale"
            if inp.exists():
                self.input_path = inp
                return
            if raw.exists() and scale.exists():
                self.raw_path = raw
                self.scale_path = scale
                return

    @property
    def available(self) -> bool:
        return self.input_path is not None or (self.raw_path is not None and self.scale_path is not None)

    def read_lux(self) -> Optional[float]:
        try:
            if self.input_path is not None:
                return max(0.0, float(self.input_path.read_text(encoding="utf-8").strip()))
            if self.raw_path is not None and self.scale_path is not None:
                raw = float(self.raw_path.read_text(encoding="utf-8").strip())
                scale = float(self.scale_path.read_text(encoding="utf-8").strip())
                return max(0.0, raw * scale)
        except Exception:
            pass
        return None


def is_on_ac_power() -> bool:
    """Returns True if connected to AC mains power (or desktop with no battery)."""
    psu_root = Path("/sys/class/power_supply")
    if not psu_root.exists():
        return True
    has_battery = False
    mains_online = False
    for entry in psu_root.iterdir():
        try:
            ptype = (entry / "type").read_text(encoding="utf-8").strip().lower()
            if ptype == "battery":
                has_battery = True
            elif ptype == "mains":
                online = (entry / "online").read_text(encoding="utf-8").strip()
                if online == "1":
                    mains_online = True
        except Exception:
            continue
    if not has_battery:
        return True
    return mains_online


class IdleMonitor:
    """Cross-desktop idle time monitor (GNOME Mutter, logind/KDE, X11)."""

    def __init__(self) -> None:
        self.backend = "none"
        self._mutter_proxy = None
        self._init_mutter()
        if self._mutter_proxy is not None:
            self.backend = "gnome-mutter"
        elif shutil.which("xprintidle") and os.environ.get("DISPLAY"):
            self.backend = "xprintidle"
        elif shutil.which("gdbus"):
            rc, _ = _run_cmd([
                "gdbus", "call", "--session",
                "--dest", "org.freedesktop.ScreenSaver",
                "--object-path", "/org/freedesktop/ScreenSaver",
                "--method", "org.freedesktop.ScreenSaver.GetSessionIdleTime",
            ])
            if rc == 0:
                self.backend = "freedesktop-screensaver"

    def _init_mutter(self) -> None:
        try:
            from gi.repository import Gio
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            proxy = Gio.DBusProxy.new_sync(
                bus,
                Gio.DBusProxyFlags.NONE,
                None,
                "org.gnome.Mutter.IdleMonitor",
                "/org/gnome/Mutter/IdleMonitor/Core",
                "org.gnome.Mutter.IdleMonitor",
                None,
            )
            res = proxy.call_sync("GetIdletime", None, Gio.DBusCallFlags.NONE, 250, None)
            _ = res.unpack()[0]
            self._mutter_proxy = proxy
        except Exception:
            self._mutter_proxy = None

    def get_idle_ms(self) -> int:
        if self.backend == "gnome-mutter" and self._mutter_proxy is not None:
            try:
                from gi.repository import Gio
                res = self._mutter_proxy.call_sync("GetIdletime", None, Gio.DBusCallFlags.NONE, 250, None)
                return int(res.unpack()[0])
            except Exception:
                return 0
        if self.backend == "xprintidle":
            rc, out = _run_cmd(["xprintidle"])
            if rc == 0 and out.isdigit():
                return int(out)
        if self.backend == "freedesktop-screensaver":
            rc, out = _run_cmd([
                "gdbus", "call", "--session",
                "--dest", "org.freedesktop.ScreenSaver",
                "--object-path", "/org/freedesktop/ScreenSaver",
                "--method", "org.freedesktop.ScreenSaver.GetSessionIdleTime",
            ])
            if rc == 0 and out:
                import re
                nums = re.findall(r"\d+", out)
                if nums:
                    return int(nums[-1]) * 1000
        return 0


class AudioActivityDetector:
    """Detects active audio/media playback via PipeWire, PulseAudio, or MPRIS."""

    def __init__(self) -> None:
        self.has_pw_dump = shutil.which("pw-dump") is not None
        self.has_pactl = shutil.which("pactl") is not None
        self.has_playerctl = shutil.which("playerctl") is not None
        self.has_asound = Path("/proc/asound").exists()

    def is_playing(self) -> bool:
        # 1. MPRIS players (Spotify, VLC, mpv, browsers)
        if self.has_playerctl:
            rc, out = _run_cmd(["playerctl", "-a", "status"], timeout=1.0)
            if rc == 0 and "Playing" in out.splitlines():
                return True

        # 2. ALSA kernel PCM status (zero daemon overhead, works for PipeWire & PulseAudio!)
        if self.has_asound:
            for status_file in glob.glob("/proc/asound/card*/pcm*p/sub*/status"):
                try:
                    content = Path(status_file).read_text(encoding="utf-8", errors="ignore")
                    if "state: RUNNING" in content:
                        return True
                except Exception:
                    continue

        # 3. PulseAudio fallback
        if self.has_pactl:
            rc, out = _run_cmd(["pactl", "list", "sink-inputs"], timeout=1.5)
            if rc == 0 and "Corked: no" in out:
                return True

        # 4. PipeWire pw-dump fallback (heavier, only if others unavailable)
        if self.has_pw_dump and not self.has_asound:
            rc, out = _run_cmd(["pw-dump", "Node"], timeout=2.0)
            if rc == 0 and out:
                try:
                    nodes = json.loads(out)
                    for n in nodes:
                        info = n.get("info", {})
                        props = info.get("props", {})
                        if props.get("media.class") == "Stream/Output/Audio" and info.get("state") == "running":
                            return True
                except Exception:
                    pass
        return False


def lux_to_target_pct(lux: float, cfg: Config) -> float:
    clamped_lux = max(0.0, min(lux, cfg.als_max_lux))
    norm = math.log10(clamped_lux + 1.0) / math.log10(cfg.als_max_lux + 1.0)
    curve = math.pow(norm, cfg.als_gamma)
    pct = cfg.als_min_pct + (cfg.als_max_pct - cfg.als_min_pct) * curve
    return max(cfg.als_min_pct, min(cfg.max_cap_brightness_pct, pct))


def compute_log_step_pct(cur_pct: float, direction: int, cfg: Config, max_raw: int = 400) -> float:
    """Computes next brightness percentage using a perceptually uniform logarithmic ratio."""
    ratio = cfg.manual_log_step_ratio
    min_raw_step_pct = max(0.25, 100.0 / max(1, max_raw))
    cur = max(float(cfg.min_safe_brightness_pct), cur_pct)
    if direction > 0:
        nxt = max(cur * ratio, cur + min_raw_step_pct)
        return min(float(cfg.max_cap_brightness_pct), nxt)
    nxt = min(cur / ratio, cur - min_raw_step_pct)
    return max(float(cfg.min_safe_brightness_pct), nxt)


def apply_manual_log_step(direction: int) -> float:
    """Applies one logarithmic manual brightness step and returns the new percentage."""
    cfg = Config.from_file()
    bl = BacklightController()
    cur = bl.get_pct()
    target = compute_log_step_pct(cur, direction, cfg, max_raw=bl.max_raw)
    if cfg.smooth_fade:
        _smooth_transition(bl, cur, target, duration_s=0.12, steps=8)
    else:
        bl.set_pct(target)
    return target


class BrightnessKeyWatcher:
    """Optional background evdev watcher to turn linear key presses into logarithmic steps."""

    def __init__(self, on_key_event) -> None:
        self._on_key_event = on_key_event
        self._stop = False
        self._thread = None

    def start(self) -> bool:
        try:
            import select
            import threading
            import evdev
        except Exception:
            return False

        devices = []
        for path in sorted(glob.glob("/dev/input/event*")):
            if not os.access(path, os.R_OK):
                continue
            try:
                dev = evdev.InputDevice(path)
                caps = dev.capabilities().get(evdev.ecodes.EV_KEY, [])
                if evdev.ecodes.KEY_BRIGHTNESSUP in caps or evdev.ecodes.KEY_BRIGHTNESSDOWN in caps:
                    devices.append(dev)
                else:
                    dev.close()
            except Exception:
                continue

        if not devices:
            return False

        def _loop() -> None:
            try:
                while not self._stop:
                    try:
                        r, _, _ = select.select(devices, [], [], 0.5)
                    except Exception:
                        break
                    for dev in r:
                        try:
                            for event in dev.read():
                                if event.type == evdev.ecodes.EV_KEY and event.value in (1, 2):
                                    if event.code == evdev.ecodes.KEY_BRIGHTNESSUP:
                                        self._on_key_event(1)
                                    elif event.code == evdev.ecodes.KEY_BRIGHTNESSDOWN:
                                        self._on_key_event(-1)
                        except Exception:
                            continue
            finally:
                for d in devices:
                    try:
                        d.close()
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop = True


# ---------------------------------------------------------------------------
# GNOME / Linux OLED Burn-In Audit & Hardening
# ---------------------------------------------------------------------------

def _gsettings_get(schema: str, key: str) -> Optional[str]:
    if not shutil.which("gsettings"):
        return None
    rc, out = _run_cmd(["gsettings", "get", schema, key])
    return out if rc == 0 else None


def _gsettings_set(schema: str, key: str, value: str) -> bool:
    if not shutil.which("gsettings"):
        return False
    rc, _ = _run_cmd(["gsettings", "set", schema, key, value])
    return rc == 0


def _is_systemd_user_service_active(name: str) -> bool:
    if not shutil.which("systemctl"):
        return False
    rc, out = _run_cmd(["systemctl", "--user", "is-active", name])
    return rc == 0 and out == "active"


def run_audit() -> Dict[str, object]:
    """Audits current Linux desktop and hardware for OLED burn-in risks."""
    bl = BacklightController()
    als = AmbientLightSensor()
    idle = IdleMonitor()
    audio = AudioActivityDetector()

    checks: List[Dict[str, str]] = []

    def add(name: str, status: str, detail: str, fix: str = "") -> None:
        checks.append({"check": name, "status": status, "detail": detail, "fix": fix})

    # Desktop checks (GNOME)
    color_scheme = _gsettings_get("org.gnome.desktop.interface", "color-scheme")
    if color_scheme is not None:
        if "prefer-dark" in color_scheme:
            add("Color Scheme", "OK", color_scheme)
        else:
            add("Color Scheme", "WARN", f"{color_scheme} (light UI increases OLED wear)", "Set prefer-dark")

    dock_fixed = _gsettings_get("org.gnome.shell.extensions.dash-to-dock", "dock-fixed")
    if dock_fixed is not None:
        if dock_fixed == "false":
            add("Dock Auto-Hide", "OK", "dock-fixed=false")
        else:
            add("Dock Auto-Hide", "WARN", "Dock stays pinned on screen (high burn-in risk)", "Set dock-fixed=false, autohide=true")

    wp = _gsettings_get("org.gnome.desktop.background", "picture-uri-dark")
    primary_color = _gsettings_get("org.gnome.desktop.background", "primary-color")
    if wp is not None:
        if wp in ("''", "'' "):
            if primary_color and "000000" in primary_color:
                add("Wallpaper", "OK", "Pure black solid background (#000000)")
            else:
                add("Wallpaper", "WARN", f"Solid color {primary_color}", "Set #000000 pure black")
        else:
            add("Wallpaper", "WARN", f"Static wallpaper active: {wp}", "Use pure black (#000000) or rotating wallpaper")

    idle_delay = _gsettings_get("org.gnome.desktop.session", "idle-delay")
    if idle_delay is not None:
        parts = idle_delay.strip().split()
        secs = int(parts[-1]) if parts and parts[-1].isdigit() else 0
        if 0 < secs <= 300:
            add("Screen Blank Delay", "OK", f"{secs}s")
        elif secs == 0:
            add("Screen Blank Delay", "WARN", "Never blanks (high burn-in risk)", "Set idle-delay to 180-300s")
        else:
            add("Screen Blank Delay", "WARN", f"{secs}s (long delay)", "Set idle-delay to 180-300s")

    show_home = _gsettings_get("org.gnome.shell.extensions.ding", "show-home")
    if show_home is not None:
        if show_home == "false":
            add("Desktop Icons (Home)", "OK", "Hidden")
        else:
            add("Desktop Icons (Home)", "WARN", "Home icon visible on desktop", "Set ding show-home=false")

    # Conflicting daemons
    conflicts = [s for s in CONFLICTING_SERVICES if _is_systemd_user_service_active(s)]
    if conflicts:
        add(
            "Conflicting Brightness Services",
            "WARN",
            ", ".join(conflicts),
            "Keep AutoBrightness=0 in DimOLED or disable conflicting service before enabling DimOLED AutoBrightness=1",
        )
    else:
        add("Conflicting Brightness Services", "OK", "None detected")

    # Hardware/backend summary
    info = {
        "backlight_backend": bl.backend,
        "backlight_device": bl.device_path.name if bl.device_path else None,
        "backlight_pct": round(bl.get_pct(), 1),
        "als_available": als.available,
        "als_lux": round(als.read_lux(), 1) if als.available and als.read_lux() is not None else None,
        "idle_backend": idle.backend,
        "idle_ms": idle.get_idle_ms(),
        "on_ac_power": is_on_ac_power(),
        "audio_playing": audio.is_playing(),
        "session_type": os.environ.get("XDG_SESSION_TYPE", "unknown"),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", "unknown"),
        "checks": checks,
    }
    return info


def run_harden() -> List[str]:
    """Applies safe OLED burn-in protection defaults on GNOME desktops."""
    actions: List[str] = []
    if not shutil.which("gsettings"):
        return ["gsettings not available on this system; skipping desktop tweaks."]

    if _gsettings_get("org.gnome.desktop.interface", "color-scheme") is not None:
        if _gsettings_set("org.gnome.desktop.interface", "color-scheme", "'prefer-dark'"):
            actions.append("Set GNOME color-scheme to prefer-dark")

    if _gsettings_get("org.gnome.shell.extensions.dash-to-dock", "dock-fixed") is not None:
        _gsettings_set("org.gnome.shell.extensions.dash-to-dock", "dock-fixed", "false")
        _gsettings_set("org.gnome.shell.extensions.dash-to-dock", "autohide", "true")
        _gsettings_set("org.gnome.shell.extensions.dash-to-dock", "intellihide", "true")
        actions.append("Enabled dock auto-hide (dash-to-dock)")

    if _gsettings_get("org.gnome.desktop.background", "picture-uri-dark") is not None:
        _gsettings_set("org.gnome.desktop.background", "picture-uri-dark", "''")
        _gsettings_set("org.gnome.desktop.background", "picture-uri", "''")
        _gsettings_set("org.gnome.desktop.background", "color-shading-type", "'solid'")
        _gsettings_set("org.gnome.desktop.background", "primary-color", "'#000000'")
        actions.append("Set pure black (#000000) OLED background")

    if _gsettings_get("org.gnome.desktop.session", "idle-delay") is not None:
        _gsettings_set("org.gnome.desktop.session", "idle-delay", "uint32 180")
        actions.append("Set GNOME screen blank idle-delay to 180s (3 min)")

    if _gsettings_get("org.gnome.settings-daemon.plugins.power", "idle-dim") is not None:
        _gsettings_set("org.gnome.settings-daemon.plugins.power", "idle-dim", "true")
        actions.append("Enabled GNOME idle-dim")

    if _gsettings_get("org.gnome.shell.extensions.ding", "show-home") is not None:
        _gsettings_set("org.gnome.shell.extensions.ding", "show-home", "false")
        actions.append("Hid Home desktop icon to prevent static pixel wear")

    return actions


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------

def write_status(state: str, extra: Optional[Dict[str, object]] = None) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        payload: Dict[str, object] = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "state": state,
            "pid": os.getpid(),
        }
        if extra:
            payload.update(extra)
        STATUS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:
        pass


def run_daemon() -> int:
    running = True

    def _stop(signum, frame):  # noqa: ANN001
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    bl = BacklightController()
    als = AmbientLightSensor()
    idle_mon = IdleMonitor()
    audio_det = AudioActivityDetector()

    cfg = Config.from_file()
    cfg_mtime = CONFIG_FILE.stat().st_mtime if CONFIG_FILE.exists() else 0.0

    is_dimmed = False
    is_blanked = False
    orig_pct = bl.get_pct()
    current_pct = orig_pct
    user_bias_pct = 0.0
    smoothed_lux = als.read_lux() or 50.0

    last_audio_time = 0.0
    consecutive_audio_ticks = 0
    last_active_time = time.monotonic()

    # Optional evdev hook to convert linear brightness key presses into logarithmic steps
    import threading
    key_lock = threading.Lock()
    pending_key: List[Tuple[float, int, float]] = []

    def _on_brightness_key(direction: int) -> None:
        with key_lock:
            pending_key.append((time.monotonic(), direction, current_pct))

    key_watcher = BrightnessKeyWatcher(_on_brightness_key)
    key_watcher_active = bool(cfg.manual_log_intercept) and key_watcher.start()

    write_status("ACTIVE", {
        "backend": bl.backend,
        "idle_backend": idle_mon.backend,
        "orig_pct": round(orig_pct, 1),
        "manual_log_keys": key_watcher_active,
    })

    try:
        while running:
            # Hot-reload config only when modified
            try:
                if CONFIG_FILE.exists():
                    mt = CONFIG_FILE.stat().st_mtime
                    if mt != cfg_mtime:
                        cfg_mtime = mt
                        cfg = Config.from_file()
            except Exception:
                pass

            if not cfg.enabled:
                if is_dimmed:
                    bl.set_pct(orig_pct)
                    is_dimmed = False
                    is_blanked = False
                    write_status("DISABLED_RESTORED")
                time.sleep(5.0)
                continue

            # Handle queued logarithmic manual brightness key presses (overrides linear DE jump)
            if cfg.manual_log_intercept:
                key_evt = None
                with key_lock:
                    if pending_key:
                        key_evt = pending_key.pop(0)
                        pending_key.clear()
                if key_evt is not None:
                    evt_ts, direction, pre_pct = key_evt
                    # Wait briefly so DE's linear step lands before we apply the exact log step
                    elapsed = time.monotonic() - evt_ts
                    if elapsed < 0.04:
                        time.sleep(0.04 - elapsed)
                    target_log = compute_log_step_pct(pre_pct, direction, cfg, max_raw=bl.max_raw)
                    cur_now = bl.get_pct()
                    if cfg.smooth_fade:
                        _smooth_transition(bl, cur_now, target_log, duration_s=0.10, steps=6, stop_check=lambda: not running)
                    else:
                        bl.set_pct(target_log)
                    current_pct = target_log
                    orig_pct = target_log
                    target_calc = lux_to_target_pct(smoothed_lux, cfg)
                    user_bias_pct = target_log - target_calc
                    last_active_time = time.monotonic()
                    is_dimmed = False
                    is_blanked = False
                    continue

            now_mono = time.monotonic()
            ac = is_on_ac_power()
            timeout_min = cfg.timeout_ac_min if ac else cfg.timeout_battery_min
            thresh_ms = timeout_min * 60 * 1000
            idle_ms = idle_mon.get_idle_ms()

            # Optional ALS continuous auto-brightness (when active and enabled)
            use_als = bool(cfg.auto_brightness) and als.available
            if use_als and not is_dimmed:
                raw_lux = als.read_lux()
                actual_pct = bl.get_pct()
                if abs(actual_pct - current_pct) > 2.5:
                    target_calc = lux_to_target_pct(smoothed_lux, cfg)
                    user_bias_pct = actual_pct - target_calc
                    current_pct = actual_pct
                if raw_lux is not None:
                    alpha = 0.07 if raw_lux > smoothed_lux else 0.025
                    smoothed_lux = (1.0 - alpha) * smoothed_lux + alpha * raw_lux
                    target_pct = max(
                        cfg.als_min_pct,
                        min(cfg.max_cap_brightness_pct, lux_to_target_pct(smoothed_lux, cfg) + user_bias_pct),
                    )
                    # Logarithmic (perceptual) micro-stepping: constant visual ratio per tick
                    c_safe = max(0.5, current_pct)
                    t_safe = max(0.5, target_pct)
                    log_diff = math.log(t_safe) - math.log(c_safe)
                    if abs(log_diff) >= 0.008:
                        log_step = math.copysign(min(abs(log_diff), max(0.004, abs(log_diff) * 0.08)), log_diff)
                        current_pct = max(
                            cfg.als_min_pct,
                            min(cfg.max_cap_brightness_pct, math.exp(math.log(c_safe) + log_step)),
                        )
                        bl.set_pct(current_pct)

            # Ultra-low-power fast path: while user is well under idle threshold
            if not is_dimmed and idle_ms < max(0, thresh_ms - 20_000):
                last_active_time = now_mono
                time.sleep(0.05 if use_als else 2.0)
                continue

            # Query audio only near threshold or while dimmed
            instant_audio = audio_det.is_playing() if cfg.ignore_when_audio_playing else False
            if instant_audio:
                last_audio_time = now_mono
                consecutive_audio_ticks += 1
            else:
                consecutive_audio_ticks = 0

            is_audio_smooth = (now_mono - last_audio_time) < cfg.audio_hold_sec
            if is_audio_smooth or idle_ms < 1500:
                last_active_time = now_mono

            effective_idle_ms = min(idle_ms, int((now_mono - last_active_time) * 1000))

            if not is_dimmed:
                if effective_idle_ms >= thresh_ms and not is_audio_smooth:
                    cur = bl.get_pct()
                    if cur > cfg.dim_brightness:
                        orig_pct = cur
                    target_dim = max(cfg.min_safe_brightness_pct, cfg.dim_brightness)
                    if cfg.smooth_fade:
                        _smooth_transition(bl, cur, target_dim, duration_s=1.8, stop_check=lambda: not running)
                    else:
                        bl.set_pct(target_dim)
                    current_pct = float(target_dim)
                    is_dimmed = True
                    is_blanked = False
                    write_status("DIMMED", {
                        "idle_sec": round(effective_idle_ms / 1000),
                        "ac_power": ac,
                        "orig_pct": round(orig_pct, 1),
                        "dim_pct": target_dim,
                    })
                time.sleep(0.5 if use_als else 1.0)
            else:
                user_moved = idle_ms < 2000
                sustained_audio = consecutive_audio_ticks >= 3
                if user_moved or sustained_audio:
                    restore_target = orig_pct if orig_pct > cfg.dim_brightness else 50.0
                    restore_target = min(restore_target, cfg.max_cap_brightness_pct)
                    if cfg.smooth_fade:
                        _smooth_transition(bl, current_pct, restore_target, duration_s=0.6, stop_check=lambda: not running)
                    else:
                        bl.set_pct(restore_target)
                    current_pct = restore_target
                    is_dimmed = False
                    is_blanked = False
                    last_active_time = now_mono
                    write_status("RESTORED", {
                        "reason": "input" if user_moved else "audio",
                        "brightness_pct": round(restore_target, 1),
                    })
                    time.sleep(0.05 if use_als else 2.0)
                else:
                    # Optional Stage-2 DPMS / Screen Blank after extended dim
                    if (
                        cfg.blank_after_dim_min > 0
                        and not is_blanked
                        and effective_idle_ms >= (thresh_ms + cfg.blank_after_dim_min * 60 * 1000)
                        and not is_audio_smooth
                    ):
                        if bl.blank_display():
                            is_blanked = True
                            write_status("BLANKED", {"idle_sec": round(effective_idle_ms / 1000)})
                    time.sleep(1.0)
    finally:
        key_watcher.stop()
        if is_dimmed:
            bl.set_pct(orig_pct)
            write_status("STOPPED_RESTORED")
        else:
            write_status("STOPPED")
    return 0


def _log_interp_pct(start_pct: float, end_pct: float, t: float) -> float:
    """Perceptually uniform logarithmic interpolation (Weber-Fechner law)."""
    s = max(0.5, start_pct)
    e = max(0.5, end_pct)
    return s * ((e / s) ** t)


def _smooth_transition(
    bl: BacklightController,
    start_pct: float,
    end_pct: float,
    duration_s: float = 1.0,
    steps: int = 32,
    stop_check=None,
) -> None:
    steps = max(1, steps)
    delay = duration_s / steps
    for i in range(1, steps + 1):
        if stop_check and stop_check():
            return
        t = i / steps
        # Logarithmic fade so low-brightness steps on OLED are ultra-smooth
        bl.set_pct(_log_interp_pct(start_pct, end_pct, t))
        time.sleep(delay)


# ---------------------------------------------------------------------------
# GTK4 / Libadwaita Settings UI (optional, uses system PyGObject)
# ---------------------------------------------------------------------------

def show_settings_ui() -> int:
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk
    except Exception:
        print("GTK4/PyGObject not available. Edit config directly at:", CONFIG_FILE)
        return 1

    cfg = Config.from_file()

    app = Gtk.Application(application_id="io.github.rmno21.DimOLED")

    def on_activate(application):  # noqa: ANN001
        win = Gtk.ApplicationWindow(application=application)
        win.set_title("DimOLED - OLED Protection Settings")
        win.set_default_size(460, 560)
        win.set_resizable(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(20)
        box.set_margin_bottom(20)
        box.set_margin_start(20)
        box.set_margin_end(20)
        win.set_child(box)

        title = Gtk.Label(label="DimOLED — Linux OLED Protection")
        title.add_css_class("title-2")
        title.set_xalign(0)
        box.append(title)

        def row(label_text: str, widget: Gtk.Widget) -> Gtk.Box:
            r = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            lbl = Gtk.Label(label=label_text)
            lbl.set_hexpand(True)
            lbl.set_xalign(0)
            r.append(lbl)
            r.append(widget)
            return r

        spin_bat = Gtk.SpinButton.new_with_range(1, 240, 1)
        spin_bat.set_value(cfg.timeout_battery_min)
        box.append(row("Battery idle timeout (min)", spin_bat))

        spin_ac = Gtk.SpinButton.new_with_range(1, 240, 1)
        spin_ac.set_value(cfg.timeout_ac_min)
        box.append(row("AC power idle timeout (min)", spin_ac))

        spin_blank = Gtk.SpinButton.new_with_range(0, 240, 1)
        spin_blank.set_value(cfg.blank_after_dim_min)
        box.append(row("Blank screen after dim (min, 0=off)", spin_blank))

        scale_dim = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 1, 50, 1)
        scale_dim.set_value(cfg.dim_brightness)
        scale_dim.set_draw_value(True)
        scale_dim.set_hexpand(True)
        box.append(row("Dimmed brightness (%)", scale_dim))

        chk_enabled = Gtk.CheckButton(label="Enable automatic OLED dimming protection")
        chk_enabled.set_active(bool(cfg.enabled))
        box.append(chk_enabled)

        chk_audio = Gtk.CheckButton(label="Do not dim while audio / video is playing")
        chk_audio.set_active(bool(cfg.ignore_when_audio_playing))
        box.append(chk_audio)

        chk_smooth = Gtk.CheckButton(label="Smooth zero-flicker fade transitions")
        chk_smooth.set_active(bool(cfg.smooth_fade))
        box.append(chk_smooth)

        chk_als = Gtk.CheckButton(label="Enable continuous ambient light auto-brightness")
        chk_als.set_active(bool(cfg.auto_brightness))
        chk_als.set_sensitive(AmbientLightSensor().available)
        box.append(chk_als)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_row.set_margin_top(12)

        btn_save = Gtk.Button(label="Save & Apply")
        btn_save.add_css_class("suggested-action")
        btn_harden = Gtk.Button(label="Harden Desktop")
        btn_close = Gtk.Button(label="Close")

        info_lbl = Gtk.Label(label="")
        info_lbl.set_xalign(0)
        info_lbl.set_wrap(True)

        def on_save(_btn):
            cfg.timeout_battery_min = int(spin_bat.get_value())
            cfg.timeout_ac_min = int(spin_ac.get_value())
            cfg.blank_after_dim_min = int(spin_blank.get_value())
            cfg.dim_brightness = int(scale_dim.get_value())
            cfg.enabled = 1 if chk_enabled.get_active() else 0
            cfg.ignore_when_audio_playing = 1 if chk_audio.get_active() else 0
            cfg.smooth_fade = 1 if chk_smooth.get_active() else 0
            cfg.auto_brightness = 1 if chk_als.get_active() else 0
            cfg.save()
            info_lbl.set_text(f"Saved to {CONFIG_FILE} (daemon hot-reloads automatically).")

        def on_harden(_btn):
            acts = run_harden()
            info_lbl.set_text("\n".join(acts) if acts else "No changes needed.")

        btn_save.connect("clicked", on_save)
        btn_harden.connect("clicked", on_harden)
        btn_close.connect("clicked", lambda _b: win.close())

        btn_row.append(btn_save)
        btn_row.append(btn_harden)
        btn_row.append(btn_close)
        box.append(btn_row)
        box.append(info_lbl)

        win.present()

    app.connect("activate", on_activate)
    return app.run(None)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def print_audit(info: Dict[str, object]) -> None:
    print("DimOLED Linux OLED Audit")
    print("=" * 40)
    print(f"Desktop:       {info['desktop']} ({info['session_type']})")
    print(f"Backlight:     {info['backlight_backend']} ({info['backlight_device'] or 'none'}) @ {info['backlight_pct']}%")
    print(f"ALS Sensor:    {'yes' if info['als_available'] else 'no'}" + (f" ({info['als_lux']} lux)" if info['als_lux'] is not None else ""))
    print(f"Idle Backend:  {info['idle_backend']} (idle={info['idle_ms']} ms)")
    print(f"Power Source:  {'AC' if info['on_ac_power'] else 'Battery'}")
    print(f"Audio Playing: {'yes' if info['audio_playing'] else 'no'}")
    print()
    for c in info["checks"]:  # type: ignore[index]
        tag = "[OK]  " if c["status"] == "OK" else "[WARN]"
        print(f"{tag} {c['check']}: {c['detail']}")
        if c.get("fix"):
            print(f"       -> Fix: {c['fix']}")


def run_self_test() -> int:
    cfg = Config()
    cfg.clamp()
    assert 1 <= cfg.dim_brightness <= 80
    lux_low = lux_to_target_pct(0.0, cfg)
    lux_mid = lux_to_target_pct(150.0, cfg)
    lux_high = lux_to_target_pct(1200.0, cfg)
    assert lux_low < lux_mid <= lux_high, f"Non-monotonic lux curve: {lux_low}, {lux_mid}, {lux_high}"
    mid_log = _log_interp_pct(1.0, 100.0, 0.5)
    assert 9.5 <= mid_log <= 10.5, f"Expected geometric mean ~10%, got {mid_log}"
    up_low = compute_log_step_pct(10.0, 1, cfg)
    up_high = compute_log_step_pct(50.0, 1, cfg)
    down_low = compute_log_step_pct(10.0, -1, cfg)
    assert (up_high - 50.0) > (up_low - 10.0) and down_low < 10.0, "Manual step must be logarithmic"
    print(f"SELF-TEST OK: lux curve ({lux_low:.1f}% -> {lux_mid:.1f}% -> {lux_high:.1f}%), log fade midpoint={mid_log:.1f}%, manual step (10%->{up_low:.1f}%, 50%->{up_high:.1f}%)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="dimoled",
        description="DimOLED for Linux — Zero-flicker OLED burn-in protection daemon & CLI",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--daemon", action="store_true", help="Run background protection daemon")
    group.add_argument("--settings", action="store_true", help="Open GTK4 Settings UI")
    group.add_argument("--audit", action="store_true", help="Audit system & desktop OLED burn-in risks")
    group.add_argument("--harden", action="store_true", help="Apply recommended GNOME OLED protection settings")
    group.add_argument("--dim-now", action="store_true", help="Immediately dim display to configured dim level")
    group.add_argument("--restore", action="store_true", help="Restore display brightness to 50%% (or --level)")
    group.add_argument("--step-up", action="store_true", help="Increase brightness by one logarithmic step")
    group.add_argument("--step-down", action="store_true", help="Decrease brightness by one logarithmic step")
    group.add_argument("--status", action="store_true", help="Show daemon status JSON")
    group.add_argument("--init-config", action="store_true", help="Write default config.ini if missing")
    group.add_argument("--self-test", action="store_true", help="Run offline sanity tests (for CI)")
    parser.add_argument("--json", action="store_true", help="Output JSON (for --audit)")
    parser.add_argument("--level", type=int, default=50, help="Brightness %% for --restore (default: 50)")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()
    if args.init_config:
        if not CONFIG_FILE.exists():
            Config().save()
            print(f"Created {CONFIG_FILE}")
        else:
            print(f"Config already exists: {CONFIG_FILE}")
        return 0
    if args.audit:
        info = run_audit()
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            print_audit(info)
        return 0
    if args.harden:
        acts = run_harden()
        for a in acts:
            print(f"[APPLIED] {a}")
        return 0
    if args.dim_now:
        cfg = Config.from_file()
        bl = BacklightController()
        ok = bl.set_pct(cfg.dim_brightness)
        print(f"Dimmed to {cfg.dim_brightness}%" if ok else "Failed to dim display")
        return 0 if ok else 1
    if args.restore:
        bl = BacklightController()
        lvl = max(1, min(100, args.level))
        ok = bl.set_pct(lvl)
        print(f"Restored brightness to {lvl}%" if ok else "Failed to restore brightness")
        return 0 if ok else 1
    if args.step_up:
        nxt = apply_manual_log_step(1)
        print(f"Brightness -> {nxt:.1f}% (logarithmic step up)")
        return 0
    if args.step_down:
        nxt = apply_manual_log_step(-1)
        print(f"Brightness -> {nxt:.1f}% (logarithmic step down)")
        return 0
    if args.status:
        if STATUS_FILE.exists():
            print(STATUS_FILE.read_text(encoding="utf-8"))
        else:
            print("No status file yet. Start daemon with: dimoled --daemon")
        return 0
    if args.settings:
        return show_settings_ui()
    if args.daemon:
        return run_daemon()

    # Default action: show audit summary
    print_audit(run_audit())
    return 0


if __name__ == "__main__":
    sys.exit(main())
