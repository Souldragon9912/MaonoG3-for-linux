"""Safe installation, clean reinstall, repair, uninstall, and diagnostics for Maono G3."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    from .version import FALLBACK_VERSION, get_version, read_version_file
except ImportError:
    from version import FALLBACK_VERSION, get_version, read_version_file

TARGET_HID_ID = "0003:0000352F:00000010"
UDEV_RULE_FILENAME = "70-maono-g3.rules"
UDEV_RULE_PATH = Path("/etc/udev/rules.d") / UDEV_RULE_FILENAME
UDEV_RULE_CONTENT = (
    '# Maono G3 Audio Mixer USB HID permissions (VID 352f / PID 0010)\n'
    'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="352f", '
    'ATTRS{idProduct}=="0010", MODE="0660", GROUP="plugdev", TAG+="uaccess"\n'
)
SERVICE_NAME = "maono-g3-mixer.service"
UPDATE_SERVICE_NAME = "maono-g3-update-check.service"
UPDATE_TIMER_NAME = "maono-g3-update-check.timer"

KNOWN_APP_RELPATHS = {
    "VERSION",
    "manager.py",
    "install_manifest.json",
    "app/__init__.py",
    "app/version.py",
    "app/maintenance.py",
    "app/hw_rgb.py",
    "app/control_suite.py",
    "app/daemon.py",
}

LEGACY_BIN_NAMES = {
    "maono-g3-manager",
    "maono-g3-suite",
    "g3-gui.py",
    "maono-g3-mixer.py",
    "g3-suite",
    "g3-config",
}

POSITIVE_CONTENT_MARKERS = (
    "maono-g3",
    "maono g3",
    "352f:0010",
    "control_suite.py",
    "daemon.py",
    "manager.py",
    "g3-gui.py",
    "maono-g3-mixer",
    "g3-suite",
)

SVG_ICON_CONTENT = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" rx="24" fill="#0d0d0d"/>
  <rect x="6" y="6" width="116" height="116" rx="20" fill="none" stroke="#facc15" stroke-width="4"/>
  <path d="M24 94 L46 34 L46 94 L68 54 L68 94 L88 68 L88 94" fill="none" stroke="#facc15" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/>
</svg>
"""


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
    def legacy_suite_root(self) -> Path:
        return self.home / ".local/share/g3-suite"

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
    def autostart_root(self) -> Path:
        return self.home / ".config/autostart"

    @property
    def systemd_root(self) -> Path:
        return self.home / ".config/systemd/user"

    @property
    def icons_root(self) -> Path:
        return self.home / ".local/share/icons"

    @property
    def manifest_path(self) -> Path:
        return self.install_root / "install_manifest.json"

    @property
    def daemon_runtime_path(self) -> Path:
        return self.config_root / "daemon_runtime.json"

    @property
    def repo_settings_path(self) -> Path:
        return self.config_root / "manager.json"

    @property
    def service_path(self) -> Path:
        return self.systemd_root / SERVICE_NAME

    @property
    def protected_ancestors(self) -> Set[Path]:
        return {
            Path("/"),
            self.home.resolve(),
            (self.home / ".local").resolve(),
            self.bin_root.resolve(),
            (self.home / ".local/share").resolve(),
            self.applications_root.resolve(),
            self.icons_root.resolve(),
            (self.home / ".config").resolve(),
            self.autostart_root.resolve(),
            (self.home / ".config/systemd").resolve(),
            self.systemd_root.resolve(),
        }


@dataclass
class ProcessInfo:
    pid: int
    role: str  # "daemon", "control_suite", "manager"
    cmdline: str
    script_path: str = ""


@dataclass
class MaintenancePlan:
    operation: str
    running_processes: List[ProcessInfo] = field(default_factory=list)
    files_to_remove: List[Path] = field(default_factory=list)
    unidentified_files: List[Path] = field(default_factory=list)
    config_exists: bool = False
    reset_config: bool = False
    retain_backups: bool = True


@dataclass
class MaintenanceResult:
    success: bool
    operation: str
    message: str
    backup_path: Optional[Path] = None
    stopped_pids: List[int] = field(default_factory=list)
    removed_paths: List[Path] = field(default_factory=list)
    skipped_unidentified: List[Path] = field(default_factory=list)
    installed_files: List[Path] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    verification: Dict[str, object] = field(default_factory=dict)


def default_runner(args: Sequence[str], check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), text=True, capture_output=True, check=check)


def _file_contains_maono_marker(path: Path) -> bool:
    try:
        if path.is_symlink():
            target_str = os.readlink(path).lower()
            if any(m in target_str for m in POSITIVE_CONTENT_MARKERS):
                return True
        if not path.is_file():
            return False
        data = path.read_bytes()[:8192].decode("utf-8", errors="ignore").lower()
        return any(marker in data for marker in POSITIVE_CONTENT_MARKERS)
    except OSError:
        return False


def is_safe_maono_target(target: Path, paths: InstallPaths, allow_config_dir: bool = False) -> Tuple[bool, str]:
    """Verify a path positively belongs to Maono G3 and is safe to remove."""
    try:
        home_resolved = paths.home.resolve()
        parent_resolved = target.parent.resolve()
        candidate = parent_resolved / target.name
    except OSError as exc:
        return False, f"Path resolution failed: {exc}"

    if candidate in paths.protected_ancestors:
        return False, f"Refusing protected directory: {candidate}"

    try:
        candidate.relative_to(home_resolved)
    except ValueError:
        return False, f"Path is outside user home directory: {candidate}"

    install_res = paths.install_root.resolve()
    if candidate == install_res or install_res in candidate.parents:
        if candidate == install_res:
            return True, "Maono G3 installation root"
        rel = candidate.relative_to(install_res).as_posix()
        if rel in KNOWN_APP_RELPATHS or rel in ("app", "__pycache__", "app/__pycache__"):
            return True, f"Known installation file: {rel}"
        if candidate.name.endswith(".pyc") and "__pycache__" in candidate.parts:
            return True, f"Python bytecode cache: {rel}"
        manifest_files = _read_manifest_files(paths)
        if str(candidate) in manifest_files or rel in manifest_files:
            return True, f"Manifest-tracked file: {rel}"
        if _file_contains_maono_marker(candidate):
            return True, f"Verified Maono G3 file in install root: {rel}"
        return False, f"Unrecognized file inside install root left untouched: {candidate}"

    legacy_res = paths.legacy_suite_root.resolve()
    if candidate == legacy_res or legacy_res in candidate.parents:
        if candidate.name == "decoder.py" and _file_contains_maono_marker(candidate):
            return True, "Legacy g3-suite decoder script"
        return False, f"Unrecognized item in legacy directory left untouched: {candidate}"

    config_res = paths.config_root.resolve()
    if candidate == config_res or config_res in candidate.parents:
        if allow_config_dir:
            return True, "Maono G3 user configuration"
        return False, "Configuration preserved unless explicitly reset or uninstalled"

    if parent_resolved == paths.bin_root.resolve():
        if candidate.name in LEGACY_BIN_NAMES:
            if not candidate.exists() and not candidate.is_symlink():
                return True, f"Launcher slot: {candidate.name}"
            if _file_contains_maono_marker(candidate):
                return True, f"Verified Maono G3 launcher: {candidate.name}"
            return False, f"File in ~/.local/bin lacks Maono G3 signature: {candidate}"
        return False, f"Unrelated binary in ~/.local/bin: {candidate}"

    if parent_resolved == paths.applications_root.resolve():
        if candidate.name.startswith("maono-g3") and candidate.name.endswith(".desktop"):
            if not candidate.exists() or _file_contains_maono_marker(candidate):
                return True, f"Maono G3 desktop entry: {candidate.name}"
        return False, f"Unrelated desktop entry: {candidate}"

    if parent_resolved == paths.autostart_root.resolve():
        if candidate.name.startswith("maono-g3") and candidate.name.endswith(".desktop"):
            if not candidate.exists() or _file_contains_maono_marker(candidate):
                return True, f"Maono G3 autostart entry: {candidate.name}"
        return False, f"Unrelated autostart entry: {candidate}"

    systemd_res = paths.systemd_root.resolve()
    if parent_resolved == systemd_res or (systemd_res in parent_resolved.parents and parent_resolved.name.endswith(".wants")):
        if candidate.name in (SERVICE_NAME, UPDATE_SERVICE_NAME, UPDATE_TIMER_NAME):
            if not candidate.exists() or candidate.is_symlink() or _file_contains_maono_marker(candidate):
                return True, f"Maono G3 systemd unit: {candidate.name}"
        return False, f"Unrelated systemd file: {candidate}"

    if parent_resolved == paths.icons_root.resolve() and candidate.name == "maono-g3.svg":
        if not candidate.exists() or _file_contains_maono_marker(candidate) or "facc15" in candidate.read_text(encoding="utf-8", errors="ignore"):
            return True, "Maono G3 generated SVG icon"

    return False, f"Path is not a recognized Maono G3 artifact: {candidate}"


