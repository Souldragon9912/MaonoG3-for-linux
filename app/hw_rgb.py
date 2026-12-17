"""Physical Maono G3 hardware RGB & face-button LED protocol helpers.

Protocol verified against physical Maono G3 (USB HID 0003:0000352F:00000010):
- Report descriptor defines 64-byte Input and Output reports with no Report ID.
- Linux hidraw requires a leading 0x00 Report ID byte on write() (65 bytes total).
- Read register:  0xC4 0x09 0x00 0x00 0x04 <addr_lo> <addr_hi> <chk_lo> <chk_hi>
- Write register: 0xC4 0x0B 0x00 0x00 0x03 <addr_lo> <addr_hi> <val_lo> <val_hi> <chk_lo> <chk_hi>
- Checksum:       (0x10000 - (sum(header_bytes) & 0xFFFF)) & 0xFFFF (little-endian)
"""
from __future__ import annotations

import glob
import os
import select
import time
from typing import Dict, List, Optional, Tuple

TARGET_HID_ID = "0003:0000352F:00000010"
OUTPUT_KNOB_REG = 0x203A
NOISE_REDUCTION_REG = 0x205E
DIRECT_MONITOR_REG = 0x2058

# Verified built-in hardware Noise Reduction DSP levels on 0x205E
HW_NOISE_REDUCTION_LEVELS: List[Tuple[int, str]] = [
    (0, "Off"),
    (1, "Low"),
    (2, "High"),
]

# Verified 8-color hardware palette for Custom Pads 1-4 (0x2049, 0x204C, 0x204F, 0x2052)
HW_COLOR_PALETTE: List[Tuple[int, str, str]] = [
    (0, "Orange", "#f97316"),
    (1, "Yellow", "#facc15"),
    (2, "Green", "#22c55e"),
    (3, "Blue", "#3b82f6"),
    (4, "Purple", "#a855f7"),
    (5, "Pink", "#ec4899"),
    (6, "Red", "#ef4444"),
    (7, "White", "#f8fafc"),
]

# Verified LED mode states for Custom Pads (0x204A verified; 0x204D/0x2050/0x2053 stride-mapped)
HW_PAD_MODES: List[Tuple[int, str]] = [
    (1, "Solid"),
    (2, "Flashing"),
    (0, "Off"),
]

# Verified 4-color hardware palette for Mute Group Color (0x203C)
HW_MUTE_GROUP_PALETTE: List[Tuple[int, str, str]] = [
    (4, "Green", "#22c55e"),
    (5, "Purple", "#a855f7"),
    (6, "Blue", "#3b82f6"),
    (7, "White", "#f8fafc"),
]

# Verified 14 Outer Ring modes combining 0x2022 (base mode) and 0x2024 (effect when 0x2022 == 1)
# Tuple format: (preset_id, display_label, reg_2022_val, reg_2024_val_or_None)
HW_RING_PRESETS: List[Tuple[str, str, int, Optional[int]]] = [
    ("off", "Off", 0, None),
    ("rainbow_flow", "Rainbow Flow", 1, 0),
    ("color_fade", "Color Fade", 1, 1),
    ("chasing_rainbow", "Chasing Rainbow", 1, 2),
    ("freeze_effect", "Freeze Current Effect", 2, None),
    ("solid_orange", "Solid Orange", 1, 3),
    ("solid_green", "Solid Green", 1, 4),
    ("solid_purple", "Solid Purple", 1, 5),
    ("solid_red", "Solid Red", 1, 6),
    ("solid_white", "Solid White", 1, 11),
    ("pulsing_orange", "Pulsing Orange", 1, 7),
    ("pulsing_green", "Pulsing Green", 1, 8),
    ("pulsing_purple", "Pulsing Purple", 1, 9),
    ("pulsing_red", "Pulsing Red", 1, 10),
]

# Verified & stride-mapped lighting registers (Submix 0x202A/0x203B & Mute state 0x203E/41/44/47 excluded)
HW_RGB_REGISTERS: Dict[str, int] = {
    "ring_mode": 0x2022,
    "ring_effect": 0x2024,
    "brightness": 0x2023,
    "mute_group_color": 0x203C,
    "pad_1_color": 0x2049,
    "pad_1_mode": 0x204A,
    "pad_2_color": 0x204C,
    "pad_2_mode": 0x204D,
    "pad_3_color": 0x204F,
    "pad_3_mode": 0x2050,
    "pad_4_color": 0x2052,
    "pad_4_mode": 0x2053,
}

# Dashboard visual color keys for Submix modes (LIVE / HP / CHAT) — software mirror only
SUBMIX_COLOR_KEYS: Tuple[str, str, str] = (
    "submix_live_color",
    "submix_hp_color",
    "submix_chat_color",
)

