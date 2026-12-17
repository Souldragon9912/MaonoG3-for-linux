import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.maintenance import (
    InstallPaths,
    clean_reinstall,
    collect_diagnostics,
    compare_versions,
    complete_uninstall,
    control_daemon_service,
    delete_backup_snapshot,
    get_daemon_autostart_enabled,
    get_daemon_logs,
    list_rollback_versions,
    find_running_maono_processes,
    UDEV_RULE_CONTENT,
    get_runtime_status,
    install_udev_rule,
    is_udev_rule_installed,
    is_update_timer_enabled,
    is_safe_maono_target,
    plan_clean_reinstall,
    prune_old_backups,
    repair_installation,
    rollback_to_backup,
    set_daemon_autostart,
    set_update_checker_timer,
    verify_installation,
)
from app.version import get_version


def fake_runner(args, check=False):
    if args[:3] == ["systemctl", "--user", "is-active"]:
        return subprocess.CompletedProcess(args, 0, stdout="active\n", stderr="")
    if args[:2] == ["pactl", "info"]:
        return subprocess.CompletedProcess(
            args,
            0,
            stdout="Server Name: PulseAudio (on PipeWire 1.2.7)\nDefault Sink: alsa_output.usb-Maono\n",
            stderr="",
        )
    if args[:4] == ["pactl", "list", "short", "sinks"]:
        return subprocess.CompletedProcess(
            args,
            0,
            stdout="1\talsa_output.usb-Maono\tPipeWire\ts16le\tRUNNING\n",
            stderr="",
        )
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.paths = InstallPaths(home=self.home)
        self.expected_version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()

    def tearDown(self):
        self.tmp.cleanup()

    def test_version_consistency_across_components(self):
        self.assertEqual(self.expected_version, "1.0.8")
        self.assertEqual(get_version([ROOT]), self.expected_version)

        manager_src = (ROOT / "manager.py").read_text(encoding="utf-8")
        suite_src = (ROOT / "app/control_suite.py").read_text(encoding="utf-8")
        daemon_src = (ROOT / "app/daemon.py").read_text(encoding="utf-8")
        self.assertIn("get_version", manager_src)
        self.assertIn("get_version", suite_src)
        self.assertIn("get_version", daemon_src)

    def test_safety_rejects_system_and_unrelated_paths(self):
        unrelated_bin = self.paths.bin_root / "my-custom-script"
        unrelated_bin.parent.mkdir(parents=True, exist_ok=True)
        unrelated_bin.write_text("#!/bin/sh\necho hello\n", encoding="utf-8")

        spoofed_name_bin = self.paths.bin_root / "g3-config"
        spoofed_name_bin.write_text("#!/bin/sh\necho unrelated tool\n", encoding="utf-8")

        unrelated_desktop = self.paths.applications_root / "firefox.desktop"
        unrelated_desktop.parent.mkdir(parents=True, exist_ok=True)
        unrelated_desktop.write_text("[Desktop Entry]\nName=Firefox\n", encoding="utf-8")

        forbidden = [
            Path("/"),
            Path("/usr/bin/python3"),
            Path("/usr/bin/pipewire"),
            Path("/usr/bin/wireplumber"),
            Path("/usr/bin/pulseaudio"),
            self.home,
            self.paths.bin_root,
            self.paths.applications_root,
            self.paths.systemd_root,
            unrelated_bin,
            spoofed_name_bin,
            unrelated_desktop,
        ]
        for target in forbidden:
            safe, _reason = is_safe_maono_target(target, self.paths)
            self.assertFalse(safe, f"Path should NEVER be marked safe for deletion: {target}")

    def test_clean_reinstall_preserves_config_creates_backup_and_cleans_legacy(self):
        self.paths.app_root.mkdir(parents=True, exist_ok=True)
        (self.paths.install_root / "VERSION").write_text("0.1.1-alpha\n", encoding="utf-8")
        (self.paths.app_root / "old_obsolete_module.py").write_text("# maono-g3 legacy\n", encoding="utf-8")

        self.paths.bin_root.mkdir(parents=True, exist_ok=True)
        legacy_gui = self.paths.bin_root / "g3-gui.py"
        legacy_gui.write_text("#!/usr/bin/env python3\n# maono-g3 legacy gui\n", encoding="utf-8")
        unrelated_tool = self.paths.bin_root / "keep-me"
        unrelated_tool.write_text("#!/bin/sh\necho keep\n", encoding="utf-8")

        self.paths.autostart_root.mkdir(parents=True, exist_ok=True)
        old_autostart = self.paths.autostart_root / "maono-g3-autostart.desktop"
        old_autostart.write_text("[Desktop Entry]\nName=Maono G3\nExec=g3-gui.py\n", encoding="utf-8")

        unknown_note = self.paths.install_root / "personal_notes.txt"
        unknown_note.write_text("do not delete my notes\n", encoding="utf-8")

        self.paths.config_root.mkdir(parents=True, exist_ok=True)
        cfg_file = self.paths.config_root / "config.json"
        user_cfg = {"sliders": {"1": ["zen"], "2": ["minecraft"], "3": ["discord"], "4": "master"}}
        cfg_file.write_text(json.dumps(user_cfg), encoding="utf-8")

        plan = plan_clean_reinstall(self.paths, reset_config=False)
        self.assertIn(legacy_gui, plan.files_to_remove)
        self.assertIn(old_autostart, plan.files_to_remove)
        self.assertIn(unknown_note, plan.unidentified_files)
        self.assertNotIn(unrelated_tool, plan.files_to_remove)

        result = clean_reinstall(ROOT, self.paths, reset_config=False, runner=fake_runner, use_systemd=True)
        self.assertTrue(result.success)
        self.assertIsNotNone(result.backup_path)
        self.assertTrue((result.backup_path / "config" / "config.json").is_file())
        self.assertTrue((result.backup_path / "install" / "VERSION").is_file())

        self.assertFalse(legacy_gui.exists())
        self.assertFalse(old_autostart.exists())
        self.assertFalse((self.paths.app_root / "old_obsolete_module.py").exists())

        self.assertTrue(unrelated_tool.is_file())
        self.assertTrue(unknown_note.is_file())
        self.assertIn(unknown_note, result.skipped_unidentified)

        self.assertTrue(cfg_file.is_file())
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8")), user_cfg)

        verif = verify_installation(self.paths, expected_version=self.expected_version)
        self.assertTrue(verif["ok"])
        self.assertEqual(verif["installed_version"], self.expected_version)

    def test_clean_reinstall_with_reset_config_backs_up_then_resets(self):
        self.paths.config_root.mkdir(parents=True, exist_ok=True)
        cfg_file = self.paths.config_root / "config.json"
        cfg_file.write_text('{"sliders": {"1": ["custom_app"]}}', encoding="utf-8")

        result = clean_reinstall(ROOT, self.paths, reset_config=True, runner=fake_runner, use_systemd=True)
        self.assertTrue(result.success)
        self.assertIsNotNone(result.backup_path)
        self.assertTrue((result.backup_path / "config" / "config.json").is_file())
        self.assertFalse(cfg_file.exists())

    def test_repair_installation_restores_damaged_files_without_touching_config(self):
        clean_reinstall(ROOT, self.paths, reset_config=False, runner=fake_runner, use_systemd=True)
        cfg_file = self.paths.config_root / "config.json"
        cfg_file.write_text('{"sliders": {"1": ["zen"]}}', encoding="utf-8")

        (self.paths.app_root / "daemon.py").unlink()
        (self.paths.bin_root / "maono-g3-suite").unlink()
        self.assertFalse(verify_installation(self.paths, expected_version=self.expected_version)["ok"])

        rep = repair_installation(ROOT, self.paths, runner=fake_runner, use_systemd=True)
        self.assertTrue(rep.success)
        self.assertTrue((self.paths.app_root / "daemon.py").is_file())
        self.assertTrue((self.paths.bin_root / "maono-g3-suite").is_file())
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8")), {"sliders": {"1": ["zen"]}})

    def test_complete_uninstall_retain_and_purge_backups(self):
        clean_reinstall(ROOT, self.paths, reset_config=False, runner=fake_runner, use_systemd=True)
        (self.paths.config_root / "config.json").write_text('{"sliders": {}}', encoding="utf-8")

        res_keep = complete_uninstall(self.paths, retain_backups=True, runner=fake_runner, use_systemd=True)
        self.assertTrue(res_keep.success)
        self.assertFalse(self.paths.install_root.exists())
        self.assertFalse(self.paths.config_root.exists())
        self.assertFalse((self.paths.bin_root / "maono-g3-suite").exists())
        self.assertFalse(self.paths.service_path.exists())
        self.assertTrue(self.paths.backup_root.exists())
        self.assertTrue((res_keep.backup_path / "config" / "config.json").is_file())

        clean_reinstall(ROOT, self.paths, reset_config=False, runner=fake_runner, use_systemd=True)
        res_purge = complete_uninstall(self.paths, retain_backups=False, runner=fake_runner, use_systemd=True)
        self.assertTrue(res_purge.success)
        self.assertFalse(self.paths.backup_root.exists())

    def test_version_mismatch_and_duplicate_process_diagnostics(self):
        clean_reinstall(ROOT, self.paths, reset_config=False, runner=fake_runner, use_systemd=True)
        uid = os.getuid()

        old_dir = self.home / "old-maono-g3-release"
        old_dir.mkdir()
        (old_dir / "VERSION").write_text("0.1.1-alpha\n", encoding="utf-8")

        fake_procs = [
            (2001, uid, ["python3", str(old_dir / "daemon.py")]),
            (2002, uid, ["python3", str(self.paths.app_root / "daemon.py")]),
            (3001, uid, ["python3", str(self.paths.app_root / "control_suite.py")]),
            (3002, uid, ["python3", str(self.paths.app_root / "control_suite.py")]),
            (4001, uid, ["python3", "/usr/bin/unrelated-app.py"]),
        ]

        detected = find_running_maono_processes(self.paths, proc_entries=fake_procs)
        self.assertEqual([p.pid for p in detected], [3001, 3002, 2001, 2002])

        status = get_runtime_status(self.paths, source_root=ROOT, runner=fake_runner, proc_entries=fake_procs)
        self.assertEqual(status["installed_version"], "1.0.8")
        self.assertEqual(status["running_daemon_version"], "0.1.1-alpha")
        self.assertTrue(status["version_mismatch"])

        findings, report = collect_diagnostics(self.paths, source_root=ROOT, runner=fake_runner, proc_entries=fake_procs)
        joined = "\n".join(findings)
        self.assertIn("Multiple Control Suite instances detected", joined)
        self.assertIn("Multiple daemon instances detected", joined)
        self.assertIn("Version mismatch", joined)
        self.assertIn("MAONO G3 LINUX DIAGNOSTIC REPORT", report)



    def test_udev_rule_detection_and_installation_flows(self):
        rule_file = self.home / "etc_udev" / "70-maono-g3.rules"
        self.assertFalse(is_udev_rule_installed(rule_file))

        # Direct root install writes rule and triggers udevadm
        calls = []
        def rec_runner(args, check=False):
            calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        ok, msg = install_udev_rule(rule_path=rule_file, runner=rec_runner, already_root=True)
        self.assertTrue(ok)
        self.assertTrue(is_udev_rule_installed(rule_file))
        self.assertEqual(rule_file.read_text(encoding="utf-8"), UDEV_RULE_CONTENT)
        self.assertEqual(calls[0], ["udevadm", "control", "--reload-rules"])
        self.assertEqual(calls[1], ["udevadm", "trigger", "--subsystem-match=hidraw"])

        # Re-running without force short-circuits cleanly without spawning commands
        calls.clear()
        ok2, msg2 = install_udev_rule(rule_path=rule_file, runner=rec_runner, already_root=False)
        self.assertTrue(ok2)
        self.assertIn("already installed", msg2.lower())
        self.assertEqual(calls, [])

        # Non-root install uses pkexec and handles cancellation (exit 126) gracefully
        rule_file2 = self.home / "etc_udev" / "70-maono-g3-pkexec.rules"
        pkexec_cmds = []
        def cancel_runner(args, check=False):
            pkexec_cmds.append(list(args))
            return subprocess.CompletedProcess(args, 126, stdout="", stderr="Dismissed")

        ok3, msg3 = install_udev_rule(rule_path=rule_file2, runner=cancel_runner, already_root=False)
        self.assertFalse(ok3)
        self.assertIn("cancelled", msg3.lower())
        self.assertEqual(pkexec_cmds[0][0], "pkexec")
        self.assertEqual(pkexec_cmds[0][-1], str(rule_file2))

        # Diagnostics reports udev status accurately
        findings_ok, _ = collect_diagnostics(self.paths, runner=fake_runner, proc_entries=[], udev_rule_path=rule_file)
        self.assertTrue(any("[OK] Persistent Maono G3 USB udev rule installed" in f for f in findings_ok))

        findings_missing, _ = collect_diagnostics(self.paths, runner=fake_runner, proc_entries=[], udev_rule_path=rule_file2)
        self.assertTrue(any("udev rule missing" in f for f in findings_missing))



    def test_compare_versions_handles_semver_and_prereleases(self):
        self.assertEqual(compare_versions("1.0.8", "1.0.7"), 1)
        self.assertEqual(compare_versions("1.0.7", "1.0.8"), -1)
        self.assertEqual(compare_versions("1.0.8", "1.0.8"), 0)
        self.assertEqual(compare_versions("1.0.0", "1.0.0-rc1"), 1)
        self.assertEqual(compare_versions("1.0.0-rc1", "0.1.10-alpha"), 1)
        self.assertEqual(compare_versions("0.1.10-alpha", "0.1.9-alpha"), 1)
        self.assertIsNone(compare_versions("Not installed", "1.0.8"))

    def test_version_rollback_lists_snapshots_and_reverts_cleanly(self):
        # 1. Install current version (1.0.8) and configure a user config file
        res_init = clean_reinstall(ROOT, self.paths, reset_config=False, runner=fake_runner, use_systemd=False)
        self.assertTrue(res_init.success)
        cfg_file = self.paths.config_root / "config.json"
        cfg_file.write_text('{"sliders": {"1": ["old_app"]}}', encoding="utf-8")

        # 2. Simulate an earlier 1.0.7 installation snapshot by changing VERSION & taking a backup
        (self.paths.install_root / "VERSION").write_text("1.0.7\n", encoding="utf-8")
        res_upgrade = clean_reinstall(ROOT, self.paths, reset_config=False, runner=fake_runner, use_systemd=False)
        self.assertTrue(res_upgrade.success)
        self.assertEqual((self.paths.install_root / "VERSION").read_text(encoding="utf-8").strip(), "1.0.8")

        # Update config after upgrade to verify preserve-config rollback leaves newer config intact
        cfg_file.write_text('{"sliders": {"1": ["new_app"]}}', encoding="utf-8")

        snaps = list_rollback_versions(self.paths)
        snap_107 = next((s for s in snaps if s["version"] == "1.0.7"), None)
        self.assertIsNotNone(snap_107)

        # 3. Roll back to 1.0.7 while keeping current config
        rb_res = rollback_to_backup(
            snap_107["path"], self.paths, restore_config=False, runner=fake_runner, use_systemd=False
        )
        self.assertTrue(rb_res.success)
        self.assertEqual((self.paths.install_root / "VERSION").read_text(encoding="utf-8").strip(), "1.0.7")
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["sliders"]["1"], ["new_app"])
        self.assertIsNotNone(rb_res.backup_path)
        self.assertEqual((rb_res.backup_path / "install" / "VERSION").read_text(encoding="utf-8").strip(), "1.0.8")

        # 4. Roll back again with restore_config=True restores snapshot config
        rb_res2 = rollback_to_backup(
            snap_107["path"], self.paths, restore_config=True, runner=fake_runner, use_systemd=False
        )
        self.assertTrue(rb_res2.success)
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["sliders"]["1"], ["old_app"])

        # 5. Safety: refuses paths outside backup_root
        with self.assertRaises(ValueError):
            rollback_to_backup(self.home, self.paths, runner=fake_runner, use_systemd=False)

    def test_no_float_point_sizes_passed_to_qfont_constructor(self):
        import re as _re
        bad_calls = []
        pattern = _re.compile(r"QFont\([^)]*,\s*\d+\.\d+")
        for py_file in (ROOT / "manager.py", *(ROOT / "app").glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), 1):
                if pattern.search(line):
                    bad_calls.append(f"{py_file.name}:{idx}: {line.strip()}")
        self.assertEqual(bad_calls, [], f"PyQt6 QFont requires int pointSize; found floats: {bad_calls}")



    def test_daemon_controls_logs_timer_and_snapshot_pruning(self):
        calls = []
        def stub_runner(args, check=False):
            calls.append(list(args))
            if args[:3] == ["systemctl", "--user", "is-enabled"]:
                return subprocess.CompletedProcess(args, 0, stdout="enabled\n", stderr="")
            if args[0] == "journalctl":
                return subprocess.CompletedProcess(args, 0, stdout="Dec 17 daemon started\n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        self.assertTrue(get_daemon_autostart_enabled(runner=stub_runner))
        ok_en, _ = set_daemon_autostart(True, runner=stub_runner)
        self.assertTrue(ok_en)
        ok_rst, _ = control_daemon_service("restart", runner=stub_runner)
        self.assertTrue(ok_rst)
        self.assertIn("daemon started", get_daemon_logs(lines=50, runner=stub_runner))

        # Background update checker timer installs & removes cleanly
        ok_t, _ = set_update_checker_timer(self.paths, True, runner=stub_runner, use_systemd=True)
        self.assertTrue(ok_t)
        self.assertTrue((self.paths.systemd_root / "maono-g3-update-check.timer").is_file())
        self.assertTrue((self.paths.systemd_root / "maono-g3-update-check.service").is_file())
        self.assertTrue(is_update_timer_enabled(self.paths, runner=stub_runner))

        ok_off, _ = set_update_checker_timer(self.paths, False, runner=stub_runner, use_systemd=True)
        self.assertTrue(ok_off)
        self.assertFalse((self.paths.systemd_root / "maono-g3-update-check.timer").exists())

        # Snapshot delete & prune keep newest N snapshots safely
        for i in range(7):
            snap = self.paths.backup_root / f"20261217-01000{i}-snap"
            (snap / "install" / "app").mkdir(parents=True, exist_ok=True)
            (snap / "install" / "VERSION").write_text(f"1.0.{i}\n", encoding="utf-8")
            (snap / "install" / "app" / "control_suite.py").write_text("# suite\n", encoding="utf-8")
            (snap / "install" / "app" / "daemon.py").write_text("# daemon\n", encoding="utf-8")

        removed = prune_old_backups(self.paths, keep_latest=5)
        self.assertEqual(len(removed), 2)
        self.assertEqual(len(list_rollback_versions(self.paths)), 5)

        newest = list_rollback_versions(self.paths)[0]["path"]
        self.assertTrue(delete_backup_snapshot(newest, self.paths))
        self.assertEqual(len(list_rollback_versions(self.paths)), 4)
        with self.assertRaises(ValueError):
            delete_backup_snapshot(self.home, self.paths)

    def test_standalone_manager_runs_without_app_directory_and_checks_updates_headless(self):
        # Copy ONLY manager.py into an isolated empty directory with an isolated HOME
        iso_dir = self.home / "isolated_downloads"
        iso_home = self.home / "isolated_home"
        iso_dir.mkdir(parents=True, exist_ok=True)
        iso_home.mkdir(parents=True, exist_ok=True)
        standalone_mgr = iso_dir / "manager.py"
        shutil.copy2(ROOT / "manager.py", standalone_mgr)

        env = dict(os.environ)
        env["HOME"] = str(iso_home)
        env.pop("PYTHONPATH", None)

        # 1. Headless --check-updates-notify exits 0 cleanly without PyQt6 or app/ directory
        res = subprocess.run(
            [sys.executable, str(standalone_mgr), "--check-updates-notify"],
            cwd=iso_dir,
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(res.returncode, 0, f"Standalone --check-updates-notify failed: {res.stderr}")

        # 2. Verify standalone mode imports and can bootstrap-install from a source package
        probe_code = (
            "import importlib.util, sys\n"
            "from pathlib import Path\n"
            f"spec = importlib.util.spec_from_file_location('standalone_mgr', {str(standalone_mgr)!r})\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules['standalone_mgr'] = mod\n"
            "# Execute only up to the PyQt6 import boundary in headless sandbox without PyQt6\n"
            "src = Path(spec.origin).read_text(encoding='utf-8').split('from PyQt6.QtCore import')[0]\n"
            "exec(compile(src, spec.origin, 'exec'), mod.__dict__)\n"
            "assert mod.STANDALONE_MODE is True\n"
            "assert mod.has_local_source_package(Path.cwd()) is False\n"
            "assert mod.describe_update_state('1.0.8', 'v1.1.0')[0] == 'update_available'\n"
            "assert mod.describe_update_state('1.0.8', 'v1.0.8')[0] == 'up_to_date'\n"
            "assert mod._github_headers()['X-GitHub-Api-Version'] == '2026-03-10'\n"
            "print('STANDALONE_OK')\n"
        )
        res2 = subprocess.run(
            [sys.executable, "-c", probe_code],
            cwd=iso_dir,
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(res2.returncode, 0, f"Standalone probe failed:\n{res2.stderr}")
        self.assertIn("STANDALONE_OK", res2.stdout)


if __name__ == "__main__":
    unittest.main()