def _read_manifest_files(paths: InstallPaths) -> Set[str]:
    try:
        if paths.manifest_path.is_file():
            data = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
            return set(data.get("files", []))
    except Exception:
        pass
    return set()


def _extract_script_path(argv: Sequence[str]) -> str:
    for arg in argv:
        if arg.endswith((".py", "maono-g3-suite", "maono-g3-manager", "g3-suite", "g3-config")):
            return arg
    return argv[0] if argv else ""


def classify_process_argv(argv: Sequence[str], paths: InstallPaths) -> Optional[Tuple[str, str]]:
    """Return (role, script_path) if argv belongs to Maono G3; otherwise None."""
    if not argv:
        return None
    joined = " ".join(argv)
    lower = joined.lower()
    script = _extract_script_path(argv)
    script_name = Path(script).name.lower() if script else ""
    install_marker = str(paths.install_root).lower()

    if script_name in ("control_suite.py", "g3-gui.py", "maono-g3-suite") or "maono-g3-suite" in lower:
        return "control_suite", script
    if script_name in ("maono-g3-mixer.py", "maono-g3-mixer"):
        return "daemon", script
    if script_name == "daemon.py" and ("maono-g3" in lower or install_marker in lower):
        return "daemon", script
    if script_name in ("maono-g3-manager", "g3-suite", "g3-config"):
        return "manager", script
    if script_name == "manager.py" and ("maono-g3" in lower or install_marker in lower):
        return "manager", script
    return None


def find_running_maono_processes(
    paths: InstallPaths,
    exclude_pids: Optional[Set[int]] = None,
    proc_entries: Optional[Iterable[Tuple[int, int, Sequence[str]]]] = None,
) -> List[ProcessInfo]:
    """Discover running Maono G3 processes owned by the current user."""
    excluded = set(exclude_pids or set())
    uid = os.getuid()
    results: List[ProcessInfo] = []

    if proc_entries is None:
        entries: List[Tuple[int, int, Sequence[str]]] = []
        proc_root = Path("/proc")
        if proc_root.is_dir():
            for child in proc_root.iterdir():
                if not child.name.isdigit():
                    continue
                pid = int(child.name)
                try:
                    st = child.stat()
                    if st.st_uid != uid:
                        continue
                    raw = (child / "cmdline").read_bytes()
                    argv = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
                    entries.append((pid, st.st_uid, argv))
                except OSError:
                    continue
    else:
        entries = list(proc_entries)

    for pid, proc_uid, argv in entries:
        if pid in excluded or proc_uid != uid:
            continue
        classified = classify_process_argv(argv, paths)
        if classified:
            role, script = classified
            results.append(ProcessInfo(pid=pid, role=role, cmdline=" ".join(argv), script_path=script))

    results.sort(key=lambda p: (p.role, p.pid))
    return results


def stop_maono_processes(
    paths: InstallPaths,
    exclude_pids: Optional[Set[int]] = None,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    use_systemd: bool = True,
    timeout: float = 2.0,
) -> List[int]:
    """Stop the Maono G3 user service and terminate running Maono G3 processes."""
    excluded = set(exclude_pids or set())
    excluded.add(os.getpid())

    if use_systemd:
        try:
            runner(["systemctl", "--user", "stop", SERVICE_NAME], check=False)
        except Exception:
            pass

    procs = find_running_maono_processes(paths, exclude_pids=excluded)
    stopped: List[int] = []
    for proc in procs:
        try:
            os.kill(proc.pid, signal.SIGTERM)
            stopped.append(proc.pid)
        except ProcessLookupError:
            stopped.append(proc.pid)
        except PermissionError:
            pass

    deadline = time.monotonic() + timeout
    while stopped and time.monotonic() < deadline:
        alive = []
        for pid in stopped:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
        if not alive:
            break
        time.sleep(0.1)

    for pid in stopped:
        try:
            os.kill(pid, 0)
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    return stopped


def find_hid_devices(sys_hidraw_root: Path = Path("/sys/class/hidraw")) -> List[Dict[str, object]]:
    devices: List[Dict[str, object]] = []
    if not sys_hidraw_root.is_dir():
        return devices
    for uevent in sorted(sys_hidraw_root.glob("hidraw*/device/uevent")):
        try:
            content = uevent.read_text(encoding="utf-8", errors="ignore")
            if TARGET_HID_ID in content:
                hid_name = uevent.parents[1].name
                dev_path = Path("/dev") / hid_name
                devices.append({
                    "node": str(dev_path),
                    "uevent": str(uevent),
                    "readable": os.access(dev_path, os.R_OK) if dev_path.exists() else False,
                    "writable": os.access(dev_path, os.W_OK) if dev_path.exists() else False,
                })
        except OSError:
            continue
    return devices


def is_udev_rule_installed(rule_path: Path = UDEV_RULE_PATH) -> bool:
    """Return True if a persistent Maono G3 (352f:0010) uaccess udev rule is present."""
    try:
        if not rule_path.is_file():
            return False
        text = rule_path.read_text(encoding="utf-8", errors="ignore").lower()
        return ("352f" in text) and ("0010" in text) and ("uaccess" in text or "0666" in text)
    except OSError:
        return False


