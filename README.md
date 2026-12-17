# Maono G3 Linux

**Version:** 1.0.8  
**Status:** Alpha release; installation, maintenance, diagnostics, button/Submix state mapping, and routing logic verified via automated software tests; physical Maono G3 hardware testing still required for new changes.

An open-source Linux control project for the Maono G3 audio mixer, built primarily for Kubuntu / KDE Plasma. The project is deliberately split into two independent applications plus a background user service:

- **Maono G3 Manager** (`manager.py`) — graphical installer, **Clean Reinstall**, **Repair Installation**, **Complete Uninstall**, backup/restore, GitHub release updater, and system diagnostics.
- **Maono G3 Control Suite** (`app/control_suite.py`) — the day-to-day mixer interface (Gold & Obsidian theme), HID monitor, fader routing, microphone/master telemetry, isolated channel mute controls, unified **Configure Buttons & Pads** editor (dual-state & 3-position Submix), profiles, and runtime diagnostics.
- **Background Daemon** (`app/daemon.py` / `maono-g3-mixer.service`) — handles non-blocking USB HID input and PipeWire/PulseAudio routing.

## 1.0.8 release notes

- **Fixed Setup Wizard Crash (`manager.py`):** Replaced floating-point `QFont("Sans", 8.5)` calls in `WizardHeaderBanner.paintEvent()` with integer point sizes (`QFont("Sans", 8)`) and wrapped `QPainter` lifecycle in `try ... finally: p.end()` in both `WizardHeaderBanner` and `WelcomeOverlay` to prevent `QBackingStore` segfaults.
- **Decoupled Manager Updates & `.zip` Archive Installer (`manager.py` & `app/maintenance.py`):**
  - Separated Manager's UI identity from the app version and added live version comparison (`compare_versions`) showing **Installed App Version**, **Running Daemon Version**, and **Available Source Version** (with clear **Update Available** / **Up to Date** banners).
  - Added a dedicated **Updates & Rollback** tab supporting one-click updates from a local source folder, direct updates from any downloaded **`.zip` release archive** without manual extraction, and optional GitHub Releases integration for when the repository is published.
