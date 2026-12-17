# Contributing

Thanks for helping make Linux audio-control software better.

## Before opening an issue

- Include your Linux distribution and version.
- Include desktop environment and session type (Wayland/X11).
- Include Python and PyQt6 versions.
- Include whether your audio server is PipeWire (`pipewire-pulse`) or PulseAudio.
- Include the exact Maono model and USB IDs if known.
- Attach an exported diagnostic report from Manager or Control Suite (reviewing for any local paths you wish to redact).

## Development checks

```bash
python3 -m py_compile manager.py app/__init__.py app/version.py app/maintenance.py app/hw_rgb.py app/control_suite.py app/daemon.py
python3 -m unittest discover -s tests -v
```

Please do not claim a hardware feature is fixed based only on static code inspection. HID LED behavior, button state, and fader synchronization must be tested on a physical device and the tested model/firmware should be documented.