def install_udev_rule(
    rule_path: Path = UDEV_RULE_PATH,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    force: bool = False,
    already_root: Optional[bool] = None,
) -> Tuple[bool, str]:
    """Install persistent udev permissions for Maono G3 (/dev/hidraw*) and reload udev.

    Uses direct write when already root, or pkexec for graphical elevation on desktop Linux.
    Returns (success, status_message).
    """
    if not force and is_udev_rule_installed(rule_path):
        return True, f"Persistent USB HID udev rule already installed at {rule_path}."

    is_root = (os.geteuid() == 0) if already_root is None else bool(already_root)
    if is_root:
        try:
            rule_path.parent.mkdir(parents=True, exist_ok=True)
            rule_path.write_text(UDEV_RULE_CONTENT, encoding="utf-8")
            os.chmod(rule_path, 0o644)
            r1 = runner(["udevadm", "control", "--reload-rules"], check=False)
            r2 = runner(["udevadm", "trigger", "--subsystem-match=hidraw"], check=False)
            if r1.returncode != 0 or r2.returncode != 0:
                err = (r1.stderr or r2.stderr or "").strip()
                return True, f"Installed {rule_path} (udevadm reload note: {err or 'replug deck if needed'})."
            return True, f"Installed persistent USB permissions at {rule_path} and reloaded udev."
        except OSError as exc:
            return False, f"Failed to write {rule_path}: {exc}"

    if runner is default_runner and not shutil.which("pkexec"):
        return (
            False,
            "pkexec is not available for graphical elevation. Run manually:\n"
            f"  echo '{UDEV_RULE_CONTENT.splitlines()[1]}' | sudo tee {rule_path} && "
            "sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw",
        )

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", prefix="maono-g3-udev-", suffix=".rules", delete=False, encoding="utf-8") as tf:
            tf.write(UDEV_RULE_CONTENT)
            tmp_path = Path(tf.name)
        os.chmod(tmp_path, 0o644)

        cmd = [
            "pkexec",
            "sh",
            "-c",
            'install -D -m 0644 "$1" "$2" && udevadm control --reload-rules && udevadm trigger --subsystem-match=hidraw',
            "--",
            str(tmp_path),
            str(rule_path),
        ]
        res = runner(cmd, check=False)
        if res.returncode == 0:
            return True, f"Installed persistent USB permissions at {rule_path} and reloaded udev."
        if res.returncode in (126, 127):
            return False, "Administrator authentication was cancelled; USB permissions rule was not installed."
        err = (res.stderr or res.stdout or "").strip()
        return False, f"Failed to install USB permissions rule (exit {res.returncode}): {err or 'unknown error'}"
    except OSError as exc:
        return False, f"Failed to invoke pkexec for USB permissions: {exc}"
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def read_daemon_runtime(paths: InstallPaths) -> Dict[str, object]:
    try:
        if paths.daemon_runtime_path.is_file():
            data = json.loads(paths.daemon_runtime_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def get_runtime_status(
    paths: InstallPaths,
    source_root: Optional[Path] = None,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    proc_entries: Optional[Iterable[Tuple[int, int, Sequence[str]]]] = None,
    sys_hidraw_root: Path = Path("/sys/class/hidraw"),
    udev_rule_path: Path = UDEV_RULE_PATH,
) -> Dict[str, object]:
    """Gather authoritative version, PID, path, service, and USB state."""
    source_version = read_version_file(Path(source_root) / "VERSION") if source_root else None
    installed_version = read_version_file(paths.install_root / "VERSION")
    if installed_version is None and (paths.app_root / "control_suite.py").is_file():
        installed_version = f"Unknown (VERSION file missing; expected {FALLBACK_VERSION})"

    procs = find_running_maono_processes(paths, proc_entries=proc_entries)
    daemon_procs = [p for p in procs if p.role == "daemon"]
    suite_procs = [p for p in procs if p.role == "control_suite"]
    manager_procs = [p for p in procs if p.role == "manager"]

    daemon_pids = [p.pid for p in daemon_procs]
    suite_pids = [p.pid for p in suite_procs]
    manager_pids = [p.pid for p in manager_procs]

    runtime_meta = read_daemon_runtime(paths)
    runtime_pid = runtime_meta.get("pid")
    runtime_ver = str(runtime_meta.get("version", "")).strip()

    if not daemon_pids:
        running_daemon_version = "Not running"
    elif isinstance(runtime_pid, int) and runtime_pid in daemon_pids and runtime_ver:
        running_daemon_version = runtime_ver
    else:
        inferred = None
        for dp in daemon_procs:
            if dp.script_path:
                sp = Path(dp.script_path)
                candidates = [sp.parent / "VERSION"]
                if len(sp.parents) > 1:
                    candidates.append(sp.parents[1] / "VERSION")
                for candidate in candidates:
                    v = read_version_file(candidate)
                    if v:
                        inferred = v
                        break
            if inferred:
                break
        running_daemon_version = inferred or "Unknown (pre-0.1.3 or external daemon)"

    systemd_state = "unknown"
    try:
        res = runner(["systemctl", "--user", "is-active", SERVICE_NAME], check=False)
        systemd_state = (res.stdout or res.stderr).strip() or "unknown"
    except Exception as exc:
        systemd_state = f"unavailable ({exc})"

    if daemon_pids:
        daemon_status = f"Running ({systemd_state})" if systemd_state == "active" else f"Running (process active, systemd: {systemd_state})"
    else:
        daemon_status = f"Stopped ({systemd_state})"

    version_mismatch = bool(
        installed_version
        and not installed_version.startswith("Unknown")
        and daemon_pids
        and running_daemon_version not in ("Not running",)
        and running_daemon_version != installed_version
    )

    hid_devices = find_hid_devices(sys_hidraw_root=sys_hidraw_root)
    usb_connected = len(hid_devices) > 0

    return {
        "source_version": source_version,
        "installed_version": installed_version or "Not installed",
        "running_daemon_version": running_daemon_version,
        "version_mismatch": version_mismatch,
        "daemon_pids": daemon_pids,
        "control_suite_pids": suite_pids,
        "manager_pids": manager_pids,
        "install_dir": str(paths.install_root),
        "manager_executable": str(paths.bin_root / "maono-g3-manager") if (paths.bin_root / "maono-g3-manager").exists() else str(paths.install_root / "manager.py"),
        "suite_executable": str(paths.app_root / "control_suite.py"),
        "daemon_executable": daemon_procs[0].script_path if daemon_procs and daemon_procs[0].script_path else str(paths.app_root / "daemon.py"),
        "daemon_status": daemon_status,
        "systemd_state": systemd_state,
        "usb_connected": usb_connected,
        "hid_devices": hid_devices,
        "udev_rule_installed": is_udev_rule_installed(udev_rule_path),
    }


def backup_existing(paths: InstallPaths, tag: str = "") -> Optional[Path]:
    if not paths.install_root.exists() and not paths.config_root.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder_name = f"{stamp}-{tag}" if tag else stamp
    backup = paths.backup_root / folder_name
    suffix = 1
    while backup.exists():
        backup = paths.backup_root / f"{folder_name}-{suffix}"
        suffix += 1
    backup.mkdir(parents=True, exist_ok=True)
    for label, src in (("install", paths.install_root), ("config", paths.config_root)):
        if src.exists():
            shutil.copytree(src, backup / label, dirs_exist_ok=True)
    return backup


def discover_maono_artifacts(paths: InstallPaths) -> Tuple[List[Path], List[Path]]:
    """Return (positively_identified_paths, unrecognized_paths_to_leave_alone)."""
    removable: List[Path] = []
    unidentified: List[Path] = []

    def check_candidate(p: Path):
        if not p.exists() and not p.is_symlink():
            return
        safe, _reason = is_safe_maono_target(p, paths, allow_config_dir=False)
        if safe:
            removable.append(p)
        else:
            unidentified.append(p)

    if paths.install_root.exists():
        for root_dir, dirs, files in os.walk(paths.install_root, topdown=False):
            rpath = Path(root_dir)
            for fname in files:
                check_candidate(rpath / fname)
            for dname in dirs:
                dpath = rpath / dname
                if dname in ("app", "__pycache__"):
                    safe, _ = is_safe_maono_target(dpath, paths)
                    if safe:
                        removable.append(dpath)
                else:
                    unidentified.append(dpath)

    if paths.legacy_suite_root.exists():
        for root_dir, dirs, files in os.walk(paths.legacy_suite_root, topdown=False):
            rpath = Path(root_dir)
            for fname in files:
                check_candidate(rpath / fname)

    if paths.bin_root.is_dir():
        for name in sorted(LEGACY_BIN_NAMES):
            check_candidate(paths.bin_root / name)

    if paths.applications_root.is_dir():
        for item in sorted(paths.applications_root.glob("maono-g3*.desktop")):
            check_candidate(item)

    if paths.autostart_root.is_dir():
        for item in sorted(paths.autostart_root.glob("maono-g3*.desktop")):
            check_candidate(item)

    if paths.systemd_root.is_dir():
        check_candidate(paths.service_path)
        for wants_link in sorted(paths.systemd_root.glob(f"*.wants/{SERVICE_NAME}")):
            check_candidate(wants_link)

    check_candidate(paths.icons_root / "maono-g3.svg")

    return removable, unidentified


def plan_clean_reinstall(
    paths: InstallPaths,
    reset_config: bool = False,
    exclude_pids: Optional[Set[int]] = None,
    proc_entries: Optional[Iterable[Tuple[int, int, Sequence[str]]]] = None,
) -> MaintenancePlan:
    excluded = set(exclude_pids or set())
    excluded.add(os.getpid())
    procs = find_running_maono_processes(paths, exclude_pids=excluded, proc_entries=proc_entries)
    removable, unidentified = discover_maono_artifacts(paths)
    return MaintenancePlan(
        operation="Clean Reinstall",
        running_processes=procs,
        files_to_remove=removable,
        unidentified_files=unidentified,
        config_exists=paths.config_root.exists(),
        reset_config=reset_config,
    )


def _remove_single_target(target: Path, paths: InstallPaths, allow_config_dir: bool = False) -> Tuple[bool, str]:
    safe, reason = is_safe_maono_target(target, paths, allow_config_dir=allow_config_dir)
    if not safe:
        return False, reason
    try:
        if target.is_symlink() or target.is_file():
            target.unlink()
            return True, f"Removed {target}"
        if target.is_dir():
            if allow_config_dir and target.resolve() == paths.config_root.resolve():
                shutil.rmtree(target)
                return True, f"Removed directory {target}"
            if not any(target.iterdir()):
                target.rmdir()
                return True, f"Removed empty directory {target}"
            return False, f"Directory not empty (contains preserved files): {target}"
    except OSError as exc:
        return False, f"Failed to remove {target}: {exc}"
    return False, f"Nothing to remove at {target}"


def _write_installed_files(source_root: Path, paths: InstallPaths) -> List[Path]:
    app_src = source_root / "app"
    required_sources = [
        source_root / "VERSION",
        source_root / "manager.py",
        app_src / "__init__.py",
        app_src / "version.py",
        app_src / "maintenance.py",
        app_src / "hw_rgb.py",
        app_src / "control_suite.py",
        app_src / "daemon.py",
    ]
    missing = [str(p) for p in required_sources if not p.is_file()]
    if missing:
        raise RuntimeError(f"Incomplete source package; missing: {', '.join(missing)}")

    paths.app_root.mkdir(parents=True, exist_ok=True)
    paths.bin_root.mkdir(parents=True, exist_ok=True)
    paths.applications_root.mkdir(parents=True, exist_ok=True)
    paths.systemd_root.mkdir(parents=True, exist_ok=True)
    paths.icons_root.mkdir(parents=True, exist_ok=True)
    paths.config_root.mkdir(parents=True, exist_ok=True)

    installed: List[Path] = []
    copy_pairs = [
        (source_root / "VERSION", paths.install_root / "VERSION"),
        (source_root / "manager.py", paths.install_root / "manager.py"),
        (app_src / "__init__.py", paths.app_root / "__init__.py"),
        (app_src / "version.py", paths.app_root / "version.py"),
        (app_src / "maintenance.py", paths.app_root / "maintenance.py"),
        (app_src / "hw_rgb.py", paths.app_root / "hw_rgb.py"),
        (app_src / "control_suite.py", paths.app_root / "control_suite.py"),
        (app_src / "daemon.py", paths.app_root / "daemon.py"),
    ]
    for src, dst in copy_pairs:
        shutil.copy2(src, dst)
        installed.append(dst)

    (paths.install_root / "manager.py").chmod(0o755)
    (paths.app_root / "control_suite.py").chmod(0o755)
    (paths.app_root / "daemon.py").chmod(0o755)

    svg_icon = paths.icons_root / "maono-g3.svg"
    if not svg_icon.exists():
        svg_icon.write_text(SVG_ICON_CONTENT, encoding="utf-8")
    installed.append(svg_icon)

    custom_png = paths.icons_root / "maono-g3.png"
    icon_ref = str(custom_png) if custom_png.is_file() else str(svg_icon)

    manager_launcher = paths.bin_root / "maono-g3-manager"
    suite_launcher = paths.bin_root / "maono-g3-suite"
    manager_launcher.write_text(
        f"#!/bin/sh\nexec python3 '{paths.install_root / 'manager.py'}' \"$@\"\n",
        encoding="utf-8",
    )
    suite_launcher.write_text(
        f"#!/bin/sh\nexec python3 '{paths.app_root / 'control_suite.py'}' \"$@\"\n",
        encoding="utf-8",
    )
    manager_launcher.chmod(0o755)
    suite_launcher.chmod(0o755)
    installed.extend([manager_launcher, suite_launcher])

    service_file = paths.service_path
    service_file.write_text(
        "[Unit]\n"
        "Description=Maono G3 Audio Mixer Daemon\n"
        "After=default.target pipewire.service pulseaudio.service\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={paths.install_root}\n"
        f"ExecStart=/usr/bin/env python3 {paths.app_root / 'daemon.py'}\n"
        "Restart=on-failure\n"
        "RestartSec=2\n\n"
        "[Install]\n"
        "WantedBy=default.target\n",
        encoding="utf-8",
    )
    installed.append(service_file)

    mgr_desktop = paths.applications_root / "maono-g3-manager.desktop"
    suite_desktop = paths.applications_root / "maono-g3-suite.desktop"
    mgr_desktop.write_text(
        "# Maono G3 Manager desktop launcher\n"
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=Maono G3 Manager\n"
        "Comment=Install, clean reinstall, repair and diagnose Maono G3 software\n"
        f"Exec={manager_launcher}\n"
        f"Icon={icon_ref}\n"
        "Terminal=false\n"
        "Categories=Settings;AudioVideo;\n",
        encoding="utf-8",
    )
    suite_desktop.write_text(
        "# Maono G3 Control Suite desktop launcher\n"
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=Maono G3 Control Suite\n"
        "Comment=Control the Maono G3 audio deck\n"
        f"Exec={suite_launcher}\n"
        f"Icon={icon_ref}\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Audio;Mixer;\n",
        encoding="utf-8",
    )
    installed.extend([mgr_desktop, suite_desktop])

    installed_ver = get_version([source_root])
    manifest_data = {
        "version": installed_ver,
        "installed_at": datetime.now().isoformat(timespec="seconds"),
        "install_root": str(paths.install_root),
        "files": [str(p) for p in installed],
    }
    paths.manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
    installed.append(paths.manifest_path)

    return installed


def verify_installation(paths: InstallPaths, expected_version: Optional[str] = None) -> Dict[str, object]:
    required_files = [
        paths.install_root / "VERSION",
        paths.install_root / "manager.py",
        paths.app_root / "__init__.py",
        paths.app_root / "version.py",
        paths.app_root / "maintenance.py",
        paths.app_root / "hw_rgb.py",
        paths.app_root / "control_suite.py",
        paths.app_root / "daemon.py",
        paths.bin_root / "maono-g3-manager",
        paths.bin_root / "maono-g3-suite",
        paths.service_path,
        paths.applications_root / "maono-g3-manager.desktop",
        paths.applications_root / "maono-g3-suite.desktop",
        paths.manifest_path,
    ]
    missing = [str(p) for p in required_files if not p.is_file()]
    non_executable = [
        str(p)
        for p in (paths.bin_root / "maono-g3-manager", paths.bin_root / "maono-g3-suite")
        if p.is_file() and not os.access(p, os.X_OK)
    ]
    installed_ver = read_version_file(paths.install_root / "VERSION")
    version_ok = bool(installed_ver) and (expected_version is None or installed_ver == expected_version)
    ok = not missing and not non_executable and version_ok
    return {
        "ok": ok,
        "installed_version": installed_ver,
        "expected_version": expected_version,
        "version_ok": version_ok,
        "missing_files": missing,
        "non_executable": non_executable,
    }


def _activate_systemd_service(
    runner: Callable[..., subprocess.CompletedProcess],
    use_systemd: bool,
    warnings: List[str],
) -> None:
    if not use_systemd:
        return
    for cmd in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", SERVICE_NAME],
        ["systemctl", "--user", "restart", SERVICE_NAME],
    ):
        try:
            res = runner(cmd, check=False)
            if res.returncode != 0:
                err = (res.stderr or res.stdout).strip()
                warnings.append(f"Command {' '.join(cmd)} exited {res.returncode}: {err}")
        except Exception as exc:
            warnings.append(f"Command {' '.join(cmd)} failed: {exc}")