- **Built-In Version History & Rollback (`app/maintenance.py` & `manager.py`):**
  - Added `list_rollback_versions()` and `rollback_to_backup()` scanning `~/.local/share/maono-g3-backups/` so you can safely revert to any previous installed version (taking a `pre-rollback` safety backup first and preserving your current config unless you opt to restore the snapshot's config too).

- **Hardware-Accurate DSP Colors & Dedicated Capture-Free Panel (`app/control_suite.py`):** Matched **Noise Reduction** indicators to the physical deck (**Low = Purple**, **High = Blue**, **Off**) and **Direct Monitoring** to **Green** when active, and moved both controls onto a dedicated hardware DSP panel with capture, action remapping, and unbind buttons removed.

- **Standalone GitHub-First Manager & Update Notifications (`manager.py` & `app/maintenance.py`):**
  - Made `manager.py` 100% standalone-capable so new users can download solely `manager.py` on a fresh Linux system, install directly from GitHub Releases (using GitHub REST API `2026-03-10`), and automatically configure `70-maono-g3.rules` + desktop launchers + daemon.
  - Added `DEFAULT_GITHUB_OWNER` / `DEFAULT_GITHUB_REPO` constants at the top of `manager.py`, non-blocking launch update checks, native `notify-send` desktop update notifications, and an optional background `systemd` user timer (`--check-updates-notify`).
  - Upgraded **Overview** with 4 color-coded status cards, inline **Start / Restart / Stop** daemon controls, **Auto-start on login** toggle, single-instance `QLocalServer` window focusing, **Live Daemon Logs (`journalctl`)**, **Copy Report for GitHub Issue**, snapshot deletion/pruning, and release-notes preview.

## 1.0.7 release notes

- **Two-Way Hardware Noise Reduction (`0x205E`) & Direct Monitoring (`0x2058`) Control (`app/hw_rgb.py`, `app/daemon.py`, `app/control_suite.py`):**
  - Reads initial Noise Reduction (`0` Off / `1` Low / `2` High) and Direct Monitoring (`0` Off / `1` On) states on connect and decodes live physical key events (`0x205E`/`0x205F` and `0x2058`/`0x2059`) in real time while preserving any custom Linux button bindings.
  - Added live color-coded DSP badges right onto the **Noise Reduction** (`DSP: Off / Low / High`) and **Direct Monitoring** (`HW: Off / On`) tiles on the **Controller Dashboard**.
  - Added a **Built-In Hardware DSP** live control panel inside the inline configurator when selecting **Noise Reduction** or **Direct Monitoring**, allowing 1-click software control directly over USB HID (`0x205E` / `0x2058`) in sync with your physical deck LEDs.

## 1.0.6 release notes

- **Built-in Persistent USB HID Permissions (`app/maintenance.py`, `manager.py`, `packaging/70-maono-g3.rules`):**
  - Automatically detects and installs `/etc/udev/rules.d/70-maono-g3.rules` (`352f:0010` with `MODE="0660"`, `GROUP="plugdev"`, `TAG+="uaccess"`) via PolicyKit (`pkexec`) and reloads `udevadm` so your Maono G3 never hits `Deck: Permission error (/dev/hidraw*)` after reboots or USB reconnects.
  - Added live `udev` status to Manager Overview, Diagnostics, and a 1-click **Install / Refresh USB Permissions** control in the Maintenance tab.
- **Guided 4-Step Setup Wizard (`manager.py`):**
  - Added `InstallWizardDialog` (**Welcome & Preflight → Options → Installing → Complete**) with Gold & Obsidian styling, live step progress pills, hardware/udev preflight checks, background installation thread, and automatic USB permissions setup.
- **Post-Install Launch Prompt & Welcome Animation (`manager.py` & `app/control_suite.py`):**
  - After closing any successful installation or wizard run, Manager prompts whether to open **Maono G3 Control Suite** right away (launching with `--welcome`).
  - Added `WelcomeOverlay` in **Maono G3 Control Suite**: a smooth 60 FPS Gold & Obsidian vector welcome animation featuring an expanding RGB/gold ring, stroke-animated Maono waveform logo, gliding studio fader bars, and click/`Esc` instant skip.

## 1.0.5 release notes

- **Customizable Submix Titles & Dynamic Header Sizing (`app/control_suite.py` & `app/daemon.py`):**
  - Added editable **Title** inputs for all three Submix positions (defaults: `LIVE`, `HP`, `CHAT`) directly inside the **Submix** inline configurator alongside Deck LED alignment and Output Sink selection.
  - Dynamically expands the Submix indicator strip and canvas minimum width for longer custom titles (`compute_submix_layout`) while preventing overlap with the Maono logo or `GAIN`/`OUT` knobs.
  - Custom Submix titles automatically mirror in **Deck RGB → Submix Indicator & Fader LEDs (Dashboard)** and persist across `config.json` and saved profiles.

## 1.0.4 release notes

- **Hardware-Matched Default Submix Colors (`app/hw_rgb.py`):** Updated default dashboard Submix colors to match the physical Maono G3 deck out of the box: **LIVE = Orange**, **HP = Blue**, and **CHAT = Green**.

## 1.0.3 release notes

- **Dynamic Submix Lights on the Software Deck (`app/control_suite.py` & `app/hw_rgb.py`):**
  - Cycling the physical **Submix** button (`LIVE` / `HP` / `CHAT`) now dynamically changes the active Submix LED dot, label, Submix button accent bar, and all four vertical fader level LED strips on the **Controller Dashboard** to match the active Submix color (defaulting to **LIVE = Blue**, **HP = Purple**, **CHAT = Green**).
  - Added a **Submix Indicator & Fader LEDs (Dashboard)** swatch section in **Deck RGB** so you can customize each Submix mode's display color to match your physical mixer without writing to unverified hardware Submix registers.

## 1.0.2 release notes

- **Corrected Physical `OUT` Knob Direction (`app/daemon.py` & `app/control_suite.py`):** Inverted the Maono G3's `0x203A`/`0x2039` attenuation register (`100 - raw`) on both live HID packets and initial device readback so turning the knob clockwise raises **`OUT`** toward `100%` and counterclockwise lowers it toward `0%`.

## 1.0.1 release notes

- **Physical Output Knob Tracking & `OUT` Label (`app/daemon.py` & `app/control_suite.py`):**
  - Decodes real-time Output knob HID packets (`0x203A` / `0x2039`, `0–100%`), reads the initial hardware knob position on connect, and updates the top-right **`OUT`** knob live on the **Controller Dashboard** without treating knob turns as button presses.
  - Relabeled the top-right output knob from `HP` to **`OUT`** to distinguish it from Submix's `HP` position (the physical Mic Gain knob is an analog preamp stage and remains reflected via PipeWire source gain).
- **Complete 14-Mode Outer Chassis Ring (`app/hw_rgb.py` & `Deck RGB` tab):**
  - Added all remaining hardware-verified `0x2024` lighting modes: **Solid Red**, **Solid White**, **Pulsing Orange**, **Pulsing Green**, **Pulsing Purple**, and **Pulsing Red**, and renamed `0x2022 = 2` to **Freeze Current Effect** to match its real animation-pause behavior.
- **Custom Pad LED Modes (`0x204A`, `0x204D`, `0x2050`, `0x2053`):**
  - Added a per-pad **Solid / Flashing / Off** selector next to each Custom Pad's 8 color swatches in **Deck RGB** (verified on Pad 1 `0x204A`; stride-mapped for Pads 2–4), mirrored live on the **Controller Dashboard** tiles.

## 1.0.0-rc1 & earlier release notes

- **Single Global LED Brightness Slider (`app/hw_rgb.py` & `Deck RGB` tab):** Consolidated brightness into one **Global LED Brightness (`0–100%`)** slider mapped to `0x2023`, removing the redundant `0x2102` face slider. Dragging rate-limits HID writes (`75 ms` minimum interval) and sends the exact final brightness cleanly on release. Existing `ring_brightness` configs migrate automatically.
- **Final Visual Cleanup Pass (`app/control_suite.py` & `manager.py`):**
  - Moved raw hex register addresses out of visible labels into hover tooltips for a clean desktop interface.
  - Updated **Noise Reduction** and **Direct Monitoring** rims on the software deck canvas to crisp neutral white matching their physical white hardware LEDs.
  - Polished the shared **Gold & Obsidian** stylesheet across both Control Suite and Manager (custom gold slider tracks/handles, slim dark scrollbars, rounded top status bar, uniform button/swatch proportions, and clean monospace status readouts).

## Earlier hardware RGB & alpha release notes

- **Hardware-to-Software Visual Color Sync (`app/control_suite.py` & `app/hw_rgb.py`):** Changing physical colors in the **Deck RGB** tab (or syncing via **Read From Deck** / loading a profile) now immediately updates the visual mixer deck on the **Controller Dashboard**:
  - **Custom Pads 1–4** on the software deck mirror your chosen hardware colors (`Orange`, `Yellow`, `Green`, `Blue`, `Purple`, `Pink`, `Red`, `White`).
  - **Mute 1–4** unmuted (`LIVE`) badges mirror your chosen **Mute Group LED Color** (`Green`, `Purple`, `Blue`, `White`), while muted (`MUTED`) stays red for clear status visibility.
  - **Outer Deck Rim** reflects your active **Outer Ring Mode** (`Off`, solid `Orange`/`Green`/`Purple`, or a `Rainbow` border gradient).

## Earlier calibrated Deck RGB & alpha release notes

- **Calibrated Hardware Deck RGB Controls (`app/hw_rgb.py` & `Deck RGB` tab):** Updated all physical lighting ranges and palettes from direct Maono G3 hardware testing:
  - **Outer Ring Modes (`0x2022` / `0x2024`):** Unified 8-mode selector covering **Off**, **Rainbow Flow**, **Color Fade**, **Chasing Rainbow**, **Solid Rainbow**, **Solid Orange**, **Solid Green**, and **Solid Purple**.
  - **True 0–100% Brightness Sliders:** Expanded `0x2023` (Outer Ring Brightness) from `0–10` to `0–100%` and added `0x2102` (Deck / Face Brightness, `0–100%`).
  - **Accurate Mute Group Color (`0x203C`):** Mapped the 4 verified unmuted group indices (**4 = Green**, **5 = Purple**, **6 = Blue**, **7 = White**) and removed unused per-channel mute color rows.
  - **Custom Pads 1–4 (`0x2049`, `0x204C`, `0x204F`, `0x2052`):** Kept the hardware-verified 8-color palette (Orange, Yellow, Green, Blue, Purple, Pink, Red, White).

## Earlier hardware RGB & alpha release notes

- **Physical Deck RGB & Face-Button LED Control (`app/hw_rgb.py` + `Deck RGB` tab):** Replaced the software UI theme picker with direct USB HID hardware lighting control (`0x00` Report ID prefix + `0xC4` opcode `0x03` writes / `0x04` reads) verified against the Maono G3 (`352F:0010`):
  - **Outer Chassis Light Ring:** Mode (`0x2022`: Off / Rainbow Flow / Solid Rainbow), Effect (`0x2024`: Standard / Color Fade), Accent Color (`0x2027`), and Global Brightness (`0x2023`: `0–10`).
  - **Custom Pads 1–4 LED Colors:** Individual 8-color hardware swatches (`0x2049`, `0x204C`, `0x204F`, `0x2052` — Orange, Yellow, Green, Blue, Purple, Pink, Red, White).
  - **Face Mute Button LED Colors:** Mute Group Accent (`0x203C`) and individual Mute 1–4 LED colors (`0x203D`, `0x2040`, `0x2043`, `0x2046`) without reintroducing software mute toggling or Submix overrides.
  - **Read From Deck, Apply All, Factory Defaults & Auto-Restore:** Reads live registers via `0x04`, persists `hw_rgb` in `~/.config/maono-g3/config.json`, and restores saved lighting automatically when the daemon reconnects to the deck.
- **HID Write Framing Fix (`app/daemon.py` & `app/control_suite.py`):** Added the leading `0x00` Report ID byte (65-byte write) required by Linux `hidraw` for unnumbered 64-byte Output reports.
- **Installer Manifest Update (`app/maintenance.py`):** Added `app/hw_rgb.py` to Clean Reinstall, Repair Installation, Complete Uninstall, and installation verification checks.

## Earlier alpha release notes

- **Button Press/Release Filtering & Rapid Toggle Handling (`app/daemon.py`):** Added `ButtonEventProcessor` to separate true state transitions from duplicate/release HID frames within a physical press envelope (`SAME_SIG_RELEASE_WINDOW_SEC = 0.16s`) while lowering the contact-bounce guard (`BUTTON_DEBOUNCE_SEC = 0.065s`) so rapid consecutive physical presses both register without lag.
- **Byte-5 Hardware Mute Alignment & Atomic Config Saves:** When a mute control has both `0x00` (live) and `0x01` (muted) signatures captured, `run_button()` aligns the software mute state directly to the hardware packet's byte-5 state (`01` = muted, `00` = live) and writes `config.json` atomically (`os.replace`) so Control Suite reads consistent state without partial-write races.
- **Disconnect State Reset:** Disconnecting the Maono G3 USB device now clears transient `ButtonEventProcessor` timestamps, cached slider volumes, and stale mute flags on both the daemon and GUI canvas.
- **Hardware-Only Mute & Submix Enforcement:** Removed the unused software-side mute helper from `app/control_suite.py`; Mute (`LIVE` / `MUTED`) and Submix (`LIVE` / `HP` / `CHAT`) states remain strictly hardware-driven.

## Earlier alpha release notes

- **Clean Reinstall:** Stops running Maono G3 GUI and daemon processes, creates a timestamped backup of configuration and installation files, removes only positively identified outdated Maono G3 files/launchers/desktop entries/autostart entries/services, preserves user configuration by default (with an optional reset checkbox), installs `1.0.1` into `~/.local/share/maono-g3`, restarts `maono-g3-mixer.service`, and verifies installation integrity.
- **Strict Safety Guardrails:** Positive target verification refuses protected system/XDG directories, system Python, PipeWire/WirePlumber/PulseAudio files, and any unrecognized files inside installation paths (leaving unknown files untouched and reporting them).
- **Repair Installation:** Replaces missing or damaged Maono G3 files, launchers, desktop entries, and user systemd service without deleting user configuration.
- **Complete Uninstall:** Stops/disables the service, removes Maono G3 program files, launchers, desktop entries, and configuration, and offers a checkbox to retain configuration backups.
- **Unified Dual-State & 3-Position Button/Pad Configurator:** Added **Configure Buttons & Pads** on the Controller Dashboard with guided 1st/2nd press capture for Mute 1–4, Pads 1–4, Noise Reduction, and Direct Monitoring (supporting both toggle mode and separate Press 1 / Press 2 split actions), plus guided 3-press capture (`LIVE` / `HP` / `CHAT`) and offline-safe sink retention for Submix.
- **Isolated Channel Mute Telemetry & 3-Position Submix Sync:** Fixed cross-channel mute reflection between sliders by using exclusive stream claiming in both the daemon and GUI telemetry, and synchronized `submix_idx` (`LIVE` / `HP` / `CHAT`) from `config.json` into the dashboard display across all three positions.
- **Version & Process Telemetry + Enhanced Diagnostics:** Displays installed version, running daemon version (with mismatch warning), daemon PID(s), Control Suite PID(s), installation directory, executable locations, daemon status, and Maono G3 USB HID connection status, with one-click `.txt` diagnostic report export.

## Requirements

- Linux desktop session (Kubuntu / KDE Plasma is the primary target)
- Python 3.10+
- PyQt6 (`python3-pyqt6`)
- PipeWire with `pipewire-pulse` or PulseAudio (`pulseaudio-utils` for `pactl`)
- `systemd --user`
- Maono G3 USB device (`0003:0000352F:00000010`)

## Installation & Maintenance

### Fresh Install or Upgrade (Clean Reinstall)

1. Extract `maono-g3-linux-1.0.1.zip`.
2. Open a terminal in the extracted `maono-g3-linux` folder and launch the Manager:
   ```bash
   sudo apt install -y python3-pyqt6 pulseaudio-utils
   python3 manager.py
   ```
3. Click **Clean Reinstall...** (in **Overview** or **Clean Reinstall & Maintenance**).
4. Review the confirmation summary showing running processes to stop, outdated Maono G3 files to remove, and your configuration policy (**preserved by default**), then confirm.
5. Open **Maono G3 Control Suite** from your KDE Application Menu or run `maono-g3-suite`.

### Installed File Layout

- `~/.local/share/maono-g3/` — installed Manager, Control Suite, daemon, `VERSION`, and `install_manifest.json`
- `~/.config/maono-g3/` — user configuration (`config.json`, `state.json`, `manager.json`, `daemon_runtime.json`, `profiles/`)
- `~/.local/share/maono-g3-backups/` — timestamped automatic and manual backups
- `~/.config/systemd/user/maono-g3-mixer.service` — user systemd background service
- `~/.local/bin/maono-g3-manager` and `~/.local/bin/maono-g3-suite` — CLI launchers
- `~/.local/share/applications/maono-g3-manager.desktop` and `maono-g3-suite.desktop` — KDE menu entries

### Repair Installation

1. Run `python3 manager.py` (from source) or `maono-g3-manager`.
2. Open **Clean Reinstall & Maintenance** and click **Run Repair Installation**.
3. Missing or damaged Maono G3 files are replaced while leaving `~/.config/maono-g3/` intact.

### Complete Uninstall

1. Open **Maono G3 Manager** → **Clean Reinstall & Maintenance**.
2. Leave **"Retain configuration backups in ~/.local/share/maono-g3-backups"** checked to keep a backup of your profiles and fader assignments, or uncheck it to remove backups as well.
3. Click **Complete Uninstall...** and confirm.

## Configuring Buttons, Pads & 3-Position Submix (Single-Window Inline Inspector)

1. Open **Maono G3 Control Suite** → **Controller Dashboard**.
2. Click any control directly on the visual Maono G3 deck (**Slider 1–4**, **Mute 1–4**, **Submix**, **Noise Reduction**, **Direct Monitoring**, or **PAD 1–4**). The right-hand configuration panel smoothly transitions between Slider routing and the inline Button/Pad/Submix configurator inside the same window.
3. For **Submix**, click **Capture Submix (Press Once)**, press Submix once on the mixer, select whichever LED (`1·LIVE`, `2·HP`, or `3·CHAT`) is currently lit on your deck, assign your 3 output devices, and click **Save Control**.
4. For **Mute 1–4**, **Pads 1–4**, **Noise Reduction**, or **Direct Monitoring**, click **Capture Button (Press 1x or 2x)**, choose **Toggle Mode** or **Split Dual-State**, select the action(s), and click **Save Control**.
5. Mute (`LIVE` / `MUTED`) and Submix (`LIVE` / `HP` / `CHAT`) states on the visual deck are driven strictly by physical hardware presses so the software display never drifts out of sync with your physical deck LEDs.

## Development & Automated Tests

```bash
python3 -m py_compile manager.py app/__init__.py app/version.py app/maintenance.py app/control_suite.py app/daemon.py
python3 -m unittest discover -s tests -v
```

## AI-assisted development disclosure

This project was developed with substantial assistance from AI tools. The original Maono G3 Python scripts were supplied by the project maintainer and used as the starting point. AI assistance was used for code review, refactoring, maintenance workflows, documentation, and test scaffolding. Human review and physical-device testing remain necessary. AI assistance does not imply endorsement by Maono.

## Disclaimer

This is an independent community project and is not affiliated with, endorsed by, or supported by Maono. Use at your own risk. Always keep a backup of your configuration and verify audio routing before relying on it for important work.
