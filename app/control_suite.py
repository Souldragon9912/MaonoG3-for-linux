#!/usr/bin/env python3
import glob
import json
import math
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from hw_rgb import (
    DIRECT_MONITOR_REG,
    HW_COLOR_PALETTE,
    HW_MUTE_GROUP_PALETTE,
    HW_NOISE_REDUCTION_LEVELS,
    HW_PAD_MODES,
    HW_RING_PRESETS,
    HW_RGB_DEFAULTS,
    NOISE_REDUCTION_REG,
    OUTPUT_KNOB_REG,
    SUBMIX_COLOR_KEYS,
    apply_hw_rgb_config,
    apply_ring_preset,
    mute_group_color_hex,
    noise_reduction_label,
    normalize_hw_rgb_config,
    pad_color_hex,
    parse_direct_monitor_pkt,
    parse_noise_reduction_pkt,
    preset_id_for_ring,
    read_hw_register,
    read_hw_rgb_state,
    ring_display_style,
    submix_color_hex,
    write_hw_direct_monitor,
    write_hw_noise_reduction,
    write_hw_rgb_setting,
)
from maintenance import InstallPaths, collect_diagnostics, get_runtime_status
from version import get_version

from PyQt6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRectF, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QTabWidget,
    QTextEdit,
    QGraphicsOpacityEffect,
    QVBoxLayout,
    QWidget,
)

SUITE_PATHS = InstallPaths()
SUITE_VERSION = get_version([APP_DIR.parent, APP_DIR, SUITE_PATHS.install_root])

TARGET_HID_ID = "0003:0000352F:00000010"
CONFIG_DIR = os.path.expanduser("~/.config/maono-g3")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
STATE_PATH = os.path.join(CONFIG_DIR, "state.json")
PROFILES_DIR = os.path.join(CONFIG_DIR, "profiles")
ICON_PATH = os.path.expanduser("~/.local/share/icons/maono-g3.png")
SERVICE_NAME = "maono-g3-mixer.service"
MY_UID = os.getuid()
CAPTURE_DEBOUNCE_SEC = 0.18
UI_POLL_INTERVAL_MS = 250

SLIDER_IDS = {0x2E: "1", 0x31: "2", 0x34: "3", 0x37: "4"}
ALL_SLIDERS = {0x2E, 0x2D, 0x31, 0x30, 0x34, 0x33, 0x37, 0x36}
OUTPUT_KNOB_IDS = {0x3A, 0x39}
DEFAULT_SUBMIX_LABELS = {"0": "LIVE", "1": "HP", "2": "CHAT"}


def normalize_submix_labels(raw=None):
    """Return normalized 3-entry dict {"0": ..., "1": ..., "2": ...} with non-empty titles."""
    out = dict(DEFAULT_SUBMIX_LABELS)
    if isinstance(raw, dict):
        for k, default_name in DEFAULT_SUBMIX_LABELS.items():
            val = str(raw.get(k, "")).strip()
            if val:
                out[k] = val[:16]
    return out


def compute_submix_layout(labels, avail_width, measured_widths=None):
    """Compute dynamic slot widths, font size, and total strip width for the 3 Submix labels.

    Returns (slot_widths_list, font_pt, total_strip_width).
    Ensures the Submix strip expands naturally for longer custom titles while never
    exceeding `avail_width` (reserving space for the Submix hardware button + padding).
    """
    clean = [str(x).strip() or d for x, d in zip(labels, ("LIVE", "HP", "CHAT"))]
    btn_and_pad = 50.0  # 36px button + 8px gap + 6px outer breathing room
    max_labels_w = max(78.0, float(avail_width) - btn_and_pad)

    if measured_widths is not None and len(measured_widths) == 3:
        raw_slots = [max(30.0, float(w) + 10.0) for w in measured_widths]
    else:
        raw_slots = [max(30.0, len(txt) * 6.4 + 10.0) for txt in clean]

    font_pt = 7
    total_labels_w = sum(raw_slots)
    if total_labels_w > max_labels_w:
        font_pt = 6
        scaled = [max(26.0, w * 0.88) for w in raw_slots]
        if sum(scaled) <= max_labels_w:
            slots = scaled
        else:
            ratio = max_labels_w / sum(scaled)
            slots = [max(24.0, w * ratio) for w in scaled]
    else:
        slots = raw_slots

    return slots, font_pt, sum(slots) + btn_and_pad
GAMES_BUNDLE = ["steam", "heroic", "lutris", "wine", "proton", "gamescope", "retroarch", "minecraft"]
IGNORED_BINS = {"sd_dummy", "speech-dispatcher", "speech-dispatcher-dummy"}
GAME_ALIASES = {
    "minecraft": ["labymod", "labbymod", "prismlauncher", "mcpelauncher", "lunarclient", "badlion"],
    "labymod": ["minecraft", "labbymod"],
    "labbymod": ["minecraft", "labymod"],
}

CONTROL_CATALOG = [
    {"key": "Mute 1", "title": "Mute 1 (Channel 1 Mute)", "kind": "dual", "default_action": "toggle_slider_mute", "default_target": "1"},
    {"key": "Mute 2", "title": "Mute 2 (Channel 2 Mute)", "kind": "dual", "default_action": "toggle_slider_mute", "default_target": "2"},
    {"key": "Mute 3", "title": "Mute 3 (Channel 3 Mute)", "kind": "dual", "default_action": "toggle_slider_mute", "default_target": "3"},
    {"key": "Mute 4", "title": "Mute 4 (Channel 4 Mute)", "kind": "dual", "default_action": "toggle_slider_mute", "default_target": "4"},
    {"key": "Submix", "title": "Submix (3-Position: LIVE / HP / CHAT)", "kind": "submix", "default_action": "cycle_submix", "default_target": "submix"},
    {"key": "Noise Reduction", "title": "Noise Reduction (Hardware DSP)", "kind": "dsp", "default_action": "", "default_target": ""},
    {"key": "Direct Monitoring", "title": "Direct Monitoring (Hardware)", "kind": "dsp", "default_action": "", "default_target": ""},
    {"key": "PAD 1", "title": "Custom Pad 1", "kind": "dual", "default_action": "play_sound", "default_target": ""},
    {"key": "PAD 2", "title": "Custom Pad 2", "kind": "dual", "default_action": "play_sound", "default_target": ""},
    {"key": "PAD 3", "title": "Custom Pad 3", "kind": "dual", "default_action": "play_sound", "default_target": ""},
    {"key": "PAD 4", "title": "Custom Pad 4", "kind": "dual", "default_action": "play_sound", "default_target": ""},
]

ACTION_OPTIONS = [
    ("Toggle Mute for Slider 1-4 Apps", "toggle_slider_mute"),
    ("Set Slider 1-4 Mute ON or OFF", "set_slider_mute"),
    ("Switch Audio Output Device (IEMs / Speakers)", "set_sink"),
    ("Cycle Submix Outputs (LIVE / HP / CHAT)", "cycle_submix"),
    ("Toggle System Mic Mute", "toggle_mic_mute"),
    ("Toggle Master Output Mute", "toggle_master_mute"),
    ("Play Soundpad Audio File", "play_sound"),
    ("Load Fader Profile", "load_profile"),
    ("Run Custom Shell Command", "run_cmd"),
]

DEFAULT_THEME = {
    "bg_main": "#0d0d0d",
    "bg_panel": "#171717",
    "bg_input": "#101010",
    "deck_body": "#141414",
    "accent": "#facc15",
    "cap_color": "#e5e7eb",
    "text_main": "#f8fafc",
    "text_dim": "#a1a1aa",
    "border": "#333022",
}

def build_stylesheet(t):
    return f"""
    QMainWindow, QDialog {{ background-color: {t['bg_main']}; color: {t['text_main']}; font-size: 9.5pt; }}
    QWidget {{ color: {t['text_main']}; }}
    QFrame#topBar {{ background-color: {t['bg_panel']}; border: 1px solid {t['border']}; border-radius: 8px; }}
    QTabWidget::pane {{ border: 1px solid {t['border']}; background-color: {t['bg_panel']}; border-radius: 8px; padding: 4px; }}
    QTabBar::tab {{ background-color: {t['bg_input']}; color: {t['text_dim']}; padding: 9px 18px; margin-right: 4px; border-top-left-radius: 7px; border-top-right-radius: 7px; font-weight: 600; }}
    QTabBar::tab:hover {{ color: {t['text_main']}; }}
    QTabBar::tab:selected {{ background-color: {t['bg_panel']}; color: {t['accent']}; border-bottom: 2px solid {t['accent']}; }}
    QGroupBox {{ border: 1px solid {t['border']}; border-radius: 9px; margin-top: 14px; padding: 14px 12px 12px 12px; background-color: {t['bg_panel']}; font-weight: bold; color: {t['accent']}; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 6px; }}
    QPushButton {{ background-color: {t['bg_input']}; color: {t['text_main']}; border: 1px solid {t['border']}; border-radius: 6px; padding: 7px 13px; font-weight: 600; }}
    QPushButton:hover {{ border-color: {t['accent']}; color: {t['accent']}; }}
    QPushButton:pressed {{ background-color: #1f1d14; }}
    QPushButton:disabled {{ color: #52525b; border-color: #27272a; }}
    QPushButton#accentBtn {{ background-color: {t['accent']}; border-color: {t['accent']}; color: #090b0e; font-weight: bold; }}
    QPushButton#accentBtn:hover {{ background-color: #fde047; border-color: #fde047; color: #090b0e; }}
    QPushButton#dangerBtn {{ background-color: #7f1d1d; border-color: #ef4444; color: #fecaca; }}
    QPushButton#dangerBtn:hover {{ background-color: #991b1b; border-color: #f87171; color: #ffffff; }}
    QComboBox, QLineEdit, QListWidget, QTextEdit {{ background-color: {t['bg_input']}; color: {t['text_main']}; border: 1px solid {t['border']}; border-radius: 6px; padding: 5px 8px; }}
    QComboBox:focus, QLineEdit:focus, QListWidget:focus, QTextEdit:focus {{ border-color: {t['accent']}; }}
    QListWidget::item {{ padding: 4px 6px; border-radius: 4px; }}
    QListWidget::item:selected {{ background-color: #2a2410; color: {t['accent']}; }}
    QCheckBox, QRadioButton {{ spacing: 8px; color: {t['text_main']}; }}
    QSlider::groove:horizontal {{ height: 6px; background: #27272a; border-radius: 3px; }}
    QSlider::sub-page:horizontal {{ background: {t['accent']}; border-radius: 3px; }}
    QSlider::handle:horizontal {{ background: {t['accent']}; border: 2px solid #0d0d0d; width: 16px; height: 16px; margin: -6px 0; border-radius: 9px; }}
    QSlider::handle:horizontal:hover {{ background: #fde047; }}
    QScrollArea {{ background: transparent; }}
    QScrollBar:vertical {{ background: {t['bg_input']}; width: 9px; margin: 2px; border-radius: 4px; }}
    QScrollBar::handle:vertical {{ background: #3f3a26; min-height: 24px; border-radius: 4px; }}
    QScrollBar::handle:vertical:hover {{ background: {t['accent']}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
    """


def find_hidraw():
    for ue in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        try:
            with open(ue, encoding="utf-8") as f:
                if TARGET_HID_ID in f.read():
                    return f"/dev/{ue.split('/')[4]}"
        except OSError:
            pass
    return None


def send_g3_hid_sig(sig_str):
    dev = find_hidraw()
    if not dev or not sig_str:
        return
    try:
        core = bytes(int(x, 16) for x in sig_str.split())
        hdr = bytes([0xC4, len(core) + 4]) + core
        chk = (0x10000 - (sum(hdr) & 0xFFFF)) & 0xFFFF
        pkt = b"\x00" + (hdr + bytes([chk & 0xFF, (chk >> 8) & 0xFF])).ljust(64, b"\x00")
        fd = os.open(dev, os.O_WRONLY)
        try:
            os.write(fd, pkt)
        finally:
            os.close(fd)
    except Exception:
        pass


def is_slider_pkt(data):
    if len(data) < 15 or data[0] != 0xC4 or data[4] != 0x03:
        return False
    end = min(data[1] - 2, len(data) - 3)
    saw = False
    for i in range(5, end, 4):
        if data[i] in ALL_SLIDERS and data[i + 1] == 0x20:
            saw = True
        else:
            return False
    return saw


def parse_output_knob_pkt(data):
    """Return 0-100 output knob volume if packet reports registers 0x203A/0x2039, else None.

    Maono G3 reports 0x203A/0x2039 as attenuation (0 = full clockwise / 100%,
    100 = full counterclockwise / 0%), so invert via (100 - raw).
    """
    if len(data) < 11 or data[0] != 0xC4 or data[4] != 0x03:
        return None
    end = min(data[1] - 2, len(data) - 3)
    val = None
    for i in range(5, end, 4):
        if data[i] in OUTPUT_KNOB_IDS and data[i + 1] == 0x20:
            raw = max(0, min(100, int(data[i + 2])))
            val = 100 - raw
        else:
            return None
    return val


def sig_of(data):
    if len(data) >= 6 and data[0] == 0xC4 and 6 <= data[1] <= 62:
        return " ".join(f"{b:02X}" for b in data[2 : data[1] - 2])
    return " ".join(f"{b:02X}" for b in bytes(data).rstrip(b"\x00"))


def read_pid_info(pid):
    """Read this stream's process and launcher ancestry, not unrelated Java processes."""
    if not str(pid).isdigit():
        return ""
    current, seen, parts = int(pid), set(), []
    for _ in range(5):
        if not current or current in seen:
            break
        seen.add(current)
        proc = f"/proc/{current}"
        try:
            if os.stat(proc).st_uid != MY_UID:
                break
        except OSError:
            break
        for fn in ("comm", "cmdline"):
            try:
                with open(f"{proc}/{fn}", "rb") as f:
                    value = f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
                if value:
                    parts.append(value)
            except OSError:
                pass
        try:
            parts.append(os.readlink(f"{proc}/cwd"))
        except OSError:
            pass
        try:
            with open(f"{proc}/stat", encoding="utf-8") as f:
                stat = f.read()
            tail = stat[stat.rfind(")") + 2:].split()
            current = int(tail[1]) if len(tail) > 1 else 0
        except (OSError, ValueError, IndexError):
            break
    return " ".join(parts).lower()


def has_app_token(haystack, token):
    token = str(token).strip().lower()
    return bool(token) and re.search(
        r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])",
        haystack.lower()
    ) is not None


def expand_app_tokens(tokens):
    expanded = set()
    for token in tokens:
        token = str(token).strip().lower()
        if token and token != "unassigned":
            expanded.add(token)
            expanded.update(GAME_ALIASES.get(token, []))
    return expanded


def stream_matches(inp, wanted):
    hay = inp.get("haystack", "")
    for token in wanted:
        if token == "minecraft":
            markers = (
                "minecraft",
                "net.minecraft",
                "labymod",
                "labbymod",
                "prismlauncher",
                "prism launcher",
                "mcpelauncher",
                "lunarclient",
                "badlion",
            )
            if any(has_app_token(hay, marker) for marker in markers):
                return True
        elif has_app_token(hay, token):
            return True
    return False


def parse_all_sink_inputs():
    try:
        out = subprocess.check_output(["pactl", "list", "sink-inputs"], text=True)
    except subprocess.SubprocessError:
        return []
    inputs, cur = [], None
    for line in out.splitlines():
        m = re.match(r"^Sink Input #(\d+)", line)
        if m:
            if cur:
                inputs.append(cur)
            cur = {"id": m.group(1), "bin": "", "name": "", "media": "", "node": "", "pid": "", "muted": False}
            continue
        if cur is not None:
            for key, pat in (
                ("bin", r'application\.process\.binary\s*=\s*"([^"]*)"'),
                ("name", r'application\.name\s*=\s*"([^"]*)"'),
                ("media", r'media\.name\s*=\s*"([^"]*)"'),
                ("node", r'node\.name\s*=\s*"([^"]*)"'),
                ("pid", r'application\.process\.id\s*=\s*"([^"]*)"'),
            ):
                mm = re.search(pat, line)
                if mm:
                    cur[key] = mm.group(1)
            if re.search(r"^\s*Mute:\s*yes", line):
                cur["muted"] = True
    if cur:
        inputs.append(cur)

    for inp in inputs:
        pid_txt = read_pid_info(inp["pid"])
        inp["haystack"] = f"{inp['bin']} {inp['name']} {inp['media']} {inp['node']} {pid_txt}".lower()
    return inputs


def route_inputs_exclusive(sliders_cfg, inputs):
    """Assign each active stream exclusively to at most one slider (matching daemon.py)."""
    routed = {"1": [], "2": [], "3": [], "4": []}
    valid = [
        item for item in inputs
        if item.get("bin", "").lower() not in IGNORED_BINS
        and item.get("name", "").lower() not in IGNORED_BINS
    ]
    claimed = set()

    for slider in ("1", "2", "3", "4"):
        target = sliders_cfg.get(slider)
        if not isinstance(target, list) or not target:
            continue
        wanted = expand_app_tokens(target)
        if not wanted:
            continue
        for item in valid:
            if item["id"] in claimed:
                continue
            if stream_matches(item, wanted):
                routed[slider].append(item)
                claimed.add(item["id"])

    for slider in ("1", "2", "3", "4"):
        target = sliders_cfg.get(slider)
        if isinstance(target, list) and any(str(x).lower() == "unassigned" for x in target):
            for item in valid:
                if item["id"] not in claimed:
                    routed[slider].append(item)
                    claimed.add(item["id"])
    return routed


