#!/usr/bin/env python3
import atexit
from datetime import datetime
import glob
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from hw_rgb import (
    HW_RGB_DEFAULTS,
    apply_hw_rgb_config,
    normalize_hw_rgb_config,
    parse_direct_monitor_pkt,
    parse_noise_reduction_pkt,
)
from version import get_version

DAEMON_VERSION = get_version([APP_DIR.parent, APP_DIR])
TARGET_HID_ID = "0003:0000352F:00000010"
CONFIG_DIR = os.path.expanduser("~/.config/maono-g3")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
STATE_PATH = os.path.join(CONFIG_DIR, "state.json")
RUNTIME_PATH = os.path.join(CONFIG_DIR, "daemon_runtime.json")
IGNORED = {"sd_dummy", "speech-dispatcher", "speech-dispatcher-dummy"}
SLIDER_IDS = {0x2E: "1", 0x31: "2", 0x34: "3", 0x37: "4"}
ALL_SLIDERS = {0x2E, 0x2D, 0x31, 0x30, 0x34, 0x33, 0x37, 0x36}
OUTPUT_KNOB_IDS = {0x3A, 0x39}
MY_UID = os.getuid()
# Per-button debounce suppresses contact bounce (<65 ms) while allowing fast
# deliberate double-taps (~120 ms+) without sluggishness.
BUTTON_DEBOUNCE_SEC = 0.065
# Ignore duplicate identical reports within a single physical press-and-release
# envelope unless a distinct report arrives in between or this window elapses.
SAME_SIG_RELEASE_WINDOW_SEC = 0.16
PID_CACHE = {}

GAME_ALIASES = {
    "minecraft": ["labymod", "labbymod", "prismlauncher", "mcpelauncher", "lunarclient", "badlion"],
    "labymod": ["minecraft", "labbymod"],
    "labbymod": ["minecraft", "labymod"],
}


def write_runtime_metadata():
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        payload = {
            "version": DAEMON_VERSION,
            "pid": os.getpid(),
            "script_path": str(Path(__file__).resolve()),
            "install_dir": str(APP_DIR.parent),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        tmp_path = f"{RUNTIME_PATH}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, RUNTIME_PATH)
    except Exception:
        pass


def cleanup_runtime_metadata():
    try:
        if os.path.isfile(RUNTIME_PATH):
            with open(RUNTIME_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("pid") == os.getpid():
                os.remove(RUNTIME_PATH)
    except Exception:
        pass


def _handle_exit_signal(_signum, _frame):
    cleanup_runtime_metadata()
    raise SystemExit(0)


def find_hidraw():
    for ue in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        try:
            with open(ue, encoding="utf-8") as f:
                if TARGET_HID_ID in f.read():
                    return f"/dev/{ue.split('/')[4]}"
        except OSError:
            pass
    return None


def send_hid_sig(sig_str):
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


def load_config():
    default = {
        "sliders": {"1": ["zen"], "2": ["discord", "vesktop"], "3": ["unassigned"], "4": "master"},
        "muted": {"1": False, "2": False, "3": False, "4": False},
        "buttons": {},
        "submix_idx": 1,
        "submix_outputs": {"0": "", "1": "", "2": ""},
        "submix_labels": {"0": "LIVE", "1": "HP", "2": "CHAT"},
        "hw_rgb": dict(HW_RGB_DEFAULTS),
    }
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            d = json.load(f)
        for k, v in default.items():
            d.setdefault(k, v)
        return d
    except Exception:
        return default


def save_config(cfg):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp_path = f"{CONFIG_PATH}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp_path, CONFIG_PATH)
    except Exception:
        pass


def switch_submix_output(cfg, index):
    """Switch the default output and move current playback streams to it."""
    index = int(index) % 3
    cfg["submix_idx"] = index
    outputs = cfg.get("submix_outputs", {})
    sink = str(outputs.get(str(index), "")).strip()
    save_config(cfg)
    if not sink:
        return False
    try:
        known = subprocess.check_output(["pactl", "list", "short", "sinks"], text=True)
        if not any(line.split("	")[1:2] and line.split("	")[1] == sink for line in known.splitlines()):
            return False
        subprocess.run(["pactl", "set-default-sink", sink], check=True)
        for stream in get_sink_inputs():
            subprocess.run(["pactl", "move-sink-input", stream["id"], sink], check=False)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def load_saved_vols():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f).get("last_vols", {})
    except Exception:
        return {}


def save_vols(vols, output_knob=None, noise_reduction=None, direct_monitor=None):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        prev_data = {}
        if os.path.isfile(STATE_PATH):
            try:
                with open(STATE_PATH, encoding="utf-8") as prev:
                    loaded = json.load(prev)
                if isinstance(loaded, dict):
                    prev_data = loaded
            except Exception:
                pass
        state = dict(prev_data)
        state["last_vols"] = vols
        if output_knob is not None:
            state["output_knob"] = max(0, min(100, int(output_knob)))
        if noise_reduction is not None:
            state["noise_reduction"] = max(0, min(2, int(noise_reduction)))
        if direct_monitor is not None:
            state["direct_monitor"] = bool(direct_monitor)
        tmp_path = f"{STATE_PATH}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp_path, STATE_PATH)
    except Exception:
        pass


def get_pid_context(pid, binary_l="", name_l=""):
    """Return metadata for this stream's process and a few launcher parents."""
    parts = []
    current = int(pid) if str(pid).isdigit() else 0
    seen = set()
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


def _has_token(haystack, token):
    token = str(token).strip().lower()
    if not token:
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])", haystack) is not None


