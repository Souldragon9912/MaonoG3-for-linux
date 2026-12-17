#!/usr/bin/env python3
"""Maono G3 Manager - standalone-ready installer, GitHub updater, notifier, rollback tool, and diagnostics."""
from __future__ import annotations

import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Repository configuration — set DEFAULT_GITHUB_OWNER once your repo is live
# so new users can download solely manager.py and install/update from GitHub.
# ---------------------------------------------------------------------------
DEFAULT_GITHUB_OWNER = "Souldragon9912"
DEFAULT_GITHUB_REPO = "MaonoG3-for-linux"
GITHUB_API_VERSION = "2026-03-10"

APP_NAME = "Maono G3 Manager"
TARGET_HID_ID = "0003:0000352F:00000010"
UDEV_RULE_FILENAME = "70-maono-g3.rules"
UDEV_RULE_PATH = Path("/etc/udev/rules.d") / UDEV_RULE_FILENAME
UDEV_RULE_CONTENT = (
    '# Maono G3 Audio Mixer USB HID permissions (VID 352f / PID 0010)\n'
    'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="352f", '
    'ATTRS{idProduct}=="0010", MODE="0660", GROUP="plugdev", TAG+="uaccess"\n'
)

ROOT = Path(__file__).resolve().parent
INSTALLED_ROOT = Path.home() / ".local/share/maono-g3"

# Allow running either from the repo, from ~/.local/share/maono-g3, or as a
# completely standalone single-file manager.py download on a fresh Linux PC.
STANDALONE_MODE = False
for _candidate_root in (ROOT, INSTALLED_ROOT):
    if (_candidate_root / "app" / "maintenance.py").is_file():
        if str(_candidate_root) not in sys.path:
            sys.path.insert(0, str(_candidate_root))
        break


def _fallback_read_version_file(version_file: Path) -> Optional[str]:
    try:
        if version_file.is_file():
            txt = version_file.read_text(encoding="utf-8").strip()
            if txt:
                return txt
    except OSError:
        pass
    return None


def _fallback_parse_version_key(version: Optional[str]) -> Optional[Tuple[int, int, int, int, int]]:
    if not version:
        return None
    m = re.match(r"^\s*v?(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)(\d*))?\s*$", str(version), re.IGNORECASE)
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_kind = (m.group(4) or "").lower()
    pre_num = int(m.group(5)) if m.group(5) else 0
    rank_map = {"": 3, "rc": 2, "beta": 1, "alpha": 0}
    return (major, minor, patch, rank_map.get(pre_kind, 0), pre_num)


def _fallback_compare_versions(version_a: Optional[str], version_b: Optional[str]) -> Optional[int]:
    ka = _fallback_parse_version_key(version_a)
    kb = _fallback_parse_version_key(version_b)
    if ka is None or kb is None:
        return None
    return 1 if ka > kb else (-1 if ka < kb else 0)


try:
    from app.maintenance import (
        InstallPaths,
        backup_existing,
        clean_reinstall,
        collect_diagnostics,
        compare_versions,
        complete_uninstall,
        control_daemon_service,
        delete_backup_snapshot,
        get_daemon_autostart_enabled,
        get_daemon_logs,
        get_runtime_status,
        install_udev_rule,
        is_udev_rule_installed,
        is_update_timer_enabled,
        list_rollback_versions,
        plan_clean_reinstall,
        prune_old_backups,
        repair_installation,
        rollback_to_backup,
        set_daemon_autostart,
        set_update_checker_timer,
    )
    from app.version import get_version, read_version_file
except ImportError:
    STANDALONE_MODE = True
    read_version_file = _fallback_read_version_file
    compare_versions = _fallback_compare_versions

    def get_version(search_roots=None) -> str:
        if search_roots:
            for r in search_roots:
                p = Path(r)
                v = read_version_file(p / "VERSION" if p.is_dir() else p)
                if v:
                    return v
        return read_version_file(INSTALLED_ROOT / "VERSION") or "standalone"

    @dataclass
    class InstallPaths:
        home: Path = field(default_factory=Path.home)

        @property
        def install_root(self) -> Path:
            return self.home / ".local/share/maono-g3"

        @property
        def app_root(self) -> Path:
            return self.install_root / "app"

        @property
        def config_root(self) -> Path:
            return self.home / ".config/maono-g3"

        @property
        def backup_root(self) -> Path:
            return self.home / ".local/share/maono-g3-backups"

        @property
        def bin_root(self) -> Path:
            return self.home / ".local/bin"

        @property
        def applications_root(self) -> Path:
            return self.home / ".local/share/applications"

        @property
        def systemd_root(self) -> Path:
            return self.home / ".config/systemd/user"

        @property
        def icons_root(self) -> Path:
            return self.home / ".local/share/icons"

        @property
        def repo_settings_path(self) -> Path:
            return self.config_root / "manager.json"

        @property
        def service_path(self) -> Path:
            return self.systemd_root / "maono-g3-mixer.service"

    def is_udev_rule_installed(rule_path: Path = UDEV_RULE_PATH) -> bool:
        try:
            if not rule_path.is_file():
                return False
            t = rule_path.read_text(encoding="utf-8", errors="ignore").lower()
            return ("352f" in t) and ("0010" in t) and ("uaccess" in t or "0666" in t)
        except OSError:
            return False

    def install_udev_rule(rule_path: Path = UDEV_RULE_PATH, force: bool = False, **_kw) -> Tuple[bool, str]:
        if not force and is_udev_rule_installed(rule_path):
            return True, f"Persistent USB HID udev rule already installed at {rule_path}."
        if not shutil.which("pkexec"):
            return False, "pkexec not found; install 70-maono-g3.rules manually with sudo."
        tmp = None
        try:
            with tempfile.NamedTemporaryFile("w", prefix="maono-g3-udev-", suffix=".rules", delete=False, encoding="utf-8") as tf:
                tf.write(UDEV_RULE_CONTENT)
                tmp = Path(tf.name)
            os.chmod(tmp, 0o644)
            res = subprocess.run(
                [
                    "pkexec", "sh", "-c",
                    'install -D -m 0644 "$1" "$2" && udevadm control --reload-rules && udevadm trigger --subsystem-match=hidraw',
                    "--", str(tmp), str(rule_path),
                ],
                text=True, capture_output=True, check=False,
            )
            if res.returncode == 0:
                return True, f"Installed persistent USB permissions at {rule_path} and reloaded udev."
            if res.returncode in (126, 127):
                return False, "Administrator authentication cancelled."
            return False, (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def _standalone_hid_devices() -> List[Dict[str, object]]:
        devs = []
        for ue in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
            try:
                if TARGET_HID_ID in Path(ue).read_text(encoding="utf-8", errors="ignore"):
                    node = Path("/dev") / Path(ue).parents[1].name
                    devs.append({
                        "node": str(node),
                        "readable": os.access(node, os.R_OK) if node.exists() else False,
                        "writable": os.access(node, os.W_OK) if node.exists() else False,
                    })
            except OSError:
                pass
        return devs

    def get_runtime_status(paths: InstallPaths, source_root: Optional[Path] = None, **_kw) -> Dict[str, object]:
        src_ver = read_version_file(Path(source_root) / "VERSION") if source_root else None
        inst_ver = read_version_file(paths.install_root / "VERSION") or "Not installed"
        devs = _standalone_hid_devices()
        res = subprocess.run(["systemctl", "--user", "is-active", "maono-g3-mixer.service"], text=True, capture_output=True, check=False)
        sd_state = (res.stdout or res.stderr or "inactive").strip()
        return {
            "source_version": src_ver,
            "installed_version": inst_ver,
            "running_daemon_version": inst_ver if sd_state == "active" else "Not running",
            "version_mismatch": False,
            "daemon_pids": [],
            "control_suite_pids": [],
            "manager_pids": [os.getpid()],
            "install_dir": str(paths.install_root),
            "suite_executable": str(paths.app_root / "control_suite.py"),
            "daemon_executable": str(paths.app_root / "daemon.py"),
            "daemon_status": f"Running ({sd_state})" if sd_state == "active" else f"Stopped ({sd_state})",
            "systemd_state": sd_state,
            "usb_connected": bool(devs),
            "hid_devices": devs,
            "udev_rule_installed": is_udev_rule_installed(),
        }

    def collect_diagnostics(paths: InstallPaths, source_root: Optional[Path] = None, **_kw):
        st = get_runtime_status(paths, source_root=source_root)
        lines = [
            "Maono G3 Diagnostics (Standalone Manager Bootstrap)",
            f"Installed Version: {st['installed_version']}",
            f"Daemon Status:     {st['daemon_status']}",
            f"USB Connected:     {st['usb_connected']} ({st['hid_devices']})",
            f"udev Rule:         {'Installed' if st['udev_rule_installed'] else 'Missing'}",
        ]
        return lines, "\n".join(lines)

    def list_rollback_versions(paths: InstallPaths) -> List[Dict[str, object]]:
        return []

    def get_daemon_autostart_enabled(**_kw) -> bool:
        res = subprocess.run(["systemctl", "--user", "is-enabled", "maono-g3-mixer.service"], text=True, capture_output=True, check=False)
        return (res.stdout or "").strip().lower() in ("enabled", "static")

    def set_daemon_autostart(enabled: bool, **_kw) -> Tuple[bool, str]:
        res = subprocess.run(["systemctl", "--user", "enable" if enabled else "disable", "maono-g3-mixer.service"], text=True, capture_output=True, check=False)
        return res.returncode == 0, (res.stderr or res.stdout or "Updated").strip()

    def control_daemon_service(action: str, **_kw) -> Tuple[bool, str]:
        res = subprocess.run(["systemctl", "--user", action, "maono-g3-mixer.service"], text=True, capture_output=True, check=False)
        return res.returncode == 0, (res.stderr or res.stdout or f"Daemon {action} done.").strip()

    def get_daemon_logs(lines: int = 80, **_kw) -> str:
        res = subprocess.run(["journalctl", "--user", "-u", "maono-g3-mixer.service", "-n", str(lines), "--no-pager"], text=True, capture_output=True, check=False)
        return (res.stdout or res.stderr or "No logs available.").strip()

    def is_update_timer_enabled(paths: InstallPaths, **_kw) -> bool:
        return (paths.systemd_root / "maono-g3-update-check.timer").is_file()

    def set_update_checker_timer(paths: InstallPaths, enabled: bool, **_kw) -> Tuple[bool, str]:
        return False, "Install Maono G3 from GitHub first to enable the background update timer."

    def backup_existing(*_a, **_kw):
        return None

    def plan_clean_reinstall(*_a, **_kw):
        raise RuntimeError("Install Maono G3 from GitHub first (standalone bootstrap mode).")

    def clean_reinstall(*_a, **_kw):
        raise RuntimeError("Use Install from GitHub to bootstrap from a downloaded release.")

    def repair_installation(*_a, **_kw):
        raise RuntimeError("Use Install from GitHub to bootstrap from a downloaded release.")

    def complete_uninstall(*_a, **_kw):
        raise RuntimeError("Nothing installed to uninstall in standalone bootstrap mode.")

    def rollback_to_backup(*_a, **_kw):
        raise RuntimeError("No local snapshots available in standalone bootstrap mode.")

    def delete_backup_snapshot(*_a, **_kw):
        return False

    def prune_old_backups(*_a, **_kw):
        return []


PATHS = InstallPaths()
ICON_PATH = PATHS.icons_root / "maono-g3.png"
SVG_ICON_PATH = PATHS.icons_root / "maono-g3.svg"


def run(args, check=False):
    return subprocess.run(args, text=True, capture_output=True, check=check)


def has_local_source_package(path: Optional[Path]) -> bool:
    if not path:
        return False
    p = Path(path)
    return (
        (p / "app" / "control_suite.py").is_file()
        and (p / "app" / "daemon.py").is_file()
        and (p / "app" / "maintenance.py").is_file()
    )


def find_project_root(path: Path) -> Path:
    if has_local_source_package(path):
        return path
    for candidate in path.rglob("control_suite.py"):
        parent = candidate.parent.parent
        if has_local_source_package(parent):
            return parent
    raise RuntimeError("The folder or archive does not contain app/control_suite.py, app/daemon.py, and app/maintenance.py.")


def _load_source_maintenance_module(source_root: Path):
    """Load app/maintenance.py directly from an extracted/local source package (enables standalone single-file install)."""
    maint_file = Path(source_root) / "app" / "maintenance.py"
    app_dir = str(Path(source_root) / "app")
    src_str = str(Path(source_root))
    for p in (app_dir, src_str):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location("maono_g3_bootstrap_maintenance", maint_file)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load installer module from {maint_file}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["maono_g3_bootstrap_maintenance"] = mod
    spec.loader.exec_module(mod)
    return mod


def execute_install_from_source(source_root: Path, paths: InstallPaths, mode: str = "clean", reset_config: bool = False):
    """Run clean_reinstall or repair_installation, dynamically loading maintenance.py if running standalone."""
    if not STANDALONE_MODE:
        if mode == "clean":
            return clean_reinstall(source_root, paths, reset_config=reset_config)
        return repair_installation(source_root, paths)
    mod = _load_source_maintenance_module(source_root)
    target_paths = mod.InstallPaths(home=paths.home)
    if mode == "clean":
        return mod.clean_reinstall(source_root, target_paths, reset_config=reset_config)
    return mod.repair_installation(source_root, target_paths)


def _github_headers() -> Dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": "Maono-G3-Manager",
    }