HW_RGB_DEFAULTS: Dict[str, object] = {
    "auto_apply": True,
    "ring_mode": 1,
    "ring_effect": 0,
    "brightness": 100,
    "mute_group_color": 4,
    "pad_1_color": 0,
    "pad_1_mode": 1,
    "pad_2_color": 1,
    "pad_2_mode": 1,
    "pad_3_color": 2,
    "pad_3_mode": 1,
    "pad_4_color": 3,
    "pad_4_mode": 1,
    "submix_live_color": 0,   # Orange
    "submix_hp_color": 3,     # Blue
    "submix_chat_color": 2,   # Green
}

APPLY_ORDER: Tuple[str, ...] = (
    "ring_mode",
    "ring_effect",
    "brightness",
    "mute_group_color",
    "pad_1_color",
    "pad_1_mode",
    "pad_2_color",
    "pad_2_mode",
    "pad_3_color",
    "pad_3_mode",
    "pad_4_color",
    "pad_4_mode",
)


def clamp_hw_rgb_value(key: str, value: int) -> int:
    val = int(value)
    if key == "ring_mode":
        return max(0, min(2, val))
    if key == "ring_effect":
        return max(0, min(11, val))
    if key == "brightness":
        return max(0, min(100, val))
    if key == "mute_group_color":
        return val if val in (4, 5, 6, 7) else 4
    if key.endswith("_mode"):
        return max(0, min(2, val))
    return max(0, min(7, val))


def preset_id_for_ring(ring_mode: int, ring_effect: int) -> str:
    rm = clamp_hw_rgb_value("ring_mode", ring_mode)
    re_val = clamp_hw_rgb_value("ring_effect", ring_effect)
    if rm == 0:
        return "off"
    if rm == 2:
        return "freeze_effect"
    for pid, _lbl, m_val, e_val in HW_RING_PRESETS:
        if m_val == 1 and e_val == re_val:
            return pid
    return "rainbow_flow"


def ring_values_for_preset(preset_id: str) -> Tuple[int, Optional[int]]:
    if preset_id == "solid_rainbow":
        preset_id = "freeze_effect"
    for pid, _lbl, m_val, e_val in HW_RING_PRESETS:
        if pid == preset_id:
            return m_val, e_val
    return 1, 0


def pad_color_hex(index: int) -> str:
    """Return the UI hex color matching a hardware Pad color index (0..7)."""
    clamped = clamp_hw_rgb_value("pad_1_color", index)
    for idx, _name, hx in HW_COLOR_PALETTE:
        if idx == clamped:
            return hx
    return "#f97316"


def mute_group_color_hex(index: int) -> str:
    """Return the UI hex color matching a hardware Mute Group color index (4..7)."""
    clamped = clamp_hw_rgb_value("mute_group_color", index)
    for idx, _name, hx in HW_MUTE_GROUP_PALETTE:
        if idx == clamped:
            return hx
    return "#22c55e"


def submix_color_hex(submix_idx: int, hw_rgb_cfg: Optional[Dict[str, object]] = None) -> str:
    """Return the UI hex color for Submix index 0 (LIVE), 1 (HP), or 2 (CHAT)."""
    idx = int(submix_idx) % 3
    key = SUBMIX_COLOR_KEYS[idx]
    default_val = int(HW_RGB_DEFAULTS[key])
    val = default_val
    if isinstance(hw_rgb_cfg, dict) and key in hw_rgb_cfg:
        try:
            val = int(hw_rgb_cfg[key])
        except (TypeError, ValueError):
            val = default_val
    return pad_color_hex(val)


def ring_display_style(ring_mode: int, ring_effect: int) -> Tuple[str, str]:
    """Return (style_kind, hex_color) for rendering the outer deck ring in the UI.

    style_kind is one of: "off", "solid", "rainbow".
    """
    pid = preset_id_for_ring(ring_mode, ring_effect)
    if pid == "off":
        return "off", "#27272a"
    if pid in ("solid_orange", "pulsing_orange"):
        return "solid", "#f97316"
    if pid in ("solid_green", "pulsing_green"):
        return "solid", "#22c55e"
    if pid in ("solid_purple", "pulsing_purple"):
        return "solid", "#a855f7"
    if pid in ("solid_red", "pulsing_red"):
        return "solid", "#ef4444"
    if pid == "solid_white":
        return "solid", "#f8fafc"
    return "rainbow", "#facc15"


