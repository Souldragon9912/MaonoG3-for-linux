import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import hw_rgb


class HwRgbProtocolTests(unittest.TestCase):
    def test_read_packet_matches_verified_0x202e_frame(self):
        pkt = hw_rgb.build_reg_read_packet(0x202E)
        self.assertEqual(len(pkt), 65)
        self.assertEqual(pkt[0], 0x00)
        self.assertEqual(pkt[1:8], bytes([0xC4, 0x09, 0x00, 0x00, 0x04, 0x2E, 0x20]))
        chk = pkt[8] | (pkt[9] << 8)
        self.assertEqual((sum(pkt[1:8]) + chk) & 0xFFFF, 0)

    def test_write_packet_framing_and_checksum_for_pad1_and_brightness(self):
        pkt = hw_rgb.build_reg_write_packet(0x2049, 4)
        self.assertEqual(len(pkt), 65)
        self.assertEqual(pkt[0], 0x00)
        self.assertEqual(pkt[1:10], bytes([0xC4, 0x0B, 0x00, 0x00, 0x03, 0x49, 0x20, 0x04, 0x00]))
        chk = pkt[10] | (pkt[11] << 8)
        self.assertEqual((sum(pkt[1:10]) + chk) & 0xFFFF, 0)

    def test_parse_reg_reply_decodes_real_g3_response(self):
        raw = bytes.fromhex("C4 0B 00 00 04 2E 20 64 00 7B FE")
        self.assertEqual(hw_rgb.parse_reg_reply(raw, expected_addr=0x202E), (0x202E, 100))
        self.assertIsNone(hw_rgb.parse_reg_reply(raw, expected_addr=0x2023))

    def test_normalize_clamps_ranges_and_migrates_ring_brightness(self):
        cfg = hw_rgb.normalize_hw_rgb_config({
            "auto_apply": False,
            "ring_mode": 99,
            "ring_effect": 12,
            "ring_brightness": 65,    # migrated into single global brightness
            "pad_1_color": 12,        # clamped -> 7
            "mute_group_color": 1,    # invalid mute index -> default 4 (Green)
        })
        self.assertFalse(cfg["auto_apply"])
        self.assertEqual(cfg["ring_mode"], 2)
        self.assertEqual(cfg["ring_effect"], 11)
        self.assertEqual(cfg["brightness"], 65)
        self.assertNotIn("deck_brightness", hw_rgb.HW_RGB_REGISTERS)
        self.assertEqual(cfg["pad_1_color"], 7)
        self.assertEqual(cfg["mute_group_color"], 4)

        # Direct low brightness (e.g. 5%) is preserved verbatim without scaling
        cfg_low = hw_rgb.normalize_hw_rgb_config({"brightness": 5})
        self.assertEqual(cfg_low["brightness"], 5)

    def test_all_eight_outer_ring_presets_roundtrip(self):
        for preset_id, _lbl, exp_m, exp_e in hw_rgb.HW_RING_PRESETS:
            m_val, e_val = hw_rgb.ring_values_for_preset(preset_id)
            self.assertEqual((m_val, e_val), (exp_m, exp_e))
            resolved = hw_rgb.preset_id_for_ring(m_val, e_val if e_val is not None else 0)
            self.assertEqual(resolved, preset_id)

    def test_apply_ring_preset_writes_2022_and_2024(self):
        written = []
        with patch.object(hw_rgb.os, "open", return_value=77), \
             patch.object(hw_rgb.os, "write", side_effect=lambda _fd, data: written.append(data)), \
             patch.object(hw_rgb.os, "close"), \
             patch.object(hw_rgb.time, "sleep"):
            ok, m_val, e_val = hw_rgb.apply_ring_preset("chasing_rainbow", dev_path="/dev/hidraw0")
        self.assertTrue(ok)
        self.assertEqual((m_val, e_val), (1, 2))
        self.assertEqual(len(written), 2)
        # First packet writes 0x2022 = 1, second writes 0x2024 = 2
        self.assertEqual(written[0][6:10], bytes([0x22, 0x20, 0x01, 0x00]))
        self.assertEqual(written[1][6:10], bytes([0x24, 0x20, 0x02, 0x00]))

    def test_submix_and_mute_state_registers_are_not_in_rgb_map(self):
        addrs = set(hw_rgb.HW_RGB_REGISTERS.values())
        for forbidden in (0x202A, 0x203B, 0x203E, 0x2041, 0x2044, 0x2047):
            self.assertNotIn(forbidden, addrs)

    def test_apply_hw_rgb_config_writes_all_registers_in_order(self):
        written_packets = []
        with patch.object(hw_rgb.os, "open", return_value=99), \
             patch.object(hw_rgb.os, "write", side_effect=lambda _fd, data: written_packets.append(data)), \
             patch.object(hw_rgb.os, "close"), \
             patch.object(hw_rgb.time, "sleep"):
            ok, count = hw_rgb.apply_hw_rgb_config(hw_rgb.HW_RGB_DEFAULTS, dev_path="/dev/hidraw0")
        self.assertTrue(ok)
        self.assertEqual(count, len(hw_rgb.APPLY_ORDER))
        self.assertEqual(len(written_packets), len(hw_rgb.APPLY_ORDER))
        self.assertTrue(all(len(p) == 65 and p[0] == 0x00 and p[5] == 0x03 for p in written_packets))



    def test_ui_color_helpers_match_hardware_palettes(self):
        self.assertEqual(hw_rgb.pad_color_hex(3), "#3b82f6")          # Blue
        self.assertEqual(hw_rgb.pad_color_hex(4), "#a855f7")          # Purple
        self.assertEqual(hw_rgb.mute_group_color_hex(5), "#a855f7")   # Purple
        self.assertEqual(hw_rgb.mute_group_color_hex(4), "#22c55e")   # Green
        self.assertEqual(hw_rgb.ring_display_style(0, 0), ("off", "#27272a"))
        self.assertEqual(hw_rgb.ring_display_style(1, 5), ("solid", "#a855f7"))
        self.assertEqual(hw_rgb.ring_display_style(1, 0)[0], "rainbow")
        self.assertEqual(hw_rgb.ring_display_style(2, 0)[0], "rainbow")



    def test_fourteen_outer_ring_presets_and_pad_modes_supported(self):
        self.assertEqual(len(hw_rgb.HW_RING_PRESETS), 14)
        self.assertEqual(hw_rgb.ring_values_for_preset("solid_red"), (1, 6))
        self.assertEqual(hw_rgb.ring_values_for_preset("pulsing_purple"), (1, 9))
        self.assertEqual(hw_rgb.ring_values_for_preset("solid_white"), (1, 11))
        self.assertEqual(hw_rgb.ring_values_for_preset("freeze_effect"), (2, None))
        # Backwards-compatible alias for solid_rainbow -> freeze_effect
        self.assertEqual(hw_rgb.ring_values_for_preset("solid_rainbow"), (2, None))
        self.assertEqual(hw_rgb.ring_display_style(1, 6), ("solid", "#ef4444"))
        self.assertEqual(hw_rgb.ring_display_style(1, 10), ("solid", "#ef4444"))
        self.assertEqual(hw_rgb.ring_display_style(1, 11), ("solid", "#f8fafc"))

        cfg = hw_rgb.normalize_hw_rgb_config({"pad_1_mode": 2, "pad_2_mode": 0, "pad_3_mode": 99})
        self.assertEqual(cfg["pad_1_mode"], 2)
        self.assertEqual(cfg["pad_2_mode"], 0)
        self.assertEqual(cfg["pad_3_mode"], 2)
        self.assertEqual(cfg["pad_4_mode"], 1)



    def test_submix_color_helpers_and_register_isolation(self):
        # Defaults: LIVE=Orange, HP=Blue, CHAT=Green
        self.assertEqual(hw_rgb.submix_color_hex(0), "#f97316")
        self.assertEqual(hw_rgb.submix_color_hex(1), "#3b82f6")
        self.assertEqual(hw_rgb.submix_color_hex(2), "#22c55e")

        # Custom colors normalize and resolve cleanly
        cfg = hw_rgb.normalize_hw_rgb_config({
            "submix_live_color": 0,   # Orange
            "submix_hp_color": 5,     # Pink
            "submix_chat_color": 7,   # White
        })
        self.assertEqual(hw_rgb.submix_color_hex(0, cfg), "#f97316")
        self.assertEqual(hw_rgb.submix_color_hex(1, cfg), "#ec4899")
        self.assertEqual(hw_rgb.submix_color_hex(2, cfg), "#f8fafc")

        # Submix dashboard color keys must never be in hardware register write maps
        for skey in hw_rgb.SUBMIX_COLOR_KEYS:
            self.assertNotIn(skey, hw_rgb.HW_RGB_REGISTERS)
            self.assertNotIn(skey, hw_rgb.APPLY_ORDER)



    def test_noise_reduction_and_direct_monitor_packet_parsing_and_writes(self):
        # Real captured packets from Maono G3 Noise Reduction key (0x205F down + 0x205E state)
        nr_down = bytes.fromhex("C4 0B 00 00 03 5F 20 02 00 AD FE")
        nr_low = bytes.fromhex("C4 0F 00 00 03 5F 20 01 00 5E 20 01 00 2B FE")
        nr_high = bytes.fromhex("C4 0F 00 00 03 5F 20 01 00 5E 20 02 00 2A FE")
        nr_off = bytes.fromhex("C4 0F 00 00 03 5F 20 01 00 5E 20 00 00 2C FE")

        self.assertIsNone(hw_rgb.parse_noise_reduction_pkt(nr_down))
        self.assertEqual(hw_rgb.parse_noise_reduction_pkt(nr_low), 1)
        self.assertEqual(hw_rgb.parse_noise_reduction_pkt(nr_high), 2)
        self.assertEqual(hw_rgb.parse_noise_reduction_pkt(nr_off), 0)
        self.assertIsNone(hw_rgb.parse_direct_monitor_pkt(nr_high))

        # Real captured packets from Maono G3 Direct Monitoring key (0x2059 down + 0x2058 state)
        dm_down = bytes.fromhex("C4 0B 00 00 03 59 20 02 00 B3 FE")
        dm_on = bytes.fromhex("C4 0F 00 00 03 59 20 01 00 58 20 01 00 37 FE")
        dm_off = bytes.fromhex("C4 0F 00 00 03 59 20 01 00 58 20 00 00 38 FE")

        self.assertIsNone(hw_rgb.parse_direct_monitor_pkt(dm_down))
        self.assertIs(hw_rgb.parse_direct_monitor_pkt(dm_on), True)
        self.assertIs(hw_rgb.parse_direct_monitor_pkt(dm_off), False)
        self.assertIsNone(hw_rgb.parse_noise_reduction_pkt(dm_on))

        # Verify DSP write helpers send 0x205E / 0x2058 writes and are excluded from RGB Apply All
        written = []
        with patch.object(hw_rgb.os, "open", return_value=55), \
             patch.object(hw_rgb.os, "write", side_effect=lambda _fd, data: written.append(data)), \
             patch.object(hw_rgb.os, "close"):
            self.assertTrue(hw_rgb.write_hw_noise_reduction(2, dev_path="/dev/hidraw0"))
            self.assertTrue(hw_rgb.write_hw_direct_monitor(True, dev_path="/dev/hidraw0"))
        self.assertEqual(written[0][6:10], bytes([0x5E, 0x20, 0x02, 0x00]))
        self.assertEqual(written[1][6:10], bytes([0x58, 0x20, 0x01, 0x00]))
        self.assertNotIn(hw_rgb.NOISE_REDUCTION_REG, hw_rgb.HW_RGB_REGISTERS.values())
        self.assertNotIn(hw_rgb.DIRECT_MONITOR_REG, hw_rgb.HW_RGB_REGISTERS.values())


if __name__ == "__main__":
    unittest.main()