def github_latest(owner: str, repo: str) -> dict:
    url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    req = urllib.request.Request(url, headers=_github_headers())
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(
                f"No published release found for {owner}/{repo} yet (HTTP 404). "
                "Create a Release on GitHub once your repository is ready."
            ) from exc
        raise RuntimeError(f"GitHub API error (HTTP {exc.code}): {exc.reason}") from exc


def download_release(owner: str, repo: str, release: dict, target: Path) -> None:
    assets = release.get("assets", []) or []
    preferred = next(
        (
            a for a in assets
            if str(a.get("name", "")).lower().endswith(".zip")
            and "maono-g3" in str(a.get("name", "")).lower()
        ),
        None,
    )
    url = preferred.get("browser_download_url") if preferred else release.get("zipball_url")
    if not url:
        raise RuntimeError("No downloadable release archive was provided by GitHub.")
    req = urllib.request.Request(url, headers={"User-Agent": "Maono-G3-Manager"})
    with urllib.request.urlopen(req, timeout=60) as response, target.open("wb") as out:
        shutil.copyfileobj(response, out)


def normalize_release_tag(tag_name: str) -> str:
    return str(tag_name or "").strip().lstrip("vV")


def load_settings(paths: InstallPaths = PATHS) -> Dict[str, object]:
    defaults: Dict[str, object] = {
        "owner": DEFAULT_GITHUB_OWNER,
        "repo": DEFAULT_GITHUB_REPO,
        "local_source": "",
        "auto_check_updates": True,
        "last_notified_tag": "",
    }
    try:
        data = json.loads(paths.repo_settings_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            owner = str(data.get("owner", "")).strip() or DEFAULT_GITHUB_OWNER
            repo = str(data.get("repo", "")).strip() or DEFAULT_GITHUB_REPO
            defaults["owner"] = owner
            defaults["repo"] = repo
            defaults["local_source"] = str(data.get("local_source", "")).strip()
            defaults["auto_check_updates"] = bool(data.get("auto_check_updates", True))
            defaults["last_notified_tag"] = str(data.get("last_notified_tag", "")).strip()
    except Exception:
        pass
    return defaults


def save_settings(
    owner: str,
    repo: str,
    local_source: str = "",
    auto_check_updates: bool = True,
    last_notified_tag: Optional[str] = None,
    paths: InstallPaths = PATHS,
) -> None:
    existing = load_settings(paths)
    tag_val = existing["last_notified_tag"] if last_notified_tag is None else str(last_notified_tag).strip()
    payload = {
        "owner": str(owner).strip(),
        "repo": str(repo).strip(),
        "local_source": str(local_source).strip(),
        "auto_check_updates": bool(auto_check_updates),
        "last_notified_tag": tag_val,
    }
    paths.config_root.mkdir(parents=True, exist_ok=True)
    paths.repo_settings_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def send_desktop_notification(title: str, body: str) -> bool:
    """Send a native Linux desktop notification via notify-send when available."""
    if not shutil.which("notify-send"):
        return False
    cmd = ["notify-send", "--app-name", APP_NAME]
    if ICON_PATH.is_file():
        cmd.extend(["-i", str(ICON_PATH)])
    elif SVG_ICON_PATH.is_file():
        cmd.extend(["-i", str(SVG_ICON_PATH)])
    cmd.extend([title, body])
    try:
        res = subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return res.returncode == 0
    except OSError:
        return False


def describe_update_state(installed_ver: str, available_ver: Optional[str]) -> Tuple[str, str]:
    """Return (state_code, human_label) comparing available_ver against installed_ver."""
    if not available_ver:
        return "unknown", "No release source configured yet"
    clean_avail = normalize_release_tag(available_ver)
    if not installed_ver or installed_ver == "Not installed" or installed_ver.startswith("Unknown"):
        return "not_installed", f"Ready to install v{clean_avail}"
    cmp_val = compare_versions(clean_avail, installed_ver)
    if cmp_val is None:
        if clean_avail != installed_ver:
            return "update_available", f"New version available ({installed_ver} → {clean_avail})"
        return "up_to_date", f"Up to date (v{installed_ver})"
    if cmp_val > 0:
        return "update_available", f"Update available: v{installed_ver} → v{clean_avail}"
    if cmp_val == 0:
        return "up_to_date", f"Up to date (v{installed_ver})"
    return "older_source", f"Available v{clean_avail} is older than installed v{installed_ver}"


def run_headless_update_check(paths: InstallPaths = PATHS, force_notify: bool = False) -> int:
    """Background CLI entrypoint (`--check-updates-notify`): check GitHub and notify desktop if newer."""
    cfg = load_settings(paths)
    owner, repo = str(cfg["owner"]).strip(), str(cfg["repo"]).strip()
    if not owner or not repo:
        return 0
    try:
        release = github_latest(owner, repo)
    except Exception:
        return 0

    tag_raw = str(release.get("tag_name", "")).strip()
    latest_ver = normalize_release_tag(tag_raw)
    if not latest_ver:
        return 0

    installed_ver = read_version_file(paths.install_root / "VERSION") or "Not installed"
    state_code, _label = describe_update_state(installed_ver, latest_ver)
    if state_code == "update_available":
        if force_notify or str(cfg.get("last_notified_tag", "")) != latest_ver:
            send_desktop_notification(
                f"Maono G3 Update Available (v{latest_ver})",
                f"Installed: v{installed_ver} → New release v{latest_ver} is ready in Maono G3 Manager.",
            )
            save_settings(
                owner,
                repo,
                str(cfg.get("local_source", "")),
                bool(cfg.get("auto_check_updates", True)),
                last_notified_tag=latest_ver,
                paths=paths,
            )
    return 0


# Fast headless exit before importing PyQt6 (saves RAM for background timer runs)
if __name__ == "__main__" and "--check-updates-notify" in sys.argv[1:]:
    raise SystemExit(run_headless_update_check(PATHS, force_notify="--force-notify" in sys.argv[1:]))


from PyQt6.QtCore import QPointF, QRectF, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QStackedWidget,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

try:
    from PyQt6.QtNetwork import QLocalServer, QLocalSocket
    HAS_QT_NETWORK = True
except ImportError:
    HAS_QT_NETWORK = False

DARK_STYLE = """
QWidget { background: #0d0d0d; color: #f8fafc; font-size: 9.5pt; }
QDialog { background: #0d0d0d; color: #f8fafc; }
QTabWidget::pane { border: 1px solid #333022; background: #171717; border-radius: 8px; padding: 6px; }
QTabBar::tab { background: #101010; color: #a1a1aa; padding: 9px 18px; margin-right: 4px; border-top-left-radius: 7px; border-top-right-radius: 7px; font-weight: 600; }
QTabBar::tab:hover { color: #f8fafc; }
QTabBar::tab:selected { background: #171717; color: #facc15; border-bottom: 2px solid #facc15; }
QGroupBox { border: 1px solid #333022; border-radius: 9px; margin-top: 14px; padding: 14px 12px 12px 12px; background: #171717; font-weight: bold; }
QGroupBox::title { color: #facc15; subcontrol-origin: margin; left: 12px; padding: 0 6px; }
QFrame#card { background: #131418; border: 1px solid #333022; border-radius: 9px; }
QFrame#updateAlert { background: #221d0c; border: 1px solid #facc15; border-radius: 8px; }
QPushButton { background: #101010; color: #f8fafc; border: 1px solid #443b1c; border-radius: 6px; padding: 7px 13px; font-weight: 600; }
QPushButton:hover { border-color: #facc15; color: #facc15; }
QPushButton:pressed { background: #1f1d14; }
QPushButton:disabled { color: #52525b; border-color: #27272a; background: #0f0f12; }
QPushButton#primary { background: #facc15; border-color: #facc15; color: #111111; font-weight: bold; }
QPushButton#primary:hover { background: #fde047; border-color: #fde047; color: #111111; }
QPushButton#primary:disabled { background: #4b4322; border-color: #4b4322; color: #a1a1aa; }
QPushButton#danger { background: #7f1d1d; border-color: #ef4444; color: #fecaca; font-weight: bold; }
QPushButton#danger:hover { background: #991b1b; border-color: #f87171; color: #ffffff; }
QPushButton#smallBtn { padding: 4px 10px; font-size: 8.5pt; }
QComboBox, QLineEdit, QTextEdit { background: #101010; border: 1px solid #333022; border-radius: 6px; padding: 6px 8px; }
QComboBox:focus, QLineEdit:focus, QTextEdit:focus { border-color: #facc15; }
QCheckBox, QRadioButton { spacing: 8px; background: transparent; }
QLabel { background: transparent; }
QLabel#muted { color: #a1a1aa; font-size: 9pt; }
QProgressBar { border: 1px solid #333022; border-radius: 6px; background: #101010; text-align: center; color: #f8fafc; font-weight: bold; min-height: 20px; }
QProgressBar::chunk { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #eab308, stop:1 #facc15); border-radius: 5px; }
QScrollArea { background: transparent; border: none; }
QScrollBar:vertical { background: #101010; width: 9px; margin: 2px; border-radius: 4px; }
QScrollBar::handle:vertical { background: #3f3a26; min-height: 24px; border-radius: 4px; }
QScrollBar::handle:vertical:hover { background: #facc15; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
"""


class StatusCard(QFrame):
    """Compact Gold & Obsidian status card with colored status dot, title, detail text, and optional actions."""

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self.dot_lbl = QLabel("●")
        self.dot_lbl.setStyleSheet("color: #71717a; font-size: 11pt;")
        self.title_lbl = QLabel(title)
        self.title_lbl.setStyleSheet("color: #facc15; font-weight: bold; font-size: 9.5pt;")
        self.badge_lbl = QLabel("")
        self.badge_lbl.setStyleSheet("color: #a1a1aa; font-size: 8.5pt; font-weight: 600;")
        hdr.addWidget(self.dot_lbl)
        hdr.addWidget(self.title_lbl)
        hdr.addStretch()
        hdr.addWidget(self.badge_lbl)
        lay.addLayout(hdr)

        self.detail_lbl = QLabel("")
        self.detail_lbl.setWordWrap(True)
        self.detail_lbl.setStyleSheet("color: #e4e4e7; font-size: 9pt; line-height: 1.35;")
        lay.addWidget(self.detail_lbl)

        self.footer_layout = QHBoxLayout()
        self.footer_layout.setSpacing(6)
        lay.addLayout(self.footer_layout)

    def set_status(self, level: str, badge: str, detail: str):
        colors = {
            "ok": "#4ade80",
            "warn": "#facc15",
            "error": "#f87171",
            "idle": "#71717a",
        }
        col = colors.get(level, "#71717a")
        self.dot_lbl.setStyleSheet(f"color: {col}; font-size: 11pt;")
        self.badge_lbl.setText(badge)
        self.badge_lbl.setStyleSheet(f"color: {col}; font-size: 8.5pt; font-weight: bold;")
        self.detail_lbl.setText(detail)


class UpdateCheckWorker(QThread):
    """Checks GitHub Releases API in the background without blocking the UI."""

    result_ready = pyqtSignal(bool, dict, str)  # ok, release_dict, error_msg

    def __init__(self, owner: str, repo: str):
        super().__init__()
        self.owner = owner
        self.repo = repo

    def run(self):
        try:
            release = github_latest(self.owner, self.repo)
            self.result_ready.emit(True, release, "")
        except Exception as exc:
            self.result_ready.emit(False, {}, str(exc))


class WizardHeaderBanner(QWidget):
    """Gold & Obsidian wizard header displaying Maono emblem, target version, and active step pills."""

    STEPS = ("1. Welcome", "2. Options", "3. Installing", "4. Complete")

    def __init__(self, subtitle_tag: str, parent=None):
        super().__init__(parent)
        self.subtitle_tag = str(subtitle_tag)
        self.current_step = 0
        self.setFixedHeight(96)

    def set_step(self, step_idx: int):
        self.current_step = max(0, min(len(self.STEPS) - 1, int(step_idx)))
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = float(self.width()), float(self.height())

            bg = QLinearGradient(0.0, 0.0, w, h)
            bg.setColorAt(0.0, QColor("#171717"))
            bg.setColorAt(1.0, QColor("#11100b"))
            p.fillRect(self.rect(), bg)

            p.setPen(QPen(QColor("#333022"), 1.0))
            p.drawLine(QPointF(0, h - 1), QPointF(w, h - 1))

            ex, ey = 36.0, 34.0
            p.setBrush(QBrush(QColor("#101010")))
            p.setPen(QPen(QColor("#facc15"), 2.0))
            p.drawEllipse(QPointF(ex, ey), 20.0, 20.0)

            path = QPainterPath()
            path.moveTo(ex - 10, ey + 7)
            path.lineTo(ex - 4, ey - 7)
            path.lineTo(ex - 4, ey + 7)
            path.lineTo(ex + 2, ey - 2)
            path.lineTo(ex + 2, ey + 7)
            path.lineTo(ex + 8, ey + 2)
            path.lineTo(ex + 8, ey + 7)
            p.setPen(QPen(QColor("#facc15"), 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(path)

            p.setPen(QPen(QColor("#facc15")))
            p.setFont(QFont("Sans", 13, QFont.Weight.Bold))
            p.drawText(QRectF(68, 12, w - 84, 24), Qt.AlignmentFlag.AlignVCenter, f"MAONO G3 SETUP WIZARD · {self.subtitle_tag}")

            p.setPen(QPen(QColor("#a1a1aa")))
            p.setFont(QFont("Sans", 8))
            p.drawText(
                QRectF(68, 34, w - 84, 18),
                Qt.AlignmentFlag.AlignVCenter,
                "Linux Hardware Control Suite, Background Mixer Daemon & Persistent USB Permissions",
            )

            pill_y = 60.0
            pill_h = 24.0
            gap = 8.0
            usable_w = w - 32.0
            pill_w = (usable_w - gap * (len(self.STEPS) - 1)) / len(self.STEPS)
            for idx, label in enumerate(self.STEPS):
                px = 16.0 + idx * (pill_w + gap)
                rect = QRectF(px, pill_y, pill_w, pill_h)
                if idx == self.current_step:
                    p.setBrush(QBrush(QColor("#facc15")))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawRoundedRect(rect, 5.0, 5.0)
                    p.setPen(QPen(QColor("#090b0e")))
                    p.setFont(QFont("Sans", 8, QFont.Weight.Bold))
                elif idx < self.current_step:
                    p.setBrush(QBrush(QColor("#1e291e")))
                    p.setPen(QPen(QColor("#4ade80"), 1.0))
                    p.drawRoundedRect(rect, 5.0, 5.0)
                    p.setPen(QPen(QColor("#4ade80")))
                    p.setFont(QFont("Sans", 8, QFont.Weight.Bold))
                else:
                    p.setBrush(QBrush(QColor("#101010")))
                    p.setPen(QPen(QColor("#2c2a20"), 1.0))
                    p.drawRoundedRect(rect, 5.0, 5.0)
                    p.setPen(QPen(QColor("#71717a")))
                    p.setFont(QFont("Sans", 8))
                prefix = "✓ " if idx < self.current_step else ""
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, prefix + label)
        finally:
            p.end()


class InstallWorkerThread(QThread):
    """Runs GitHub download or local install, optional udev setup, and verification off the UI thread."""

    progress = pyqtSignal(int, str, str)
    completed = pyqtSignal(bool, dict)

    def __init__(
        self,
        paths: InstallPaths,
        source_kind: str = "github",  # "github" or "local"
        local_source: Optional[Path] = None,
        github_owner: str = "",
        github_repo: str = "",
        mode: str = "clean",
        reset_config: bool = False,
        setup_udev: bool = True,
    ):
        super().__init__()
        self.paths = paths
        self.source_kind = source_kind
        self.local_source = local_source
        self.github_owner = github_owner
        self.github_repo = github_repo
        self.mode = mode
        self.reset_config = reset_config
        self.setup_udev = setup_udev

    def run(self):
        summary = {
            "app_ok": False,
            "app_message": "",
            "udev_attempted": False,
            "udev_ok": is_udev_rule_installed(),
            "udev_message": "",
            "backup_path": "",
            "installed_version": "",
            "daemon_status": "",
        }
        tmp_dir_obj = None
        try:
            if self.source_kind == "github":
                if not self.github_owner or not self.github_repo:
                    raise RuntimeError("GitHub owner and repository must be configured before installing from GitHub.")
                self.progress.emit(10, "Checking latest GitHub release...", f"Querying github.com/{self.github_owner}/{self.github_repo}/releases/latest ...")
                release = github_latest(self.github_owner, self.github_repo)
                tag = release.get("tag_name") or "latest"
                tmp_dir_obj = tempfile.TemporaryDirectory(prefix="maono-g3-gh-")
                archive = Path(tmp_dir_obj.name) / "release.zip"
                self.progress.emit(22, f"Downloading release {tag} from GitHub...", f"Downloading {tag} archive...")
                download_release(self.github_owner, self.github_repo, release, archive)
                extracted = Path(tmp_dir_obj.name) / "source"
                extracted.mkdir()
                self.progress.emit(34, "Extracting release package...", "Unpacking downloaded release archive...")
                with zipfile.ZipFile(archive, "r") as zf:
                    zf.extractall(extracted)
                source_root = find_project_root(extracted)
            else:
                if not self.local_source or not has_local_source_package(self.local_source):
                    raise RuntimeError("Selected local source folder does not contain a valid Maono G3 package.")
                source_root = Path(self.local_source)
                self.progress.emit(20, "Preparing local source package...", f"Source: {source_root}")

            if self.mode == "clean":
                self.progress.emit(
                    45,
                    "Installing Maono G3 (Clean Update / Reinstall)...",
                    "Backing up previous version, updating files/launchers/service, and preserving config...",
                )
            else:
                self.progress.emit(
                    45,
                    "Installing / repairing Maono G3 files...",
                    "Updating application files, desktop entries, and systemd user service...",
                )

            result = execute_install_from_source(
                source_root,
                self.paths,
                mode=self.mode,
                reset_config=self.reset_config,
            )
            summary["app_ok"] = bool(result.success)
            summary["app_message"] = result.message or ("Successful" if result.success else "Failed")
            if getattr(result, "backup_path", None):
                summary["backup_path"] = str(result.backup_path)
                self.progress.emit(64, "Application installed.", f"Rollback snapshot saved: {result.backup_path}")
            else:
                self.progress.emit(64, "Application step finished.", f"Result: {summary['app_message']}")

            if not result.success:
                self.progress.emit(100, "Installation failed.", f"[ERROR] {summary['app_message']}")
                self.completed.emit(False, summary)
                return

            if self.setup_udev:
                summary["udev_attempted"] = True
                if is_udev_rule_installed():
                    summary["udev_ok"] = True
                    summary["udev_message"] = f"Already installed at {UDEV_RULE_PATH}."
                    self.progress.emit(80, "USB HID permissions verified.", f"[OK] {summary['udev_message']}")
                else:
                    self.progress.emit(
                        74,
                        "Installing persistent USB HID permissions (admin password prompt)...",
                        f"Installing {UDEV_RULE_PATH} via pkexec and reloading udev...",
                    )
                    u_ok, u_msg = install_udev_rule()
                    summary["udev_ok"] = u_ok
                    summary["udev_message"] = u_msg
                    tag_lbl = "[OK]" if u_ok else "[WARN]"
                    self.progress.emit(86, "USB permissions step finished.", f"{tag_lbl} {u_msg}")
                    if u_ok:
                        run(["systemctl", "--user", "restart", "maono-g3-mixer.service"], check=False)
            else:
                summary["udev_message"] = (
                    f"Already installed at {UDEV_RULE_PATH}."
                    if summary["udev_ok"]
                    else "Skipped by user choice."
                )

            self.progress.emit(95, "Verifying daemon & installation...", "Checking installed version and service state...")
            st = get_runtime_status(self.paths, source_root=source_root)
            summary["installed_version"] = st["installed_version"]
            summary["daemon_status"] = st["daemon_status"]
            self.progress.emit(
                100,
                "Installation complete!",
                f"[OK] Maono G3 v{st['installed_version']} installed · Daemon: {st['daemon_status']}",
            )
            self.completed.emit(True, summary)
        except Exception as exc:
            summary["app_ok"] = False
            summary["app_message"] = str(exc)
            self.progress.emit(100, "Installation failed.", f"[ERROR] {exc}")
            self.completed.emit(False, summary)
        finally:
            if tmp_dir_obj is not None:
                tmp_dir_obj.cleanup()


class InstallWizardDialog(QDialog):
    """Guided 4-step Setup Wizard supporting both GitHub Releases (standalone) and local source folders."""

    def __init__(
        self,
        paths: InstallPaths,
        local_source: Optional[Path],
        github_owner: str,
        github_repo: str,
        prefer_github: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.paths = paths
        self.local_source = local_source if has_local_source_package(local_source) else None
        self.github_owner = github_owner.strip()
        self.github_repo = github_repo.strip()
        self.prefer_github = bool(prefer_github) or (self.local_source is None)
        self.install_succeeded = False
        self.install_summary_data = {}
        self._worker = None

        tag_label = f"{self.github_owner}/{self.github_repo}" if (self.prefer_github and self.github_owner) else (
            f"v{read_version_file(self.local_source / 'VERSION')}" if self.local_source else "GitHub Installer"
        )

        self.setWindowTitle("Maono G3 Setup Wizard")
        self.setMinimumSize(650, 510)
        self.setStyleSheet(DARK_STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.banner = WizardHeaderBanner(tag_label, parent=self)
        root.addWidget(self.banner)

        content_wrap = QWidget()
        cw_lay = QVBoxLayout(content_wrap)
        cw_lay.setContentsMargins(18, 14, 18, 14)
        cw_lay.setSpacing(12)

        self.stack = QStackedWidget()
        cw_lay.addWidget(self.stack, 1)

        self._build_welcome_page()
        self._build_options_page()
        self._build_progress_page()
        self._build_finish_page()

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)

        self.back_btn = QPushButton("← Back")
        self.back_btn.clicked.connect(self._go_back)

        self.next_btn = QPushButton("Continue →")
        self.next_btn.setObjectName("primary")
        self.next_btn.clicked.connect(self._go_next)

        footer.addWidget(self.cancel_btn)
        footer.addStretch()
        footer.addWidget(self.back_btn)
        footer.addWidget(self.next_btn)
        cw_lay.addLayout(footer)
        root.addWidget(content_wrap, 1)

        self._refresh_preflight()
        self._set_page(0)

    def _build_welcome_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        intro = QLabel(
            "Welcome to the <b>Maono G3 Linux Setup Wizard</b>.<br>"
            "This wizard installs or updates the Maono G3 Control Suite, background PipeWire mixer daemon, "
            "application menu entries, and persistent USB HID permissions — saving an automatic rollback backup of any existing version."
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 12, 14, 12)
        cl.setSpacing(6)
        hdr = QLabel("System Preflight Check")
        hdr.setStyleSheet("color: #facc15; font-weight: bold;")
        cl.addWidget(hdr)
        self.preflight_lbl = QLabel("Scanning system...")
        self.preflight_lbl.setWordWrap(True)
        self.preflight_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.preflight_lbl.setStyleSheet("font-size: 9.2pt; line-height: 1.45;")
        cl.addWidget(self.preflight_lbl)
        lay.addWidget(card)
        lay.addStretch()
        self.stack.addWidget(page)

    def _build_options_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        src_group = QGroupBox("Package Source")
        sl = QVBoxLayout(src_group)
        sl.setSpacing(6)

        self.src_github_rb = QRadioButton("Download Latest Release from GitHub (Recommended)")
        gh_label = f"github.com/{self.github_owner}/{self.github_repo}" if self.github_owner else "Configure GitHub owner/repo in Updates & Rollback first"
        self.src_github_sub = QLabel(gh_label)
        self.src_github_sub.setObjectName("muted")
        self.src_github_sub.setContentsMargins(24, 0, 0, 2)

        self.src_local_rb = QRadioButton("Install from Local Source Folder")
        loc_ver = read_version_file(self.local_source / "VERSION") if self.local_source else None
        loc_label = f"{self.local_source} (v{loc_ver})" if self.local_source else "No local source folder selected"
        self.src_local_sub = QLabel(loc_label)
        self.src_local_sub.setObjectName("muted")
        self.src_local_sub.setContentsMargins(24, 0, 0, 0)

        self.src_btn_group = QButtonGroup(self)
        self.src_btn_group.addButton(self.src_github_rb)
        self.src_btn_group.addButton(self.src_local_rb)

        can_gh = bool(self.github_owner and self.github_repo)
        can_local = self.local_source is not None
        self.src_github_rb.setEnabled(can_gh)
        self.src_local_rb.setEnabled(can_local)
        if self.prefer_github and can_gh:
            self.src_github_rb.setChecked(True)
        elif can_local:
            self.src_local_rb.setChecked(True)
        else:
            self.src_github_rb.setChecked(True)

        sl.addWidget(self.src_github_rb)
        sl.addWidget(self.src_github_sub)
        sl.addWidget(self.src_local_rb)
        sl.addWidget(self.src_local_sub)
        lay.addWidget(src_group)

        mode_group = QGroupBox("Installation Mode & Permissions")
        ml = QVBoxLayout(mode_group)
        ml.setSpacing(6)

        self.mode_clean_rb = QRadioButton("Clean Install / Update (Recommended — creates rollback snapshot, preserves config)")
        self.mode_clean_rb.setChecked(True)
        self.mode_standard_rb = QRadioButton("In-Place Repair (replaces application files without removing extra files)")
        self.mode_btn_group = QButtonGroup(self)
        self.mode_btn_group.addButton(self.mode_clean_rb)
        self.mode_btn_group.addButton(self.mode_standard_rb)
        self.mode_clean_rb.toggled.connect(self._sync_option_states)

        self.udev_cb = QCheckBox(f"Install persistent USB HID permissions ({UDEV_RULE_PATH})")
        self.reset_cfg_cb = QCheckBox("Reset user configuration to factory defaults (a backup is still saved first)")
        self.reset_cfg_cb.setChecked(False)

        ml.addWidget(self.mode_clean_rb)
        ml.addWidget(self.mode_standard_rb)
        ml.addWidget(self.udev_cb)
        ml.addWidget(self.reset_cfg_cb)
        lay.addWidget(mode_group)
        lay.addStretch()
        self.stack.addWidget(page)

    def _build_progress_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self.prog_headline = QLabel("Starting installation...")
        self.prog_headline.setStyleSheet("color: #facc15; font-weight: bold; font-size: 10.5pt;")
        lay.addWidget(self.prog_headline)

        self.prog_bar = QProgressBar()
        self.prog_bar.setRange(0, 100)
        self.prog_bar.setValue(0)
        lay.addWidget(self.prog_bar)

        self.prog_log = QTextEdit()
        self.prog_log.setReadOnly(True)
        self.prog_log.setStyleSheet("font-family: monospace; font-size: 9pt;")
        lay.addWidget(self.prog_log, 1)
        self.stack.addWidget(page)

    def _build_finish_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        self.finish_title = QLabel("Installation Complete!")
        self.finish_title.setStyleSheet("color: #4ade80; font-size: 15pt; font-weight: bold;")
        lay.addWidget(self.finish_title)

        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 12, 14, 12)
        self.finish_details = QLabel()
        self.finish_details.setWordWrap(True)
        self.finish_details.setTextFormat(Qt.TextFormat.RichText)
        self.finish_details.setStyleSheet("font-size: 9.5pt; line-height: 1.45;")
        cl.addWidget(self.finish_details)
        lay.addWidget(card)

        close_hint = QLabel(
            "Click <b>Finish</b> to close the wizard. You will be asked if you'd like to open "
            "<b>Maono G3 Control Suite</b> right away."
        )
        close_hint.setObjectName("muted")
        close_hint.setWordWrap(True)
        lay.addWidget(close_hint)
        lay.addStretch()
        self.stack.addWidget(page)

    def _refresh_preflight(self):
        st = get_runtime_status(self.paths, source_root=self.local_source)
        udev_ok = bool(st["udev_rule_installed"])
        usb_str = (
            f"<span style='color:#4ade80;'>Connected ({', '.join(d['node'] for d in st['hid_devices'])})</span>"
            if st["usb_connected"]
            else "<span style='color:#facc15;'>Not currently connected (you can still install now)</span>"
        )
        udev_str = (
            f"<span style='color:#4ade80;'>Installed ({UDEV_RULE_PATH})</span>"
            if udev_ok
            else "<span style='color:#facc15;'>Not installed — wizard will configure automatically</span>"
        )
        gh_str = (
            f"<code>github.com/{self.github_owner}/{self.github_repo}</code>"
            if (self.github_owner and self.github_repo)
            else "<span style='color:#a1a1aa;'>Not configured yet</span>"
        )
        self.preflight_lbl.setText(
            f"<b>Installed App Version:</b> {st['installed_version']}<br>"
            f"<b>Running Daemon Version:</b> {st['running_daemon_version']}<br>"
            f"<b>GitHub Repository:</b> {gh_str}<br>"
            f"<b>Install Location:</b> <code>{self.paths.install_root}</code><br>"
            f"<b>Maono G3 USB Deck:</b> {usb_str}<br>"
            f"<b>USB HID Permissions:</b> {udev_str}"
        )
        self.udev_cb.setChecked(not udev_ok)
        if udev_ok:
            self.udev_cb.setText(f"USB HID permissions already installed ({UDEV_RULE_PATH})")

    def _sync_option_states(self):
        is_clean = self.mode_clean_rb.isChecked()
        self.reset_cfg_cb.setEnabled(is_clean)
        if not is_clean:
            self.reset_cfg_cb.setChecked(False)

    def _set_page(self, idx: int):
        self.stack.setCurrentIndex(idx)
        self.banner.set_step(idx)
        if idx == 0:
            self.back_btn.setVisible(False)
            self.cancel_btn.setVisible(True)
            self.cancel_btn.setEnabled(True)
            self.next_btn.setEnabled(True)
            self.next_btn.setText("Continue →")
        elif idx == 1:
            self.back_btn.setVisible(True)
            self.back_btn.setEnabled(True)
            self.cancel_btn.setVisible(True)
            self.cancel_btn.setEnabled(True)
            can_install = (self.src_github_rb.isChecked() and self.src_github_rb.isEnabled()) or (
                self.src_local_rb.isChecked() and self.src_local_rb.isEnabled()
            )
            self.next_btn.setEnabled(can_install)
            self.next_btn.setText("Install / Update Now →")
        elif idx == 2:
            self.back_btn.setVisible(False)
            self.cancel_btn.setVisible(True)
            self.cancel_btn.setEnabled(False)
            self.next_btn.setEnabled(False)
            self.next_btn.setText("Installing...")
        else:
            self.back_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            self.next_btn.setEnabled(True)
            self.next_btn.setText("Finish")

    def _go_back(self):
        if self.stack.currentIndex() == 1:
            self._set_page(0)

    def _go_next(self):
        cur = self.stack.currentIndex()
        if cur == 0:
            self._set_page(1)
        elif cur == 1:
            self._start_install()
        elif cur == 3:
            self.accept()

    def _start_install(self):
        self.prog_log.clear()
        self.prog_bar.setValue(5)
        self._set_page(2)

        src_kind = "github" if self.src_github_rb.isChecked() else "local"
        mode = "clean" if self.mode_clean_rb.isChecked() else "standard"
        self._worker = InstallWorkerThread(
            paths=self.paths,
            source_kind=src_kind,
            local_source=self.local_source,
            github_owner=self.github_owner,
            github_repo=self.github_repo,
            mode=mode,
            reset_config=self.reset_cfg_cb.isChecked(),
            setup_udev=self.udev_cb.isChecked(),
        )
        self._worker.progress.connect(self._on_progress)
        self._worker.completed.connect(self._on_completed)
        self._worker.start()

    def _on_progress(self, pct: int, headline: str, log_line: str):
        self.prog_bar.setValue(max(0, min(100, pct)))
        self.prog_headline.setText(headline)
        if log_line:
            self.prog_log.append(log_line)

    def _on_completed(self, ok: bool, summary: dict):
        self.install_succeeded = bool(ok)
        self.install_summary_data = dict(summary)
        if ok:
            self.finish_title.setText("Installation Complete!")
            self.finish_title.setStyleSheet("color: #4ade80; font-size: 15pt; font-weight: bold;")
            udev_line = (
                f"<span style='color:#4ade80;'>✓ Ready</span> — {summary.get('udev_message', '')}"
                if summary.get("udev_ok")
                else f"<span style='color:#facc15;'>! Attention</span> — {summary.get('udev_message', '')}"
            )
            backup_line = (
                f"<br><b>Rollback Snapshot Saved:</b> <code>{summary['backup_path']}</code>"
                if summary.get("backup_path")
                else ""
            )
            self.finish_details.setText(
                f"<b>Installed Version:</b> {summary.get('installed_version', 'Installed')}<br>"
                f"<b>Background Daemon:</b> {summary.get('daemon_status', 'Active')}<br>"
                f"<b>USB HID Permissions:</b> {udev_line}"
                f"{backup_line}"
            )
        else:
            self.finish_title.setText("Installation Encountered an Error")
            self.finish_title.setStyleSheet("color: #f87171; font-size: 15pt; font-weight: bold;")
            self.finish_details.setText(
                f"<b>Details:</b> {summary.get('app_message', 'Unknown error')}<br>"
                "Check your GitHub repository settings or open Diagnostics in Maono G3 Manager."
            )
        self._set_page(3)


class ManagerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        if ICON_PATH.is_file():
            self.setWindowIcon(QIcon(str(ICON_PATH)))
        elif SVG_ICON_PATH.is_file():
            self.setWindowIcon(QIcon(str(SVG_ICON_PATH)))
        self.resize(900, 700)
        self.setStyleSheet(DARK_STYLE)

        self.settings = load_settings(PATHS)
        self.source_root = self._resolve_initial_source_root(str(self.settings.get("local_source", "")))
        self.latest_github_release: Optional[dict] = None
        self._update_check_worker: Optional[UpdateCheckWorker] = None
        self._loading_ui = False

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)

        self._build_overview_tab()
        self._build_updates_tab()
        self._build_maintenance_tab()
        self._build_diagnostics_tab()

        self.refresh_all()

        # Automatic non-blocking GitHub update check on launch when configured
        if (
            self.settings.get("auto_check_updates", True)
            and self.owner_edit.text().strip()
            and self.repo_edit.text().strip()
        ):
            self.check_github_updates(silent=True)

    # ------------------------------------------------------------------
    # Tab Builders
    # ------------------------------------------------------------------
    def _build_overview_tab(self):
        home = QWidget()
        hv = QVBoxLayout(home)
        hv.setSpacing(10)

        hero = QLabel(
            "MAONO G3 MANAGER<br>"
            "<small>GitHub Installer & Updater · Version Rollback · Background Daemon · USB Permissions</small>"
        )
        hero.setTextFormat(Qt.TextFormat.RichText)
        hero.setStyleSheet("font-size: 18px; font-weight: bold; color: #facc15; padding: 6px 2px;")
        hv.addWidget(hero)

        # Highlighted update notification banner (visible when GitHub or local update is ready)
        self.update_alert = QFrame()
        self.update_alert.setObjectName("updateAlert")
        ua_lay = QHBoxLayout(self.update_alert)
        ua_lay.setContentsMargins(12, 8, 12, 8)
        self.update_alert_lbl = QLabel("")
        self.update_alert_lbl.setWordWrap(True)
        self.update_alert_lbl.setStyleSheet("color: #facc15; font-weight: bold;")
        self.update_alert_btn = QPushButton("Update Now")
        self.update_alert_btn.setObjectName("primary")
        self.update_alert_btn.clicked.connect(self._on_alert_update_clicked)
        ua_lay.addWidget(self.update_alert_lbl, 1)
        ua_lay.addWidget(self.update_alert_btn)
        self.update_alert.setVisible(False)
        hv.addWidget(self.update_alert)

        # 2x2 Scannable Status Cards Grid
        cards_grid = QGridLayout()
        cards_grid.setSpacing(10)

        self.card_app = StatusCard("Application & Versions")
        self.card_daemon = StatusCard("Background Mixer Daemon")
        self.card_usb = StatusCard("Maono G3 USB Deck")
        self.card_udev = StatusCard("USB HID Permissions")

        # Card 2 inline controls: Start / Restart / Stop + Auto-start toggle
        self.daemon_start_btn = QPushButton("Start")
        self.daemon_start_btn.setObjectName("smallBtn")
        self.daemon_start_btn.clicked.connect(lambda: self.run_daemon_action("start"))

        self.daemon_restart_btn = QPushButton("Restart")
        self.daemon_restart_btn.setObjectName("smallBtn")
        self.daemon_restart_btn.clicked.connect(lambda: self.run_daemon_action("restart"))

        self.daemon_stop_btn = QPushButton("Stop")
        self.daemon_stop_btn.setObjectName("smallBtn")
        self.daemon_stop_btn.clicked.connect(lambda: self.run_daemon_action("stop"))

        self.autostart_cb = QCheckBox("Auto-start on login")
        self.autostart_cb.toggled.connect(self._on_autostart_toggled)

        self.card_daemon.footer_layout.addWidget(self.daemon_start_btn)
        self.card_daemon.footer_layout.addWidget(self.daemon_restart_btn)
        self.card_daemon.footer_layout.addWidget(self.daemon_stop_btn)
        self.card_daemon.footer_layout.addStretch()
        self.card_daemon.footer_layout.addWidget(self.autostart_cb)

        # Card 4 inline quick-fix button when udev rule is missing
        self.udev_quick_fix_btn = QPushButton("Install Rule Now")
        self.udev_quick_fix_btn.setObjectName("primary")
        self.udev_quick_fix_btn.clicked.connect(self.run_install_udev)
        self.card_udev.footer_layout.addWidget(self.udev_quick_fix_btn)
        self.card_udev.footer_layout.addStretch()

        cards_grid.addWidget(self.card_app, 0, 0)
        cards_grid.addWidget(self.card_daemon, 0, 1)
        cards_grid.addWidget(self.card_usb, 1, 0)
        cards_grid.addWidget(self.card_udev, 1, 1)
        hv.addLayout(cards_grid)

        # Primary action row
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.primary_action_btn = QPushButton("Launch Setup Wizard...")
        self.primary_action_btn.setObjectName("primary")
        self.primary_action_btn.clicked.connect(self.run_setup_wizard)

        launch_btn = QPushButton("Open Control Suite")
        launch_btn.clicked.connect(lambda: self.launch_suite(welcome=False))

        updates_tab_btn = QPushButton("Updates & Rollback")
        updates_tab_btn.clicked.connect(lambda: self.tabs.setCurrentIndex(1))

        refresh_overview_btn = QPushButton("Refresh Status")
        refresh_overview_btn.clicked.connect(self.refresh_all)

        actions.addWidget(self.primary_action_btn)
        actions.addWidget(launch_btn)
        actions.addWidget(updates_tab_btn)
        actions.addWidget(refresh_overview_btn)
        hv.addLayout(actions)

        self.overview_log = QTextEdit()
        self.overview_log.setReadOnly(True)
        self.overview_log.setMaximumHeight(135)
        self.overview_log.setPlaceholderText("Installation, GitHub update, daemon, and rollback logs appear here...")
        hv.addWidget(self.overview_log)

        self.tabs.addTab(home, "Overview")

    def _build_updates_tab(self):
        updates_scroll = QScrollArea()
        updates_scroll.setWidgetResizable(True)
        update = QWidget()
        uv = QVBoxLayout(update)
        uv.setSpacing(12)

        # 1. GitHub Releases & Update Notifications (Primary)
        gh_group = QGroupBox("1. GitHub Releases & Update Notifications")
        gh_lay = QVBoxLayout(gh_group)
        gh_lay.setSpacing(8)

        self.gh_status_lbl = QLabel("Configure your GitHub repository to install and receive automatic update notifications.")
        self.gh_status_lbl.setWordWrap(True)
        self.gh_status_lbl.setStyleSheet("font-weight: bold; color: #facc15;")
        gh_lay.addWidget(self.gh_status_lbl)

        form = QFormLayout()
        self.owner_edit = QLineEdit(str(self.settings.get("owner", "")))
        self.owner_edit.setPlaceholderText("GitHub username or organization (e.g. your-username)")
        self.repo_edit = QLineEdit(str(self.settings.get("repo", "")))
        self.repo_edit.setPlaceholderText("Repository name (e.g. maono-g3-linux)")
        form.addRow("GitHub Owner:", self.owner_edit)
        form.addRow("Repository:", self.repo_edit)
        gh_lay.addLayout(form)

        gh_btns = QHBoxLayout()
        save_repo_btn = QPushButton("Save Repository")
        save_repo_btn.clicked.connect(self.save_repo)

        self.check_gh_btn = QPushButton("Check for Updates")
        self.check_gh_btn.clicked.connect(lambda: self.check_github_updates(silent=False))

        self.install_gh_btn = QPushButton("Install / Update from GitHub")
        self.install_gh_btn.setObjectName("primary")
        self.install_gh_btn.clicked.connect(self.update_from_github)

        gh_btns.addWidget(save_repo_btn)
        gh_btns.addWidget(self.check_gh_btn)
        gh_btns.addWidget(self.install_gh_btn)
        gh_lay.addLayout(gh_btns)

        self.auto_check_cb = QCheckBox("Automatically check GitHub for new releases when Manager opens")
        self.auto_check_cb.setChecked(bool(self.settings.get("auto_check_updates", True)))
        self.auto_check_cb.toggled.connect(self._on_auto_check_toggled)
        gh_lay.addWidget(self.auto_check_cb)

        self.bg_notify_cb = QCheckBox(
            "Enable background desktop notifications when a new GitHub release is published (systemd user timer)"
        )
        self.bg_notify_cb.toggled.connect(self._on_bg_notify_toggled)
        gh_lay.addWidget(self.bg_notify_cb)

        self.changelog_view = QTextEdit()
        self.changelog_view.setReadOnly(True)
        self.changelog_view.setMaximumHeight(120)
        self.changelog_view.setPlaceholderText("Latest GitHub release notes and changelog preview will appear here after checking...")
        gh_lay.addWidget(self.changelog_view)
        uv.addWidget(gh_group)

        # 2. Version History & Rollback
        rb_group = QGroupBox("2. Version History & Rollback")
        rb_lay = QVBoxLayout(rb_group)
        rb_lay.setSpacing(8)

        rb_desc = QLabel(
            "Every update saves a snapshot of your previous version in ~/.local/share/maono-g3-backups/. "
            "If a newer release ever causes trouble, select any saved snapshot below to roll back safely."
        )
        rb_desc.setObjectName("muted")
        rb_desc.setWordWrap(True)
        rb_lay.addWidget(rb_desc)

        rb_select_row = QHBoxLayout()
        self.rollback_combo = QComboBox()
        rb_refresh_btn = QPushButton("Refresh")
        rb_refresh_btn.clicked.connect(self.refresh_rollback_list)
        rb_select_row.addWidget(self.rollback_combo, 1)
        rb_select_row.addWidget(rb_refresh_btn)
        rb_lay.addLayout(rb_select_row)

        self.rollback_cfg_cb = QCheckBox(
            "Also restore saved configuration from that snapshot (unchecked keeps your current faders & bindings)"
        )
        self.rollback_cfg_cb.setChecked(False)
        rb_lay.addWidget(self.rollback_cfg_cb)

        rb_actions = QHBoxLayout()
        self.rollback_btn = QPushButton("Roll Back to Selected Version...")
        self.rollback_btn.clicked.connect(self.run_version_rollback)
        self.delete_snap_btn = QPushButton("Delete Snapshot")
        self.delete_snap_btn.clicked.connect(self.run_delete_snapshot)
        self.prune_snaps_btn = QPushButton("Keep Last 5")
        self.prune_snaps_btn.clicked.connect(self.run_prune_snapshots)
        rb_actions.addWidget(self.rollback_btn, 2)
        rb_actions.addWidget(self.delete_snap_btn, 1)
        rb_actions.addWidget(self.prune_snaps_btn, 1)
        rb_lay.addLayout(rb_actions)
        uv.addWidget(rb_group)

        # 3. Local Source Folder (Offline / Pre-GitHub Development)
        local_group = QGroupBox("3. Local Source Folder (Offline / Development Testing)")
        lg_lay = QVBoxLayout(local_group)
        lg_lay.setSpacing(6)

        src_row = QHBoxLayout()
        self.source_path_edit = QLineEdit(str(self.source_root) if self.source_root else "")
        self.source_path_edit.setReadOnly(True)
        self.source_path_edit.setPlaceholderText("No local source folder selected (optional once GitHub repo is live)")
        browse_src_btn = QPushButton("Browse...")
        browse_src_btn.clicked.connect(self.browse_source_folder)
        self.local_update_btn = QPushButton("Install / Update from Folder")
        self.local_update_btn.clicked.connect(self.run_local_update)
        src_row.addWidget(self.source_path_edit, 1)
        src_row.addWidget(browse_src_btn)
        src_row.addWidget(self.local_update_btn)
        lg_lay.addLayout(src_row)
        uv.addWidget(local_group)

        self.update_log = QTextEdit()
        self.update_log.setReadOnly(True)
        self.update_log.setMaximumHeight(110)
        self.update_log.setPlaceholderText("GitHub update and rollback logs will appear here...")
        uv.addWidget(self.update_log)

        updates_scroll.setWidget(update)
        self.tabs.addTab(updates_scroll, "Updates & Rollback")

    def _build_maintenance_tab(self):
        maint_scroll = QScrollArea()
        maint_scroll.setWidgetResizable(True)
        maint = QWidget()
        mv = QVBoxLayout(maint)
        mv.setSpacing(10)

        udev_group = QGroupBox("1. Persistent USB HID Permissions (70-maono-g3.rules)")
        ud_lay = QVBoxLayout(udev_group)
        udev_desc = QLabel(
            "Installs /etc/udev/rules.d/70-maono-g3.rules for the Maono G3 (352f:0010) and reloads udev "
            "so your user always has read/write access to /dev/hidraw* across reboots and USB reconnects."
        )
        udev_desc.setWordWrap(True)
        ud_lay.addWidget(udev_desc)
        udev_row = QHBoxLayout()
        self.udev_status_lbl = QLabel()
        udev_install_btn = QPushButton("Install / Refresh USB Permissions")
        udev_install_btn.setObjectName("primary")
        udev_install_btn.clicked.connect(self.run_install_udev)
        udev_row.addWidget(self.udev_status_lbl, 1)
        udev_row.addWidget(udev_install_btn)
        ud_lay.addLayout(udev_row)
        mv.addWidget(udev_group)

        clean_group = QGroupBox("2. Clean Reinstall & Repair")
        cg_lay = QVBoxLayout(clean_group)
        clean_desc = QLabel(
            "Clean Reinstall stops Maono G3 processes, creates a rollback snapshot, removes outdated files/launchers, "
            "and reinstalls cleanly from your configured local source folder. Repair refreshes files in place."
        )
        clean_desc.setWordWrap(True)
        cg_lay.addWidget(clean_desc)
        self.reset_config_cb = QCheckBox("Reset configuration during Clean Reinstall (a backup is still created first)")
        cg_lay.addWidget(self.reset_config_cb)
        cr_row = QHBoxLayout()
        clean_run_btn = QPushButton("Run Clean Reinstall...")
        clean_run_btn.setObjectName("primary")
        clean_run_btn.clicked.connect(self.run_clean_reinstall)
        repair_run_btn = QPushButton("Repair Installation")
        repair_run_btn.clicked.connect(self.run_repair)
        cr_row.addWidget(clean_run_btn)
        cr_row.addWidget(repair_run_btn)
        cg_lay.addLayout(cr_row)
        mv.addWidget(clean_group)

        folders_group = QGroupBox("3. Snapshots & Quick Folders")
        fg_lay = QHBoxLayout(folders_group)
        snap_btn = QPushButton("Create Snapshot Backup Now")
        snap_btn.clicked.connect(self.create_manual_backup)
        open_cfg_btn = QPushButton("Open Config Folder")
        open_cfg_btn.clicked.connect(lambda: self._open_folder(PATHS.config_root))
        open_bk_btn = QPushButton("Open Backups Folder")
        open_bk_btn.clicked.connect(lambda: self._open_folder(PATHS.backup_root))
        fg_lay.addWidget(snap_btn)
        fg_lay.addWidget(open_cfg_btn)
        fg_lay.addWidget(open_bk_btn)
        mv.addWidget(folders_group)

        uninstall_group = QGroupBox("4. Complete Uninstall")
        ug_lay = QVBoxLayout(uninstall_group)
        uninstall_desc = QLabel(
            "Removes the Maono G3 application, daemon, systemd user services/timers, desktop launchers, and configuration."
        )
        uninstall_desc.setWordWrap(True)
        ug_lay.addWidget(uninstall_desc)
        self.retain_backups_cb = QCheckBox("Retain version & configuration backups in ~/.local/share/maono-g3-backups")
        self.retain_backups_cb.setChecked(True)
        ug_lay.addWidget(self.retain_backups_cb)
        uninstall_btn = QPushButton("Complete Uninstall...")
        uninstall_btn.setObjectName("danger")
        uninstall_btn.clicked.connect(self.run_uninstall)
        ug_lay.addWidget(uninstall_btn)
        mv.addWidget(uninstall_group)

        mv.addStretch()
        maint_scroll.setWidget(maint)
        self.tabs.addTab(maint_scroll, "Maintenance")

    def _build_diagnostics_tab(self):
        diag = QWidget()
        dv = QVBoxLayout(diag)
        dv.setSpacing(8)

        sub_tabs = QTabWidget()
        self.diag_text = QTextEdit()
        self.diag_text.setReadOnly(True)
        self.diag_text.setStyleSheet("font-family: monospace; font-size: 9pt;")
        sub_tabs.addTab(self.diag_text, "System Diagnostics")

        self.daemon_log_view = QTextEdit()
        self.daemon_log_view.setReadOnly(True)
        self.daemon_log_view.setStyleSheet("font-family: monospace; font-size: 9pt;")
        sub_tabs.addTab(self.daemon_log_view, "Live Daemon Logs (journalctl)")
        dv.addWidget(sub_tabs, 1)

        diag_btns = QHBoxLayout()
        refresh_diag = QPushButton("Refresh")
        refresh_diag.clicked.connect(self.refresh_diagnostics)
        copy_gh_btn = QPushButton("Copy Report for GitHub Issue")
        copy_gh_btn.clicked.connect(self.copy_diagnostics_for_github)
        export_diag = QPushButton("Export Report...")
        export_diag.setObjectName("primary")
        export_diag.clicked.connect(self.export_diagnostics)
        diag_btns.addWidget(refresh_diag)
        diag_btns.addWidget(copy_gh_btn)
        diag_btns.addWidget(export_diag)
        dv.addLayout(diag_btns)
        self.tabs.addTab(diag, "Diagnostics & Logs")

    # ------------------------------------------------------------------
    # State & Status Refresh
    # ------------------------------------------------------------------
    def _resolve_initial_source_root(self, saved_local_source: str) -> Optional[Path]:
        try:
            if ROOT.resolve() != PATHS.install_root.resolve() and has_local_source_package(ROOT):
                return ROOT
        except OSError:
            pass
        if saved_local_source and has_local_source_package(Path(saved_local_source)):
            return Path(saved_local_source)
        if has_local_source_package(ROOT):
            return ROOT
        return None

    def _available_update_version(self) -> Tuple[Optional[str], str]:
        """Return (version_str, origin) preferring GitHub release if fetched, else local source."""
        if self.latest_github_release:
            tag = normalize_release_tag(self.latest_github_release.get("tag_name", ""))
            if tag:
                return tag, "github"
        if self.source_root and has_local_source_package(self.source_root):
            return read_version_file(self.source_root / "VERSION"), "local"
        return None, ""

    def refresh_all(self):
        self._loading_ui = True
        st = get_runtime_status(PATHS, source_root=self.source_root)
        installed_ver = str(st["installed_version"])
        avail_ver, origin = self._available_update_version()
        state_code, state_label = describe_update_state(installed_ver, avail_ver)

        # Card 1: Application & Versions
        app_level = "ok" if state_code == "up_to_date" else ("warn" if state_code in ("update_available", "not_installed") else "idle")
        app_badge = "Up to Date" if state_code == "up_to_date" else (
            f"Update: v{avail_ver}" if state_code == "update_available" else (
                "Not Installed" if state_code == "not_installed" else installed_ver
            )
        )
        mismatch_str = "\n[!] Running daemon version differs — restart daemon or update." if st["version_mismatch"] else ""
        src_note = (
            f"GitHub Latest: v{avail_ver}" if origin == "github" else (
                f"Local Source: v{avail_ver}" if origin == "local" else "GitHub repo not checked yet"
            )
        )
        self.card_app.set_status(
            "error" if st["version_mismatch"] else app_level,
            app_badge,
            f"Installed: {installed_ver}\nRunning Daemon: {st['running_daemon_version']}\n{src_note}{mismatch_str}",
        )

        # Top Update Alert Banner + Primary Button
        if state_code == "update_available":
            where = "GitHub" if origin == "github" else "Local Source"
            self.update_alert_lbl.setText(f"New Maono G3 release available from {where}: v{installed_ver} → v{avail_ver}")
            self.update_alert_btn.setText(f"Update to v{avail_ver}")
            self.update_alert.setVisible(True)
            self.primary_action_btn.setText(f"Update to v{avail_ver} (Wizard)...")
        elif state_code == "not_installed":
            self.update_alert.setVisible(False)
            self.primary_action_btn.setText("Install Maono G3 (Setup Wizard)...")
        else:
            self.update_alert.setVisible(False)
            self.primary_action_btn.setText("Launch Setup Wizard...")

        # Card 2: Background Mixer Daemon
        daemon_active = st["systemd_state"] == "active" or bool(st["daemon_pids"])
        pids_str = ", ".join(map(str, st["daemon_pids"])) if st["daemon_pids"] else "none"
        self.card_daemon.set_status(
            "ok" if daemon_active else "error",
            "Active" if daemon_active else "Stopped",
            f"Status: {st['daemon_status']}\nPID(s): {pids_str}  ·  Service: maono-g3-mixer.service",
        )
        self.autostart_cb.setChecked(get_daemon_autostart_enabled())

        # Card 3: Maono G3 USB Deck
        if st["usb_connected"]:
            devs = st["hid_devices"]
            all_rw = all(d["readable"] and d["writable"] for d in devs)
            nodes = ", ".join(f"{d['node']} ({'rw OK' if d['readable'] and d['writable'] else 'NO ACCESS'})" for d in devs)
            self.card_usb.set_status(
                "ok" if all_rw else "error",
                "Connected" if all_rw else "Permission Error",
                f"Device: {nodes}\nUSB ID: 352f:0010 (Maono G3)",
            )
        else:
            self.card_usb.set_status(
                "warn",
                "Not Detected",
                "Plug in your Maono G3 via USB to connect.\nYou can still install and configure software offline.",
            )

        # Card 4: USB HID Permissions
        udev_ok = bool(st["udev_rule_installed"])
        if udev_ok:
            self.card_udev.set_status("ok", "Installed", f"Persistent udev rule active:\n{UDEV_RULE_PATH}")
            self.udev_quick_fix_btn.setVisible(False)
            self.udev_status_lbl.setText(f"Status: Installed ({UDEV_RULE_PATH})")
            self.udev_status_lbl.setStyleSheet("color: #4ade80; font-weight: bold;")
        else:
            self.card_udev.set_status(
                "warn",
                "Missing",
                "Install 70-maono-g3.rules once so /dev/hidraw* stays accessible across reboots.",
            )
            self.udev_quick_fix_btn.setVisible(True)
            self.udev_status_lbl.setText("Status: Not installed (recommended to prevent /dev/hidraw* errors)")
            self.udev_status_lbl.setStyleSheet("color: #facc15; font-weight: bold;")

        # Updates tab status & background timer checkbox
        owner, repo = self.owner_edit.text().strip(), self.repo_edit.text().strip()
        if owner and repo:
            if self.latest_github_release:
                gh_tag = normalize_release_tag(self.latest_github_release.get("tag_name", ""))
                _sc, gh_msg = describe_update_state(installed_ver, gh_tag)
                self.gh_status_lbl.setText(f"github.com/{owner}/{repo}  ·  {gh_msg}")
            else:
                self.gh_status_lbl.setText(f"Repository: github.com/{owner}/{repo}  ·  Click 'Check for Updates'")
        else:
            self.gh_status_lbl.setText(
                "GitHub repository not set yet — enter Owner & Repository once published, or use Local Source below."
            )

        self.bg_notify_cb.setChecked(is_update_timer_enabled(PATHS))
        self.source_path_edit.setText(str(self.source_root) if self.source_root else "")
        self.local_update_btn.setEnabled(has_local_source_package(self.source_root))

        self.refresh_rollback_list()
        self.refresh_diagnostics()
        self._loading_ui = False

    def refresh_rollback_list(self):
        self.rollback_combo.clear()
        snaps = list_rollback_versions(PATHS)
        if not snaps:
            self.rollback_combo.addItem("No saved version snapshots available yet", "")
            self.rollback_btn.setEnabled(False)
            self.delete_snap_btn.setEnabled(False)
            self.prune_snaps_btn.setEnabled(False)
            return
        for snap in snaps:
            cfg_tag = " · has config" if snap["has_config"] else ""
            self.rollback_combo.addItem(f"{snap['label']}{cfg_tag}", str(snap["path"]))
        self.rollback_btn.setEnabled(True)
        self.delete_snap_btn.setEnabled(True)
        self.prune_snaps_btn.setEnabled(len(snaps) > 5)

    def log_overview(self, text: str):
        self.overview_log.append(text)

    def _prompt_launch_suite(self, action_label: str = "Installation"):
        reply = QMessageBox.question(
            self,
            "Open Maono G3 Control Suite?",
            f"{action_label} completed successfully.\n\nWould you like to open Maono G3 Control Suite now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.launch_suite(welcome=True)

    def _ensure_udev_if_missing(self):
        if is_udev_rule_installed():
            return
        reply = QMessageBox.question(
            self,
            "Install Persistent USB Permissions?",
            f"Persistent Maono G3 USB permissions ({UDEV_RULE_PATH}) are not installed yet.\n\n"
            "Install this udev rule now so /dev/hidraw* stays accessible across reboots?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.run_install_udev(silent_if_ok=True)

    # ------------------------------------------------------------------
    # Daemon & Folder Quick Actions
    # ------------------------------------------------------------------
    def run_daemon_action(self, action: str):
        ok, msg = control_daemon_service(action)
        self.log_overview(f"Daemon ({action}): {msg}")
        self.refresh_all()
        if not ok:
            QMessageBox.warning(self, f"Daemon {action.title()} Notice", msg)

    def _on_autostart_toggled(self, checked: bool):
        if self._loading_ui:
            return
        ok, msg = set_daemon_autostart(checked)
        self.log_overview(f"Daemon Auto-Start: {msg}")
        if not ok:
            QMessageBox.warning(self, "Auto-Start Notice", msg)
            self.refresh_all()

    def _open_folder(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(folder)], start_new_session=True)
        else:
            QMessageBox.information(self, "Folder Path", str(folder))

    # ------------------------------------------------------------------
    # GitHub Update Checking, Notifications & Installation
    # ------------------------------------------------------------------
    def _on_alert_update_clicked(self):
        _ver, origin = self._available_update_version()
        if origin == "github":
            self.update_from_github()
        else:
            self.run_local_update()

    def save_repo(self):
        owner, repo = self.owner_edit.text().strip(), self.repo_edit.text().strip()
        if not owner or not repo:
            QMessageBox.warning(self, "GitHub Source Required", "Enter both the GitHub owner and repository name.")
            return
        save_settings(
            owner,
            repo,
            str(self.source_root or ""),
            self.auto_check_cb.isChecked(),
            paths=PATHS,
        )
        self.latest_github_release = None
        self.update_log.append(f"Saved GitHub repository: github.com/{owner}/{repo}")
        self.refresh_all()

    def _on_auto_check_toggled(self, checked: bool):
        if self._loading_ui:
            return
        save_settings(
            self.owner_edit.text().strip(),
            self.repo_edit.text().strip(),
            str(self.source_root or ""),
            bool(checked),
            paths=PATHS,
        )

    def _on_bg_notify_toggled(self, checked: bool):
        if self._loading_ui:
            return
        ok, msg = set_update_checker_timer(PATHS, bool(checked))
        self.log_overview(f"Update Notifications: {msg}")
        self.update_log.append(msg)
        if not ok:
            QMessageBox.warning(self, "Background Update Timer", msg)
            self.refresh_all()

    def check_github_updates(self, silent: bool = False):
        owner, repo = self.owner_edit.text().strip(), self.repo_edit.text().strip()
        if not owner or not repo:
            if not silent:
                self.update_log.append("Enter a GitHub Owner and Repository first.")
            return
        if self._update_check_worker and self._update_check_worker.isRunning():
            return
        self.check_gh_btn.setEnabled(False)
        self.check_gh_btn.setText("Checking...")
        self._update_check_worker = UpdateCheckWorker(owner, repo)
        self._update_check_worker.result_ready.connect(
            lambda ok, rel, err, s=silent: self._on_github_check_done(ok, rel, err, s)
        )
        self._update_check_worker.start()

    def _on_github_check_done(self, ok: bool, release: dict, err: str, silent: bool):
        self.check_gh_btn.setEnabled(True)
        self.check_gh_btn.setText("Check for Updates")
        if not ok:
            if not silent:
                self.update_log.append(f"GitHub update check failed: {err}")
                self.gh_status_lbl.setText(f"GitHub check notice: {err}")
            return

        self.latest_github_release = release
        tag = str(release.get("tag_name", "untagged"))
        clean_ver = normalize_release_tag(tag)
        name = str(release.get("name", "") or tag)
        published = str(release.get("published_at", ""))[:10]
        body = str(release.get("body", "") or "No release notes provided.").strip()
        url = str(release.get("html_url", ""))

        self.changelog_view.setPlainText(f"{name} ({tag}) — {published}\n{url}\n\n{body}")
        self.update_log.append(f"Latest GitHub release: {tag} ({published})")

        st = get_runtime_status(PATHS, source_root=self.source_root)
        state_code, _lbl = describe_update_state(str(st["installed_version"]), clean_ver)
        if state_code == "update_available":
            cfg = load_settings(PATHS)
            if str(cfg.get("last_notified_tag", "")) != clean_ver:
                send_desktop_notification(
                    f"Maono G3 Update Available (v{clean_ver})",
                    f"Installed: v{st['installed_version']} → v{clean_ver} is ready to install in Maono G3 Manager.",
                )
                save_settings(
                    self.owner_edit.text().strip(),
                    self.repo_edit.text().strip(),
                    str(self.source_root or ""),
                    self.auto_check_cb.isChecked(),
                    last_notified_tag=clean_ver,
                    paths=PATHS,
                )
        self.refresh_all()

    def update_from_github(self):
        owner, repo = self.owner_edit.text().strip(), self.repo_edit.text().strip()
        if not owner or not repo:
            QMessageBox.warning(
                self,
                "GitHub Repository Required",
                "Enter the GitHub Owner and Repository in Updates & Rollback first.",
            )
            self.tabs.setCurrentIndex(1)
            return
        save_settings(owner, repo, str(self.source_root or ""), self.auto_check_cb.isChecked(), paths=PATHS)
        wiz = InstallWizardDialog(
            PATHS,
            local_source=self.source_root,
            github_owner=owner,
            github_repo=repo,
            prefer_github=True,
            parent=self,
        )
        wiz.exec()
        self.refresh_all()
        if wiz.install_succeeded:
            ver = wiz.install_summary_data.get("installed_version", "latest")
            self.log_overview(f"GitHub Install / Update (v{ver}): Successful.")
            self.update_log.append(f"Installed v{ver} from github.com/{owner}/{repo}.")
            self._prompt_launch_suite("GitHub update")

    # ------------------------------------------------------------------
    # Setup Wizard, Local Source, Rollback & Maintenance
    # ------------------------------------------------------------------
    def run_setup_wizard(self):
        owner, repo = self.owner_edit.text().strip(), self.repo_edit.text().strip()
        prefer_gh = bool(owner and repo) and (self.source_root is None or self.latest_github_release is not None)
        wiz = InstallWizardDialog(
            PATHS,
            local_source=self.source_root,
            github_owner=owner,
            github_repo=repo,
            prefer_github=prefer_gh,
            parent=self,
        )
        wiz.exec()
        self.refresh_all()
        if wiz.install_succeeded:
            ver = wiz.install_summary_data.get("installed_version", "")
            self.log_overview(f"Setup Wizard (v{ver}): Successful.")
            self.update_log.append(f"Setup Wizard installed v{ver} successfully.")
            self._prompt_launch_suite("Setup")

    def browse_source_folder(self):
        start_dir = str(self.source_root) if self.source_root else str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select Maono G3 Source Folder", start_dir)
        if not chosen:
            return
        try:
            resolved = find_project_root(Path(chosen))
            self.source_root = resolved
            save_settings(
                self.owner_edit.text().strip(),
                self.repo_edit.text().strip(),
                str(resolved),
                self.auto_check_cb.isChecked(),
                paths=PATHS,
            )
            ver = read_version_file(resolved / "VERSION") or "unknown"
            self.update_log.append(f"Selected local source folder: {resolved} (v{ver})")
            self.refresh_all()
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Source Folder", str(exc))

    def run_local_update(self):
        if not self.source_root or not has_local_source_package(self.source_root):
            QMessageBox.warning(self, "No Local Source", "Browse to a valid Maono G3 source folder first.")
            return
        target_ver = read_version_file(self.source_root / "VERSION") or "unknown"
        st = get_runtime_status(PATHS, source_root=self.source_root)
        if QMessageBox.question(
            self,
            f"Install / Update v{target_ver}?",
            f"Install Maono G3 v{target_ver} from:\n{self.source_root}\n\n"
            f"Installed version: {st['installed_version']}\n"
            "A rollback snapshot of your current installation will be saved automatically and your configuration will be preserved.\n\n"
            "Proceed?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            result = execute_install_from_source(self.source_root, PATHS, mode="clean", reset_config=False)
            self.log_overview(f"Local Update -> v{target_ver}: {'Successful' if result.success else 'Failed'}.")
            self.update_log.append(result.message)
            if result.success:
                self._ensure_udev_if_missing()
            self.refresh_all()
            if result.success:
                QMessageBox.information(self, "Update Complete", f"Installed Maono G3 v{target_ver}.")
                self._prompt_launch_suite("Update")
            else:
                QMessageBox.warning(self, "Update Finished with Warnings", result.message)
        except Exception as exc:
            QMessageBox.critical(self, "Update Failed", str(exc))

    def run_version_rollback(self):
        snap_path_str = str(self.rollback_combo.currentData() or "").strip()
        if not snap_path_str:
            return
        snap_path = Path(snap_path_str)
        snap_label = self.rollback_combo.currentText()
        restore_cfg = self.rollback_cfg_cb.isChecked()
        cfg_desc = (
            "RESTORE configuration from the selected snapshot"
            if restore_cfg
            else "KEEP your current faders, buttons, and RGB configuration"
        )
        if QMessageBox.question(
            self,
            "Confirm Version Rollback",
            f"Roll back Maono G3 to:\n  {snap_label}\n\n"
            f"• A safety backup of your current installation will be created first.\n"
            f"• Configuration policy: {cfg_desc}.\n"
            f"• Background daemon will restart automatically.\n\n"
            "Proceed with rollback?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            result = rollback_to_backup(snap_path, PATHS, restore_config=restore_cfg)
            self.log_overview(result.message)
            self.update_log.append(result.message)
            self.refresh_all()
            if result.success:
                QMessageBox.information(self, "Version Rollback Complete", result.message)
                self._prompt_launch_suite("Rollback")
            else:
                QMessageBox.warning(self, "Rollback Finished with Warnings", result.message)
        except Exception as exc:
            QMessageBox.critical(self, "Rollback Failed", str(exc))

    def run_delete_snapshot(self):
        snap_path_str = str(self.rollback_combo.currentData() or "").strip()
        if not snap_path_str:
            return
        snap_label = self.rollback_combo.currentText()
        if QMessageBox.question(
            self,
            "Delete Snapshot?",
            f"Permanently delete saved snapshot:\n  {snap_label}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_backup_snapshot(Path(snap_path_str), PATHS)
            self.update_log.append(f"Deleted snapshot: {snap_label}")
            self.refresh_rollback_list()
        except Exception as exc:
            QMessageBox.critical(self, "Delete Snapshot Failed", str(exc))

    def run_prune_snapshots(self):
        if QMessageBox.question(
            self,
            "Prune Older Snapshots?",
            "Keep the 5 most recent rollback snapshots and delete older ones?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = prune_old_backups(PATHS, keep_latest=5)
            self.update_log.append(f"Pruned {len(removed)} older snapshot(s).")
            self.refresh_rollback_list()
        except Exception as exc:
            QMessageBox.critical(self, "Prune Failed", str(exc))

    def run_install_udev(self, silent_if_ok: bool = False):
        ok, msg = install_udev_rule(force=True)
        self.log_overview(f"USB Permissions: {msg}")
        if ok:
            run(["systemctl", "--user", "restart", "maono-g3-mixer.service"], check=False)
            self.refresh_all()
            if not silent_if_ok:
                QMessageBox.information(self, "USB Permissions Installed", msg)
        else:
            self.refresh_all()
            QMessageBox.warning(self, "USB Permissions Notice", msg)

    def run_clean_reinstall(self):
        if not self.source_root or not has_local_source_package(self.source_root):
            QMessageBox.information(
                self,
                "Use GitHub or Select Folder",
                "No local source folder is selected. Use 'Install / Update from GitHub' or select a local source folder in Updates & Rollback.",
            )
            return
        reset_cfg = self.reset_config_cb.isChecked()
        target_ver = read_version_file(self.source_root / "VERSION") or "unknown"
        plan = plan_clean_reinstall(PATHS, reset_config=reset_cfg)
        confirm_text = (
            f"Clean Reinstall Maono G3 v{target_ver}:\n\n"
            f"• Back up current version & config to ~/.local/share/maono-g3-backups/\n"
            f"• Stop {len(plan.running_processes)} running Maono G3 process(es)\n"
            f"• Replace {len(plan.files_to_remove)} Maono G3 file(s)\n"
            f"• Configuration: {'RESET to defaults (backed up first)' if reset_cfg else 'PRESERVE'}\n\n"
            "Proceed?"
        )
        if QMessageBox.question(
            self,
            "Confirm Clean Reinstall",
            confirm_text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            result = execute_install_from_source(self.source_root, PATHS, mode="clean", reset_config=reset_cfg)
            self.log_overview(result.message)
            if result.success:
                self._ensure_udev_if_missing()
            self.refresh_all()
            if result.success:
                QMessageBox.information(self, "Clean Reinstall Complete", result.message)
                self._prompt_launch_suite("Clean Reinstall")
            else:
                QMessageBox.warning(self, "Clean Reinstall Finished with Warnings", result.message)
        except Exception as exc:
            QMessageBox.critical(self, "Clean Reinstall Failed", str(exc))

    def run_repair(self):
        if not self.source_root or not has_local_source_package(self.source_root):
            QMessageBox.information(
                self,
                "No Local Source",
                "Select a local source folder or reinstall from GitHub in Updates & Rollback.",
            )
            return
        try:
            result = execute_install_from_source(self.source_root, PATHS, mode="standard", reset_config=False)
            self.log_overview(result.message)
            if result.success:
                self._ensure_udev_if_missing()
            self.refresh_all()
            QMessageBox.information(self, "Repair Complete", result.message)
            if result.success:
                self._prompt_launch_suite("Repair")
        except Exception as exc:
            QMessageBox.critical(self, "Repair Failed", str(exc))

    def run_uninstall(self):
        retain_backups = self.retain_backups_cb.isChecked()
        backup_note = (
            "A final snapshot WILL be kept in ~/.local/share/maono-g3-backups/."
            if retain_backups
            else "WARNING: Existing backups in ~/.local/share/maono-g3-backups/ will ALSO be deleted!"
        )
        if QMessageBox.question(
            self,
            "Confirm Complete Uninstall",
            "Stop and disable Maono G3 services, close running windows, and remove all Maono G3 files and config?\n\n"
            f"{backup_note}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            result = complete_uninstall(PATHS, retain_backups=retain_backups)
            self.log_overview(result.message)
            QMessageBox.information(self, "Complete Uninstall Finished", result.message)
            self.refresh_all()
        except Exception as exc:
            QMessageBox.critical(self, "Uninstall Failed", str(exc))

    def create_manual_backup(self):
        backup = backup_existing(PATHS, tag="manual")
        if backup:
            self.log_overview(f"Created snapshot backup at {backup}")
            self.refresh_rollback_list()
            QMessageBox.information(self, "Snapshot Created", f"Snapshot saved to:\n{backup}")
        else:
            QMessageBox.information(self, "Nothing to Back Up", "No existing installation or configuration directory found.")

    def launch_suite(self, welcome: bool = False):
        path = PATHS.app_root / "control_suite.py"
        if path.exists():
            cmd = [sys.executable, str(path)]
            if welcome:
                cmd.append("--welcome")
            subprocess.Popen(cmd, start_new_session=True)
        else:
            QMessageBox.warning(self, "Not Installed", "Install Maono G3 first using the Setup Wizard.")

    # ------------------------------------------------------------------
    # Diagnostics & Logs
    # ------------------------------------------------------------------
    def refresh_diagnostics(self):
        _findings, report = collect_diagnostics(PATHS, source_root=self.source_root)
        self.diag_text.setPlainText(report)
        self.daemon_log_view.setPlainText(get_daemon_logs(lines=80))

    def copy_diagnostics_for_github(self):
        diag = self.diag_text.toPlainText().strip()
        logs = self.daemon_log_view.toPlainText().strip()
        md = (
            "### Maono G3 System Diagnostics\n"
            "```text\n"
            f"{diag}\n"
            "```\n\n"
            "### Recent Daemon Logs\n"
            "```text\n"
            f"{logs}\n"
            "```\n"
        )
        QApplication.clipboard().setText(md)
        self.log_overview("Copied formatted Diagnostics & Daemon Logs to clipboard for GitHub Issue.")
        QMessageBox.information(self, "Copied", "Formatted diagnostics and daemon logs copied to your clipboard.")

    def export_diagnostics(self):
        _findings, report = collect_diagnostics(PATHS, source_root=self.source_root)
        logs = get_daemon_logs(lines=120)
        ver = read_version_file(PATHS.install_root / "VERSION") or "standalone"
        default_name = str(Path.home() / f"maono-g3-diagnostics-{ver}.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Export Diagnostic Report", default_name, "Text Files (*.txt);;All Files (*)")
        if path:
            Path(path).write_text(report + "\n\n=== DAEMON LOGS ===\n" + logs + "\n", encoding="utf-8")
            QMessageBox.information(self, "Diagnostics Exported", f"Diagnostic report saved to:\n{path}")

    def bring_to_front(self):
        self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()


def _attach_single_instance(window: ManagerWindow):
    """Attach a per-user QLocalServer so launching Manager twice focuses the running window."""
    if not HAS_QT_NETWORK:
        return None
    socket_name = f"maono-g3-manager-{os.getuid()}"
    probe = QLocalSocket()
    probe.connectToServer(socket_name)
    if probe.waitForConnected(200):
        probe.write(b"RAISE\n")
        probe.waitForBytesWritten(200)
        probe.disconnectFromServer()
        return "EXISTING"

    QLocalServer.removeServer(socket_name)
    server = QLocalServer(window)

    def _on_new_conn():
        client = server.nextPendingConnection()
        if client is not None:
            client.readAll()
            client.disconnectFromServer()
            client.deleteLater()
        window.bring_to_front()

    server.newConnection.connect(_on_new_conn)
    server.listen(socket_name)
    return server


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setDesktopFileName("maono-g3-manager")
    window = ManagerWindow()
    inst = _attach_single_instance(window)
    if inst == "EXISTING":
        return 0
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