def clean_reinstall(
    source_root: Path,
    paths: InstallPaths,
    reset_config: bool = False,
    exclude_pids: Optional[Set[int]] = None,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    use_systemd: bool = True,
) -> MaintenanceResult:
    """Perform a safe Clean Reinstall of Maono G3."""
    source_root = Path(source_root).resolve()
    expected_version = get_version([source_root])
    warnings: List[str] = []

    backup_path = backup_existing(paths, tag="pre-clean-reinstall")
    stopped_pids = stop_maono_processes(
        paths,
        exclude_pids=exclude_pids,
        runner=runner,
        use_systemd=use_systemd,
    )

    removable, unidentified = discover_maono_artifacts(paths)
    removed_paths: List[Path] = []
    skipped_unidentified: List[Path] = list(unidentified)

    for target in removable:
        ok, msg = _remove_single_target(target, paths, allow_config_dir=False)
        if ok:
            removed_paths.append(target)
        elif target.exists() or target.is_symlink():
            skipped_unidentified.append(target)
            warnings.append(msg)

    if paths.install_root.exists() and not any(paths.install_root.iterdir()):
        _remove_single_target(paths.install_root, paths, allow_config_dir=False)

    if reset_config and paths.config_root.exists():
        ok, msg = _remove_single_target(paths.config_root, paths, allow_config_dir=True)
        if ok:
            removed_paths.append(paths.config_root)
        else:
            warnings.append(msg)

    installed_files = _write_installed_files(source_root, paths)
    _activate_systemd_service(runner, use_systemd, warnings)

    verification = verify_installation(paths, expected_version=expected_version)
    if not verification["ok"]:
        warnings.append(f"Verification reported issues: {verification}")

    summary = (
        f"Clean Reinstall of Maono G3 {expected_version} completed. "
        f"Backup: {backup_path or 'none needed'}. "
        f"Removed {len(removed_paths)} outdated item(s); "
        f"configuration {'reset (backed up first)' if reset_config else 'preserved'}."
    )
    if skipped_unidentified:
        summary += f" Left {len(skipped_unidentified)} unrecognized file(s) untouched."

    return MaintenanceResult(
        success=bool(verification["ok"]),
        operation="Clean Reinstall",
        message=summary,
        backup_path=backup_path,
        stopped_pids=stopped_pids,
        removed_paths=removed_paths,
        skipped_unidentified=skipped_unidentified,
        installed_files=installed_files,
        warnings=warnings,
        verification=verification,
    )