def get_active_streams():
    apps, seen = [], set()
    for inp in parse_all_sink_inputs():
        b, n = inp["bin"], inp["name"]
        if b.lower() in IGNORED_BINS or n.lower() in IGNORED_BINS:
            continue
        if stream_matches(inp, {"minecraft"}) and "minecraft" not in seen:
            seen.add("minecraft")
            apps.append(("minecraft", f"Minecraft [Live: {n or b or 'Java audio'}]"))
        for token, label in ((n, f"{n} [PipeWire App]"), (b, f"{b} [Binary]")):
            if token and token.lower() not in seen:
                seen.add(token.lower())
                apps.append((token, label))
    return apps


def get_output_sinks():
    try:
        out = subprocess.check_output(["pactl", "list", "sinks"], text=True)
    except (OSError, subprocess.SubprocessError):
        return []
    sinks, cn, cd = [], "", ""
    for line in out.splitlines() + ["Sink #END"]:
        if line.startswith("Sink #"):
            if cn:
                sinks.append((cn, cd or cn))
            cn, cd = "", ""
        mn = re.match(r"^\s*Name:\s*(\S+)", line)
        if mn:
            cn = mn.group(1)
        md = re.match(r"^\s*Description:\s*(.+)", line)
        if md:
            cd = md.group(1).strip()
    return sinks


def poll_pipewire_telemetry(config_data):
    sliders_cfg = config_data.get("sliders", {})
    mcfg = config_data.get("muted", {})
    mutes = {s: bool(mcfg.get(s, False)) for s in ("1", "2", "3", "4")}
    gain_pct, master_pct = 50, 50
    try:
        live_inputs = parse_all_sink_inputs()
        routed = route_inputs_exclusive(sliders_cfg, live_inputs)
        for s in ("1", "2", "3", "4"):
            tgt = sliders_cfg.get(s)
            if tgt == "master":
                mutes[s] = "yes" in subprocess.check_output(["pactl", "get-sink-mute", "@DEFAULT_SINK@"], text=True).lower()
            elif tgt == "mic":
                mutes[s] = "yes" in subprocess.check_output(["pactl", "get-source-mute", "@DEFAULT_SOURCE@"], text=True).lower()
            elif isinstance(tgt, list) and tgt:
                matches = routed.get(s, [])
                if matches:
                    mutes[s] = all(bool(item.get("muted")) for item in matches)
                else:
                    mutes[s] = bool(mcfg.get(s, False))

        sk_out = subprocess.check_output(["pactl", "list", "sinks"], text=True)
        for blk in sk_out.split("Sink #")[1:]:
            if "maono" in blk.lower() or "g3" in blk.lower():
                mv = re.search(r"Volume:.*?(\d+)%", blk)
                if mv:
                    master_pct = min(100, int(mv.group(1)))
                    break
        else:
            mv = re.search(r"Volume:.*?(\d+)%", sk_out)
            if mv:
                master_pct = min(100, int(mv.group(1)))

        sr_out = subprocess.check_output(["pactl", "list", "sources"], text=True)
        for blk in sr_out.split("Source #")[1:]:
            if ".monitor" in blk.lower():
                continue
            if "maono" in blk.lower() or "g3" in blk.lower():
                mv = re.search(r"Volume:.*?(\d+)%", blk)
                if mv:
                    gain_pct = min(100, int(mv.group(1)))
                    break
        else:
            for blk in sr_out.split("Source #")[1:]:
                if ".monitor" in blk.lower():
                    continue
                mv = re.search(r"Volume:.*?(\d+)%", blk)
                if mv:
                    gain_pct = min(100, int(mv.group(1)))
                    break
    except Exception:
        pass
    return mutes, gain_pct, master_pct


def apply_submix_output(config_data, index):
    index = int(index) % 3
    config_data["submix_idx"] = index
    sink = str(config_data.get("submix_outputs", {}).get(str(index), "")).strip()
    if not sink:
        return False
    try:
        subprocess.run(["pactl", "set-default-sink", sink], check=True, capture_output=True, text=True)
        for inp in parse_all_sink_inputs():
            subprocess.run(
                ["pactl", "move-sink-input", inp["id"], sink],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


class HidMonitorThread(QThread):
    slider_moved = pyqtSignal(str, int)
    output_knob_moved = pyqtSignal(int)
    noise_reduction_changed = pyqtSignal(int)
    direct_monitor_changed = pyqtSignal(bool)
    control_pressed = pyqtSignal(str, str)
    raw_packet = pyqtSignal(str)
    hw_status = pyqtSignal(bool, str)

    def __init__(self):
        super().__init__()
        self._running = True

    def stop(self):
        self._running = False
        self.wait(1000)

    def run(self):
        last_vals = {}
        last_out_knob = None
        last_nr = None
        last_dm = None
        while self._running:
            dev = find_hidraw()
            if not dev:
                last_out_knob = None
                last_nr = None
                last_dm = None
                self.hw_status.emit(False, "Disconnected")
                time.sleep(1.5)
                continue
            try:
                fd = os.open(dev, os.O_RDONLY)
            except OSError:
                self.hw_status.emit(False, f"Permission error ({dev})")
                time.sleep(1.5)
                continue
            self.hw_status.emit(True, f"Connected ({dev})")
            try:
                init_out = read_hw_register(OUTPUT_KNOB_REG, dev_path=dev, timeout=0.06)
                if init_out is not None:
                    init_out = 100 - max(0, min(100, int(init_out)))
                    last_out_knob = init_out
                    self.output_knob_moved.emit(init_out)
                init_nr = read_hw_register(NOISE_REDUCTION_REG, dev_path=dev, timeout=0.06)
                if init_nr is not None:
                    init_nr = max(0, min(2, int(init_nr)))
                    last_nr = init_nr
                    self.noise_reduction_changed.emit(init_nr)
                init_dm = read_hw_register(DIRECT_MONITOR_REG, dev_path=dev, timeout=0.06)
                if init_dm is not None:
                    init_dm = bool(init_dm)
                    last_dm = init_dm
                    self.direct_monitor_changed.emit(init_dm)
            except Exception:
                pass
            try:
                while self._running:
                    if not select.select([fd], [], [], 0.3)[0]:
                        continue
                    data = os.read(fd, 64)
                    if not data:
                        break
                    if is_slider_pkt(data):
                        end = min(data[1] - 2, len(data) - 3)
                        self.raw_packet.emit(f"[SLIDER]  {' '.join(f'{b:02X}' for b in data[:data[1]])}")
                        for i in range(5, end, 4):
                            c = data[i]
                            if c in SLIDER_IDS and data[i + 1] == 0x20:
                                sn, val = SLIDER_IDS[c], data[i + 2]
                                if last_vals.get(sn) != val:
                                    last_vals[sn] = val
                                    self.slider_moved.emit(sn, val)
                    else:
                        knob_val = parse_output_knob_pkt(data)
                        if knob_val is not None:
                            self.raw_packet.emit(f"[KNOB]    OUT={knob_val}%  {' '.join(f'{b:02X}' for b in data[:data[1]])}")
                            if knob_val != last_out_knob:
                                last_out_knob = knob_val
                                self.output_knob_moved.emit(knob_val)
                        else:
                            nr_val = parse_noise_reduction_pkt(data)
                            if nr_val is not None and nr_val != last_nr:
                                last_nr = nr_val
                                self.noise_reduction_changed.emit(nr_val)
                            dm_val = parse_direct_monitor_pkt(data)
                            if dm_val is not None and dm_val != last_dm:
                                last_dm = dm_val
                                self.direct_monitor_changed.emit(dm_val)

                            s, rh = sig_of(data), " ".join(f"{b:02X}" for b in data[:20])
                            if nr_val is not None:
                                self.raw_packet.emit(f"[DSP]     NR={noise_reduction_label(nr_val)}  SIG='{s}'  RAW={rh}")
                            elif dm_val is not None:
                                self.raw_packet.emit(f"[DSP]     DM={'On' if dm_val else 'Off'}  SIG='{s}'  RAW={rh}")
                            else:
                                self.raw_packet.emit(f"[CONTROL] SIG='{s}'  RAW={rh}")
                            if s:
                                self.control_pressed.emit(s, rh)
            except OSError:
                pass
            finally:
                os.close(fd)
                time.sleep(0.5)


class ActionTargetRow(QWidget):
    """Reusable action + target selector supporting both toggle and split dual-state actions."""
    def __init__(self, initial_action="toggle_slider_mute", initial_target="1"):
        super().__init__()
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)

        self.action_combo = QComboBox()
        for label, code in ACTION_OPTIONS:
            self.action_combo.addItem(label, code)

        self.target_combo = QComboBox()
        self.target_edit = QLineEdit()
        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.clicked.connect(self._browse)

        row.addWidget(self.action_combo, 3)
        row.addWidget(self.target_combo, 3)
        row.addWidget(self.target_edit, 3)
        row.addWidget(self.browse_btn, 1)

        self.action_combo.currentIndexChanged.connect(lambda: self._refresh_target(""))
        self.set_value(initial_action, initial_target)

    def _browse(self):
        p, _ = QFileDialog.getOpenFileName(
            self, "Select Audio File", os.path.expanduser("~"), "Audio (*.wav *.mp3 *.ogg *.flac);;All (*)"
        )
        if p:
            self.target_edit.setText(p)

    def _refresh_target(self, preset_target=""):
        act = self.action_combo.currentData()
        self.target_combo.clear()
        self.target_combo.hide()
        self.target_edit.hide()
        self.target_edit.setReadOnly(False)
        self.browse_btn.hide()

        if act == "toggle_slider_mute":
            for s in ("1", "2", "3", "4"):
                self.target_combo.addItem(f"Slider {s}", s)
            if preset_target:
                idx = self.target_combo.findData(str(preset_target))
                if idx >= 0:
                    self.target_combo.setCurrentIndex(idx)
            self.target_combo.show()
        elif act == "set_slider_mute":
            for s in ("1", "2", "3", "4"):
                self.target_combo.addItem(f"Slider {s} -> MUTE ON", f"{s}:1")
                self.target_combo.addItem(f"Slider {s} -> MUTE OFF", f"{s}:0")
            if preset_target:
                idx = self.target_combo.findData(str(preset_target))
                if idx >= 0:
                    self.target_combo.setCurrentIndex(idx)
            self.target_combo.show()
        elif act == "set_sink":
            sinks = get_output_sinks()
            known_ids = set()
            for sn, desc in sinks:
                self.target_combo.addItem(f"{desc} ({sn})", sn)
                known_ids.add(sn)
            if preset_target and preset_target not in known_ids:
                self.target_combo.addItem(f"{preset_target} [Saved / Offline]", preset_target)
            if preset_target:
                idx = self.target_combo.findData(preset_target)
                if idx >= 0:
                    self.target_combo.setCurrentIndex(idx)
            self.target_combo.show()
        elif act == "cycle_submix":
            self.target_edit.setText("Three-position Submix (LIVE / HP / CHAT)")
            self.target_edit.setReadOnly(True)
            self.target_edit.show()
        elif act == "load_profile":
            if os.path.isdir(PROFILES_DIR):
                for fn in sorted(os.listdir(PROFILES_DIR)):
                    if fn.endswith(".json"):
                        self.target_combo.addItem(fn[:-5], fn[:-5])
            if preset_target:
                idx = self.target_combo.findData(preset_target)
                if idx >= 0:
                    self.target_combo.setCurrentIndex(idx)
            self.target_combo.show()
        elif act == "play_sound":
            self.target_edit.setPlaceholderText("/path/to/sound.wav")
            if preset_target:
                self.target_edit.setText(preset_target)
            self.target_edit.show()
            self.browse_btn.show()
        elif act == "run_cmd":
            self.target_edit.setPlaceholderText("Shell command")
            if preset_target:
                self.target_edit.setText(preset_target)
            self.target_edit.show()

    def set_value(self, action, target=""):
        idx = self.action_combo.findData(action)
        if idx >= 0:
            self.action_combo.setCurrentIndex(idx)
        self._refresh_target(target)

    def get_value(self):
        act = self.action_combo.currentData()
        if act in ("toggle_slider_mute", "set_slider_mute", "set_sink", "load_profile"):
            tgt = str(self.target_combo.currentData() or "")
        elif act == "cycle_submix":
            tgt = "submix"
        elif act in ("toggle_mic_mute", "toggle_master_mute"):
            tgt = act
        else:
            tgt = self.target_edit.text().strip()
        return act, tgt