def normalize_hw_rgb_config(raw: Optional[Dict[str, object]]) -> Dict[str, object]:
    out = dict(HW_RGB_DEFAULTS)
    if not isinstance(raw, dict):
        return out
    if "auto_apply" in raw:
        out["auto_apply"] = bool(raw["auto_apply"])
    if "brightness" not in raw and "ring_brightness" in raw:
        try:
            out["brightness"] = clamp_hw_rgb_value("brightness", int(raw["ring_brightness"]))
        except (TypeError, ValueError):
            pass
    for key in tuple(HW_RGB_REGISTERS.keys()) + SUBMIX_COLOR_KEYS:
        if key in raw:
            try:
                out[key] = clamp_hw_rgb_value(key, int(raw[key]))
            except (TypeError, ValueError):
                pass
    return out


def find_hidraw() -> Optional[str]:
    for ue in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        try:
            with open(ue, encoding="utf-8", errors="ignore") as f:
                if TARGET_HID_ID in f.read():
                    return f"/dev/{ue.split('/')[4]}"
        except OSError:
            pass
    return None


def _checksum_bytes(hdr: bytes) -> bytes:
    chk = (0x10000 - (sum(hdr) & 0xFFFF)) & 0xFFFF
    return bytes([chk & 0xFF, (chk >> 8) & 0xFF])


def build_reg_read_packet(addr: int) -> bytes:
    """Build a 65-byte hidraw write buffer (0x00 Report ID + 64-byte 0xC4 read frame)."""
    hdr = bytes([0xC4, 0x09, 0x00, 0x00, 0x04, addr & 0xFF, (addr >> 8) & 0xFF])
    frame = (hdr + _checksum_bytes(hdr)).ljust(64, b"\x00")
    return b"\x00" + frame


def build_reg_write_packet(addr: int, val: int) -> bytes:
    """Build a 65-byte hidraw write buffer (0x00 Report ID + 64-byte 0xC4 write frame)."""
    hdr = bytes([
        0xC4,
        0x0B,
        0x00,
        0x00,
        0x03,
        addr & 0xFF,
        (addr >> 8) & 0xFF,
        val & 0xFF,
        (val >> 8) & 0xFF,
    ])
    frame = (hdr + _checksum_bytes(hdr)).ljust(64, b"\x00")
    return b"\x00" + frame