def repair_installation(
    source_root: Path,
    paths: InstallPaths,
    exclude_pids: Optional[Set[int]] = None,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    use_systemd: bool = True,
) -> MaintenanceResult:
    """Replace missing or damaged Maono G3 files without deleting user configuration."""
    source_root = Path(source_root).resolve()
    expected_version = get_version([source_root])
    warnings: List[str] = []

    backup_path = backup_existing(paths, tag="pre-repair")
    stopped_pids = stop_maono_processes(
        paths,
        exclude_pids=exclude_pids,
        runner=runner,
        use_systemd=use_systemd,
    )

    installed_files = _write_installed_files(source_root, paths)
    _activate_systemd_service(runner, use_systemd, warnings)
    verification = verify_installation(paths, expected_version=expected_version)

    return MaintenanceResult(
        success=bool(verification["ok"]),
        operation="Repair Installation",
        message=(
            f"Repair Installation of Maono G3 {expected_version} completed. "
            f"User configuration preserved. Backup: {backup_path or 'none needed'}."
        ),
        backup_path=backup_path,
        stopped_pids=stopped_pids,
        installed_files=installed_files,
        warnings=warnings,
        verification=verification,
    )


def complete_uninstall(
    paths: InstallPaths,
    retain_backups: bool = True,
    exclude_pids: Optional[Set[int]] = None,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    use_systemd: bool = True,
) -> MaintenanceResult:
    """Remove Maono G3 application files, launchers, service, and configuration."""
    warnings: List[str] = []
    backup_path: Optional[Path] = None

    if retain_backups:
        backup_path = backup_existing(paths, tag="uninstall-config")

    if use_systemd:
        try:
            runner(["systemctl", "--user", "disable", "--now", SERVICE_NAME], check=False)
        except Exception as exc:
            warnings.append(f"systemctl disable warning: {exc}")

    stopped_pids = stop_maono_processes(
        paths,
        exclude_pids=exclude_pids,
        runner=runner,
        use_systemd=use_systemd,
    )

    removable, unidentified = discover_maono_artifacts(paths)
    removed_paths: List[Path] = []
    skipped_unidentified: List[Path] = list(unidentified)

    for target in removable:
        ok, msg = _remove_single_target(target, paths, allow_config_dir=False)
        if ok:
            removed_paths.append(target)
        elif target.exists() or target.is_symlink():
            skipped_unidentified.append(target)
            warnings.append(msg)

    if paths.install_root.exists() and not any(paths.install_root.iterdir()):
        _remove_single_target(paths.install_root, paths, allow_config_dir=False)

    if paths.config_root.exists():
        ok, msg = _remove_single_target(paths.config_root, paths, allow_config_dir=True)
        if ok:
            removed_paths.append(paths.config_root)
        else:
            warnings.append(msg)

    if not retain_backups and paths.backup_root.exists():
        shutil.rmtree(paths.backup_root, ignore_errors=True)
        removed_paths.append(paths.backup_root)

    if use_systemd:
        try:
            runner(["systemctl", "--user", "daemon-reload"], check=False)
        except Exception:
            pass

    msg = f"Maono G3 uninstalled ({len(removed_paths)} item(s) removed)."
    if retain_backups and backup_path:
        msg += f" Configuration backup retained at {backup_path}."
    if skipped_unidentified:
        msg += f" Left {len(skipped_unidentified)} unrecognized file(s) untouched."

    return MaintenanceResult(
        success=True,
        operation="Complete Uninstall",
        message=msg,
        backup_path=backup_path,
        stopped_pids=stopped_pids,
        removed_paths=removed_paths,
        skipped_unidentified=skipped_unidentified,
        warnings=warnings,
    )