class AnimatedInspectorStack(QStackedWidget):
    """QStackedWidget with a subtle slide + fade transition when switching panels."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._anim_group = []

    def setCurrentIndexAnimated(self, index: int, direction: int = 1):
        if index == self.currentIndex() or index < 0 or index >= self.count():
            self.setCurrentIndex(index)
            return
        self.setCurrentIndex(index)
        widget = self.currentWidget()
        if widget is None:
            return

        # Clean up any prior opacity effect before starting a new transition
        effect = QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(effect)

        fade = QPropertyAnimation(effect, b"opacity", self)
        fade.setDuration(210)
        fade.setStartValue(0.25)
        fade.setEndValue(1.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)

        end_pos = widget.pos()
        start_pos = QPoint(end_pos.x() + (18 * direction), end_pos.y())
        slide = QPropertyAnimation(widget, b"pos", self)
        slide.setDuration(210)
        slide.setStartValue(start_pos)
        slide.setEndValue(end_pos)
        slide.setEasingCurve(QEasingCurve.Type.OutCubic)

        def _cleanup():
            widget.setGraphicsEffect(None)
            self._anim_group.clear()

        fade.finished.connect(_cleanup)
        self._anim_group = [fade, slide]
        fade.start()
        slide.start()


class InlineControlConfiguratorWidget(QGroupBox):
    """Inline right-hand configurator for Mute 1-4, Submix (3-Pos), Pads 1-4, and Top Keys."""
    config_saved = pyqtSignal()
    back_to_sliders = pyqtSignal()
    hw_noise_reduction_set = pyqtSignal(int)
    hw_direct_monitor_set = pyqtSignal(bool)

    def __init__(self, config_data, hid_thread, parent=None):
        super().__init__("CONTROL & PAD CONFIGURATOR", parent)
        self.config_data = config_data
        self.hid_thread = hid_thread
        self.capturing = False
        self._last_capture_ts = 0.0
        self._loading_ui = False

        self.dual_sigs = ["", ""]
        self.submix_sig = ""
        self.hw_nr_level = 0
        self.hw_dm_on = False

        root = QVBoxLayout(self)

        # Top navigation bar: control selector + Back to Sliders
        nav_row = QHBoxLayout()
        self.ctrl_combo = QComboBox()
        for meta in CONTROL_CATALOG:
            self.ctrl_combo.addItem(meta["title"], meta["key"])
        self.ctrl_combo.currentIndexChanged.connect(self._on_combo_changed)

        back_btn = QPushButton("← Sliders")
        back_btn.setToolTip("Return to Slider 1-4 routing configuration")
        back_btn.clicked.connect(self._on_back_clicked)

        nav_row.addWidget(self.ctrl_combo, 4)
        nav_row.addWidget(back_btn, 1)
        root.addLayout(nav_row)

        self.status_badge_lbl = QLabel("Status: Unbound")
        self.status_badge_lbl.setStyleSheet("font-weight: bold; color: #facc15;")
        root.addWidget(self.status_badge_lbl)

        self.capture_banner = QLabel("Click Capture, then press the physical button on your Maono G3.")
        self.capture_banner.setWordWrap(True)
        self.capture_banner.setStyleSheet(
            "background-color: #101010; border: 1px solid #333022; padding: 7px; border-radius: 5px; font-size: 11px;"
        )
        root.addWidget(self.capture_banner)

        self.stack = QStackedWidget()
        root.addWidget(self.stack)

        # --- Page 0: Dual-State Button / Pad Editor ---
        dual_page = QWidget()
        dp_lay = QVBoxLayout(dual_page)
        dp_lay.setContentsMargins(0, 4, 0, 0)

        sig_grid = QGridLayout()
        self.dual_sig_lbls = [QLabel("Not captured"), QLabel("Not captured (optional 2nd state)")]
        for idx, lbl in enumerate(self.dual_sig_lbls):
            lbl.setStyleSheet("font-family: monospace; color: #facc15; font-size: 11px;")
            sig_grid.addWidget(QLabel(f"Press {idx + 1}:"), idx, 0)
            sig_grid.addWidget(lbl, idx, 1)
        dp_lay.addLayout(sig_grid)

        cap_dual_row = QHBoxLayout()
        self.cap_dual_btn = QPushButton("Capture Button (Press 1x or 2x)")
        self.cap_dual_btn.setObjectName("accentBtn")
        self.cap_dual_btn.clicked.connect(self._start_capture)
        reset_dual_btn = QPushButton("Reset")
        reset_dual_btn.clicked.connect(self._reset_capture)
        cap_dual_row.addWidget(self.cap_dual_btn, 3)
        cap_dual_row.addWidget(reset_dual_btn, 1)
        dp_lay.addLayout(cap_dual_row)

        self.hw_sync_note = QLabel(
            "Hardware-synced: Mute state follows physical deck presses so software and deck LEDs never drift out of sync."
        )
        self.hw_sync_note.setWordWrap(True)
        self.hw_sync_note.setStyleSheet("color: #a1a1aa; font-size: 11px;")
        dp_lay.addWidget(self.hw_sync_note)


        self.mode_toggle_radio = QRadioButton("Toggle Mode (Same action on Press 1 & Press 2)")
        self.mode_split_radio = QRadioButton("Split Dual-State (Different Press 1 & Press 2 actions)")
        self.mode_toggle_radio.setChecked(True)
        self.mode_toggle_radio.toggled.connect(self._update_dual_mode_ui)
        dp_lay.addWidget(self.mode_toggle_radio)
        dp_lay.addWidget(self.mode_split_radio)

        self.state1_lbl = QLabel("Action:")
        dp_lay.addWidget(self.state1_lbl)
        self.state1_row = ActionTargetRow()
        dp_lay.addWidget(self.state1_row)

        self.state2_lbl = QLabel("Action on 2nd Press (State 2):")
        dp_lay.addWidget(self.state2_lbl)
        self.state2_row = ActionTargetRow()
        dp_lay.addWidget(self.state2_row)
        dp_lay.addStretch()
        self.stack.addWidget(dual_page)

        # --- Page 1: Clean 1-Press 3-Position Submix Editor ---
        sub_page = QWidget()
        sp_lay = QVBoxLayout(sub_page)
        sp_lay.setContentsMargins(0, 4, 0, 0)

        ss_row = QHBoxLayout()
        ss_row.addWidget(QLabel("Submix Signature:"))
        self.submix_sig_lbl = QLabel("Not captured")
        self.submix_sig_lbl.setStyleSheet("font-family: monospace; color: #facc15; font-size: 11px;")
        ss_row.addWidget(self.submix_sig_lbl, 1)
        sp_lay.addLayout(ss_row)

        sub_cap_row = QHBoxLayout()
        cap_sub_btn = QPushButton("Capture Submix (Press Once)")
        cap_sub_btn.setObjectName("accentBtn")
        cap_sub_btn.clicked.connect(self._start_capture)
        rst_sub_btn = QPushButton("Reset")
        rst_sub_btn.clicked.connect(self._reset_capture)
        sub_cap_row.addWidget(cap_sub_btn, 3)
        sub_cap_row.addWidget(rst_sub_btn, 1)
        sp_lay.addLayout(sub_cap_row)

        sp_lay.addWidget(QLabel("Customize Titles, Align Deck LED & Output Devices:"))
        so_grid = QGridLayout()
        so_grid.setHorizontalSpacing(6)
        so_grid.addWidget(QLabel("#"), 0, 0)
        so_grid.addWidget(QLabel("Title"), 0, 1)
        so_grid.addWidget(QLabel("LED"), 0, 2)
        so_grid.addWidget(QLabel("Output Sink"), 0, 3)

        self.submix_pos_radios = []
        self.submix_label_edits = {}
        self.submix_sink_combos = {}
        sinks = get_output_sinks()
        saved_outputs = self.config_data.get("submix_outputs", {"0": "", "1": "", "2": ""})
        saved_labels = normalize_submix_labels(self.config_data.get("submix_labels"))
        cur_sub_idx = int(self.config_data.get("submix_idx", 1)) % 3

        for pos_idx, default_name in enumerate(("LIVE", "HP", "CHAT")):
            so_grid.addWidget(QLabel(f"{pos_idx + 1}"), pos_idx + 1, 0)

            edit = QLineEdit(saved_labels[str(pos_idx)])
            edit.setPlaceholderText(default_name)
            edit.setMaxLength(16)
            edit.setMinimumWidth(78)
            edit.setToolTip(f"Custom display title for Submix position {pos_idx + 1} (default: {default_name})")
            self.submix_label_edits[str(pos_idx)] = edit
            so_grid.addWidget(edit, pos_idx + 1, 1)

            rb = QRadioButton("Lit")
            rb.setChecked(pos_idx == cur_sub_idx)
            self.submix_pos_radios.append(rb)
            so_grid.addWidget(rb, pos_idx + 1, 2)

            combo = QComboBox()
            combo.addItem("— Skip / None —", "")
            known_ids = set()
            for sn, desc in sinks:
                combo.addItem(f"{desc} ({sn})", sn)
                known_ids.add(sn)
            saved_sn = str(saved_outputs.get(str(pos_idx), "")).strip()
            if saved_sn and saved_sn not in known_ids:
                combo.addItem(f"{saved_sn} [Saved]", saved_sn)
            idx = combo.findData(saved_sn)
            combo.setCurrentIndex(max(0, idx))
            self.submix_sink_combos[str(pos_idx)] = combo
            so_grid.addWidget(combo, pos_idx + 1, 3)

        so_grid.setColumnStretch(1, 1)
        so_grid.setColumnStretch(3, 2)
        sp_lay.addLayout(so_grid)
        sub_hint = QLabel(
            "Each physical Submix press cycles Position 1 → 2 → 3 → 1. Rename any position above, select whichever LED is currently lit on your deck, and click Save Control."
        )
        sub_hint.setWordWrap(True)
        sub_hint.setStyleSheet("color: #a1a1aa; font-size: 11px;")
        sp_lay.addWidget(sub_hint)
        sp_lay.addStretch()
        self.stack.addWidget(sub_page)

        # --- Page 2: Dedicated Built-In Hardware DSP Controls (No Capture / Rebinding) ---
        dsp_page = QWidget()
        dsp_page_lay = QVBoxLayout(dsp_page)
        dsp_page_lay.setContentsMargins(0, 4, 0, 0)
        dsp_page_lay.setSpacing(10)

        self.dsp_box = QGroupBox("Built-In Hardware DSP")
        dsp_lay = QVBoxLayout(self.dsp_box)
        dsp_lay.setSpacing(8)
        self.dsp_status_lbl = QLabel("Live Hardware State")
        self.dsp_status_lbl.setStyleSheet("font-weight: bold; color: #facc15; font-size: 11px;")
        dsp_lay.addWidget(self.dsp_status_lbl)

        self.nr_btn_wrap = QWidget()
        nr_row = QHBoxLayout(self.nr_btn_wrap)
        nr_row.setContentsMargins(0, 0, 0, 0)
        nr_row.setSpacing(8)
        self.nr_level_btns = {}
        for lvl_code, lvl_name in HW_NOISE_REDUCTION_LEVELS:
            btn = QPushButton(lvl_name)
            btn.setToolTip(f"Set Maono G3 built-in Noise Reduction DSP to {lvl_name} (register 0x205E = {lvl_code})")
            btn.clicked.connect(lambda _chk, lv=lvl_code: self._set_hw_noise_reduction(lv))
            self.nr_level_btns[lvl_code] = btn
            nr_row.addWidget(btn)
        dsp_lay.addWidget(self.nr_btn_wrap)

        self.dm_btn_wrap = QWidget()
        dm_row = QHBoxLayout(self.dm_btn_wrap)
        dm_row.setContentsMargins(0, 0, 0, 0)
        dm_row.setSpacing(8)
        self.dm_state_btns = {}
        for enabled_flag, dm_name in ((False, "Off"), (True, "On")):
            btn = QPushButton(dm_name)
            btn.setToolTip(f"Set Maono G3 hardware Direct Monitoring to {dm_name} (register 0x2058 = {1 if enabled_flag else 0})")
            btn.clicked.connect(lambda _chk, en=enabled_flag: self._set_hw_direct_monitor(en))
            self.dm_state_btns[enabled_flag] = btn
            dm_row.addWidget(btn)
        dsp_lay.addWidget(self.dm_btn_wrap)

        self.dsp_hint_lbl = QLabel(
            "Dedicated Maono G3 hardware control — already synced automatically over USB HID without manual capture or remapping. "
            "Changes apply immediately and stay in sync with physical button presses."
        )
        self.dsp_hint_lbl.setWordWrap(True)
        self.dsp_hint_lbl.setStyleSheet("color: #a1a1aa; font-size: 11px;")
        dsp_lay.addWidget(self.dsp_hint_lbl)
        dsp_page_lay.addWidget(self.dsp_box)
        dsp_page_lay.addStretch()
        self.stack.addWidget(dsp_page)

        # Bottom Save / Unbind row (hidden for dedicated hardware DSP controls)
        self.btn_bar_wrap = QWidget()
        btn_bar = QHBoxLayout(self.btn_bar_wrap)
        btn_bar.setContentsMargins(0, 0, 0, 0)
        save_ctrl_btn = QPushButton("Save Control")
        save_ctrl_btn.setObjectName("accentBtn")
        save_ctrl_btn.clicked.connect(self._save_current_control)

        clear_ctrl_btn = QPushButton("Unbind")
        clear_ctrl_btn.setObjectName("dangerBtn")
        clear_ctrl_btn.clicked.connect(self._clear_current_control)

        btn_bar.addWidget(save_ctrl_btn, 2)
        btn_bar.addWidget(clear_ctrl_btn, 1)
        root.addWidget(self.btn_bar_wrap)

        self.hid_thread.control_pressed.connect(self._on_hid_control)
        self.select_control("Mute 1")

    def _on_back_clicked(self):
        self.capturing = False
        self.back_to_sliders.emit()

    def _meta_by_key(self, key: str):
        for meta in CONTROL_CATALOG:
            if meta["key"].lower() == str(key).lower():
                return meta
        return CONTROL_CATALOG[0]

    def _find_binding_entry(self, ctrl_meta):
        key = ctrl_meta["key"].lower()
        buttons = self.config_data.get("buttons", {})
        for psig, info in buttons.items():
            lbl = str(info.get("label", "")).lower()
            if key in lbl:
                return psig, info
            if ctrl_meta["default_action"] == "toggle_slider_mute" and info.get("action") == "toggle_slider_mute":
                if str(info.get("target")) == ctrl_meta["default_target"]:
                    return psig, info
            if ctrl_meta["kind"] == "submix" and info.get("action") == "cycle_submix":
                return psig, info
        return None, None

    def select_control(self, key: str):
        meta = self._meta_by_key(key)
        self._loading_ui = True
        idx = self.ctrl_combo.findData(meta["key"])
        if idx >= 0:
            self.ctrl_combo.setCurrentIndex(idx)
        self._loading_ui = False
        self._load_meta(meta)

    def _on_combo_changed(self, idx: int):
        if self._loading_ui or idx < 0:
            return
        key = self.ctrl_combo.itemData(idx)
        self._load_meta(self._meta_by_key(key))

    def _load_meta(self, meta):
        self.capturing = False
        self.setTitle(f"CONFIGURE: {meta['key'].upper()}")

        if meta["kind"] == "dsp":
            self.status_badge_lbl.setText("Status: Built-In Hardware DSP (Live Sync)")
            self.capture_banner.setVisible(False)
            self.btn_bar_wrap.setVisible(False)
            self.stack.setCurrentIndex(2)
            key_low = meta["key"].lower()
            if key_low == "noise reduction":
                self.dsp_box.setTitle("Built-In Hardware Noise Reduction")
                self.nr_btn_wrap.setVisible(True)
                self.dm_btn_wrap.setVisible(False)
            else:
                self.dsp_box.setTitle("Built-In Hardware Direct Monitoring")
                self.nr_btn_wrap.setVisible(False)
                self.dm_btn_wrap.setVisible(True)
            self._refresh_dsp_buttons()
            return

        self.capture_banner.setVisible(True)
        self.btn_bar_wrap.setVisible(True)
        psig, info = self._find_binding_entry(meta)

        if not psig:
            self.status_badge_lbl.setText("Status: Unbound")
        elif meta["kind"] == "submix":
            self.status_badge_lbl.setText("Status: Bound (3-Position Hardware Cycle)")
        else:
            sigs = [s for s in info.get("state_sigs", []) if s] or ([psig] + info.get("alt_sigs", []))
            self.status_badge_lbl.setText(f"Status: Bound ({len(set(sigs))}-State)")

        if meta["kind"] == "submix":
            self.stack.setCurrentIndex(1)
            self.submix_sig = psig or ""
            cur_idx = int(self.config_data.get("submix_idx", 1)) % 3
            for i, rb in enumerate(self.submix_pos_radios):
                rb.setChecked(i == cur_idx)
            # Refresh sink list while preserving saved/offline entries
            sinks = get_output_sinks()
            saved_outputs = self.config_data.get("submix_outputs", {"0": "", "1": "", "2": ""})
            saved_labels = normalize_submix_labels(self.config_data.get("submix_labels"))
            for pos_idx in range(3):
                if str(pos_idx) in self.submix_label_edits:
                    self.submix_label_edits[str(pos_idx)].setText(saved_labels[str(pos_idx)])
                combo = self.submix_sink_combos[str(pos_idx)]
                combo.clear()
                combo.addItem("— Skip / None —", "")
                known_ids = set()
                for sn, desc in sinks:
                    combo.addItem(f"{desc} ({sn})", sn)
                    known_ids.add(sn)
                saved_sn = str(saved_outputs.get(str(pos_idx), "")).strip()
                if saved_sn and saved_sn not in known_ids:
                    combo.addItem(f"{saved_sn} [Saved]", saved_sn)
                c_idx = combo.findData(saved_sn)
                combo.setCurrentIndex(max(0, c_idx))

            self.capture_banner.setText(
                "Click 'Capture Submix (Press Once)', tap Submix once on the deck, verify the lit LED, and click Save Control."
            )
            self._refresh_sig_labels()
        else:
            self.stack.setCurrentIndex(0)
            self.dual_sigs = ["", ""]
            key_low = meta["key"].lower()
            self.hw_sync_note.setVisible(key_low.startswith("mute "))
            if info:
                existing = [s for s in info.get("state_sigs", []) if s]
                if not existing and psig:
                    existing = [psig] + [s for s in info.get("alt_sigs", []) if s]
                for i in range(min(2, len(existing))):
                    self.dual_sigs[i] = existing[i]

                state_actions = info.get("state_actions", {})
                if isinstance(state_actions, dict) and ("0" in state_actions or "1" in state_actions):
                    self.mode_split_radio.setChecked(True)
                    s0 = state_actions.get("0", {})
                    s1 = state_actions.get("1", {})
                    self.state1_row.set_value(s0.get("action", meta["default_action"]), s0.get("target", meta["default_target"]))
                    self.state2_row.set_value(s1.get("action", meta["default_action"]), s1.get("target", meta["default_target"]))
                else:
                    self.mode_toggle_radio.setChecked(True)
                    act = info.get("action", meta["default_action"])
                    tgt = info.get("target", meta["default_target"])
                    self.state1_row.set_value(act, tgt)
                    self.state2_row.set_value(act, tgt)
            else:
                self.mode_toggle_radio.setChecked(True)
                self.state1_row.set_value(meta["default_action"], meta["default_target"])
                self.state2_row.set_value(meta["default_action"], meta["default_target"])
            self.capture_banner.setText(
                "Click 'Capture Button' and press the physical control once (or twice for 2-state ON/OFF)."
            )
            self._update_dual_mode_ui()
            self._refresh_sig_labels()

    def set_hw_dsp_state(self, nr_level=None, dm_on=None):
        if nr_level is not None:
            self.hw_nr_level = max(0, min(2, int(nr_level)))
        if dm_on is not None:
            self.hw_dm_on = bool(dm_on)
        self._refresh_dsp_buttons()

    def _refresh_dsp_buttons(self):
        nr_styles = {
            0: ("#e4e4e7", "#090b0e"),  # Off
            1: ("#a855f7", "#f8fafc"),  # Low -> Purple
            2: ("#3b82f6", "#f8fafc"),  # High -> Blue
        }
        for code, btn in self.nr_level_btns.items():
            if code == self.hw_nr_level:
                bg, fg = nr_styles[code]
                btn.setStyleSheet(
                    f"background-color: {bg}; color: {fg}; font-weight: bold; "
                    f"border: 2px solid #facc15; border-radius: 6px; padding: 6px 10px;"
                )
            else:
                btn.setStyleSheet("")
        for flag, btn in self.dm_state_btns.items():
            if flag == self.hw_dm_on:
                bg = "#22c55e" if flag else "#e4e4e7"  # On -> Green, Off -> neutral white
                btn.setStyleSheet(
                    f"background-color: {bg}; color: #090b0e; font-weight: bold; "
                    f"border: 2px solid #facc15; border-radius: 6px; padding: 6px 10px;"
                )
            else:
                btn.setStyleSheet("")
        cur_key = str(self.ctrl_combo.currentData() or "").lower()
        if cur_key == "noise reduction":
            self.dsp_status_lbl.setText(f"Hardware Noise Reduction: {noise_reduction_label(self.hw_nr_level)}")
        elif cur_key == "direct monitoring":
            self.dsp_status_lbl.setText(f"Hardware Direct Monitoring: {'On' if self.hw_dm_on else 'Off'}")

    def _set_hw_noise_reduction(self, level: int):
        lvl = max(0, min(2, int(level)))
        ok = write_hw_noise_reduction(lvl)
        self.hw_nr_level = lvl
        self._refresh_dsp_buttons()
        if ok:
            self.dsp_status_lbl.setText(f"Hardware Noise Reduction -> {noise_reduction_label(lvl)}")
            self.dsp_status_lbl.setStyleSheet("font-weight: bold; color: #4ade80; font-size: 11px;")
        else:
            self.dsp_status_lbl.setText("Hardware Noise Reduction · Deck offline")
            self.dsp_status_lbl.setStyleSheet("font-weight: bold; color: #f87171; font-size: 11px;")
        self.hw_noise_reduction_set.emit(lvl)

    def _set_hw_direct_monitor(self, enabled: bool):
        en = bool(enabled)
        ok = write_hw_direct_monitor(en)
        self.hw_dm_on = en
        self._refresh_dsp_buttons()
        if ok:
            self.dsp_status_lbl.setText(f"Hardware Direct Monitoring -> {'On' if en else 'Off'}")
            self.dsp_status_lbl.setStyleSheet("font-weight: bold; color: #4ade80; font-size: 11px;")
        else:
            self.dsp_status_lbl.setText("Hardware Direct Monitoring · Deck offline")
            self.dsp_status_lbl.setStyleSheet("font-weight: bold; color: #f87171; font-size: 11px;")
        self.hw_direct_monitor_set.emit(en)

    def _update_dual_mode_ui(self):
        split = self.mode_split_radio.isChecked()
        self.state1_lbl.setText("Action on 1st Press (State 1):" if split else "Action:")
        self.state2_lbl.setVisible(split)
        self.state2_row.setVisible(split)

    def _refresh_sig_labels(self):
        self.submix_sig_lbl.setText(self.submix_sig or "Not captured")
        self.dual_sig_lbls[0].setText(self.dual_sigs[0] or "Not captured")
        self.dual_sig_lbls[1].setText(self.dual_sigs[1] or "Not captured (optional 2nd state)")

    def _start_capture(self):
        meta = self._meta_by_key(self.ctrl_combo.currentData())
        if meta["kind"] == "dsp":
            self.capturing = False
            return
        self.capturing = True
        self._last_capture_ts = time.monotonic()
        if meta["kind"] == "submix":
            self.capture_banner.setText("LISTENING: Press Submix ONCE on your Maono G3 now...")
        elif not self.dual_sigs[0]:
            self.capture_banner.setText("LISTENING: Press the physical button ONCE now for Press 1...")
        else:
            self.capture_banner.setText("LISTENING: Press the button a SECOND time for State 2 (or click Save Control)...")

    def _reset_capture(self):
        self.capturing = False
        self.submix_sig = ""
        self.dual_sigs = ["", ""]
        self._refresh_sig_labels()
        self.capture_banner.setText("Capture cleared. Click Capture when ready.")

    def _on_hid_control(self, sig, _raw):
        if not self.capturing:
            return
        now = time.monotonic()
        if (now - self._last_capture_ts) < CAPTURE_DEBOUNCE_SEC:
            return
        self._last_capture_ts = now

        meta = self._meta_by_key(self.ctrl_combo.currentData())
        if meta["kind"] == "submix":
            self.submix_sig = sig
            self.capturing = False
            self._refresh_sig_labels()
            self.capture_banner.setText(f"Captured Submix ({sig})! Verify Deck LED and click Save Control.")
            return

        if not self.dual_sigs[0]:
            self.dual_sigs[0] = sig
            self._refresh_sig_labels()
            self.capture_banner.setText(
                f"Press 1 captured ({sig}). Press a 2nd time for State 2, or click Save Control now."
            )
        elif sig != self.dual_sigs[0]:
            self.dual_sigs[1] = sig
            self.capturing = False
            self._refresh_sig_labels()
            self.capture_banner.setText(f"Both states captured ({self.dual_sigs[0]} / {sig})! Click Save Control.")
        else:
            self.capture_banner.setText(
                f"Same signature received ({sig}) — sends 1 state per press. Click Save Control."
            )

    def _save_current_control(self):
        meta = self._meta_by_key(self.ctrl_combo.currentData())
        if meta["kind"] == "dsp":
            return
        buttons = self.config_data.setdefault("buttons", {})

        old_psig, _ = self._find_binding_entry(meta)
        if old_psig:
            buttons.pop(old_psig, None)

        if meta["kind"] == "submix":
            self.config_data["submix_outputs"] = {
                k: str(combo.currentData() or "") for k, combo in self.submix_sink_combos.items()
            }
            self.config_data["submix_labels"] = normalize_submix_labels({
                k: edit.text().strip() for k, edit in self.submix_label_edits.items()
            })
            for i, rb in enumerate(self.submix_pos_radios):
                if rb.isChecked():
                    self.config_data["submix_idx"] = i
                    break
            if self.submix_sig:
                for other_sig, other_info in list(buttons.items()):
                    if self.submix_sig == other_sig or self.submix_sig in other_info.get("alt_sigs", []):
                        buttons.pop(other_sig, None)
                buttons[self.submix_sig] = {
                    "label": "Submix",
                    "action": "cycle_submix",
                    "target": "submix",
                    "state_sigs": [self.submix_sig],
                    "alt_sigs": [],
                }
            self._load_meta(meta)
            self.capture_banner.setText("Saved Submix titles, binding, deck LED alignment, and 3 output sinks.")
            self.config_saved.emit()
            return

        valid_sigs = [s for s in self.dual_sigs if s]
        if not valid_sigs:
            QMessageBox.warning(self, "Capture Required", "Press 'Capture Button' and capture at least one press first.")
            return

        primary = valid_sigs[0]
        for other_sig, other_info in list(buttons.items()):
            if primary == other_sig or primary in other_info.get("alt_sigs", []) or primary in other_info.get("state_sigs", []):
                buttons.pop(other_sig, None)

        act1, tgt1 = self.state1_row.get_value()
        entry = {
            "label": meta["key"],
            "action": act1,
            "target": tgt1,
            "state_sigs": list(self.dual_sigs),
            "alt_sigs": [s for s in valid_sigs[1:] if s != primary],
        }
        if self.mode_split_radio.isChecked():
            act2, tgt2 = self.state2_row.get_value()
            entry["state_actions"] = {
                "0": {"action": act1, "target": tgt1},
                "1": {"action": act2, "target": tgt2},
            }

        buttons[primary] = entry
        self._load_meta(meta)
        self.capture_banner.setText(f"Saved {meta['key']} ({len(set(valid_sigs))} state(s) mapped).")
        self.config_saved.emit()

    def _clear_current_control(self):
        meta = self._meta_by_key(self.ctrl_combo.currentData())
        if meta["kind"] == "dsp":
            return
        old_psig, _ = self._find_binding_entry(meta)
        if old_psig:
            self.config_data.get("buttons", {}).pop(old_psig, None)
        self.submix_sig = ""
        self.dual_sigs = ["", ""]
        self._load_meta(meta)
        self.capture_banner.setText(f"Unbound {meta['key']}.")
        self.config_saved.emit()


class MaonoDeckCanvas(QWidget):
    slider_selected = pyqtSignal(str)
    control_selected = pyqtSignal(str)
    pad_context_requested = pyqtSignal(str, QPointF)

    def __init__(self, theme, hw_rgb=None, submix_labels=None):
        super().__init__()
        self.theme = theme
        self.hw_rgb = normalize_hw_rgb_config(hw_rgb)
        self.submix_labels = normalize_submix_labels(submix_labels)
        self.levels = {"1": 50, "2": 50, "3": 50, "4": 50}
        self.known_levels = {"1": False, "2": False, "3": False, "4": False}
        self.mutes = {"1": False, "2": False, "3": False, "4": False}
        self.labels = {"1": "zen", "2": "discord", "3": "unassigned", "4": "MASTER"}
        self.pad_sublabels = {}
        self.gain_pct, self.master_pct, self.submix_idx = 50, 50, 1
        self.output_knob_known = False
        self.noise_reduction_level = 0
        self.noise_reduction_known = False
        self.direct_monitor_on = False
        self.direct_monitor_known = False
        self.selected_slider = "1"
        self.selected_control = ""  # Empty when a slider is selected; e.g. "PAD 1", "Submix", "Mute 1" when a control is selected
        self.slider_rects, self.mute_rects, self.pad_rects = {}, {}, {}
        self._update_canvas_min_size()
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_theme(self, theme):
        self.theme = theme
        self.update()

    def set_hw_rgb(self, hw_rgb_cfg):
        self.hw_rgb = normalize_hw_rgb_config(hw_rgb_cfg)
        self.update()

    def pad_display_hex(self, pad_num: int) -> str:
        key = f"pad_{pad_num}_color"
        return pad_color_hex(int(self.hw_rgb.get(key, pad_num - 1)))

    def pad_led_mode(self, pad_num: int) -> int:
        key = f"pad_{pad_num}_mode"
        return int(self.hw_rgb.get(key, 1))

    def mute_live_display_hex(self) -> str:
        return mute_group_color_hex(int(self.hw_rgb.get("mute_group_color", 4)))

    def active_submix_display_hex(self) -> str:
        return submix_color_hex(self.submix_idx, self.hw_rgb)

    def outer_ring_display_style(self):
        return ring_display_style(
            int(self.hw_rgb.get("ring_mode", 1)),
            int(self.hw_rgb.get("ring_effect", 0)),
        )

    def set_slider_level(self, s_num, val):
        self.levels[s_num] = max(0, min(100, int(val)))
        self.known_levels[s_num] = True
        self.update()

    def _update_canvas_min_size(self):
        label_list = [self.submix_labels["0"], self.submix_labels["1"], self.submix_labels["2"]]
        _slots, _pt, strip_w = compute_submix_layout(label_list, avail_width=600.0)
        # Keep default 580px for standard short labels; grow smoothly up to 740px for longer titles
        needed_w = int(max(580, min(740, strip_w + 380)))
        self.setMinimumSize(needed_w, 440)

    def set_submix_labels(self, labels_cfg):
        self.submix_labels = normalize_submix_labels(labels_cfg)
        self._update_canvas_min_size()
        self.update()

    def set_submix_index(self, idx):
        self.submix_idx = int(idx) % 3
        self.update()

    def set_output_knob(self, val):
        self.master_pct = max(0, min(100, int(val)))
        self.output_knob_known = True
        self.update()

    def set_noise_reduction_level(self, level: int):
        self.noise_reduction_level = max(0, min(2, int(level)))
        self.noise_reduction_known = True
        self.update()

    def set_direct_monitor(self, enabled: bool):
        self.direct_monitor_on = bool(enabled)
        self.direct_monitor_known = True
        self.update()

    def dsp_tile_style(self, label: str):
        """Return (status_badge, rim_hex, active_flag) for Noise Reduction or Direct Monitoring tile."""
        if label == "Noise Reduction":
            lvl = self.noise_reduction_level
            if lvl == 1:
                return "DSP: Low", "#a855f7", True   # Purple
            if lvl == 2:
                return "DSP: High", "#3b82f6", True  # Blue
            return "DSP: Off", "#e4e4e7", False      # Off
        if label == "Direct Monitoring":
            if self.direct_monitor_on:
                return "HW: On", "#22c55e", True     # Green
            return "HW: Off", "#e4e4e7", False       # Off
        return "", "#e4e4e7", False

    def set_telemetry(self, mutes, gain_pct, master_pct):
        self.mutes = dict(mutes)
        self.gain_pct = gain_pct
        if not self.output_knob_known:
            self.master_pct = master_pct
        self.update()

    def select_slider(self, s_num):
        self.selected_slider = s_num
        self.selected_control = ""
        self.update()

    def select_control(self, ctrl_key: str):
        self.selected_control = ctrl_key
        self.update()

    def set_slider_labels(self, sliders_cfg):
        for s in ["1", "2", "3", "4"]:
            v = sliders_cfg.get(s, [])
            if isinstance(v, str):
                self.labels[s] = v.upper()
            elif not v:
                self.labels[s] = "empty"
            elif len(v) > 3:
                self.labels[s] = "GAMES"
            else:
                self.labels[s] = ",".join(v)[:10]
        self.update()

    def set_button_annotations(self, buttons_cfg):
        self.pad_sublabels.clear()
        for info in buttons_cfg.values():
            lbl, act = info.get("label", ""), info.get("action", "")
            for key in ["Submix", "PAD 1", "PAD 2", "PAD 3", "PAD 4"]:
                if key.lower() in lbl.lower():
                    if "state_actions" in info:
                        self.pad_sublabels[key] = "2-state split"
                    else:
                        self.pad_sublabels[key] = act.replace("toggle_", "").replace("_", " ")[:12]
        self.update()

    def mousePressEvent(self, event):
        pos = event.position()
        is_right = event.button() == Qt.MouseButton.RightButton
        # Clicking any Mute badge opens Mute 1-4 inline configuration without toggling software mute out of sync with hardware
        for s_num, mrect in self.mute_rects.items():
            if mrect.contains(pos):
                ctrl_key = f"Mute {s_num}"
                self.selected_control = ctrl_key
                self.update()
                self.control_selected.emit(ctrl_key)
                return
        # Clicking Submix, Noise Reduction, Direct Monitoring, or PAD 1-4 opens that control inline on the right
        for pname, prect in self.pad_rects.items():
            if prect.contains(pos):
                self.selected_control = pname
                self.update()
                if is_right:
                    self.pad_context_requested.emit(pname, event.globalPosition())
                else:
                    self.control_selected.emit(pname)
                return
        for s_num, srect in self.slider_rects.items():
            if srect.contains(pos):
                self.selected_slider = s_num
                self.selected_control = ""
                self.update()
                self.slider_selected.emit(s_num)
                return
        super().mousePressEvent(event)

    def _draw_maono_logo(self, p, x, y, col):
        p.save()
        p.setPen(QPen(col, 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        path = QPainterPath()
        path.moveTo(x, y + 20)
        path.lineTo(x + 8, y + 2)
        path.lineTo(x + 8, y + 20)
        path.lineTo(x + 15, y + 9)
        path.lineTo(x + 15, y + 20)
        path.lineTo(x + 21, y + 14)
        path.lineTo(x + 21, y + 20)
        p.drawPath(path)
        p.setFont(QFont("Sans", 13, QFont.Weight.Bold))
        p.drawText(QRectF(x + 27, y + 1, 95, 24), Qt.AlignmentFlag.AlignVCenter, "maono")
        p.restore()

    def _draw_knob(self, p, cx, cy, r, pct, label, accent, border_col, txt_main):
        p.setBrush(QBrush(QColor("#0a0c0e")))
        p.setPen(QPen(border_col, 1.8))
        p.drawEllipse(QPointF(cx, cy), r + 3, r + 3)
        grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
        grad.setColorAt(0.0, QColor("#2c3038"))
        grad.setColorAt(1.0, QColor("#121418"))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(accent, 1.6))
        p.drawEllipse(QPointF(cx, cy), r, r)
        rad = math.radians((-135.0 + (pct / 100.0) * 270.0) - 90.0)
        p.setPen(QPen(accent, 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(
            QPointF(cx + math.cos(rad) * 5, cy + math.sin(rad) * 5),
            QPointF(cx + math.cos(rad) * (r - 3), cy + math.sin(rad) * (r - 3)),
        )
        p.setPen(QPen(txt_main))
        p.setFont(QFont("Sans", 7, QFont.Weight.Bold))
        p.drawText(QRectF(cx - 32, cy + r + 4, 64, 14), Qt.AlignmentFlag.AlignCenter, f"{label} {pct}%")

    def paintEvent(self, _event):
        p = QPainter(self)
        try:
            self._paint_welcome(p)
        finally:
            p.end()

    def _paint_welcome(self, p):
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self.theme
        accent, deck_bg, panel_bg = QColor(t["accent"]), QColor(t["deck_body"]), QColor(t["bg_input"])
        cap_col, txt_main, txt_dim, border_col = (
            QColor(t["cap_color"]),
            QColor(t["text_main"]),
            QColor(t["text_dim"]),
            QColor(t["border"]),
        )
        w, h = float(self.width()), float(self.height())
        deck = QRectF(10.0, 10.0, w - 20.0, h - 20.0)
        ring_kind, ring_hex = self.outer_ring_display_style()
        if ring_kind == "rainbow":
            rgrad = QLinearGradient(deck.left(), deck.top(), deck.right(), deck.bottom())
            rgrad.setColorAt(0.00, QColor("#ef4444"))
            rgrad.setColorAt(0.18, QColor("#f97316"))
            rgrad.setColorAt(0.35, QColor("#facc15"))
            rgrad.setColorAt(0.52, QColor("#22c55e"))
            rgrad.setColorAt(0.70, QColor("#3b82f6"))
            rgrad.setColorAt(0.86, QColor("#a855f7"))
            rgrad.setColorAt(1.00, QColor("#ec4899"))
            p.setPen(QPen(QBrush(rgrad), 3.2))
        elif ring_kind == "off":
            p.setPen(QPen(QColor(ring_hex), 2.0))
        else:
            p.setPen(QPen(QColor(ring_hex), 3.2))
        p.drawRoundedRect(deck.adjusted(1, 2, -1, 1), 18.0, 18.0)
        p.setBrush(QBrush(deck_bg))
        p.setPen(QPen(border_col, 1.8))
        p.drawRoundedRect(deck, 18.0, 18.0)
        self._draw_maono_logo(p, deck.left() + 20.0, deck.top() + 18.0, accent)

        knob_x = max(deck.left() + deck.width() * 0.65, deck.right() - 180.0)
        submix_col = QColor(self.active_submix_display_hex())
        sub_labels_list = [self.submix_labels["0"], self.submix_labels["1"], self.submix_labels["2"]]
        sub_left_bound = deck.left() + 128.0
        sub_right_bound = knob_x - 10.0
        avail_sub_w = max(130.0, sub_right_bound - sub_left_bound)

        base_font = QFont("Sans", 7, QFont.Weight.Bold)
        fm = QFontMetricsF(base_font)
        measured = [fm.horizontalAdvance(lbl) for lbl in sub_labels_list]
        slot_widths, sub_font_pt, strip_w = compute_submix_layout(sub_labels_list, avail_sub_w, measured_widths=measured)
        sub_font = QFont("Sans", sub_font_pt, QFont.Weight.Bold)
        sub_fm = QFontMetricsF(sub_font)

        sub_x = sub_left_bound + max(0.0, (avail_sub_w - strip_w) / 2.0)
        sub_y = deck.top() + 16.0
        cur_x = sub_x + 4.0
        for i, ic in enumerate(sub_labels_list):
            slot_w = slot_widths[i]
            active_sub = (i == self.submix_idx)
            mode_col = QColor(submix_color_hex(i, self.hw_rgb))
            display_txt = sub_fm.elidedText(ic, Qt.TextElideMode.ElideRight, max(16.0, slot_w - 4.0))
            p.setPen(QPen(mode_col if active_sub else txt_dim))
            p.setFont(sub_font)
            p.drawText(QRectF(cur_x, sub_y, slot_w, 14), Qt.AlignmentFlag.AlignCenter, display_txt)
            p.setBrush(QBrush(mode_col if active_sub else QColor("#2a2e35")))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(cur_x + slot_w / 2.0, sub_y + 21.0), 3.8, 3.8)
            cur_x += slot_w

        # Make the entire Submix LED + button region clickable to open Submix inline config
        sub_btn = QRectF(cur_x + 6.0, sub_y + 2.0, 36.0, 26.0)
        sub_hit_rect = QRectF(sub_x, sub_y - 2.0, (sub_btn.right() - sub_x) + 4.0, 34.0)
        self.pad_rects["Submix"] = sub_hit_rect
        if self.selected_control == "Submix":
            hl = QColor(submix_col)
            hl.setAlpha(28)
            p.setBrush(QBrush(hl))
            p.setPen(QPen(submix_col, 1.6))
            p.drawRoundedRect(sub_hit_rect, 7.0, 7.0)

        p.setBrush(QBrush(panel_bg))
        p.setPen(QPen(submix_col if ("Submix" in self.pad_sublabels or self.selected_control == "Submix") else border_col, 1.4))
        p.drawRoundedRect(sub_btn, 6.0, 6.0)
        p.setBrush(QBrush(submix_col))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(sub_btn.center().x() - 7, sub_btn.bottom() - 7, 14, 3), 1.5, 1.5)
        self._draw_knob(p, knob_x + 28.0, deck.top() + 34.0, 20.0, self.gain_pct, "GAIN", accent, border_col, txt_main)
        self._draw_knob(p, knob_x + 114.0, deck.top() + 34.0, 20.0, self.master_pct, "OUT", accent, border_col, txt_main)

        body_top, body_h = deck.top() + 82.0, deck.height() - 98.0
        fader_zone_w, pad_zone_x = deck.width() * 0.61, deck.left() + deck.width() * 0.61 + 18.0
        pad_zone_w = deck.width() - fader_zone_w - 34.0
        p.setPen(QPen(border_col, 1.0))
        p.drawLine(QPointF(pad_zone_x - 9.0, body_top + 6.0), QPointF(pad_zone_x - 9.0, deck.bottom() - 18.0))

        self.slider_rects.clear()
        self.mute_rects.clear()
        col_gap = 8.0
        col_w = (fader_zone_w - 24.0 - col_gap * 3.0) / 4.0
        for idx, s_num in enumerate(["1", "2", "3", "4"]):
            cx = deck.left() + 16.0 + idx * (col_w + col_gap)
            srect = QRectF(cx, body_top, col_w, body_h - 42.0)
            self.slider_rects[s_num] = srect
            is_sel = (not self.selected_control) and (s_num == self.selected_slider)
            if is_sel:
                hl = QColor(accent)
                hl.setAlpha(22)
                p.setBrush(QBrush(hl))
                p.setPen(QPen(accent, 1.6))
                p.drawRoundedRect(srect, 8.0, 8.0)
            lvl = self.levels[s_num]
            pct_str = f"{lvl}%" if self.known_levels[s_num] else "--%"
            p.setPen(QPen(accent if is_sel else txt_main))
            p.setFont(QFont("Sans", 8, QFont.Weight.Bold))
            p.drawText(QRectF(cx, srect.top() + 3, col_w, 15), Qt.AlignmentFlag.AlignCenter, pct_str)

            track_top, track_h, slot_x = srect.top() + 24.0, srect.height() - 58.0, srect.center().x() - 7.0
            p.setBrush(QBrush(QColor("#08090b")))
            p.setPen(QPen(border_col, 1.0))
            p.drawRoundedRect(QRectF(slot_x, track_top, 5.0, track_h), 2.5, 2.5)

            lit_leds = (lvl // 10) if self.known_levels[s_num] else 0
            for step in range(1, 11):
                ty = track_top + track_h - (step / 10.0) * track_h
                p.setPen(QPen(txt_dim, 1.0))
                p.drawLine(QPointF(slot_x - 6.0, ty), QPointF(slot_x - 2.0, ty))
                p.setBrush(QBrush(submix_col if step <= lit_leds else QColor("#262a32")))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(slot_x + 11.0, ty), 2.3, 2.3)

            cap_center_y = track_top + track_h - (lvl / 100.0) * track_h
            cap_r = QRectF(slot_x - 10.0, cap_center_y - 9.0, 26.0, 18.0)
            cgrad = QLinearGradient(cap_r.topLeft(), cap_r.bottomLeft())
            cgrad.setColorAt(0.0, cap_col)
            cgrad.setColorAt(0.5, cap_col.darker(118))
            cgrad.setColorAt(1.0, cap_col)
            p.setBrush(QBrush(cgrad))
            p.setPen(QPen(accent if is_sel else QColor("#525866"), 1.4))
            p.drawRoundedRect(cap_r, 3.0, 3.0)
            p.setPen(QPen(QColor("#181a20"), 1.5))
            p.drawLine(QPointF(cap_r.left() + 5, cap_r.center().y()), QPointF(cap_r.right() - 5, cap_r.center().y()))

            p.setPen(QPen(accent if is_sel else txt_dim))
            p.setFont(QFont("Sans", 7, QFont.Weight.Bold))
            p.drawText(QRectF(cx, srect.bottom() - 28, col_w, 13), Qt.AlignmentFlag.AlignCenter, f"CH {s_num}")
            p.setPen(QPen(txt_main if is_sel else txt_dim))
            p.drawText(QRectF(cx, srect.bottom() - 15, col_w, 13), Qt.AlignmentFlag.AlignCenter, self.labels[s_num])

            mrect = QRectF(cx + 4.0, srect.bottom() + 8.0, col_w - 8.0, 26.0)
            self.mute_rects[s_num] = mrect
            is_muted = self.mutes.get(s_num, False)
            is_mute_sel = self.selected_control == f"Mute {s_num}"
            led_col = QColor("#ef4444") if is_muted else QColor(self.mute_live_display_hex())
            p.setBrush(QBrush(led_col))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(mrect.adjusted(1, 3, -1, 2), 6.0, 6.0)
            p.setBrush(QBrush(QColor("#1c1f26")))
            p.setPen(QPen(accent if is_mute_sel else led_col, 2.0 if is_mute_sel else 1.3))
            p.drawRoundedRect(mrect.adjusted(0, 0, 0, -2), 6.0, 6.0)
            p.setPen(QPen(led_col))
            p.setFont(QFont("Sans", 7, QFont.Weight.Bold))
            p.drawText(mrect.adjusted(0, 0, 0, -2), Qt.AlignmentFlag.AlignCenter, "MUTED" if is_muted else "LIVE")

        grid_gap = 10.0
        cell_w = (pad_zone_w - grid_gap) / 2.0
        top_row_h = 42.0
        pad_row_h = (body_h - top_row_h - grid_gap * 2.0) / 2.0
        for c_idx, label in enumerate(("Noise Reduction", "Direct Monitoring")):
            dsp_badge, rim_hex, is_active = self.dsp_tile_style(label)
            rim = QColor(rim_hex)
            px = pad_zone_x + c_idx * (cell_w + grid_gap)
            prect = QRectF(px, body_top, cell_w, top_row_h)
            self.pad_rects[label] = prect
            is_ctrl_sel = self.selected_control == label
            if is_active:
                tile_fill = QColor(rim)
                tile_fill.setAlpha(60 if is_ctrl_sel else 38)
                p.setBrush(QBrush(tile_fill))
            else:
                p.setBrush(QBrush(panel_bg))
            p.setPen(QPen(accent if is_ctrl_sel else rim, 2.4 if is_ctrl_sel else 1.6))
            p.drawRoundedRect(prect, 8.0, 8.0)
            p.setPen(QPen(txt_main))
            p.setFont(QFont("Sans", 7, QFont.Weight.Bold))
            p.drawText(prect, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, f"{label}\n{dsp_badge}")

        for idx, plabel in enumerate(("PAD 1", "PAD 2", "PAD 3", "PAD 4")):
            pad_mode = self.pad_led_mode(idx + 1)
            glow = QColor("#3f3f46") if pad_mode == 0 else QColor(self.pad_display_hex(idx + 1))
            r_idx, c_idx = divmod(idx, 2)
            px = pad_zone_x + c_idx * (cell_w + grid_gap)
            py = body_top + top_row_h + grid_gap + r_idx * (pad_row_h + grid_gap)
            prect = QRectF(px, py, cell_w, pad_row_h)
            self.pad_rects[plabel] = prect
            is_ctrl_sel = self.selected_control == plabel
            fill = QColor(glow)
            fill.setAlpha(30 if pad_mode == 0 else (75 if is_ctrl_sel else 45))
            p.setBrush(QBrush(fill))
            pen_style = Qt.PenStyle.DashLine if pad_mode == 2 else Qt.PenStyle.SolidLine
            p.setPen(QPen(accent if is_ctrl_sel else glow, 2.5 if is_ctrl_sel else 1.6, pen_style))
            p.drawRoundedRect(prect, 10.0, 10.0)
            p.setPen(QPen(txt_dim if pad_mode == 0 else txt_main))
            p.setFont(QFont("Sans", 8, QFont.Weight.Bold))
            sub = self.pad_sublabels.get(plabel, "Click to bind")
            mode_tag = " · Off" if pad_mode == 0 else (" · Flash" if pad_mode == 2 else "")
            p.drawText(prect, Qt.AlignmentFlag.AlignCenter, f"{plabel}{mode_tag}\n{sub}")


class SmartComboBox(QComboBox):
    about_to_show = pyqtSignal()

    def showPopup(self):
        self.about_to_show.emit()
        super().showPopup()


class SliderInspectorWidget(QGroupBox):
    changed = pyqtSignal()
    slider_clicked = pyqtSignal(str)
    swap_requested = pyqtSignal(str, str)

    def __init__(self):
        super().__init__("SELECTED SLIDER CONFIG: SLIDER 1")
        self.slider_num, self._loading = "1", False
        layout = QVBoxLayout(self)

        sel_row = QHBoxLayout()
        self.sel_btns = {}
        for s in ["1", "2", "3", "4"]:
            b = QPushButton(f"Slider {s}")
            b.clicked.connect(lambda _chk, sn=s: self.slider_clicked.emit(sn))
            self.sel_btns[s] = b
            sel_row.addWidget(b)
        layout.addLayout(sel_row)

        self.pos_lbl = QLabel("Live Position: waiting for slider movement...")
        self.pos_lbl.setStyleSheet("font-weight: bold;")
        layout.addWidget(self.pos_lbl)

        layout.addWidget(QLabel("Control Mode:"))
        self.mode_combo = QComboBox()
        for t, d in [
            ("Specific Apps", "apps"),
            ("Games Bundle (Steam, Heroic, Minecraft...)", "games"),
            ("Unassigned Apps (Catch-All)", "unassigned"),
            ("Master Output Volume", "master"),
            ("Default Mic Gain", "mic"),
        ]:
            self.mode_combo.addItem(t, d)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        layout.addWidget(self.mode_combo)

        layout.addWidget(QLabel("Assigned Applications:"))
        self.app_list = QListWidget()
        layout.addWidget(self.app_list)

        self.stream_combo = SmartComboBox()
        self.stream_combo.setEditable(True)
        self.stream_combo.lineEdit().setPlaceholderText("Pick live audio app / game or type name...")
        self.stream_combo.about_to_show.connect(self._populate_streams_now)
        layout.addWidget(self.stream_combo)

        btn_row = QHBoxLayout()
        self.add_btn, self.rem_btn = QPushButton("Add App"), QPushButton("Remove Selected")
        self.add_btn.setObjectName("accentBtn")
        self.add_btn.clicked.connect(self._add_app)
        self.rem_btn.clicked.connect(self._remove_app)
        btn_row.addWidget(self.add_btn)
        btn_row.addWidget(self.rem_btn)
        layout.addLayout(btn_row)

        swap_row = QHBoxLayout()
        self.swap_left, self.swap_right = QPushButton("<- Swap Left"), QPushButton("Swap Right ->")
        self.swap_left.clicked.connect(lambda: self.swap_requested.emit(self.slider_num, str(int(self.slider_num) - 1)))
        self.swap_right.clicked.connect(lambda: self.swap_requested.emit(self.slider_num, str(int(self.slider_num) + 1)))
        swap_row.addWidget(self.swap_left)
        swap_row.addWidget(self.swap_right)
        layout.addLayout(swap_row)
        self._populate_streams_now()

    def _populate_streams_now(self):
        cur_txt = self.stream_combo.currentText()
        self.stream_combo.clear()
        for b, n in get_active_streams():
            self.stream_combo.addItem(n, b)
        self.stream_combo.setEditText(cur_txt)

    def set_active_slider(self, s_num):
        self.slider_num = s_num
        self.setTitle(f"SELECTED SLIDER CONFIG: SLIDER {s_num}")
        ni = int(s_num)
        self.swap_left.setEnabled(ni > 1)
        self.swap_right.setEnabled(ni < 4)
        for k, btn in self.sel_btns.items():
            btn.setObjectName("accentBtn" if k == s_num else "")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def update_live_pos(self, val):
        self.pos_lbl.setText(f"Live Physical Position: {val}%  ({val // 10}/10 LEDs)")

    def load_value(self, val):
        self._loading = True
        self.app_list.clear()
        if val == "master":
            self.mode_combo.setCurrentIndex(self.mode_combo.findData("master"))
            self.app_list.addItem("[System Master Output]")
        elif val == "mic":
            self.mode_combo.setCurrentIndex(self.mode_combo.findData("mic"))
            self.app_list.addItem("[Default Mic Input]")
        elif val == ["unassigned"]:
            self.mode_combo.setCurrentIndex(self.mode_combo.findData("unassigned"))
            self.app_list.addItem("[All Unassigned Apps]")
        elif isinstance(val, list) and (
            set(val) == set(GAMES_BUNDLE)
            or set(val) == set(GAMES_BUNDLE + ["java", "prism"])
        ):
            self.mode_combo.setCurrentIndex(self.mode_combo.findData("games"))
            for i in val:
                self.app_list.addItem(i)
        else:
            self.mode_combo.setCurrentIndex(self.mode_combo.findData("apps"))
            if isinstance(val, list):
                for i in val:
                    self.app_list.addItem(i)
        self.stream_combo.setEnabled(True)
        self.add_btn.setEnabled(True)
        self.rem_btn.setEnabled(self.mode_combo.currentData() == "apps")
        self._loading = False

    def _on_mode_changed(self):
        if self._loading:
            return
        m = self.mode_combo.currentData()
        self.app_list.clear()
        if m == "master":
            self.app_list.addItem("[System Master Output]")
        elif m == "mic":
            self.app_list.addItem("[Default Mic Input]")
        elif m == "unassigned":
            self.app_list.addItem("[All Unassigned Apps]")
        elif m == "games":
            for g in GAMES_BUNDLE:
                self.app_list.addItem(g)
        self.stream_combo.setEnabled(True)
        self.add_btn.setEnabled(True)
        self.rem_btn.setEnabled(m == "apps")
        self.changed.emit()

    def _add_app(self):
        idx, txt = self.stream_combo.currentIndex(), self.stream_combo.currentText().strip()
        val = (self.stream_combo.itemData(idx) or txt) if (idx >= 0 and self.stream_combo.itemText(idx).strip() == txt) else txt
        if not val:
            return
        if self.mode_combo.currentData() != "apps":
            self._loading = True
            self.mode_combo.setCurrentIndex(self.mode_combo.findData("apps"))
            self.app_list.clear()
            self.rem_btn.setEnabled(True)
            self._loading = False
        if val.lower() not in [self.app_list.item(i).text().lower() for i in range(self.app_list.count())]:
            self.app_list.addItem(val)
            self.stream_combo.setEditText("")
            self.changed.emit()

    def _remove_app(self):
        r = self.app_list.currentRow()
        if r >= 0 and self.mode_combo.currentData() == "apps":
            self.app_list.takeItem(r)
            self.changed.emit()

    def export_value(self):
        m = self.mode_combo.currentData()
        if m in ("master", "mic"):
            return m
        if m == "unassigned":
            return ["unassigned"]
        if m == "games":
            return list(GAMES_BUNDLE)
        return [self.app_list.item(i).text() for i in range(self.app_list.count())]


class DeckRgbWidget(QWidget):
    """Physical Maono G3 hardware RGB lighting & face-button LED controller."""
    hw_rgb_changed = pyqtSignal(dict)

    PAD_ROWS = [
        ("pad_1_color", "pad_1_mode", "Custom Pad 1", "Color 0x2049 · Mode 0x204A"),
        ("pad_2_color", "pad_2_mode", "Custom Pad 2", "Color 0x204C · Mode 0x204D"),
        ("pad_3_color", "pad_3_mode", "Custom Pad 3", "Color 0x204F · Mode 0x2050"),
        ("pad_4_color", "pad_4_mode", "Custom Pad 4", "Color 0x2052 · Mode 0x2053"),
    ]

    BRIGHTNESS_DRAG_INTERVAL_SEC = 0.075

    def __init__(self, hw_rgb_cfg=None, submix_labels=None, parent=None):
        super().__init__(parent)
        self.hw_rgb = normalize_hw_rgb_config(hw_rgb_cfg)
        self.submix_labels = normalize_submix_labels(submix_labels)
        self._loading = False
        self._dragging_brightness = False
        self._last_brightness_write_ts = 0.0
        self.swatch_groups = {}  # key -> (palette_list, {color_idx: QPushButton})
        self.pad_mode_combos = {}  # mode_key -> QComboBox
        self.submix_row_labels = {}  # "0"/"1"/"2" -> QLabel

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        # Top status & action bar
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.status_lbl = QLabel("Deck Lighting Ready")
        self.status_lbl.setStyleSheet("font-weight: bold; color: #facc15;")
        self.status_lbl.setToolTip("Direct USB HID lighting control (Maono G3 0xC4 protocol)")

        read_btn = QPushButton("Read From Deck")
        read_btn.setToolTip("Sync current lighting settings from the connected Maono G3")
        read_btn.clicked.connect(self.read_from_deck)

        apply_btn = QPushButton("Apply All")
        apply_btn.setObjectName("accentBtn")
        apply_btn.setToolTip("Write all lighting settings below to the Maono G3")
        apply_btn.clicked.connect(self.apply_all_to_deck)

        reset_btn = QPushButton("Reset Defaults")
        reset_btn.setToolTip("Restore factory default lighting on the deck")
        reset_btn.clicked.connect(self.restore_defaults)

        top_row.addWidget(self.status_lbl, 1)
        top_row.addWidget(read_btn)
        top_row.addWidget(apply_btn)
        top_row.addWidget(reset_btn)
        outer.addLayout(top_row)

        self.auto_apply_cb = QCheckBox("Automatically restore saved lighting when the Maono G3 connects")
        self.auto_apply_cb.setChecked(bool(self.hw_rgb.get("auto_apply", True)))
        self.auto_apply_cb.toggled.connect(self._on_auto_apply_toggled)
        outer.addWidget(self.auto_apply_cb)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(0, 2, 6, 4)
        body_lay.setSpacing(12)

        # --- Section 1: Outer Ring & Global Brightness ---
        ring_box = QGroupBox("Chassis Light Ring & Global Brightness")
        rl = QGridLayout(ring_box)
        rl.setHorizontalSpacing(14)
        rl.setVerticalSpacing(10)

        mode_lbl = QLabel("Outer Ring Mode:")
        mode_lbl.setToolTip("Hardware registers 0x2022 / 0x2024")
        rl.addWidget(mode_lbl, 0, 0)
        self.ring_preset_combo = QComboBox()
        self.ring_preset_combo.setToolTip("Select the Maono G3 outer chassis RGB strip effect (0x2022 / 0x2024)")
        for preset_id, label, _m, _e in HW_RING_PRESETS:
            self.ring_preset_combo.addItem(label, preset_id)
        self.ring_preset_combo.currentIndexChanged.connect(self._on_ring_preset_changed)
        rl.addWidget(self.ring_preset_combo, 0, 1)

        bright_lbl = QLabel("Global LED Brightness:")
        bright_lbl.setToolTip("Hardware register 0x2023 (0–100%)")
        rl.addWidget(bright_lbl, 1, 0)

        br_row = QHBoxLayout()
        br_row.setSpacing(10)
        self.bright_slider = QSlider(Qt.Orientation.Horizontal)
        self.bright_slider.setRange(0, 100)
        self.bright_slider.setSingleStep(5)
        self.bright_slider.setPageStep(10)
        self.bright_slider.setToolTip("Adjust overall LED brightness on the Maono G3 (0x2023, 0–100%)")
        self.bright_slider.sliderPressed.connect(self._on_brightness_pressed)
        self.bright_slider.sliderMoved.connect(self._on_brightness_moved)
        self.bright_slider.sliderReleased.connect(self._on_brightness_released)
        self.bright_slider.valueChanged.connect(self._on_brightness_value_changed)

        self.bright_val_lbl = QLabel("100%")
        self.bright_val_lbl.setMinimumWidth(44)
        self.bright_val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.bright_val_lbl.setStyleSheet("font-weight: bold; color: #facc15;")
        br_row.addWidget(self.bright_slider, 1)
        br_row.addWidget(self.bright_val_lbl)
        rl.addLayout(br_row, 1, 1)
        rl.setColumnStretch(1, 1)
        body_lay.addWidget(ring_box)

        # --- Section 2: Custom Pads 1-4 (Color + LED Mode) ---
        pads_box = QGroupBox("Custom Pads")
        pl = QGridLayout(pads_box)
        pl.setHorizontalSpacing(12)
        pl.setVerticalSpacing(8)
        for row_idx, (color_key, mode_key, label, tip) in enumerate(self.PAD_ROWS):
            lbl = QLabel(label + ":")
            lbl.setToolTip(tip)
            pl.addWidget(lbl, row_idx, 0)
            pl.addLayout(self._build_color_swatch_row(color_key, HW_COLOR_PALETTE, tip), row_idx, 1)

            mode_combo = QComboBox()
            mode_combo.setMinimumWidth(96)
            mode_combo.setToolTip(f"{label} LED mode ({tip})")
            for m_val, m_label in HW_PAD_MODES:
                mode_combo.addItem(m_label, m_val)
            mode_combo.currentIndexChanged.connect(
                lambda _idx, mk=mode_key, cb=mode_combo: self._on_pad_mode_changed(mk, cb)
            )
            self.pad_mode_combos[mode_key] = mode_combo
            pl.addWidget(mode_combo, row_idx, 2)
        pl.setColumnStretch(1, 1)
        body_lay.addWidget(pads_box)

        # --- Section 3: Mute Buttons Group Color ---
        mutes_box = QGroupBox("Mute Buttons")
        ml = QGridLayout(mutes_box)
        ml.setHorizontalSpacing(14)
        ml.setVerticalSpacing(8)
        mute_lbl = QLabel("Unmuted Color:")
        mute_lbl.setToolTip("Hardware register 0x203C (applied across all four mute keys when live)")
        ml.addWidget(mute_lbl, 0, 0)
        ml.addLayout(
            self._build_color_swatch_row(
                "mute_group_color",
                HW_MUTE_GROUP_PALETTE,
                "Hardware register 0x203C",
            ),
            0,
            1,
        )
        ml.setColumnStretch(1, 1)
        body_lay.addWidget(mutes_box)

        # --- Section 4: Submix Indicator & Fader LEDs (Dashboard Visual Sync) ---
        submix_box = QGroupBox("Submix Indicator & Fader LEDs (Dashboard)")
        sl = QGridLayout(submix_box)
        sl.setHorizontalSpacing(14)
        sl.setVerticalSpacing(8)
        for row_idx, skey in enumerate(SUBMIX_COLOR_KEYS):
            s_title = self.submix_labels[str(row_idx)]
            lbl = QLabel(f"{s_title}:")
            lbl.setToolTip(f"Dashboard LED color for Submix position {row_idx + 1} ({s_title}) — does not modify hardware Submix state")
            self.submix_row_labels[str(row_idx)] = lbl
            sl.addWidget(lbl, row_idx, 0)
            sl.addLayout(
                self._build_color_swatch_row(
                    skey,
                    HW_COLOR_PALETTE,
                    f"Dashboard Submix position {row_idx + 1} LED color",
                ),
                row_idx,
                1,
            )
        sl.setColumnStretch(1, 1)
        body_lay.addWidget(submix_box)

        note = QLabel(
            "Changes apply directly to your Maono G3 and mirror on the Controller Dashboard. "
            "Mute on/off state and Submix position remain strictly hardware-controlled."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #a1a1aa; font-size: 11px; padding: 2px 2px;")
        body_lay.addWidget(note)
        body_lay.addStretch()

        scroll.setWidget(body)
        outer.addWidget(scroll)

        self.load_config(self.hw_rgb)

    def _build_color_swatch_row(self, key: str, palette, reg_tip: str = ""):
        row = QHBoxLayout()
        row.setSpacing(6)
        btns = {}
        for idx, name, hx in palette:
            btn = QPushButton(name)
            btn.setToolTip(f"{name} · {reg_tip} (value {idx})" if reg_tip else f"{name} (value {idx})")
            btn.setMinimumWidth(72)
            btn.clicked.connect(lambda _chk, k=key, v=idx: self._set_color_value(k, v))
            btns[idx] = btn
            row.addWidget(btn)
        row.addStretch()
        self.swatch_groups[key] = (palette, btns)
        return row

    def _style_swatch_row(self, key: str, selected_idx: int):
        palette, btns = self.swatch_groups.get(key, ([], {}))
        for idx, _name, hx in palette:
            btn = btns.get(idx)
            if not btn:
                continue
            txt_col = "#090b0e" if hx in ("#f97316", "#facc15", "#22c55e", "#f8fafc") else "#f8fafc"
            if idx == selected_idx:
                btn.setStyleSheet(
                    f"background-color: {hx}; color: {txt_col}; font-weight: bold; "
                    f"border: 3px solid #facc15; border-radius: 6px; padding: 5px 8px;"
                )
            else:
                btn.setStyleSheet(
                    f"background-color: {hx}; color: {txt_col}; font-weight: 600; "
                    f"border: 1px solid #27272a; border-radius: 6px; padding: 5px 8px;"
                )

    def set_submix_labels(self, labels_cfg):
        self.submix_labels = normalize_submix_labels(labels_cfg)
        for pos_str, lbl in self.submix_row_labels.items():
            title = self.submix_labels[pos_str]
            lbl.setText(f"{title}:")
            lbl.setToolTip(f"Dashboard LED color for Submix position {int(pos_str) + 1} ({title}) — does not modify hardware Submix state")

    def load_config(self, hw_rgb_cfg: dict):
        self._loading = True
        self.hw_rgb = normalize_hw_rgb_config(hw_rgb_cfg)
        self.auto_apply_cb.setChecked(bool(self.hw_rgb.get("auto_apply", True)))

        pid = preset_id_for_ring(int(self.hw_rgb["ring_mode"]), int(self.hw_rgb["ring_effect"]))
        p_idx = self.ring_preset_combo.findData(pid)
        self.ring_preset_combo.setCurrentIndex(max(0, p_idx))

        br = int(self.hw_rgb["brightness"])
        self.bright_slider.setValue(br)
        self.bright_val_lbl.setText(f"{br}%")

        for key in self.swatch_groups:
            self._style_swatch_row(key, int(self.hw_rgb.get(key, 0)))
        for mode_key, combo in self.pad_mode_combos.items():
            m_idx = combo.findData(int(self.hw_rgb.get(mode_key, 1)))
            combo.setCurrentIndex(max(0, m_idx))
        self._loading = False

    def _friendly_label(self, key: str, val: int) -> str:
        if key == "brightness":
            return f"Global Brightness {val}%"
        if key == "mute_group_color":
            for idx, name, _hx in HW_MUTE_GROUP_PALETTE:
                if idx == val:
                    return f"Mute Buttons -> {name}"
        if key.startswith("pad_") and key.endswith("_color"):
            num = key.split("_")[1]
            for idx, name, _hx in HW_COLOR_PALETTE:
                if idx == val:
                    return f"Pad {num} -> {name}"
        if key.startswith("pad_") and key.endswith("_mode"):
            num = key.split("_")[1]
            for m_val, m_label in HW_PAD_MODES:
                if m_val == val:
                    return f"Pad {num} Mode -> {m_label}"
        if key in SUBMIX_COLOR_KEYS:
            pos_str = str(SUBMIX_COLOR_KEYS.index(key))
            mode_name = self.submix_labels.get(pos_str, DEFAULT_SUBMIX_LABELS[pos_str])
            for idx, name, _hx in HW_COLOR_PALETTE:
                if idx == val:
                    return f"Submix {mode_name} -> {name}"
        return f"{key} = {val}"

    def _emit_and_write(self, key: str, val: int, save_config: bool = True):
        self.hw_rgb[key] = int(val)
        desc = self._friendly_label(key, int(val))
        if key in SUBMIX_COLOR_KEYS:
            self.status_lbl.setText(f"Deck Lighting · {desc} (Dashboard)")
            self.status_lbl.setStyleSheet("font-weight: bold; color: #4ade80;")
        else:
            ok = write_hw_rgb_setting(key, int(val))
            if ok:
                self.status_lbl.setText(f"Deck Lighting · {desc}")
                self.status_lbl.setStyleSheet("font-weight: bold; color: #4ade80;")
            else:
                self.status_lbl.setText(f"Deck Lighting · Saved {desc} (deck offline)")
                self.status_lbl.setStyleSheet("font-weight: bold; color: #facc15;")
        if save_config:
            self.hw_rgb_changed.emit(dict(self.hw_rgb))

    def _on_auto_apply_toggled(self, checked: bool):
        if self._loading:
            return
        self.hw_rgb["auto_apply"] = bool(checked)
        self.hw_rgb_changed.emit(dict(self.hw_rgb))

    def _on_ring_preset_changed(self):
        if self._loading:
            return
        preset_id = str(self.ring_preset_combo.currentData() or "rainbow_flow")
        ok, m_val, e_val = apply_ring_preset(preset_id)
        self.hw_rgb["ring_mode"] = m_val
        if e_val is not None:
            self.hw_rgb["ring_effect"] = e_val
        label = self.ring_preset_combo.currentText()
        if ok:
            self.status_lbl.setText(f"Deck Lighting · Outer Ring -> {label}")
            self.status_lbl.setStyleSheet("font-weight: bold; color: #4ade80;")
        else:
            self.status_lbl.setText(f"Deck Lighting · Saved {label} (deck offline)")
            self.status_lbl.setStyleSheet("font-weight: bold; color: #facc15;")
        self.hw_rgb_changed.emit(dict(self.hw_rgb))

    def _on_brightness_pressed(self):
        self._dragging_brightness = True

    def _on_brightness_moved(self, val: int):
        self.bright_val_lbl.setText(f"{val}%")
        if self._loading:
            return
        now = time.monotonic()
        if (now - self._last_brightness_write_ts) >= self.BRIGHTNESS_DRAG_INTERVAL_SEC:
            self._last_brightness_write_ts = now
            self._emit_and_write("brightness", int(val), save_config=False)

    def _on_brightness_released(self):
        self._dragging_brightness = False
        if self._loading:
            return
        val = int(self.bright_slider.value())
        self.bright_val_lbl.setText(f"{val}%")
        self._last_brightness_write_ts = time.monotonic()
        self._emit_and_write("brightness", val, save_config=True)

    def _on_brightness_value_changed(self, val: int):
        self.bright_val_lbl.setText(f"{val}%")
        if self._loading or self._dragging_brightness:
            return
        self._last_brightness_write_ts = time.monotonic()
        self._emit_and_write("brightness", int(val), save_config=True)

    def _set_color_value(self, key: str, color_idx: int):
        self._style_swatch_row(key, color_idx)
        self._emit_and_write(key, color_idx)

    def _on_pad_mode_changed(self, mode_key: str, combo: QComboBox):
        if self._loading:
            return
        val = int(combo.currentData())
        self._emit_and_write(mode_key, val)

    def read_from_deck(self):
        live = read_hw_rgb_state()
        if not live:
            self.status_lbl.setText("Deck Lighting · Unable to read from Maono G3 (check USB connection)")
            self.status_lbl.setStyleSheet("font-weight: bold; color: #f87171;")
            return
        merged = dict(self.hw_rgb)
        merged.update(live)
        self.load_config(merged)
        self.status_lbl.setText("Deck Lighting · Synced from Maono G3")
        self.status_lbl.setStyleSheet("font-weight: bold; color: #4ade80;")
        self.hw_rgb_changed.emit(dict(self.hw_rgb))

    def apply_all_to_deck(self):
        ok, _count = apply_hw_rgb_config(self.hw_rgb)
        if ok:
            self.status_lbl.setText("Deck Lighting · Applied to Maono G3")
            self.status_lbl.setStyleSheet("font-weight: bold; color: #4ade80;")
        else:
            self.status_lbl.setText("Deck Lighting · Deck offline (settings saved)")
            self.status_lbl.setStyleSheet("font-weight: bold; color: #f87171;")
        self.hw_rgb_changed.emit(dict(self.hw_rgb))

    def restore_defaults(self):
        defaults = dict(HW_RGB_DEFAULTS)
        defaults["auto_apply"] = bool(self.hw_rgb.get("auto_apply", True))
        self.load_config(defaults)
        self.apply_all_to_deck()


def should_show_welcome(config_data: dict, suite_version: str, force_welcome: bool = False) -> bool:
    """Return True when the Control Suite welcome animation should play."""
    if force_welcome:
        return True
    if not isinstance(config_data, dict):
        return True
    return str(config_data.get("last_welcome_version", "")).strip() != str(suite_version).strip()


class WelcomeOverlay(QWidget):
    """Smooth Gold & Obsidian animated welcome overlay for Maono G3 Control Suite."""
    finished = pyqtSignal()

    DURATION_MS = 2350
    FRAME_MS = 16

    def __init__(self, version: str, parent=None):
        super().__init__(parent)
        self.version = str(version)
        self._progress = 0.0
        self._start_ts = 0.0
        self._closed = False
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._timer = QTimer(self)
        self._timer.setInterval(self.FRAME_MS)
        self._timer.timeout.connect(self._on_tick)

    def start(self):
        self._closed = False
        self._progress = 0.0
        self._start_ts = time.monotonic()
        if self.parentWidget() is not None:
            self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()
        self.setFocus()
        self._timer.start()

    def dismiss(self):
        if self._closed:
            return
        self._closed = True
        self._timer.stop()
        self.hide()
        self.finished.emit()
        self.deleteLater()

    def _on_tick(self):
        elapsed_ms = (time.monotonic() - self._start_ts) * 1000.0
        self._progress = min(1.0, max(0.0, elapsed_ms / float(self.DURATION_MS)))
        self.update()
        if self._progress >= 1.0:
            self.dismiss()

    def mousePressEvent(self, _event):
        self.dismiss()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.dismiss()
            return
        super().keyPressEvent(event)

    @staticmethod
    def _ease_out_cubic(t: float) -> float:
        t = max(0.0, min(1.0, t))
        return 1.0 - (1.0 - t) ** 3

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = float(self.width()), float(self.height())
        cx, cy = w / 2.0, h / 2.0 - 14.0
        prog = self._progress

        # Overall alpha: smooth fade-in (0..0.14), hold (0.14..0.78), smooth fade-out (0.78..1.0)
        if prog < 0.14:
            master_alpha = self._ease_out_cubic(prog / 0.14)
        elif prog > 0.78:
            master_alpha = 1.0 - self._ease_out_cubic((prog - 0.78) / 0.22)
        else:
            master_alpha = 1.0

        # Frosted obsidian backdrop
        bg_col = QColor(10, 11, 14)
        bg_col.setAlpha(int(242 * master_alpha))
        p.fillRect(self.rect(), bg_col)

        # Subtle radial gold glow
        glow_r = min(w, h) * 0.42
        rad_grad = QRadialGradient(QPointF(cx, cy - 10.0), glow_r)
        g_inner = QColor(250, 204, 21, int(52 * master_alpha))
        g_mid = QColor(250, 204, 21, int(14 * master_alpha))
        g_outer = QColor(10, 11, 14, 0)
        rad_grad.setColorAt(0.0, g_inner)
        rad_grad.setColorAt(0.55, g_mid)
        rad_grad.setColorAt(1.0, g_outer)
        p.setBrush(QBrush(rad_grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(cx, cy - 10.0), glow_r, glow_r)

        # Center animated emblem ring (draws smoothly from 0.05..0.48)
        ring_t = self._ease_out_cubic((prog - 0.04) / 0.44)
        emblem_cy = cy - 48.0
        ring_r = 58.0 * (0.86 + 0.14 * ring_t)

        # Dark emblem disc
        disc = QColor(20, 21, 26, int(235 * master_alpha))
        p.setBrush(QBrush(disc))
        p.setPen(QPen(QColor(51, 48, 34, int(220 * master_alpha)), 2.0))
        p.drawEllipse(QPointF(cx, emblem_cy), ring_r, ring_r)

        # Sweeping RGB-to-Gold outer halo arc
        arc_grad = QLinearGradient(cx - ring_r, emblem_cy - ring_r, cx + ring_r, emblem_cy + ring_r)
        arc_grad.setColorAt(0.0, QColor(249, 115, 22, int(255 * master_alpha)))
        arc_grad.setColorAt(0.35, QColor(250, 204, 21, int(255 * master_alpha)))
        arc_grad.setColorAt(0.70, QColor(59, 130, 246, int(255 * master_alpha)))
        arc_grad.setColorAt(1.0, QColor(168, 85, 247, int(255 * master_alpha)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QBrush(arc_grad), 4.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        arc_rect = QRectF(cx - ring_r, emblem_cy - ring_r, ring_r * 2.0, ring_r * 2.0)
        p.drawArc(arc_rect, 90 * 16, int(-360 * 16 * ring_t))

        # Animated Maono waveform M strokes (0.12..0.52)
        wave_t = self._ease_out_cubic((prog - 0.12) / 0.40)
        pts = [
            QPointF(cx - 28.0, emblem_cy + 18.0),
            QPointF(cx - 12.0, emblem_cy - 20.0),
            QPointF(cx - 12.0, emblem_cy + 18.0),
            QPointF(cx + 4.0, emblem_cy - 6.0),
            QPointF(cx + 4.0, emblem_cy + 18.0),
            QPointF(cx + 20.0, emblem_cy + 4.0),
            QPointF(cx + 20.0, emblem_cy + 18.0),
        ]
        segs = len(pts) - 1
        drawn_segs = wave_t * segs
        wpath = QPainterPath()
        wpath.moveTo(pts[0])
        for i in range(segs):
            if drawn_segs >= i + 1:
                wpath.lineTo(pts[i + 1])
            elif drawn_segs > i:
                frac = drawn_segs - i
                nx = pts[i].x() + (pts[i + 1].x() - pts[i].x()) * frac
                ny = pts[i].y() + (pts[i + 1].y() - pts[i].y()) * frac
                wpath.lineTo(QPointF(nx, ny))
                break
        gold_pen = QColor(250, 204, 21, int(255 * master_alpha))
        p.setPen(QPen(gold_pen, 5.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPath(wpath)

        # Animated 4-fader studio bar row (0.28..0.68)
        fader_t = self._ease_out_cubic((prog - 0.28) / 0.38)
        targets = (0.78, 0.56, 0.88, 0.66)
        pip_colors = ("#f97316", "#facc15", "#22c55e", "#3b82f6")
        row_w = 152.0
        start_x = cx - row_w / 2.0
        track_top = emblem_cy + ring_r + 22.0
        track_h = 40.0
        for idx, (tgt, hex_c) in enumerate(zip(targets, pip_colors)):
            fx = start_x + idx * 44.0 + 10.0
            stagger = self._ease_out_cubic((prog - (0.26 + idx * 0.05)) / 0.30)
            lvl = tgt * stagger
            track_col = QColor(36, 39, 46, int(220 * master_alpha * fader_t))
            p.setBrush(QBrush(track_col))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(fx - 2.5, track_top, 5.0, track_h), 2.5, 2.5)

            fill_h = track_h * lvl
            fill_c = QColor(hex_c)
            fill_c.setAlpha(int(230 * master_alpha * fader_t))
            p.setBrush(QBrush(fill_c))
            p.drawRoundedRect(QRectF(fx - 2.5, track_top + track_h - fill_h, 5.0, fill_h), 2.5, 2.5)

            cap_y = track_top + track_h - fill_h
            cap_c = QColor(248, 250, 252, int(245 * master_alpha * fader_t))
            p.setBrush(QBrush(cap_c))
            p.setPen(QPen(QColor(250, 204, 21, int(220 * master_alpha * fader_t)), 1.2))
            p.drawRoundedRect(QRectF(fx - 9.0, cap_y - 4.0, 18.0, 8.0), 2.5, 2.5)

        # Title, subtitle & skip hint (0.20..0.55)
        text_t = self._ease_out_cubic((prog - 0.20) / 0.32)
        title_y = track_top + track_h + 18.0 - (1.0 - text_t) * 10.0
        title_col = QColor(250, 204, 21, int(255 * master_alpha * text_t))
        p.setPen(QPen(title_col))
        p.setFont(QFont("Sans", 18, QFont.Weight.Bold))
        p.drawText(QRectF(0, title_y, w, 30), Qt.AlignmentFlag.AlignCenter, "MAONO G3 CONTROL SUITE")

        sub_col = QColor(228, 228, 231, int(225 * master_alpha * text_t))
        p.setPen(QPen(sub_col))
        p.setFont(QFont("Sans", 10, QFont.Weight.Medium))
        p.drawText(
            QRectF(0, title_y + 30, w, 22),
            Qt.AlignmentFlag.AlignCenter,
            f"Version {self.version}  ·  Hardware Sync Ready",
        )

        hint_col = QColor(161, 161, 170, int(170 * master_alpha * text_t))
        p.setPen(QPen(hint_col))
        p.setFont(QFont("Sans", 8))
        p.drawText(QRectF(0, h - 34, w, 20), Qt.AlignmentFlag.AlignCenter, "Click anywhere or press Esc to continue")


class MaonoG3Window(QMainWindow):
    def __init__(self, force_welcome: bool = False):
        super().__init__()
        self._force_welcome = bool(force_welcome)
        self._welcome_overlay = None
        self.setWindowTitle(f"Maono G3 Hardware Control Suite · {SUITE_VERSION}")
        if os.path.isfile(ICON_PATH):
            self.setWindowIcon(QIcon(ICON_PATH))
        elif (SUITE_PATHS.icons_root / "maono-g3.svg").is_file():
            self.setWindowIcon(QIcon(str(SUITE_PATHS.icons_root / "maono-g3.svg")))
        self.resize(1120, 670)
        os.makedirs(CONFIG_DIR, exist_ok=True)
        os.makedirs(PROFILES_DIR, exist_ok=True)
        self.config_data = self._read_config()
        self.theme = dict(DEFAULT_THEME)
        self.hid_thread = HidMonitorThread()
        self._build_ui()
        self._apply_theme(self.theme, save=False)

        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                st_data = json.load(f)
                for sn, val in st_data.get("last_vols", {}).items():
                    self.deck_canvas.set_slider_level(sn, val)
                if "output_knob" in st_data:
                    self.deck_canvas.set_output_knob(st_data["output_knob"])
                if "noise_reduction" in st_data:
                    self._on_noise_reduction_changed(st_data["noise_reduction"])
                if "direct_monitor" in st_data:
                    self._on_direct_monitor_changed(st_data["direct_monitor"])
        except Exception:
            pass

        self.hid_thread.slider_moved.connect(self._on_slider_moved)
        self.hid_thread.output_knob_moved.connect(self._on_output_knob_moved)
        self.hid_thread.noise_reduction_changed.connect(self._on_noise_reduction_changed)
        self.hid_thread.direct_monitor_changed.connect(self._on_direct_monitor_changed)
        self.hid_thread.control_pressed.connect(self._on_control_pressed)
        self.hid_thread.raw_packet.connect(self._on_raw)
        self.hid_thread.hw_status.connect(self._on_hw)
        self.hid_thread.start()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh_status)
        self.timer.start(UI_POLL_INTERVAL_MS)
        self._refresh_status()

        if should_show_welcome(self.config_data, SUITE_VERSION, force_welcome=self._force_welcome):
            QTimer.singleShot(40, self.show_welcome_animation)

    def _read_config(self):
        d = {
            "sliders": {"1": ["zen"], "2": ["discord", "vesktop"], "3": ["unassigned"], "4": "master"},
            "muted": {"1": False, "2": False, "3": False, "4": False},
            "buttons": {},
            "submix_idx": 1,
            "submix_outputs": {"0": "", "1": "", "2": ""},
            "submix_labels": dict(DEFAULT_SUBMIX_LABELS),
            "hw_rgb": dict(HW_RGB_DEFAULTS),
            "active_profile": "",
            "last_welcome_version": "",
            "theme": dict(DEFAULT_THEME),
        }
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            for k, v in d.items():
                data.setdefault(k, v)
            return data
        except Exception:
            return d

    def _write_config(self):
        self.config_data["theme"] = dict(DEFAULT_THEME)
        self.config_data["submix_idx"] = self.deck_canvas.submix_idx
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.config_data, f, indent=2)

    def _build_ui(self):
        c = QWidget()
        self.setCentralWidget(c)
        root = QVBoxLayout(c)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        tb = QFrame()
        tb.setObjectName("topBar")
        tl = QHBoxLayout(tb)
        tl.setContentsMargins(12, 8, 12, 8)
        self.hw_lbl, self.daemon_lbl = QLabel("Deck: Checking..."), QLabel("Daemon: Checking...")
        self.ver_pid_lbl = QLabel(f"Installed: {SUITE_VERSION} | Suite PID: {os.getpid()}")
        self.ver_pid_lbl.setStyleSheet("color: #facc15; font-weight: bold;")
        rb = QPushButton("Restart Daemon")
        rb.clicked.connect(lambda: (subprocess.run(["systemctl", "--user", "restart", SERVICE_NAME]), self._refresh_status()))
        tl.addWidget(self.hw_lbl)
        tl.addSpacing(12)
        tl.addWidget(self.daemon_lbl)
        tl.addSpacing(12)
        tl.addWidget(self.ver_pid_lbl)
        tl.addWidget(rb)
        tl.addStretch()
        tl.addWidget(QLabel("Profile:"))
        self.prof_combo = QComboBox()
        self.prof_combo.setMinimumWidth(140)
        self.prof_combo.activated.connect(self._on_profile_picked)
        tl.addWidget(self.prof_combo)
        self.save_btn = QPushButton("Save")
        self.save_btn.clicked.connect(self._save_prof_current)
        save_as_btn = QPushButton("Save As...")
        save_as_btn.setObjectName("accentBtn")
        save_as_btn.clicked.connect(self._save_prof_as)
        tl.addWidget(self.save_btn)
        tl.addWidget(save_as_btn)
        root.addWidget(tb)

        tabs = QTabWidget()
        root.addWidget(tabs)
        dash_tab = QWidget()
        dash_lay = QHBoxLayout(dash_tab)

        left_col = QVBoxLayout()
        self.deck_canvas = MaonoDeckCanvas(self.theme, hw_rgb=self.config_data.get("hw_rgb"), submix_labels=self.config_data.get("submix_labels"))
        self.deck_canvas.set_submix_index(self.config_data.get("submix_idx", 1))
        self.deck_canvas.set_slider_labels(self.config_data["sliders"])
        self.deck_canvas.set_button_annotations(self.config_data["buttons"])
        self.deck_canvas.slider_selected.connect(self._on_deck_slider_selected)
        self.deck_canvas.control_selected.connect(self._on_deck_control_selected)
        self.deck_canvas.pad_context_requested.connect(self._on_deck_pad_menu)
        left_col.addWidget(self.deck_canvas)

        hint = QLabel(
            "Tip: Click any slider, pad, Mute badge, or Submix control on the deck to configure it inline on the right. "
            "Mute and Submix states follow your physical deck LEDs."
        )
        hint.setStyleSheet("color: #a1a1aa; font-size: 11px;")
        left_col.addWidget(hint)

        right_col = QVBoxLayout()
        top_actions = QHBoxLayout()
        ref_btn = QPushButton("Refresh Live Apps")
        ref_btn.clicked.connect(lambda: self.inspector._populate_streams_now())
        btns_pads_btn = QPushButton("Buttons & Pads")
        btns_pads_btn.clicked.connect(lambda: self._on_deck_control_selected("PAD 1"))
        submix_btn = QPushButton("Submix")
        submix_btn.clicked.connect(lambda: self._on_deck_control_selected("Submix"))
        top_actions.addWidget(ref_btn)
        top_actions.addWidget(btns_pads_btn)
        top_actions.addWidget(submix_btn)
        right_col.addLayout(top_actions)

        self.right_stack = AnimatedInspectorStack()
        self.inspector = SliderInspectorWidget()
        self.inspector.load_value(self.config_data["sliders"].get("1", []))
        self.inspector.slider_clicked.connect(self._on_deck_slider_selected)
        self.inspector.changed.connect(self._on_inspector_changed)
        self.inspector.swap_requested.connect(self._swap_sliders)

        self.control_panel = InlineControlConfiguratorWidget(self.config_data, self.hid_thread, parent=self)
        self.control_panel.config_saved.connect(self._on_inline_control_saved)
        self.control_panel.back_to_sliders.connect(lambda: self._on_deck_slider_selected(self.inspector.slider_num))
        self.control_panel.hw_noise_reduction_set.connect(self.deck_canvas.set_noise_reduction_level)
        self.control_panel.hw_direct_monitor_set.connect(self.deck_canvas.set_direct_monitor)

        self.right_stack.addWidget(self.inspector)      # index 0
        self.right_stack.addWidget(self.control_panel)  # index 1
        right_col.addWidget(self.right_stack)

        dash_lay.addLayout(left_col, 3)
        dash_lay.addLayout(right_col, 2)
        tabs.addTab(dash_tab, "Controller Dashboard")

        it = QWidget()
        iv = QVBoxLayout(it)
        ib = QHBoxLayout()
        ib.addWidget(QLabel("Live raw USB HID packets:"))
        ib.addStretch()
        cl = QPushButton("Clear Log")
        cl.clicked.connect(lambda: self.raw_log.clear())
        ib.addWidget(cl)
        iv.addLayout(ib)
        self.raw_log = QTextEdit()
        self.raw_log.setReadOnly(True)
        self.raw_log.setFont(QFont("Monospace", 9))
        iv.addWidget(self.raw_log)
        tabs.addTab(it, "Live HID Inspector")

        self.rgb_tab = DeckRgbWidget(self.config_data.get("hw_rgb"), submix_labels=self.config_data.get("submix_labels"), parent=self)
        self.rgb_tab.hw_rgb_changed.connect(self._on_hw_rgb_changed)
        tabs.addTab(self.rgb_tab, "Deck RGB")

        sys_tab = QWidget()
        sv = QVBoxLayout(sys_tab)
        info_box = QGroupBox("Version, Process & Installation Telemetry")
        info_lay = QVBoxLayout(info_box)
        self.sys_info_lbl = QLabel("Loading runtime telemetry...")
        self.sys_info_lbl.setWordWrap(True)
        self.sys_info_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info_lay.addWidget(self.sys_info_lbl)
        sv.addWidget(info_box)

        self.diag_view = QTextEdit()
        self.diag_view.setReadOnly(True)
        self.diag_view.setFont(QFont("Monospace", 9))
        sv.addWidget(self.diag_view)

        diag_btn_row = QHBoxLayout()
        ref_diag_btn = QPushButton("Refresh Diagnostics")
        ref_diag_btn.clicked.connect(self._refresh_diagnostics_tab)
        exp_diag_btn = QPushButton("Export Diagnostic Report...")
        exp_diag_btn.setObjectName("accentBtn")
        exp_diag_btn.clicked.connect(self._export_diagnostic_report)
        diag_btn_row.addWidget(ref_diag_btn)
        diag_btn_row.addWidget(exp_diag_btn)
        sv.addLayout(diag_btn_row)
        tabs.addTab(sys_tab, "System & Diagnostics")

        self._reload_profs()
        self._refresh_diagnostics_tab()
        self.inspector.set_active_slider("1")

    def _on_inline_control_saved(self):
        self.deck_canvas.set_submix_index(int(self.config_data.get("submix_idx", 1)) % 3)
        self.deck_canvas.set_submix_labels(self.config_data.get("submix_labels"))
        if hasattr(self, "rgb_tab"):
            self.rgb_tab.set_submix_labels(self.config_data.get("submix_labels"))
        self.deck_canvas.set_button_annotations(self.config_data.get("buttons", {}))
        self._write_config()

    def _on_hw_rgb_changed(self, new_hw_rgb: dict):
        self.config_data["hw_rgb"] = normalize_hw_rgb_config(new_hw_rgb)
        self.deck_canvas.set_hw_rgb(self.config_data["hw_rgb"])
        self._write_config()

    def _apply_theme(self, new_theme, save=True):
        self.theme = dict(new_theme)
        QApplication.instance().setStyleSheet(build_stylesheet(self.theme))
        self.deck_canvas.set_theme(self.theme)
        if save:
            self._write_config()

    def _on_deck_slider_selected(self, s_num):
        self.deck_canvas.select_slider(s_num)
        self.inspector.set_active_slider(s_num)
        self.inspector.load_value(self.config_data["sliders"].get(s_num, []))
        if self.deck_canvas.known_levels.get(s_num):
            self.inspector.update_live_pos(self.deck_canvas.levels[s_num])
        else:
            self.inspector.pos_lbl.setText("Live Position: waiting for slider movement...")
        self.right_stack.setCurrentIndexAnimated(0, direction=-1)

    def _on_deck_control_selected(self, ctrl_key: str):
        self.deck_canvas.select_control(ctrl_key)
        self.control_panel.select_control(ctrl_key)
        self.right_stack.setCurrentIndexAnimated(1, direction=1)

    def _find_binding_by_label(self, name):
        for psig, info in self.config_data.get("buttons", {}).items():
            if name.lower() in info.get("label", "").lower():
                return psig, info
            if name == "Submix" and info.get("action") == "cycle_submix":
                return psig, info
        return None, None

    def _on_deck_pad_menu(self, pad_name, gpos):
        menu = QMenu(self)
        is_dsp = pad_name in ("Noise Reduction", "Direct Monitoring")
        act_cfg = menu.addAction(
            f"Open '{pad_name}' Hardware Controls" if is_dsp else f"Configure '{pad_name}' in Right Panel"
        )
        psig, _info = (None, None) if is_dsp else self._find_binding_by_label(pad_name)
        act_del = menu.addAction("Unbind Control") if psig else None
        chosen = menu.exec(gpos.toPoint() if hasattr(gpos, "toPoint") else gpos)
        if chosen == act_cfg:
            self._on_deck_control_selected(pad_name)
        elif act_del and chosen == act_del:
            self.config_data["buttons"].pop(psig, None)
            self.deck_canvas.set_button_annotations(self.config_data["buttons"])
            if self.right_stack.currentIndex() == 1:
                self.control_panel.select_control(pad_name)
            self._write_config()

    def _resolve_submix_idx_from_sig(self, info, sig):
        state_sigs = [str(x).strip() for x in info.get("state_sigs", []) if str(x).strip()]
        if len(set(state_sigs)) == 3 and sig in state_sigs:
            idx = state_sigs.index(sig)
            if idx in (0, 1, 2):
                return idx
        return (self.deck_canvas.submix_idx + 1) % 3

    def _on_control_pressed(self, sig, _raw):
        for psig, info in self.config_data.get("buttons", {}).items():
            if sig == psig or sig in info.get("alt_sigs", []) or sig in info.get("state_sigs", []):
                if info.get("action") == "cycle_submix" or "submix" in info.get("label", "").lower():
                    next_idx = self._resolve_submix_idx_from_sig(info, sig)
                    self.deck_canvas.set_submix_index(next_idx)
                    self.config_data["submix_idx"] = next_idx
                break
        QTimer.singleShot(15, self._sync_from_disk)

    def _sync_from_disk(self):
        latest = self._read_config()
        self.config_data["muted"] = latest.get("muted", self.config_data["muted"])
        if "submix_idx" in latest:
            self.config_data["submix_idx"] = int(latest["submix_idx"]) % 3
            self.deck_canvas.set_submix_index(self.config_data["submix_idx"])
        if "submix_outputs" in latest:
            self.config_data["submix_outputs"] = latest["submix_outputs"]
        if "submix_labels" in latest:
            self.config_data["submix_labels"] = normalize_submix_labels(latest["submix_labels"])
            self.deck_canvas.set_submix_labels(self.config_data["submix_labels"])
            if hasattr(self, "rgb_tab"):
                self.rgb_tab.set_submix_labels(self.config_data["submix_labels"])
        self._refresh_status()

    def _on_inspector_changed(self):
        s_num = self.inspector.slider_num
        self.config_data["sliders"][s_num] = self.inspector.export_value()
        self.deck_canvas.set_slider_labels(self.config_data["sliders"])
        self._write_config()

    def _swap_sliders(self, a, b):
        sliders = self.config_data["sliders"]
        sliders[a], sliders[b] = sliders.get(b, []), sliders.get(a, [])
        self.inspector.load_value(sliders.get(self.inspector.slider_num, []))
        self.deck_canvas.set_slider_labels(sliders)
        self._write_config()

    def _on_slider_moved(self, s_num, val):
        self.deck_canvas.set_slider_level(s_num, val)
        if s_num == self.inspector.slider_num:
            self.inspector.update_live_pos(val)

    def _on_output_knob_moved(self, val):
        self.deck_canvas.set_output_knob(val)

    def _on_noise_reduction_changed(self, level: int):
        self.deck_canvas.set_noise_reduction_level(level)
        if hasattr(self, "control_panel"):
            self.control_panel.set_hw_dsp_state(nr_level=level)

    def _on_direct_monitor_changed(self, enabled: bool):
        self.deck_canvas.set_direct_monitor(enabled)
        if hasattr(self, "control_panel"):
            self.control_panel.set_hw_dsp_state(dm_on=enabled)

    def _on_raw(self, l):
        if self.raw_log.document().blockCount() > 300:
            self.raw_log.clear()
        self.raw_log.append(l)

    def _on_hw(self, ok, t):
        self.hw_lbl.setText(f"Deck: {t}")
        self.hw_lbl.setStyleSheet(f"font-weight: bold; color: {'#4ade80' if ok else '#f87171'};")
        if not ok:
            self.config_data["muted"] = {"1": False, "2": False, "3": False, "4": False}
            self.deck_canvas.known_levels = {"1": False, "2": False, "3": False, "4": False}
            self.deck_canvas.mutes = {"1": False, "2": False, "3": False, "4": False}
            self.deck_canvas.output_knob_known = False
            self.deck_canvas.noise_reduction_known = False
            self.deck_canvas.direct_monitor_known = False
            self.deck_canvas.update()

    def _refresh_status(self):
        st = get_runtime_status(SUITE_PATHS, source_root=APP_DIR.parent)
        ok = st["systemd_state"] == "active" or bool(st["daemon_pids"])
        d_pids = ", ".join(map(str, st["daemon_pids"])) if st["daemon_pids"] else "none"
        self.daemon_lbl.setText(f"Daemon: {'Active' if ok else 'Stopped'} (PID {d_pids})")
        self.daemon_lbl.setStyleSheet(f"font-weight: bold; color: {'#4ade80' if ok else '#f87171'};")

        mismatch_tag = " [VERSION MISMATCH!]" if st["version_mismatch"] else ""
        self.ver_pid_lbl.setText(
            f"Installed: {st['installed_version']} | Running Daemon: {st['running_daemon_version']}{mismatch_tag} | Suite PID: {os.getpid()}"
        )
        self.ver_pid_lbl.setStyleSheet(
            "color: #f87171; font-weight: bold;" if st["version_mismatch"] else "color: #facc15; font-weight: bold;"
        )

        if hasattr(self, "sys_info_lbl"):
            all_suite_pids = ", ".join(map(str, st["control_suite_pids"])) if st["control_suite_pids"] else str(os.getpid())
            usb_str = (
                f"Connected ({', '.join(d['node'] for d in st['hid_devices'])})"
                if st["usb_connected"]
                else "Not detected"
            )
            self.sys_info_lbl.setText(
                f"Installed Application Version: {st['installed_version']}\n"
                f"Running Daemon Version:        {st['running_daemon_version']}{mismatch_tag}\n"
                f"Daemon Status:                 {st['daemon_status']}\n"
                f"Daemon Process ID (PID):       {d_pids}\n"
                f"Control Suite PID(s):          {all_suite_pids} (Current window PID: {os.getpid()})\n"
                f"Installation Directory:        {st['install_dir']}\n"
                f"Control Suite Executable:      {Path(__file__).resolve()}\n"
                f"Daemon Executable:             {st['daemon_executable']}\n"
                f"Maono G3 USB Status:           {usb_str}"
            )

        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                disk_cfg = json.load(f)
            self.config_data["muted"] = disk_cfg.get("muted", self.config_data["muted"])
            if "submix_idx" in disk_cfg:
                new_sub = int(disk_cfg["submix_idx"]) % 3
                if new_sub != self.deck_canvas.submix_idx:
                    self.config_data["submix_idx"] = new_sub
                    self.deck_canvas.set_submix_index(new_sub)
        except Exception:
            pass
        mutes, g_pct, m_pct = poll_pipewire_telemetry(self.config_data)
        self.deck_canvas.set_telemetry(mutes, g_pct, m_pct)

    def _refresh_diagnostics_tab(self):
        if hasattr(self, "diag_view"):
            _findings, report = collect_diagnostics(SUITE_PATHS, source_root=APP_DIR.parent)
            self.diag_view.setPlainText(report)

    def _export_diagnostic_report(self):
        _findings, report = collect_diagnostics(SUITE_PATHS, source_root=APP_DIR.parent)
        default_path = str(Path.home() / f"maono-g3-suite-diagnostics-{SUITE_VERSION}.txt")
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Export Diagnostic Report", default_path, "Text Files (*.txt);;All Files (*)"
        )
        if out_path:
            Path(out_path).write_text(report + "\n", encoding="utf-8")
            QMessageBox.information(self, "Diagnostics Exported", f"Diagnostic report saved to:\n{out_path}")

    def _reload_profs(self):
        self.prof_combo.clear()
        if os.path.isdir(PROFILES_DIR):
            for fn in sorted(os.listdir(PROFILES_DIR)):
                if fn.endswith(".json"):
                    self.prof_combo.addItem(fn[:-5])
        act = self.config_data.get("active_profile", "")
        if act:
            idx = self.prof_combo.findText(act)
            if idx >= 0:
                self.prof_combo.setCurrentIndex(idx)

    def _on_profile_picked(self, index):
        name = self.prof_combo.itemText(index).strip()
        p = os.path.join(PROFILES_DIR, f"{name}.json")
        if name and os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                prof = json.load(f)
            self.config_data["sliders"] = prof.get("sliders", self.config_data["sliders"])
            if "buttons" in prof:
                self.config_data["buttons"] = prof["buttons"]
            if "hw_rgb" in prof:
                self.config_data["hw_rgb"] = normalize_hw_rgb_config(prof["hw_rgb"])
                self.deck_canvas.set_hw_rgb(self.config_data["hw_rgb"])
                if hasattr(self, "rgb_tab"):
                    self.rgb_tab.load_config(self.config_data["hw_rgb"])
                    apply_hw_rgb_config(self.config_data["hw_rgb"])
            if "submix_labels" in prof:
                self.config_data["submix_labels"] = normalize_submix_labels(prof["submix_labels"])
                self.deck_canvas.set_submix_labels(self.config_data["submix_labels"])
                if hasattr(self, "rgb_tab"):
                    self.rgb_tab.set_submix_labels(self.config_data["submix_labels"])
            self.config_data["active_profile"] = name
            self.inspector.load_value(self.config_data["sliders"].get(self.inspector.slider_num, []))
            self.deck_canvas.set_slider_labels(self.config_data["sliders"])
            self.deck_canvas.set_button_annotations(self.config_data["buttons"])
            self._write_config()

    def _save_prof_current(self):
        name = self.prof_combo.currentText().strip()
        if not name:
            self._save_prof_as()
            return
        self.config_data["active_profile"] = name
        self._write_config()
        with open(os.path.join(PROFILES_DIR, f"{name}.json"), "w", encoding="utf-8") as f:
            json.dump(self.config_data, f, indent=2)
        self.save_btn.setText("Saved!")
        QTimer.singleShot(1200, lambda: self.save_btn.setText("Save"))

    def _save_prof_as(self):
        n, ok = QInputDialog.getText(self, "Save Profile As", "New profile name:")
        n = re.sub(r"[^a-zA-Z0-9_-]", "", n or "")
        if ok and n:
            self.config_data["active_profile"] = n
            self._write_config()
            with open(os.path.join(PROFILES_DIR, f"{n}.json"), "w", encoding="utf-8") as f:
                json.dump(self.config_data, f, indent=2)
            self._reload_profs()

    def show_welcome_animation(self):
        if self._welcome_overlay is not None:
            return
        self.config_data["last_welcome_version"] = SUITE_VERSION
        try:
            self._write_config()
        except Exception:
            pass
        overlay = WelcomeOverlay(SUITE_VERSION, parent=self)
        overlay.finished.connect(self._on_welcome_finished)
        self._welcome_overlay = overlay
        overlay.start()

    def _on_welcome_finished(self):
        self._welcome_overlay = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._welcome_overlay is not None:
            self._welcome_overlay.setGeometry(self.rect())

    def closeEvent(self, event):
        if self._welcome_overlay is not None:
            self._welcome_overlay.dismiss()
        self.hid_thread.stop()
        super().closeEvent(event)


if __name__ == "__main__":
    force_welcome = "--welcome" in sys.argv[1:]
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setDesktopFileName("maono-g3-suite")
    if os.path.isfile(ICON_PATH):
        app.setWindowIcon(QIcon(ICON_PATH))
    w = MaonoG3Window(force_welcome=force_welcome)
    w.show()
    sys.exit(app.exec())
