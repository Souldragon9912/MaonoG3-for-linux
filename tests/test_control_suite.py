import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "app" / "control_suite.py"


def load_control_suite_module():
    # Provide lightweight stub PyQt6 modules if running in a headless CI container without PyQt6
    if importlib.util.find_spec("PyQt6") is None:
        pyqt6 = types.ModuleType("PyQt6")
        qtcore = types.ModuleType("PyQt6.QtCore")
        qtgui = types.ModuleType("PyQt6.QtGui")
        qtwidgets = types.ModuleType("PyQt6.QtWidgets")

        class _DummyMeta(type):
            def __getattr__(cls, _name):
                return _Dummy()

        class _Dummy(metaclass=_DummyMeta):
            def __init__(self, *a, **kw):
                pass

            def __call__(self, *a, **kw):
                return _Dummy()

            def __or__(self, _other):
                return _Dummy()

            def findData(self, *_a, **_kw):
                return 0

            def __getattr__(self, _name):
                return _Dummy()

        class _Easing:
            class Type:
                OutCubic = 0

        qtcore.QEasingCurve = _Easing
        qtcore.QPoint = _Dummy
        qtcore.QPointF = _Dummy
        qtcore.QPropertyAnimation = _Dummy
        qtcore.QRectF = _Dummy
        qtcore.Qt = _Dummy
        qtcore.QThread = _Dummy
        qtcore.QTimer = _Dummy
        qtcore.pyqtSignal = lambda *a, **kw: _Dummy()

        for name in ("QBrush", "QColor", "QFont", "QFontMetricsF", "QIcon", "QLinearGradient", "QPainter", "QPainterPath", "QPen", "QRadialGradient"):
            setattr(qtgui, name, _Dummy)
        for name in (
            "QApplication", "QCheckBox", "QComboBox", "QDialog", "QDialogButtonBox", "QFileDialog",
            "QFrame", "QGridLayout", "QGroupBox", "QHBoxLayout", "QInputDialog",
            "QLabel", "QLineEdit", "QListWidget", "QListWidgetItem", "QMainWindow",
            "QMenu", "QMessageBox", "QPushButton", "QRadioButton", "QScrollArea", "QSlider", "QStackedWidget",
            "QTabWidget", "QTextEdit", "QGraphicsOpacityEffect", "QVBoxLayout", "QWidget",
        ):
            setattr(qtwidgets, name, _Dummy)

        sys.modules["PyQt6"] = pyqt6
        sys.modules["PyQt6.QtCore"] = qtcore
        sys.modules["PyQt6.QtGui"] = qtgui
        sys.modules["PyQt6.QtWidgets"] = qtwidgets

    spec = importlib.util.spec_from_file_location("maono_control_suite", SUITE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cs = load_control_suite_module()


class ControlSuiteIsolationTests(unittest.TestCase):
    def test_channel_1_mute_does_not_bleed_into_channel_3(self):
        cfg = {
            "sliders": {"1": ["zen"], "2": ["discord"], "3": ["unassigned"], "4": "master"},
            "muted": {"1": True, "2": False, "3": False, "4": False},
        }
        live_streams = [
            {"id": "10", "bin": "zen-bin", "name": "Zen Browser", "haystack": "zen-bin zen browser", "muted": True},
            {"id": "11", "bin": "Discord", "name": "Discord", "haystack": "discord discord", "muted": False},
        ]
        with patch.object(cs, "parse_all_sink_inputs", return_value=live_streams), \
             patch.object(cs.subprocess, "check_output", return_value="Mute: no\nVolume: 65%\n"):
            mutes, _gain, _master = cs.poll_pipewire_telemetry(cfg)

        self.assertTrue(mutes["1"])
        self.assertFalse(mutes["2"])
        self.assertFalse(mutes["3"])
        self.assertFalse(mutes["4"])

    def test_channel_3_mute_persists_even_when_no_stream_is_active(self):
        cfg = {
            "sliders": {"1": ["zen"], "2": ["discord"], "3": ["minecraft"], "4": "master"},
            "muted": {"1": False, "2": False, "3": True, "4": False},
        }
        with patch.object(cs, "parse_all_sink_inputs", return_value=[]), \
             patch.object(cs.subprocess, "check_output", return_value="Mute: no\nVolume: 50%\n"):
            mutes, _gain, _master = cs.poll_pipewire_telemetry(cfg)

        self.assertFalse(mutes["1"])
        self.assertTrue(mutes["3"])



    def test_gui_submix_resolver_cycles_when_single_signature_captured(self):
        win = cs.MaonoG3Window.__new__(cs.MaonoG3Window)
        win.deck_canvas = type("Canvas", (), {"submix_idx": 0})()
        info = {"label": "Submix", "action": "cycle_submix", "state_sigs": ["03 10 01 00"]}
        self.assertEqual(win._resolve_submix_idx_from_sig(info, "03 10 01 00"), 1)
        win.deck_canvas.submix_idx = 1
        self.assertEqual(win._resolve_submix_idx_from_sig(info, "03 10 01 00"), 2)
        win.deck_canvas.submix_idx = 2
        self.assertEqual(win._resolve_submix_idx_from_sig(info, "03 10 01 00"), 0)



    def test_clicking_mute_or_submix_selects_inline_control_without_desyncing_hardware_state(self):
        # Verify MaonoG3Window uses inline right_stack instead of opening popup dialogs
        win = cs.MaonoG3Window.__new__(cs.MaonoG3Window)
        selected_controls = []
        stacked_calls = []

        win.deck_canvas = type("Canvas", (), {
            "submix_idx": 1,
            "select_control": lambda _self, k: selected_controls.append(k),
        })()
        win.control_panel = type("Panel", (), {
            "select_control": lambda _self, k: selected_controls.append(f"panel:{k}"),
        })()
        win.right_stack = type("Stack", (), {
            "setCurrentIndexAnimated": lambda _self, idx, direction=1: stacked_calls.append((idx, direction)),
        })()

        win._on_deck_control_selected("Submix")
        self.assertEqual(selected_controls, ["Submix", "panel:Submix"])
        self.assertEqual(stacked_calls, [(1, 1)])
        # Submix index must remain untouched until physical hardware press
        self.assertEqual(win.deck_canvas.submix_idx, 1)

        win._on_deck_control_selected("Mute 2")
        self.assertEqual(selected_controls[-2:], ["Mute 2", "panel:Mute 2"])



    def test_window_initializes_hid_thread_before_build_ui(self):
        events = []

        class FakeHid:
            def __init__(self):
                events.append("hid_init")
                self.slider_moved = type("Sig", (), {"connect": lambda *a: None})()
                self.output_knob_moved = type("Sig", (), {"connect": lambda *a: None})()
                self.noise_reduction_changed = type("Sig", (), {"connect": lambda *a: None})()
                self.direct_monitor_changed = type("Sig", (), {"connect": lambda *a: None})()
                self.control_pressed = type("Sig", (), {"connect": lambda *a: None})()
                self.raw_packet = type("Sig", (), {"connect": lambda *a: None})()
                self.hw_status = type("Sig", (), {"connect": lambda *a: None})()

            def start(self):
                events.append("hid_start")

        def fake_build_ui(win_self):
            assert hasattr(win_self, "hid_thread"), "hid_thread must exist before _build_ui()"
            events.append("build_ui")

        with patch.object(cs, "HidMonitorThread", FakeHid), \
             patch.object(cs.MaonoG3Window, "_build_ui", fake_build_ui), \
             patch.object(cs.MaonoG3Window, "_apply_theme", lambda *a, **kw: None), \
             patch.object(cs.MaonoG3Window, "_refresh_status", lambda *a, **kw: None), \
             patch.object(cs.QTimer, "start", lambda *a, **kw: None, create=True):
            cs.MaonoG3Window()

        self.assertEqual(events, ["hid_init", "build_ui", "hid_start"])



    def test_no_software_mute_toggle_function_exists(self):
        self.assertFalse(hasattr(cs, "toggle_slider_mute_now"))

    def test_gui_disconnect_clears_stale_mute_and_level_indicators(self):
        win = cs.MaonoG3Window.__new__(cs.MaonoG3Window)
        win.hw_lbl = type("Lbl", (), {"setText": lambda *a: None, "setStyleSheet": lambda *a: None})()
        win.config_data = {"muted": {"1": True, "2": False, "3": True, "4": False}}
        win.deck_canvas = type("Canvas", (), {
            "known_levels": {"1": True, "2": True, "3": True, "4": True},
            "mutes": {"1": True, "2": False, "3": True, "4": False},
            "updated": False,
            "update": lambda self: setattr(self, "updated", True),
        })()
        win._on_hw(False, "Disconnected")
        self.assertEqual(win.config_data["muted"], {"1": False, "2": False, "3": False, "4": False})
        self.assertEqual(win.deck_canvas.mutes, {"1": False, "2": False, "3": False, "4": False})
        self.assertEqual(win.deck_canvas.known_levels, {"1": False, "2": False, "3": False, "4": False})
        self.assertTrue(win.deck_canvas.updated)



    def test_deck_rgb_widget_writes_physical_hardware_register_on_color_change(self):
        widget = cs.DeckRgbWidget(cs.HW_RGB_DEFAULTS)
        with patch.object(cs, "write_hw_rgb_setting", return_value=True) as mock_write:
            widget._set_color_value("pad_1_color", 4)
        mock_write.assert_called_once_with("pad_1_color", 4)
        self.assertEqual(widget.hw_rgb["pad_1_color"], 4)



    def test_deck_rgb_widget_writes_verified_mute_group_index(self):
        widget = cs.DeckRgbWidget(cs.HW_RGB_DEFAULTS)
        with patch.object(cs, "write_hw_rgb_setting", return_value=True) as mock_write:
            widget._set_color_value("mute_group_color", 6)
        mock_write.assert_called_once_with("mute_group_color", 6)
        self.assertEqual(widget.hw_rgb["mute_group_color"], 6)



    def test_deck_canvas_mirrors_hardware_pad_mute_and_ring_colors(self):
        canvas = cs.MaonoDeckCanvas(
            cs.DEFAULT_THEME,
            hw_rgb={
                "ring_mode": 1,
                "ring_effect": 5,       # Solid Purple
                "mute_group_color": 5,  # Purple
                "pad_1_color": 3,       # Blue
                "pad_2_color": 6,       # Red
            },
        )
        self.assertEqual(canvas.mute_live_display_hex(), "#a855f7")
        self.assertEqual(canvas.pad_display_hex(1), "#3b82f6")
        self.assertEqual(canvas.pad_display_hex(2), "#ef4444")
        self.assertEqual(canvas.outer_ring_display_style(), ("solid", "#a855f7"))

        # Updating hw_rgb dynamically refreshes resolved colors
        canvas.set_hw_rgb({"ring_mode": 1, "ring_effect": 0, "mute_group_color": 6, "pad_1_color": 2})
        self.assertEqual(canvas.mute_live_display_hex(), "#3b82f6")
        self.assertEqual(canvas.pad_display_hex(1), "#22c55e")
        self.assertEqual(canvas.outer_ring_display_style()[0], "rainbow")

    def test_window_hw_rgb_change_updates_canvas_and_writes_config(self):
        win = cs.MaonoG3Window.__new__(cs.MaonoG3Window)
        win.config_data = {"hw_rgb": dict(cs.HW_RGB_DEFAULTS)}
        received = []
        written = []
        win.deck_canvas = type("Canvas", (), {"set_hw_rgb": lambda _self, cfg: received.append(cfg)})()
        win._write_config = lambda: written.append(True)

        win._on_hw_rgb_changed({"mute_group_color": 5, "pad_1_color": 3})
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["mute_group_color"], 5)
        self.assertEqual(received[0]["pad_1_color"], 3)
        self.assertEqual(written, [True])



    def test_deck_rgb_single_brightness_slider_throttles_drag_and_flushes_on_release(self):
        widget = cs.DeckRgbWidget(cs.HW_RGB_DEFAULTS)
        self.assertIn("bright_slider", widget.__dict__)
        self.assertNotIn("deck_bright_slider", widget.__dict__)
        widget.bright_slider.value = lambda: 42

        with patch.object(cs, "write_hw_rgb_setting", return_value=True) as mock_write, \
             patch.object(cs.time, "monotonic", side_effect=[10.00, 10.02, 10.10, 10.12]):
            widget._on_brightness_pressed()
            # First drag tick writes immediately
            widget._on_brightness_moved(30)
            # Second drag tick 20ms later is throttled
            widget._on_brightness_moved(35)
            # Third drag tick 100ms after first writes
            widget._on_brightness_moved(40)
            # Release flushes final slider value (42)
            widget._on_brightness_released()

        self.assertEqual(
            [c.args for c in mock_write.call_args_list],
            [("brightness", 30), ("brightness", 40), ("brightness", 42)],
        )
        self.assertEqual(widget.hw_rgb["brightness"], 42)



    def test_output_knob_telemetry_tracks_hardware_and_resets_on_disconnect(self):
        raw_min = bytes.fromhex("C4 0F 00 00 03 3A 20 64 00 39 20 64 00 00 00")
        raw_max = bytes.fromhex("C4 0F 00 00 03 3A 20 00 00 39 20 00 00 00 00")
        self.assertEqual(cs.parse_output_knob_pkt(raw_min), 0)
        self.assertEqual(cs.parse_output_knob_pkt(raw_max), 100)

        canvas = cs.MaonoDeckCanvas(cs.DEFAULT_THEME)
        canvas.set_output_knob(84)
        self.assertTrue(canvas.output_knob_known)
        self.assertEqual(canvas.master_pct, 84)

        # PipeWire poll must not overwrite live hardware OUT knob value
        canvas.set_telemetry({"1": False, "2": False, "3": False, "4": False}, 12, 50)
        self.assertEqual(canvas.master_pct, 84)
        self.assertEqual(canvas.gain_pct, 12)

    def test_deck_rgb_pad_mode_change_writes_hardware_mode_register(self):
        widget = cs.DeckRgbWidget(cs.HW_RGB_DEFAULTS)
        fake_combo = type("Combo", (), {"currentData": lambda self: 2})()
        with patch.object(cs, "write_hw_rgb_setting", return_value=True) as mock_write:
            widget._on_pad_mode_changed("pad_1_mode", fake_combo)
        mock_write.assert_called_once_with("pad_1_mode", 2)
        self.assertEqual(widget.hw_rgb["pad_1_mode"], 2)



    def test_deck_canvas_submix_lights_change_with_active_submix(self):
        canvas = cs.MaonoDeckCanvas(cs.DEFAULT_THEME)
        canvas.set_submix_index(0)  # LIVE -> Orange
        self.assertEqual(canvas.active_submix_display_hex(), "#f97316")
        canvas.set_submix_index(1)  # HP -> Blue
        self.assertEqual(canvas.active_submix_display_hex(), "#3b82f6")
        canvas.set_submix_index(2)  # CHAT -> Green
        self.assertEqual(canvas.active_submix_display_hex(), "#22c55e")

        # Customizing a Submix color in DeckRgbWidget updates dashboard without HID hardware writes
        widget = cs.DeckRgbWidget(cs.HW_RGB_DEFAULTS)
        with patch.object(cs, "write_hw_rgb_setting") as mock_write:
            widget._set_color_value("submix_live_color", 4)  # Purple
        mock_write.assert_not_called()
        self.assertEqual(widget.hw_rgb["submix_live_color"], 4)
        canvas.set_hw_rgb(widget.hw_rgb)
        canvas.set_submix_index(0)
        self.assertEqual(canvas.active_submix_display_hex(), "#a855f7")



    def test_custom_submix_labels_normalize_and_expand_layout_safely(self):
        # Blank or missing entries fall back cleanly to defaults
        norm = cs.normalize_submix_labels({"0": "  Stream  ", "1": "", "2": "Speakers & IEMs Ultra Long"})
        self.assertEqual(norm["0"], "Stream")
        self.assertEqual(norm["1"], "HP")
        self.assertEqual(norm["2"], "Speakers & IEMs ")  # capped at 16 chars

        # Short default labels fit easily at 7pt
        slots_short, pt_short, total_short = cs.compute_submix_layout(["LIVE", "HP", "CHAT"], avail_width=240.0)
        self.assertEqual(pt_short, 7)
        self.assertLessEqual(total_short, 240.0)

        # Longer custom titles widen slots when room is available
        slots_long, pt_long, total_long = cs.compute_submix_layout(["Speakers", "Headphones", "Stream"], avail_width=320.0)
        self.assertGreater(total_long, total_short)
        self.assertLessEqual(total_long, 320.0)

        # Very long titles in a narrow header shrink font to 6pt and never exceed avail_width
        slots_tight, pt_tight, total_tight = cs.compute_submix_layout(
            ["Studio Monitors", "Gaming Headset", "OBS Stream Mix"], avail_width=200.0
        )
        self.assertEqual(pt_tight, 6)
        self.assertLessEqual(total_tight, 200.5)

    def test_custom_submix_labels_sync_between_canvas_and_rgb_tab(self):
        custom = {"0": "Speakers", "1": "IEMs", "2": "Stream"}
        canvas = cs.MaonoDeckCanvas(cs.DEFAULT_THEME, submix_labels=custom)
        self.assertEqual(canvas.submix_labels, custom)

        rgb = cs.DeckRgbWidget(cs.HW_RGB_DEFAULTS, submix_labels=custom)
        self.assertEqual(rgb.submix_labels, custom)
        self.assertEqual(rgb._friendly_label("submix_live_color", 0), "Submix Speakers -> Orange")

        rgb.set_submix_labels({"0": "Main", "1": "Headset", "2": "Discord"})
        self.assertEqual(rgb._friendly_label("submix_hp_color", 3), "Submix Headset -> Blue")



    def test_should_show_welcome_respects_force_flag_and_version_tracking(self):
        self.assertTrue(cs.should_show_welcome({}, "1.0.8", force_welcome=False))
        self.assertTrue(cs.should_show_welcome({"last_welcome_version": "1.0.5"}, "1.0.8", force_welcome=False))
        self.assertFalse(cs.should_show_welcome({"last_welcome_version": "1.0.8"}, "1.0.8", force_welcome=False))
        self.assertTrue(cs.should_show_welcome({"last_welcome_version": "1.0.8"}, "1.0.8", force_welcome=True))

    def test_welcome_overlay_starts_and_dismisses_cleanly(self):
        overlay = cs.WelcomeOverlay("1.0.8")
        overlay.parentWidget = lambda: None
        overlay.start()
        self.assertFalse(overlay._closed)
        overlay.dismiss()
        self.assertTrue(overlay._closed)
        # Idempotent second dismiss does not raise
        overlay.dismiss()



    def test_deck_canvas_and_inline_configurator_sync_hardware_dsp_states(self):
        canvas = cs.MaonoDeckCanvas(cs.DEFAULT_THEME)
        self.assertEqual(canvas.dsp_tile_style("Noise Reduction"), ("DSP: Off", "#e4e4e7", False))
        self.assertEqual(canvas.dsp_tile_style("Direct Monitoring"), ("HW: Off", "#e4e4e7", False))

        # Hardware-matched colors: Noise Reduction = Purple (1) -> Blue (2) -> Off (0); Direct Monitoring = Green (On)
        canvas.set_noise_reduction_level(1)
        self.assertEqual(canvas.dsp_tile_style("Noise Reduction"), ("DSP: Low", "#a855f7", True))
        canvas.set_noise_reduction_level(2)
        self.assertEqual(canvas.dsp_tile_style("Noise Reduction"), ("DSP: High", "#3b82f6", True))
        canvas.set_noise_reduction_level(0)
        self.assertEqual(canvas.dsp_tile_style("Noise Reduction"), ("DSP: Off", "#e4e4e7", False))

        canvas.set_direct_monitor(True)
        self.assertEqual(canvas.dsp_tile_style("Direct Monitoring"), ("HW: On", "#22c55e", True))

        fake_hid = type("Hid", (), {"control_pressed": type("Sig", (), {"connect": lambda *a: None})()})()
        with patch.object(cs, "get_output_sinks", return_value=[]):
            panel = cs.InlineControlConfiguratorWidget({"buttons": {}, "submix_outputs": {}}, fake_hid)

        # Verify Noise Reduction & Direct Monitoring are dedicated kind="dsp" controls with no capture mode
        nr_meta = panel._meta_by_key("Noise Reduction")
        dm_meta = panel._meta_by_key("Direct Monitoring")
        self.assertEqual(nr_meta["kind"], "dsp")
        self.assertEqual(dm_meta["kind"], "dsp")

        panel.ctrl_combo.currentData = lambda: "Noise Reduction"
        panel.select_control("Noise Reduction")
        panel._start_capture()
        self.assertFalse(panel.capturing)

        with patch.object(cs, "write_hw_noise_reduction", return_value=True) as mock_nr, \
             patch.object(cs, "write_hw_direct_monitor", return_value=True) as mock_dm:
            panel._set_hw_noise_reduction(2)
            panel._set_hw_direct_monitor(True)
        mock_nr.assert_called_once_with(2)
        mock_dm.assert_called_once_with(True)
        self.assertEqual(panel.hw_nr_level, 2)
        self.assertTrue(panel.hw_dm_on)


if __name__ == "__main__":
    unittest.main()