def collect_diagnostics(
    paths: InstallPaths,
    source_root: Optional[Path] = None,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    proc_entries: Optional[Iterable[Tuple[int, int, Sequence[str]]]] = None,
    sys_hidraw_root: Path = Path("/sys/class/hidraw"),
    udev_rule_path: Path = UDEV_RULE_PATH,
) -> Tuple[List[str], str]:
    """Run full system diagnostics and return (findings_list, formatted_report)."""
    status = get_runtime_status(
        paths,
        source_root=source_root,
        runner=runner,
        proc_entries=proc_entries,
        sys_hidraw_root=sys_hidraw_root,
        udev_rule_path=udev_rule_path,
    )
    findings: List[str] = []

    suite_pids = status["control_suite_pids"]
    daemon_pids = status["daemon_pids"]
    manager_pids = status["manager_pids"]
    if len(suite_pids) > 1:
        findings.append(f"[WARN] Multiple Control Suite instances detected (PIDs: {suite_pids}). Close duplicate windows.")
    else:
        findings.append(f"[OK] Control Suite instance count: {len(suite_pids)} (PIDs: {suite_pids or 'none'}).")

    if len(daemon_pids) > 1:
        findings.append(f"[ERROR] Multiple daemon instances detected (PIDs: {daemon_pids}). Run Clean Reinstall or stop duplicate daemons.")
    elif len(daemon_pids) == 1:
        findings.append(f"[OK] Single daemon instance running (PID: {daemon_pids[0]}).")
    else:
        findings.append("[WARN] Background daemon is not currently running.")

    if status["version_mismatch"]:
        findings.append(
            f"[ERROR] Version mismatch: installed version is {status['installed_version']}, "
            f"but running daemon is {status['running_daemon_version']}. Restart daemon or run Clean Reinstall."
        )
    else:
        findings.append(
            f"[OK] Version consistency: installed={status['installed_version']}, "
            f"running_daemon={status['running_daemon_version']}."
        )

    if paths.install_root.exists():
        verif = verify_installation(paths)
        if verif["missing_files"]:
            findings.append(f"[ERROR] Missing installed application files: {', '.join(verif['missing_files'])}")
        else:
            findings.append("[OK] All required application files are present in installation directory.")
        if verif["non_executable"]:
            findings.append(f"[WARN] Non-executable launchers: {', '.join(verif['non_executable'])}")
    else:
        findings.append("[WARN] Application is not yet installed in ~/.local/share/maono-g3.")

    if paths.service_path.is_file():
        svc_text = paths.service_path.read_text(encoding="utf-8", errors="ignore")
        expected_exec = str(paths.app_root / "daemon.py")
        if expected_exec not in svc_text:
            findings.append(f"[ERROR] Incorrect ExecStart path in {paths.service_path} (expected {expected_exec}).")
        else:
            findings.append(f"[OK] Systemd service ExecStart points to {expected_exec}.")
    else:
        findings.append(f"[WARN] Systemd user service unit not found at {paths.service_path}.")

    legacy_present = [
        str(paths.bin_root / name)
        for name in ("g3-gui.py", "maono-g3-mixer.py", "g3-suite", "g3-config")
        if (paths.bin_root / name).exists() or (paths.bin_root / name).is_symlink()
    ]
    if legacy_present:
        findings.append(f"[WARN] Legacy prototype scripts detected (Clean Reinstall will remove them): {', '.join(legacy_present)}")

    path_env = os.environ.get("PATH", "")
    if str(paths.bin_root) not in path_env.split(":"):
        findings.append(f"[WARN] {paths.bin_root} is not in PATH; use full path or desktop menu entries.")

    if status["udev_rule_installed"]:
        findings.append(f"[OK] Persistent Maono G3 USB udev rule installed at {udev_rule_path}.")
    else:
        findings.append(
            f"[WARN] Persistent Maono G3 USB udev rule missing ({udev_rule_path}). "
            "Use Maono G3 Manager -> Setup Wizard or 'Install USB Permissions' to prevent /dev/hidraw* permission errors."
        )

    hid_devices = status["hid_devices"]
    if not hid_devices:
        findings.append(f"[WARN] Maono G3 USB HID interface ({TARGET_HID_ID}) not detected. Check USB cable/port.")
    else:
        for dev in hid_devices:
            if not dev["readable"] or not dev["writable"]:
                findings.append(
                    f"[ERROR] HID permission problem on {dev['node']} (read={dev['readable']}, write={dev['writable']}). "
                    "Run 'Install USB Permissions' in Maono G3 Manager to install 70-maono-g3.rules."
                )
            else:
                findings.append(f"[OK] Maono G3 HID interface accessible at {dev['node']} (read/write OK).")

    pactl_info_out = ""
    try:
        p_info = runner(["pactl", "info"], check=False)
        pactl_info_out = p_info.stdout or p_info.stderr
        if p_info.returncode != 0:
            findings.append(f"[ERROR] Audio server query (pactl info) failed: {pactl_info_out.strip()}")
        else:
            server_line = next((l for l in pactl_info_out.splitlines() if "Server Name:" in l), "Server Name: unknown")
            sink_line = next((l for l in pactl_info_out.splitlines() if "Default Sink:" in l), "Default Sink: unknown")
            findings.append(f"[OK] Audio server reachable ({server_line.strip()} | {sink_line.strip()}).")
    except Exception as exc:
        pactl_info_out = str(exc)
        findings.append(f"[ERROR] Audio routing tool 'pactl' unavailable: {exc}")

    sinks_out = ""
    try:
        s_res = runner(["pactl", "list", "short", "sinks"], check=False)
        sinks_out = s_res.stdout or ""
        available_sinks = {line.split("	")[1] for line in sinks_out.splitlines() if len(line.split("	")) >= 2}
        cfg_file = paths.config_root / "config.json"
        if cfg_file.is_file():
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            submix_outputs = cfg.get("submix_outputs", {})
            for pos, label in (("0", "LIVE"), ("1", "HP"), ("2", "CHAT")):
                configured_sink = str(submix_outputs.get(pos, "")).strip()
                if configured_sink and available_sinks and configured_sink not in available_sinks:
                    findings.append(
                        f"[WARN] Submix {label} sink '{configured_sink}' is not currently available in PipeWire/PulseAudio."
                    )
    except Exception as exc:
        findings.append(f"[WARN] Could not verify Submix audio sinks: {exc}")

    report_sections = [
        "====================================================================",
        "MAONO G3 LINUX DIAGNOSTIC REPORT",
        f"Generated: {datetime.now().isoformat(timespec='seconds')}",
        "====================================================================",
        "",
        "--- SUMMARY FINDINGS ---",
        "\n".join(findings),
        "",
        "--- VERSION & PROCESS TELEMETRY ---",
        f"Source package version:  {status['source_version'] or 'N/A (running installed)'}",
        f"Installed version:       {status['installed_version']}",
        f"Running daemon version:  {status['running_daemon_version']}",
        f"Version mismatch:        {'YES' if status['version_mismatch'] else 'No'}",
        f"Daemon status:           {status['daemon_status']}",
        f"Daemon PID(s):           {', '.join(map(str, daemon_pids)) if daemon_pids else 'None'}",
        f"Control Suite PID(s):    {', '.join(map(str, suite_pids)) if suite_pids else 'None'}",
        f"Manager PID(s):          {', '.join(map(str, manager_pids)) if manager_pids else 'None'}",
        f"Installation directory:  {status['install_dir']}",
        f"Manager executable:      {status['manager_executable']}",
        f"Control Suite executable:{status['suite_executable']}",
        f"Daemon executable:       {status['daemon_executable']}",
        f"USB HID connected:       {'Yes' if status['usb_connected'] else 'No'}",
        "",
        "--- AUDIO SERVER (pactl info) ---",
        pactl_info_out.strip() or "(no output)",
        "",
        "--- AVAILABLE AUDIO SINKS ---",
        sinks_out.strip() or "(no output)",
    ]

    return findings, "\n".join(report_sections)