def expand_tokens(tokens):
    out = set()
    for token in tokens:
        token = str(token).lower().strip()
        if not token or token == "unassigned":
            continue
        out.add(token)
        out.update(GAME_ALIASES.get(token, []))
    return out


def input_matches(inp, wanted):
    haystack = inp.get("haystack", "")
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
            if any(_has_token(haystack, marker) for marker in markers):
                return True
        elif _has_token(haystack, token):
            return True
    return False


def get_sink_inputs():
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
            cur = {"id": m.group(1), "binary": "", "name": "", "media": "", "node": "", "pid": "", "muted": False}
            continue
        if cur is not None:
            for key, pat in (
                ("binary", r'application\.process\.binary\s*=\s*"([^"]*)"'),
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
        bl, nl = inp["binary"].lower(), inp["name"].lower()
        pid_txt = get_pid_context(inp["pid"], bl, nl)
        inp["haystack"] = f"{bl} {nl} {inp['media']} {inp['node']} {pid_txt}".lower()
    return inputs


def route_inputs(sliders_cfg, inputs):
    routed = {"1": [], "2": [], "3": [], "4": []}
    valid = [
        item for item in inputs
        if item.get("binary", "").lower() not in IGNORED
        and item.get("name", "").lower() not in IGNORED
    ]
    claimed = set()

    for slider in ("1", "2", "3", "4"):
        target = sliders_cfg.get(slider)
        if not isinstance(target, list) or not target:
            continue
        wanted = expand_tokens(target)
        if not wanted:
            continue
        for item in valid:
            if item["id"] in claimed:
                continue
            if input_matches(item, wanted):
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


def apply_sliders(target_sliders, last_vols, mcfg, sliders_cfg, inputs):
    routed = route_inputs(sliders_cfg, inputs)
    cmds = []
    for s_num in target_sliders:
        target = sliders_cfg.get(s_num)
        if not target:
            continue
        vol = last_vols.get(s_num)
        mute_flag = "1" if bool(mcfg.get(s_num, False)) else "0"
        if target == "master":
            if vol is not None:
                cmds.append(f"pactl set-sink-volume @DEFAULT_SINK@ {max(0, min(100, int(vol)))}%")
            cmds.append(f"pactl set-sink-mute @DEFAULT_SINK@ {mute_flag}")
        elif target == "mic":
            if vol is not None:
                cmds.append(f"pactl set-source-volume @DEFAULT_SOURCE@ {max(0, min(100, int(vol)))}%")
            cmds.append(f"pactl set-source-mute @DEFAULT_SOURCE@ {mute_flag}")
        else:
            for inp in routed.get(s_num, []):
                if vol is not None:
                    cmds.append(f"pactl set-sink-input-volume {inp['id']} {max(0, min(100, int(vol)))}%")
                cmds.append(f"pactl set-sink-input-mute {inp['id']} {mute_flag}")
    if cmds:
        subprocess.Popen(["sh", "-c", "; ".join(cmds)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def find_mute_feedback_sig(s_num, is_muted, buttons_cfg):
    want = "01" if is_muted else "00"
    s_str = str(s_num)
    for psig, info in buttons_cfg.items():
        act = str(info.get("action", ""))
        tgt = str(info.get("target", ""))
        state_actions = info.get("state_actions", {})
        state_sigs = [str(x).strip() for x in info.get("state_sigs", []) if str(x).strip()]

        # Support Split Dual-State mute bindings (e.g. state 0 -> s:1, state 1 -> s:0)
        if isinstance(state_actions, dict) and state_sigs:
            desired_tgt = f"{s_str}:{'1' if is_muted else '0'}"
            for idx_key, step in state_actions.items():
                if isinstance(step, dict) and step.get("action") == "set_slider_mute" and str(step.get("target")) == desired_tgt:
                    idx_i = int(idx_key)
                    if 0 <= idx_i < len(state_sigs):
                        return state_sigs[idx_i]

        if act == "toggle_slider_mute" and tgt == s_str:
            cands = [psig] + [s for s in info.get("alt_sigs", []) if s] + state_sigs
            chosen = next((c for c in cands if len(c.split()) >= 6 and c.split()[5] == want), psig)
            parts = chosen.split()
            if len(parts) >= 6 and parts[5] in ("00", "01"):
                parts[5] = want
                chosen = " ".join(parts)
            return chosen
    return ""


def sync_hardware_mute_led(s_num, is_muted, buttons_cfg):
    chosen = find_mute_feedback_sig(s_num, is_muted, buttons_cfg)
    if chosen:
        send_hid_sig(chosen)


def resolve_submix_position(btn, cfg, sig=""):
    """Determine the target 3-position Submix index (0=LIVE, 1=HP, 2=CHAT).

    On physical Maono G3 hardware, the Submix button emits the same momentary
    HID signature on every press while the deck's firmware cycles its LED
    locally. Only map directly by signature index if 3 distinct signatures
    were captured; otherwise advance (current + 1) % 3 on each press.
    """
    state_sigs = [str(x).strip() for x in btn.get("state_sigs", []) if str(x).strip()]
    distinct = set(state_sigs)
    if len(distinct) == 3 and sig and sig in state_sigs:
        idx = state_sigs.index(sig)
        if idx in (0, 1, 2):
            return idx

    current = int(cfg.get("submix_idx", 1)) % 3
    return (current + 1) % 3


def resolve_button_step(btn, sig=""):
    """Resolve effective (action, target) for dual-state or standard toggle buttons."""
    state_sigs = [str(x).strip() for x in btn.get("state_sigs", [])]
    state_actions = btn.get("state_actions", {})
    if sig and sig in state_sigs and isinstance(state_actions, dict):
        idx_str = str(state_sigs.index(sig))
        step = state_actions.get(idx_str)
        if isinstance(step, dict) and step.get("action"):
            return str(step.get("action", "")), str(step.get("target", ""))
    return str(btn.get("action", "")), str(btn.get("target", ""))


def is_release_packet(sig: str) -> bool:
    """Detect explicit key-up / release reports in 0xC4 control frames.

    In captured Maono G3 0xC4 control reports (payload after length byte:
    <seq_hi> <seq_lo> <cmd_type> <control_id> <value_byte>), a value byte of
    0x00 on a key-up report or an all-zero control value indicates release,
    unless that exact signature was explicitly bound as an active state in
    config.json (for example, 2-state toggle hardware where state 0 = 0x00
    and state 1 = 0x01).
    """
    parts = str(sig).split()
    if len(parts) < 5:
        return False
    # If all payload bytes are 00, treat as idle/release report
    if all(b == "00" for b in parts):
        return True
    return False


class ButtonEventProcessor:
    """Stateful per-control HID event filter preventing double-triggers on press+release.

    Handles both observed Maono G3 hardware patterns cleanly:
    1. Dual-state hardware toggles (e.g. Mute buttons emitting State A on press 1
       and State B on press 2, plus potential duplicate/release frames):
       - Distinct state transitions (A -> B or B -> A) execute immediately after a
         short contact-bounce filter (`debounce_sec`, default 65 ms) so rapid
         consecutive physical presses both register without lag.
       - Identical repeated signatures from the same control within
         `release_window_sec` (default 160 ms) are suppressed as release/duplicate
         echoes of the same physical press; once `release_window_sec` elapses
         (or the alternate state arrives), the next press executes immediately.
    2. Single-signature momentary controls (e.g. Submix emitting one signature per press):
       - Consecutive identical packets within `release_window_sec` (press + release
         pair) trigger once on the leading edge and ignore the trailing release.
       - Presses spaced >= `release_window_sec` apart each trigger cleanly.
    3. Device disconnect (`reset()`):
       - Clears all per-control timestamps, last signatures, and pending bounce
         state so reconnecting the mixer never carries stale event state.
    """

    def __init__(
        self,
        debounce_sec: float = BUTTON_DEBOUNCE_SEC,
        release_window_sec: float = SAME_SIG_RELEASE_WINDOW_SEC,
    ):
        self.debounce_sec = float(debounce_sec)
        self.release_window_sec = float(release_window_sec)
        self._last_trigger_ts = {}   # primary_key -> float timestamp
        self._last_trigger_sig = {}  # primary_key -> str signature

    def reset(self):
        self._last_trigger_ts.clear()
        self._last_trigger_sig.clear()

    def should_trigger(self, primary_key: str, sig: str, btn: dict, now: float) -> bool:
        if not sig or is_release_packet(sig):
            return False

        # Ignore unbound explicit release signature if configured on the binding
        release_sigs = {str(s).strip() for s in btn.get("release_sigs", []) if str(s).strip()}
        if sig in release_sigs:
            return False

        last_ts = self._last_trigger_ts.get(primary_key)
        last_sig = self._last_trigger_sig.get(primary_key)

        if last_ts is not None:
            elapsed = now - last_ts
            # 1. Hardware contact-bounce guard (applies even if signature flickers)
            if elapsed < self.debounce_sec:
                return False
            # 2. Same signature repeated within the press/release envelope of one press
            if sig == last_sig and elapsed < self.release_window_sec:
                return False

        self._last_trigger_ts[primary_key] = now
        self._last_trigger_sig[primary_key] = sig
        return True


def run_button(btn, cfg, last_vols, sig=""):
    act, tgt = resolve_button_step(btn, sig)
    scfg, mcfg = cfg["sliders"], cfg["muted"]
    if act == "toggle_slider_mute" and tgt in ("1", "2", "3", "4"):
        # If the hardware signature encodes an explicit binary state in byte 5
        # (0x01 = muted, 0x00 = live) AND both states were captured on this
        # control, align the target mute state directly to the hardware report
        # so software and hardware LEDs never invert out of step.
        state_sigs = [str(x).strip() for x in btn.get("state_sigs", []) if str(x).strip()]
        alt_sigs = [str(x).strip() for x in btn.get("alt_sigs", []) if str(x).strip()]
        all_known = set(state_sigs) | set(alt_sigs)
        parts = str(sig).split()
        if len(all_known) >= 2 and len(parts) >= 6 and parts[5] in ("00", "01"):
            new_state = (parts[5] == "01")
        else:
            new_state = not bool(mcfg.get(tgt, False))
        mcfg[tgt] = new_state
        save_config(cfg)
        apply_sliders([tgt], last_vols, mcfg, scfg, get_sink_inputs())
        sync_hardware_mute_led(tgt, new_state, cfg["buttons"])
    elif act == "set_slider_mute":
        # Format target: "<slider>:<0|1>"
        parts = tgt.split(":")
        if len(parts) == 2 and parts[0] in ("1", "2", "3", "4"):
            s_num, desired = parts[0], parts[1] == "1"
            mcfg[s_num] = desired
            save_config(cfg)
            apply_sliders([s_num], last_vols, mcfg, scfg, get_sink_inputs())
            sync_hardware_mute_led(s_num, desired, cfg["buttons"])
    elif act == "toggle_mic_mute":
        subprocess.Popen(["pactl", "set-source-mute", "@DEFAULT_SOURCE@", "toggle"])
    elif act == "toggle_master_mute":
        subprocess.Popen(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"])
    elif act == "set_sink" and tgt:
        subprocess.run(["pactl", "set-default-sink", tgt], check=False)
        for i in get_sink_inputs():
            subprocess.Popen(["pactl", "move-sink-input", i["id"], tgt])
    elif act == "cycle_submix":
        next_index = resolve_submix_position(btn, cfg, sig)
        switch_submix_output(cfg, next_index)
    elif act == "play_sound" and tgt and os.path.isfile(os.path.expanduser(tgt)):
        sf = os.path.expanduser(tgt)
        try:
            subprocess.Popen(["pw-play", sf], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            subprocess.Popen(["paplay", sf], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif act == "load_profile" and tgt:
        pp = os.path.expanduser(f"~/.config/maono-g3/profiles/{tgt}.json")
        if os.path.isfile(pp):
            try:
                with open(pp, encoding="utf-8") as f:
                    prof = json.load(f)
                cfg["sliders"] = prof.get("sliders", cfg["sliders"])
                save_config(cfg)
            except Exception:
                pass
    elif act == "run_cmd" and tgt:
        subprocess.Popen(tgt, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def sig_of(data):
    if len(data) >= 6 and data[0] == 0xC4 and 6 <= data[1] <= 62:
        return " ".join(f"{b:02X}" for b in data[2 : data[1] - 2])
    return " ".join(f"{b:02X}" for b in bytes(data).rstrip(b"\x00"))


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


def find_btn(sig, btns):
    if sig in btns:
        return sig, btns[sig]
    for k, v in btns.items():
        if sig in v.get("alt_sigs", []) or sig in v.get("state_sigs", []):
            return k, v
    return None, None


def reset_stale_disconnect_state(last_vols, known_ids, btn_processor):
    """Clear transient HID/stream state when the Maono G3 disconnects."""
    last_vols.clear()
    known_ids.clear()
    btn_processor.reset()
    try:
        cfg = load_config()
        if any(bool(v) for v in cfg.get("muted", {}).values()):
            cfg["muted"] = {"1": False, "2": False, "3": False, "4": False}
            save_config(cfg)
    except Exception:
        pass


def main():
    write_runtime_metadata()
    atexit.register(cleanup_runtime_metadata)
    signal.signal(signal.SIGTERM, _handle_exit_signal)
    signal.signal(signal.SIGINT, _handle_exit_signal)

    last_vols, known_ids, last_mt = load_saved_vols(), set(), 0.0
    last_output_knob = None
    last_noise_reduction = None
    last_direct_monitor = None
    btn_processor = ButtonEventProcessor()
    while True:
        write_runtime_metadata()
        dev = find_hidraw()
        if not dev:
            reset_stale_disconnect_state(last_vols, known_ids, btn_processor)
            time.sleep(1.0)
            continue
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            reset_stale_disconnect_state(last_vols, known_ids, btn_processor)
            time.sleep(1.0)
            continue
        # Reset transient button tracking on every fresh device open
        btn_processor.reset()
        try:
            init_cfg = load_config()
            hw_rgb_cfg = normalize_hw_rgb_config(init_cfg.get("hw_rgb"))
            if hw_rgb_cfg.get("auto_apply", True):
                apply_hw_rgb_config(hw_rgb_cfg, dev_path=dev)
        except Exception:
            pass
        try:
            while True:
                r, _, _ = select.select([fd], [], [], 0.05)
                cfg = load_config()
                scfg, mcfg, bcfg = cfg["sliders"], cfg["muted"], cfg["buttons"]
                try:
                    mt = os.path.getmtime(CONFIG_PATH)
                except OSError:
                    mt = 0.0

                if r:
                    chg, btn_sigs, knob_chg = {}, [], False
                    while True:
                        try:
                            data = os.read(fd, 64)
                        except BlockingIOError:
                            break
                        if not data:
                            raise OSError("EOF")
                        if is_slider_pkt(data):
                            end = min(data[1] - 2, len(data) - 3)
                            for i in range(5, end, 4):
                                c = data[i]
                                if c in SLIDER_IDS and data[i + 1] == 0x20:
                                    sn, val = SLIDER_IDS[c], data[i + 2]
                                    if last_vols.get(sn) != val:
                                        last_vols[sn] = val
                                        chg[sn] = val
                        else:
                            knob_val = parse_output_knob_pkt(data)
                            if knob_val is not None:
                                if knob_val != last_output_knob:
                                    last_output_knob = knob_val
                                    knob_chg = True
                            else:
                                nr_val = parse_noise_reduction_pkt(data)
                                if nr_val is not None and nr_val != last_noise_reduction:
                                    last_noise_reduction = nr_val
                                    knob_chg = True
                                dm_val = parse_direct_monitor_pkt(data)
                                if dm_val is not None and dm_val != last_direct_monitor:
                                    last_direct_monitor = dm_val
                                    knob_chg = True
                                s = sig_of(data)
                                if s:
                                    btn_sigs.append(s)
                    if chg:
                        save_vols(
                            last_vols,
                            output_knob=last_output_knob,
                            noise_reduction=last_noise_reduction,
                            direct_monitor=last_direct_monitor,
                        )
                        inps = get_sink_inputs()
                        known_ids = {i["id"] for i in inps}
                        apply_sliders(list(chg.keys()), last_vols, mcfg, scfg, inps)
                    elif knob_chg:
                        save_vols(
                            last_vols,
                            output_knob=last_output_knob,
                            noise_reduction=last_noise_reduction,
                            direct_monitor=last_direct_monitor,
                        )
                    for s in btn_sigs:
                        pk, bnd = find_btn(s, bcfg)
                        if bnd and btn_processor.should_trigger(pk, s, bnd, time.monotonic()):
                            if "submix" in str(bnd.get("label", "")).lower() and bnd.get("action") != "cycle_submix":
                                bnd = dict(bnd, action="cycle_submix")
                            run_button(bnd, cfg, last_vols, s)
                else:
                    inps = get_sink_inputs()
                    cids = {i["id"] for i in inps}
                    if mt != last_mt:
                        last_mt = mt
                        apply_sliders(["1", "2", "3", "4"], last_vols, mcfg, scfg, inps)
                    else:
                        nids = cids - known_ids
                        if nids:
                            ninps = [i for i in inps if i["id"] in nids]
                            apply_sliders(["1", "2", "3", "4"], last_vols, mcfg, scfg, ninps)
                    known_ids = cids
        except OSError:
            pass
        finally:
            os.close(fd)
            reset_stale_disconnect_state(last_vols, known_ids, btn_processor)
            time.sleep(0.5)


if __name__ == "__main__":
    main()