def parse_reg_reply(data: bytes, expected_addr: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """Parse a 0xC4 opcode 0x04 register reply into (addr, value)."""
    if not data or len(data) < 11 or data[0] != 0xC4 or data[4] != 0x04:
        return None
    addr = data[5] | (data[6] << 8)
    if expected_addr is not None and addr != expected_addr:
        return None
    val = data[7] | (data[8] << 8)
    return addr, val


def _drain_fd(fd: int) -> None:
    while select.select([fd], [], [], 0.005)[0]:
        try:
            os.read(fd, 64)
        except BlockingIOError:
            break


def read_hw_register(addr: int, dev_path: Optional[str] = None, timeout: float = 0.08) -> Optional[int]:
    dev = dev_path or find_hidraw()
    if not dev:
        return None
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        _drain_fd(fd)
        os.write(fd, build_reg_read_packet(addr))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not select.select([fd], [], [], 0.015)[0]:
                continue
            data = os.read(fd, 64)
            parsed = parse_reg_reply(data, expected_addr=addr)
            if parsed is not None:
                return parsed[1]
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def write_hw_register(addr: int, val: int, dev_path: Optional[str] = None) -> bool:
    dev = dev_path or find_hidraw()
    if not dev:
        return False
    try:
        fd = os.open(dev, os.O_WRONLY)
    except OSError:
        return False
    try:
        os.write(fd, build_reg_write_packet(addr, val))
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def write_hw_rgb_setting(key: str, val: int, dev_path: Optional[str] = None) -> bool:
    if key not in HW_RGB_REGISTERS:
        return False
    clamped = clamp_hw_rgb_value(key, val)
    return write_hw_register(HW_RGB_REGISTERS[key], clamped, dev_path=dev_path)


def apply_ring_preset(preset_id: str, dev_path: Optional[str] = None) -> Tuple[bool, int, Optional[int]]:
    """Write 0x2022 (and 0x2024 when mode == 1) for a unified outer-ring preset."""
    m_val, e_val = ring_values_for_preset(preset_id)
    dev = dev_path or find_hidraw()
    if not dev:
        return False, m_val, e_val
    try:
        fd = os.open(dev, os.O_WRONLY)
    except OSError:
        return False, m_val, e_val
    try:
        os.write(fd, build_reg_write_packet(HW_RGB_REGISTERS["ring_mode"], m_val))
        if e_val is not None:
            time.sleep(0.015)
            os.write(fd, build_reg_write_packet(HW_RGB_REGISTERS["ring_effect"], e_val))
        return True, m_val, e_val
    except OSError:
        return False, m_val, e_val
    finally:
        os.close(fd)


def read_hw_rgb_state(dev_path: Optional[str] = None, timeout: float = 0.06) -> Optional[Dict[str, int]]:
    dev = dev_path or find_hidraw()
    if not dev:
        return None
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return None
    results: Dict[str, int] = {}
    try:
        for key in APPLY_ORDER:
            addr = HW_RGB_REGISTERS[key]
            _drain_fd(fd)
            os.write(fd, build_reg_read_packet(addr))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not select.select([fd], [], [], 0.012)[0]:
                    continue
                data = os.read(fd, 64)
                parsed = parse_reg_reply(data, expected_addr=addr)
                if parsed is not None:
                    results[key] = clamp_hw_rgb_value(key, parsed[1])
                    break
        return results if results else None
    except OSError:
        return None
    finally:
        os.close(fd)


def apply_hw_rgb_config(hw_rgb_cfg: Dict[str, object], dev_path: Optional[str] = None) -> Tuple[bool, int]:
    """Write all configured hardware RGB registers to the Maono G3."""
    dev = dev_path or find_hidraw()
    if not dev:
        return False, 0
    normalized = normalize_hw_rgb_config(hw_rgb_cfg)
    try:
        fd = os.open(dev, os.O_WRONLY)
    except OSError:
        return False, 0
    written = 0
    try:
        for key in APPLY_ORDER:
            if key == "ring_effect" and int(normalized["ring_mode"]) != 1:
                continue
            addr = HW_RGB_REGISTERS[key]
            val = clamp_hw_rgb_value(key, int(normalized[key]))
            os.write(fd, build_reg_write_packet(addr, val))
            written += 1
            time.sleep(0.012)
        return True, written
    except OSError:
        return False, written
    finally:
        os.close(fd)


def noise_reduction_label(level: int) -> str:
    """Return display label ('Off', 'Low', 'High') for hardware Noise Reduction level 0..2."""
    clamped = max(0, min(2, int(level)))
    for code, name in HW_NOISE_REDUCTION_LEVELS:
        if code == clamped:
            return name
    return "Off"


def _extract_c4_write_reg(data: bytes, target_addr: int) -> Optional[int]:
    """Extract a 16-bit value for `target_addr` from an incoming 0xC4 opcode 0x03 HID report."""
    if not data or len(data) < 11 or data[0] != 0xC4 or data[4] != 0x03:
        return None
    pkt_len = data[1]
    if pkt_len < 11 or pkt_len > len(data):
        pkt_len = len(data)
    end = min(pkt_len - 2, len(data) - 3)
    lo = target_addr & 0xFF
    hi = (target_addr >> 8) & 0xFF
    for i in range(5, end, 4):
        if data[i] == lo and data[i + 1] == hi:
            return data[i + 2] | (data[i + 3] << 8)
    return None


def parse_noise_reduction_pkt(data: bytes) -> Optional[int]:
    """Return 0 (Off), 1 (Low), or 2 (High) if packet updates 0x205E, else None."""
    val = _extract_c4_write_reg(data, NOISE_REDUCTION_REG)
    if val is None:
        return None
    return max(0, min(2, int(val)))


def parse_direct_monitor_pkt(data: bytes) -> Optional[bool]:
    """Return True (On) or False (Off) if packet updates 0x2058, else None."""
    val = _extract_c4_write_reg(data, DIRECT_MONITOR_REG)
    if val is None:
        return None
    return bool(val)


def read_hw_noise_reduction(dev_path: Optional[str] = None, timeout: float = 0.08) -> Optional[int]:
    """Read live hardware Noise Reduction level (0=Off, 1=Low, 2=High) from 0x205E."""
    val = read_hw_register(NOISE_REDUCTION_REG, dev_path=dev_path, timeout=timeout)
    if val is None:
        return None
    return max(0, min(2, int(val)))


def write_hw_noise_reduction(level: int, dev_path: Optional[str] = None) -> bool:
    """Write hardware Noise Reduction level (0=Off, 1=Low, 2=High) directly to 0x205E."""
    return write_hw_register(NOISE_REDUCTION_REG, max(0, min(2, int(level))), dev_path=dev_path)


def read_hw_direct_monitor(dev_path: Optional[str] = None, timeout: float = 0.08) -> Optional[bool]:
    """Read live hardware Direct Monitoring state (False=Off, True=On) from 0x2058."""
    val = read_hw_register(DIRECT_MONITOR_REG, dev_path=dev_path, timeout=timeout)
    if val is None:
        return None
    return bool(val)


def write_hw_direct_monitor(enabled: bool, dev_path: Optional[str] = None) -> bool:
    """Write hardware Direct Monitoring state (0=Off, 1=On) directly to 0x2058."""
    return write_hw_register(DIRECT_MONITOR_REG, 1 if enabled else 0, dev_path=dev_path)