def parse_version_key(version: Optional[str]) -> Optional[Tuple[int, int, int, int, int]]:
    """Parse semver-like strings (e.g. '1.0.8', '1.0.0-rc1', '0.1.10-alpha') into a sortable tuple."""
    if not version:
        return None
    m = re.match(r"^\s*v?(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)(\d*))?\s*$", str(version), re.IGNORECASE)
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_kind = (m.group(4) or "").lower()
    pre_num = int(m.group(5)) if m.group(5) else 0
    # Final releases sort above rc > beta > alpha
    rank_map = {"": 3, "rc": 2, "beta": 1, "alpha": 0}
    return (major, minor, patch, rank_map.get(pre_kind, 0), pre_num)


def compare_versions(version_a: Optional[str], version_b: Optional[str]) -> Optional[int]:
    """Return 1 if version_a > version_b, -1 if version_a < version_b, 0 if equal, or None if unparseable."""
    ka = parse_version_key(version_a)
    kb = parse_version_key(version_b)
    if ka is None or kb is None:
        return None
    if ka > kb:
        return 1
    if ka < kb:
        return -1
    return 0


def list_rollback_versions(paths: InstallPaths) -> List[Dict[str, object]]:
    """List saved backup snapshots under ~/.local/share/maono-g3-backups that contain an installable version."""
    entries: List[Dict[str, object]] = []
    if not paths.backup_root.is_dir():
        return entries

    for child in sorted(paths.backup_root.iterdir(), key=lambda p: p.name, reverse=True):
        if not child.is_dir():
            continue
        inst_dir = child / "install"
        if not ((inst_dir / "app" / "control_suite.py").is_file() and (inst_dir / "app" / "daemon.py").is_file()):
            continue
        ver = read_version_file(inst_dir / "VERSION") or "Unknown"
        has_config = (child / "config").is_dir()

        # Parse timestamp prefix YYYYMMDD-HHMMSS[-tag]
        m = re.match(r"^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})(?:-(.+))?$", child.name)
        if m:
            stamp = f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}:{m.group(5)}:{m.group(6)}"
            tag = m.group(7) or "backup"
        else:
            stamp = child.name
            tag = "backup"

        entries.append({
            "name": child.name,
            "path": child,
            "version": ver,
            "timestamp": stamp,
            "tag": tag,
            "has_config": has_config,
            "label": f"v{ver} · {stamp} ({tag})",
        })
    return entries


def _write_launchers_and_service(paths: InstallPaths) -> List[Path]:
    """Regenerate launchers, desktop entries, and systemd user service for paths.install_root."""
    paths.bin_root.mkdir(parents=True, exist_ok=True)
    paths.applications_root.mkdir(parents=True, exist_ok=True)
    paths.systemd_root.mkdir(parents=True, exist_ok=True)
    paths.icons_root.mkdir(parents=True, exist_ok=True)

    written: List[Path] = []
    for script in (
        paths.install_root / "manager.py",
        paths.app_root / "control_suite.py",
        paths.app_root / "daemon.py",
    ):
        if script.is_file():
            script.chmod(0o755)

    svg_icon = paths.icons_root / "maono-g3.svg"
    if not svg_icon.exists():
        svg_icon.write_text(SVG_ICON_CONTENT, encoding="utf-8")
    written.append(svg_icon)

    custom_png = paths.icons_root / "maono-g3.png"
    icon_ref = str(custom_png) if custom_png.is_file() else str(svg_icon)

    manager_launcher = paths.bin_root / "maono-g3-manager"
    suite_launcher = paths.bin_root / "maono-g3-suite"
    manager_launcher.write_text(
        f"#!/bin/sh\nexec python3 '{paths.install_root / 'manager.py'}' \"$@\"\n",
        encoding="utf-8",
    )
    suite_launcher.write_text(
        f"#!/bin/sh\nexec python3 '{paths.app_root / 'control_suite.py'}' \"$@\"\n",
        encoding="utf-8",
    )
    manager_launcher.chmod(0o755)
    suite_launcher.chmod(0o755)
    written.extend([manager_launcher, suite_launcher])

    service_file = paths.service_path
    service_file.write_text(
        "[Unit]\n"
        "Description=Maono G3 Audio Mixer Daemon\n"
        "After=default.target pipewire.service pulseaudio.service\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={paths.install_root}\n"
        f"ExecStart=/usr/bin/env python3 {paths.app_root / 'daemon.py'}\n"
        "Restart=on-failure\n"
        "RestartSec=2\n\n"
        "[Install]\n"
        "WantedBy=default.target\n",
        encoding="utf-8",
    )
    written.append(service_file)

    mgr_desktop = paths.applications_root / "maono-g3-manager.desktop"
    suite_desktop = paths.applications_root / "maono-g3-suite.desktop"
    mgr_desktop.write_text(
        "# Maono G3 Manager desktop launcher\n"
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=Maono G3 Manager\n"
        "Comment=Install, update, roll back, repair and diagnose Maono G3 software\n"
        f"Exec={manager_launcher}\n"
        f"Icon={icon_ref}\n"
        "Terminal=false\n"
        "Categories=Settings;AudioVideo;\n",
        encoding="utf-8",
    )
    suite_desktop.write_text(
        "# Maono G3 Control Suite desktop launcher\n"
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=Maono G3 Control Suite\n"
        "Comment=Control the Maono G3 audio deck\n"
        f"Exec={suite_launcher}\n"
        f"Icon={icon_ref}\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Audio;Mixer;\n",
        encoding="utf-8",
    )
    written.extend([mgr_desktop, suite_desktop])
    return written


