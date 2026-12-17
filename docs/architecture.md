# Architecture overview

```text
VERSION (authoritative release string: 1.0.8)
  └─ app/version.py (shared version loader)

Maono G3 Manager (manager.py)
  ├─ app/maintenance.py (Clean Reinstall, Repair, Uninstall, Backup/Restore, Diagnostics)
  ├─ GitHub Releases updater
  └─ Version, PID & path telemetry

Maono G3 Control Suite (app/control_suite.py)
  ├─ PyQt6 dashboard (Gold & Obsidian theme) and profiles
  ├─ app-to-fader assignments & isolated mute state display
  ├─ unified dual-state & 3-position Submix configurator
  ├─ live HID inspector
  ├─ physical Deck RGB & face-button LED tab (app/hw_rgb.py)
  └─ System & Diagnostics tab with report export

User systemd service: maono-g3-mixer.service (app/daemon.py)
  ├─ non-blocking HID input monitoring
  ├─ fader-to-stream volume and mute application
  ├─ application process ancestry matching
  ├─ 3-position Submix output switching & dual-state split actions
  └─ daemon_runtime.json version/PID heartbeat
```

## Boundaries

- The Manager remains independent from the Control Suite so it can clean reinstall or repair the suite if the GUI fails.
- `app/maintenance.py` uses only the Python standard library so installation, cleanup, and diagnostics logic can be unit-tested without a GUI session.
- Configuration in `~/.config/maono-g3/` is user-owned data and is backed up before destructive operations and preserved by default across Clean Reinstall and Repair.
- Positive file identification ensures Clean Reinstall and Complete Uninstall never touch unrelated user files, system Python, PipeWire, WirePlumber, or PulseAudio components.
