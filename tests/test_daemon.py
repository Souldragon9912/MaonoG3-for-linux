import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / "app" / "daemon.py"
spec = importlib.util.spec_from_file_location("maono_daemon", DAEMON)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class MatchingTests(unittest.TestCase):
    def test_minecraft_class_matches(self):
        item = {"haystack": "java net.minecraft.client.main.main", "binary": "java", "name": "Java"}
        self.assertTrue(mod.input_matches(item, {"minecraft"}))

    def test_generic_openal_does_not_match_minecraft(self):
        item = {"haystack": "generic openal lwjgl audio application", "binary": "java", "name": "Generic App"}
        self.assertFalse(mod.input_matches(item, {"minecraft"}))

    def test_submix_switch_moves_streams_to_selected_sink(self):
        cfg = {"submix_idx": 0, "submix_outputs": {"0": "", "1": "bluez_output.headset", "2": ""}}
        with patch.object(mod, "save_config"), \
             patch.object(mod.subprocess, "check_output", return_value="7\tbluez_output.headset\tdriver\tRUNNING\n"), \
             patch.object(mod.subprocess, "run") as run_cmd, \
             patch.object(mod, "get_sink_inputs", return_value=[{"id": "55"}]):
            self.assertTrue(mod.switch_submix_output(cfg, 1))
        self.assertEqual(cfg["submix_idx"], 1)
        self.assertEqual(run_cmd.call_args_list[0].args[0], ["pactl", "set-default-sink", "bluez_output.headset"])
        self.assertEqual(run_cmd.call_args_list[1].args[0], ["pactl", "move-sink-input", "55", "bluez_output.headset"])

    def test_submix_identical_signature_cycles_all_three_positions(self):
        btn = {
            "label": "Submix",
            "action": "cycle_submix",
            "target": "submix",
            "state_sigs": ["03 10 01 00"],
        }
        cfg = {"sliders": {}, "muted": {}, "submix_idx": 0}
        # Press 1: 0 (LIVE) -> 1 (HP)
        p1 = mod.resolve_submix_position(btn, cfg, "03 10 01 00")
        self.assertEqual(p1, 1)
        cfg["submix_idx"] = p1
        # Press 2: 1 (HP) -> 2 (CHAT)
        p2 = mod.resolve_submix_position(btn, cfg, "03 10 01 00")
        self.assertEqual(p2, 2)
        cfg["submix_idx"] = p2
        # Press 3: 2 (CHAT) -> 0 (LIVE)
        p3 = mod.resolve_submix_position(btn, cfg, "03 10 01 00")
        self.assertEqual(p3, 0)

    def test_find_mute_feedback_sig_supports_split_and_toggle_modes(self):
        buttons = {
            "00 01 03 20 01 01": {
                "label": "Mute 1",
                "action": "set_slider_mute",
                "target": "1:1",
                "state_sigs": ["00 01 03 20 01 01", "00 01 03 20 01 00"],
                "state_actions": {
                    "0": {"action": "set_slider_mute", "target": "1:1"},
                    "1": {"action": "set_slider_mute", "target": "1:0"},
                },
            }
        }
        self.assertEqual(mod.find_mute_feedback_sig("1", True, buttons), "00 01 03 20 01 01")
        self.assertEqual(mod.find_mute_feedback_sig("1", False, buttons), "00 01 03 20 01 00")

    def test_submix_explicit_state_sigs_selects_all_three_positions(self):
        btn = {
            "action": "cycle_submix",
            "target": "submix",
            "state_sigs": ["03 10 01 AA", "03 10 01 BB", "03 10 01 CC"],
        }
        cfg = {"sliders": {}, "muted": {}, "submix_idx": 0}
        self.assertEqual(mod.resolve_submix_position(btn, cfg, "03 10 01 AA"), 0)
        self.assertEqual(mod.resolve_submix_position(btn, cfg, "03 10 01 BB"), 1)
        self.assertEqual(mod.resolve_submix_position(btn, cfg, "03 10 01 CC"), 2)

    def test_dual_state_split_actions_resolve_per_press(self):
        btn = {
            "action": "set_sink",
            "target": "sink_speakers",
            "state_sigs": ["00 01 03 20 01 01", "00 01 03 20 01 00"],
            "state_actions": {
                "0": {"action": "set_sink", "target": "sink_speakers"},
                "1": {"action": "set_sink", "target": "sink_earbuds"},
            },
        }
        self.assertEqual(mod.resolve_button_step(btn, "00 01 03 20 01 01"), ("set_sink", "sink_speakers"))
        self.assertEqual(mod.resolve_button_step(btn, "00 01 03 20 01 00"), ("set_sink", "sink_earbuds"))

    def test_explicit_stream_routes_to_assigned_fader(self):
        cfg = {"1": ["zen"], "2": ["discord"], "3": ["unassigned"], "4": "master"}
        inputs = [
            {"id": "10", "binary": "zen", "name": "Zen", "haystack": "zen zen"},
            {"id": "11", "binary": "discord", "name": "Discord", "haystack": "discord discord"},
            {"id": "12", "binary": "game", "name": "Game", "haystack": "game game"},
        ]
        routed = mod.route_inputs(cfg, inputs)
        self.assertEqual([x["id"] for x in routed["1"]], ["10"])
        self.assertEqual([x["id"] for x in routed["2"]], ["11"])
        self.assertEqual([x["id"] for x in routed["3"]], ["12"])

    def test_daemon_version_matches_authoritative_version_file(self):
        expected = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(mod.DAEMON_VERSION, expected)

    def test_daemon_writes_and_cleans_runtime_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt_path = os.path.join(tmp, "daemon_runtime.json")
            with patch.object(mod, "CONFIG_DIR", tmp), patch.object(mod, "RUNTIME_PATH", rt_path):
                mod.write_runtime_metadata()
                self.assertTrue(os.path.isfile(rt_path))
                data = json.loads(Path(rt_path).read_text(encoding="utf-8"))
                self.assertEqual(data["version"], mod.DAEMON_VERSION)
                self.assertEqual(data["pid"], os.getpid())
                mod.cleanup_runtime_metadata()
                self.assertFalse(os.path.exists(rt_path))



    def test_quick_consecutive_button_presses_within_subsecond_are_allowed(self):
        self.assertLessEqual(mod.BUTTON_DEBOUNCE_SEC, 0.25)
        cfg = {"sliders": {"1": ["zen"]}, "muted": {"1": False, "2": False, "3": False, "4": False}, "buttons": {}}
        with patch.object(mod, "save_config"), \
             patch.object(mod, "get_sink_inputs", return_value=[]), \
             patch.object(mod, "apply_sliders") as apply_s, \
             patch.object(mod, "sync_hardware_mute_led"):
            btn = {"action": "toggle_slider_mute", "target": "1"}
            mod.run_button(btn, cfg, {"1": 50}, "00 01 03 20 01 01")
            mod.run_button(btn, cfg, {"1": 50}, "00 01 03 20 01 00")
        self.assertEqual(apply_s.call_count, 2)
        self.assertEqual(cfg["muted"]["1"], False)



    def test_req1_and_req2_one_press_produces_one_transition_and_release_does_not_toggle(self):
        # Single-signature control (press + release emit same packet 30ms apart)
        proc = mod.ButtonEventProcessor(debounce_sec=0.065, release_window_sec=0.16)
        btn = {"label": "Submix", "action": "cycle_submix", "target": "submix", "state_sigs": ["03 10 01 00"]}
        self.assertTrue(proc.should_trigger("03 10 01 00", "03 10 01 00", btn, 10.000))
        # Release report 35ms later must NOT trigger a second transition
        self.assertFalse(proc.should_trigger("03 10 01 00", "03 10 01 00", btn, 10.035))

        # Explicit release_sigs or all-zero idle report must never toggle
        btn_rel = {
            "label": "Mute 1",
            "action": "toggle_slider_mute",
            "target": "1",
            "state_sigs": ["00 01 03 20 01 01", "00 01 03 20 01 00"],
            "release_sigs": ["03 20 01 FF"],
        }
        self.assertFalse(proc.should_trigger("00 01 03 20 01 01", "03 20 01 FF", btn_rel, 11.000))
        self.assertFalse(proc.should_trigger("00 01 03 20 01 01", "00 00 00 00 00", btn_rel, 11.050))

    def test_req3_and_req4_rapid_consecutive_physical_presses_both_register(self):
        proc = mod.ButtonEventProcessor(debounce_sec=0.065, release_window_sec=0.16)
        btn = {
            "label": "Mute 1",
            "action": "toggle_slider_mute",
            "target": "1",
            "state_sigs": ["00 01 03 20 01 01", "00 01 03 20 01 00"],
        }
        # Press 1 at t=1.000s (mutes)
        self.assertTrue(proc.should_trigger("00 01 03 20 01 01", "00 01 03 20 01 01", btn, 1.000))
        # Contact bounce 20ms later is suppressed
        self.assertFalse(proc.should_trigger("00 01 03 20 01 01", "00 01 03 20 01 00", btn, 1.020))
        # Rapid 2nd physical press 95ms after press 1 (unmutes) registers immediately
        self.assertTrue(proc.should_trigger("00 01 03 20 01 01", "00 01 03 20 01 00", btn, 1.095))
        # Rapid 3rd physical press 95ms after press 2 (mutes again) registers immediately
        self.assertTrue(proc.should_trigger("00 01 03 20 01 01", "00 01 03 20 01 01", btn, 1.190))

    def test_req5_and_req6_led_and_software_mute_stay_synced_per_channel_independently(self):
        cfg = {
            "sliders": {"1": ["zen"], "2": ["discord"], "3": ["minecraft"], "4": "master"},
            "muted": {"1": False, "2": False, "3": False, "4": False},
            "buttons": {
                "00 01 03 20 01 01": {
                    "label": "Mute 1",
                    "action": "toggle_slider_mute",
                    "target": "1",
                    "state_sigs": ["00 01 03 20 01 01", "00 01 03 20 01 00"],
                },
                "00 02 03 20 02 01": {
                    "label": "Mute 2",
                    "action": "toggle_slider_mute",
                    "target": "2",
                    "state_sigs": ["00 02 03 20 02 01", "00 02 03 20 02 00"],
                },
                "00 03 03 20 03 01": {
                    "label": "Mute 3",
                    "action": "toggle_slider_mute",
                    "target": "3",
                    "state_sigs": ["00 03 03 20 03 01", "00 03 03 20 03 00"],
                },
                "00 04 03 20 04 01": {
                    "label": "Mute 4",
                    "action": "toggle_slider_mute",
                    "target": "4",
                    "state_sigs": ["00 04 03 20 04 01", "00 04 03 20 04 00"],
                },
            },
        }
        with patch.object(mod, "save_config"), \
             patch.object(mod, "get_sink_inputs", return_value=[]), \
             patch.object(mod, "apply_sliders") as apply_s, \
             patch.object(mod, "sync_hardware_mute_led") as sync_led:
            # Mute channel 2 only
            mod.run_button(cfg["buttons"]["00 02 03 20 02 01"], cfg, {"1": 50, "2": 50, "3": 50, "4": 50}, "00 02 03 20 02 01")
            self.assertEqual(cfg["muted"], {"1": False, "2": True, "3": False, "4": False})
            apply_s.assert_called_with(["2"], {"1": 50, "2": 50, "3": 50, "4": 50}, cfg["muted"], cfg["sliders"], [])
            sync_led.assert_called_with("2", True, cfg["buttons"])

            # Mute channel 4 only; channel 2 remains muted, channels 1 & 3 stay live
            mod.run_button(cfg["buttons"]["00 04 03 20 04 01"], cfg, {"1": 50, "2": 50, "3": 50, "4": 50}, "00 04 03 20 04 01")
            self.assertEqual(cfg["muted"], {"1": False, "2": True, "3": False, "4": True})
            sync_led.assert_called_with("4", True, cfg["buttons"])

            # Sending the same muted report again keeps channel 2 muted (byte 5 == 01) rather than inverting
            mod.run_button(cfg["buttons"]["00 02 03 20 02 01"], cfg, {"1": 50, "2": 50, "3": 50, "4": 50}, "00 02 03 20 02 01")
            self.assertTrue(cfg["muted"]["2"])

    def test_req7_device_disconnection_clears_stale_event_and_mute_state(self):
        proc = mod.ButtonEventProcessor(debounce_sec=0.065, release_window_sec=0.16)
        btn = {"label": "Mute 1", "action": "toggle_slider_mute", "target": "1", "state_sigs": ["00 01 03 20 01 01"]}
        self.assertTrue(proc.should_trigger("00 01 03 20 01 01", "00 01 03 20 01 01", btn, 50.000))

        last_vols = {"1": 75, "2": 40}
        known_ids = {"101", "102"}
        fake_cfg = {"muted": {"1": True, "2": True, "3": False, "4": False}}

        with patch.object(mod, "load_config", return_value=fake_cfg), \
             patch.object(mod, "save_config") as save_c:
            mod.reset_stale_disconnect_state(last_vols, known_ids, proc)

        self.assertEqual(last_vols, {})
        self.assertEqual(known_ids, set())
        self.assertEqual(fake_cfg["muted"], {"1": False, "2": False, "3": False, "4": False})
        save_c.assert_called_once_with(fake_cfg)
        # Immediately after reconnect (even 10ms later), first press must register cleanly
        self.assertTrue(proc.should_trigger("00 01 03 20 01 01", "00 01 03 20 01 01", btn, 50.010))



    def test_output_knob_packet_is_decoded_and_not_treated_as_slider(self):
        # Real captured packet from Maono G3 Output knob: attenuation 0x2B (43) -> 57% volume
        raw = bytes.fromhex("C4 0F 00 00 03 3A 20 2B 00 39 20 2B 00 21 FE")
        self.assertFalse(mod.is_slider_pkt(raw))
        self.assertEqual(mod.parse_output_knob_pkt(raw), 57)

        # Full clockwise (raw 0x00) -> 100%; full counterclockwise (raw 0x64) -> 0%
        max_raw = bytes.fromhex("C4 0F 00 00 03 3A 20 00 00 39 20 00 00 00 00")
        min_raw = bytes.fromhex("C4 0F 00 00 03 3A 20 64 00 39 20 64 00 00 00")
        self.assertEqual(mod.parse_output_knob_pkt(max_raw), 100)
        self.assertEqual(mod.parse_output_knob_pkt(min_raw), 0)

        # Slider packet must return None from parse_output_knob_pkt
        slider_raw = bytes.fromhex("C4 0F 00 00 03 2E 20 50 00 2D 20 50 00 00 00")
        self.assertIsNone(mod.parse_output_knob_pkt(slider_raw))


if __name__ == "__main__":
    unittest.main()