def rollback_to_backup(
    backup_dir: Path,
    paths: InstallPaths,
    restore_config: bool = False,
    exclude_pids: Optional[Set[int]] = None,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    use_systemd: bool = True,
) -> MaintenanceResult:
    """Safely roll back the installed Maono G3 application to a saved backup snapshot."""
    backup_dir = Path(backup_dir).resolve()
    backup_root_resolved = paths.backup_root.resolve()
    if backup_root_resolved not in backup_dir.parents or not backup_dir.is_dir():
        raise ValueError(f"Refusing to roll back from path outside {paths.backup_root}: {backup_dir}")

    src_install = backup_dir / "install"
    if not ((src_install / "app" / "control_suite.py").is_file() and (src_install / "app" / "daemon.py").is_file()):
        raise RuntimeError(f"Backup snapshot is missing required app files: {backup_dir}")

    target_version = read_version_file(src_install / "VERSION") or "Unknown"
    warnings: List[str] = []

    safety_backup = backup_existing(paths, tag="pre-rollback")
    stopped_pids = stop_maono_processes(
        paths,
        exclude_pids=exclude_pids,
        runner=runner,
        use_systemd=use_systemd,
    )

    if paths.install_root.exists():
        shutil.rmtree(paths.install_root)
    shutil.copytree(src_install, paths.install_root)

    if restore_config and (backup_dir / "config").is_dir():
        if paths.config_root.exists():
            shutil.rmtree(paths.config_root)
        shutil.copytree(backup_dir / "config", paths.config_root)

    written = _write_launchers_and_service(paths)
    _activate_systemd_service(runner, use_systemd, warnings)

    installed_ver = read_version_file(paths.install_root / "VERSION") or "Unknown"
    ok = (
        (paths.app_root / "control_suite.py").is_file()
        and (paths.app_root / "daemon.py").is_file()
        and installed_ver == target_version
    )
    summary = (
        f"Rolled back Maono G3 to {target_version} from snapshot {backup_dir.name}. "
        f"Safety backup: {safety_backup or 'none'}. "
        f"Configuration {'restored from snapshot' if (restore_config and (backup_dir / 'config').is_dir()) else 'preserved'}."
    )
    return MaintenanceResult(
        success=ok,
        operation="Version Rollback",
        message=summary,
        backup_path=safety_backup,
        stopped_pids=stopped_pids,
        installed_files=written,
        warnings=warnings,
        verification={"ok": ok, "installed_version": installed_ver, "expected_version": target_version},
    )


def get_daemon_autostart_enabled(
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
) -> bool:
    """Return True if maono-g3-mixer.service is enabled to start automatically on login."""
    try:
        res = runner(["systemctl", "--user", "is-enabled", SERVICE_NAME], check=False)
        state = (res.stdout or res.stderr or "").strip().lower()
        return state in ("enabled", "static", "enabled-runtime")
    except Exception:
        return False


def set_daemon_autostart(
    enabled: bool,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
) -> Tuple[bool, str]:
    """Enable or disable automatic startup of maono-g3-mixer.service on user login."""
    cmd = ["systemctl", "--user", "enable" if enabled else "disable", SERVICE_NAME]
    try:
        res = runner(cmd, check=False)
        if res.returncode == 0:
            return True, f"Auto-start on login {'enabled' if enabled else 'disabled'}."
        err = (res.stderr or res.stdout or "").strip()
        return False, f"Could not update auto-start setting: {err or f'exit {res.returncode}'}"
    except Exception as exc:
        return False, f"Could not update auto-start setting: {exc}"


def control_daemon_service(
    action: str,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
) -> Tuple[bool, str]:
    """Start, stop, or restart maono-g3-mixer.service via systemd --user."""
    act = str(action).strip().lower()
    if act not in ("start", "stop", "restart"):
        raise ValueError(f"Unsupported daemon action: {action}")
    try:
        runner(["systemctl", "--user", "daemon-reload"], check=False)
        res = runner(["systemctl", "--user", act, SERVICE_NAME], check=False)
        if res.returncode == 0:
            return True, f"Daemon {act} completed."
        err = (res.stderr or res.stdout or "").strip()
        return False, f"Daemon {act} failed: {err or f'exit {res.returncode}'}"
    except Exception as exc:
        return False, f"Daemon {act} failed: {exc}"


def get_daemon_logs(
    lines: int = 80,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
) -> str:
    """Return recent journald logs for maono-g3-mixer.service."""
    n = max(10, min(500, int(lines)))
    try:
        res = runner(
            ["journalctl", "--user", "-u", SERVICE_NAME, "-n", str(n), "--no-pager"],
            check=False,
        )
        text = (res.stdout or "").strip()
        if text:
            return text
        err = (res.stderr or "").strip()
        return err or "No daemon logs recorded yet."
    except Exception as exc:
        return f"Unable to read journalctl logs: {exc}"


def is_update_timer_enabled(
    paths: InstallPaths,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
) -> bool:
    """Return True if the background GitHub update-notification timer is installed and active/enabled."""
    timer_file = paths.systemd_root / UPDATE_TIMER_NAME
    if not timer_file.is_file():
        return False
    try:
        res = runner(["systemctl", "--user", "is-enabled", UPDATE_TIMER_NAME], check=False)
        state = (res.stdout or "").strip().lower()
        return state in ("enabled", "static", "enabled-runtime")
    except Exception:
        return False


def set_update_checker_timer(
    paths: InstallPaths,
    enabled: bool,
    runner: Callable[..., subprocess.CompletedProcess] = default_runner,
    use_systemd: bool = True,
) -> Tuple[bool, str]:
    """Install/enable or disable the daily systemd user timer for GitHub update notifications."""
    svc_file = paths.systemd_root / UPDATE_SERVICE_NAME
    timer_file = paths.systemd_root / UPDATE_TIMER_NAME
    if not enabled:
        if use_systemd:
            runner(["systemctl", "--user", "disable", "--now", UPDATE_TIMER_NAME], check=False)
            runner(["systemctl", "--user", "daemon-reload"], check=False)
        for f in (timer_file, svc_file):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        return True, "Background update notification timer disabled."

    manager_script = paths.install_root / "manager.py"
    paths.systemd_root.mkdir(parents=True, exist_ok=True)
    svc_file.write_text(
        "# Maono G3 Manager background GitHub update checker\n"
        "[Unit]\n"
        "Description=Maono G3 GitHub Update Notification Check\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart=/usr/bin/env python3 {manager_script} --check-updates-notify\n",
        encoding="utf-8",
    )
    timer_file.write_text(
        "# Maono G3 Manager daily GitHub update check timer\n"
        "[Unit]\n"
        "Description=Check for Maono G3 Linux releases on GitHub\n\n"
        "[Timer]\n"
        "OnBootSec=2min\n"
        "OnUnitActiveSec=12h\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n",
        encoding="utf-8",
    )
    if use_systemd:
        runner(["systemctl", "--user", "daemon-reload"], check=False)
        res = runner(["systemctl", "--user", "enable", "--now", UPDATE_TIMER_NAME], check=False)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            return False, f"Timer files written, but systemctl enable failed: {err}"
    return True, "Background GitHub update notifications enabled (checks on boot and every 12 hours)."


def delete_backup_snapshot(backup_dir: Path, paths: InstallPaths) -> bool:
    """Safely delete a single backup snapshot strictly inside paths.backup_root."""
    target = Path(backup_dir).resolve()
    root_res = paths.backup_root.resolve()
    if root_res not in target.parents or not target.is_dir():
        raise ValueError(f"Refusing to delete snapshot outside {paths.backup_root}: {target}")
    shutil.rmtree(target)
    return True


def prune_old_backups(paths: InstallPaths, keep_latest: int = 5) -> List[Path]:
    """Delete older snapshots beyond keep_latest (newest first) and return deleted paths."""
    keep = max(1, int(keep_latest))
    snaps = list_rollback_versions(paths)
    removed: List[Path] = []
    for snap in snaps[keep:]:
        p = Path(snap["path"])
        delete_backup_snapshot(p, paths)
        removed.append(p)
    return removed
