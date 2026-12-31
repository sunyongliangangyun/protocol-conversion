"""验证18罐联测工具能区分两路输入并拒绝失效或错位数据。"""

from datetime import datetime
import struct
import unittest
from unittest.mock import Mock

from aoke_gateway.protocol import crc_valid, parse_inventory
from tools.virtual_test import check_snapshot, decode_values, read_words, sample_response


def demo_blocks():
    blocks = []
    for source in (1, 2):
        for tank in parse_inventory(sample_response(source=source)).tanks:
            blocks.append(list(struct.unpack(">6H", struct.pack(">3f", *tank.values[3:6]))))
    return blocks


class VirtualToolTests(unittest.TestCase):
    def test_master_uses_input_registers_and_rejects_function_03(self):
        client = Mock()
        response = client.read_input_registers.return_value
        response.isError.return_value = False
        response.registers = [0x4120, 0]
        self.assertEqual(read_words(client, 4, 0, 2), [0x4120, 0])
        client.read_input_registers.assert_called_once_with(0, count=2, device_id=1)
        with self.assertRaisesRegex(ValueError, "04"):
            read_words(client, 3, 0, 2)
        client.read_holding_registers.assert_not_called()

    def test_two_source_samples_have_nine_local_tanks_and_distinct_values(self):
        now = datetime(2026, 11, 15, 12, 34, 56)
        for source in (1, 2):
            frame = sample_response(now, source)
            self.assertTrue(crc_valid(frame))
            inventory = parse_inventory(frame)
            self.assertEqual(inventory.sampled_at, now)
            self.assertEqual([tank.tank_id for tank in inventory.tanks], list(range(1, 10)))
            self.assertEqual(inventory.tanks[0].values[3], source * 1000 + 10.5)
            self.assertEqual(inventory.tanks[-1].values[3], source * 1000 + 90.5)
            self.assertAlmostEqual(inventory.tanks[-1].values[5], 20.9 + source, places=4)

    def test_big_endian_float_decode_matches_picture(self):
        words = list(struct.unpack(">6H", struct.pack(">3f", 807.6, 260.7, -7.5)))
        self.assertEqual(words[:2], [0x4449, 0xE666])
        values = decode_values(words)
        self.assertAlmostEqual(values[0], 807.6, places=3)
        self.assertEqual(values[2], -7.5)

    def test_snapshot_check_accepts_complete_18_tanks(self):
        check_snapshot(demo_blocks())

    def test_snapshot_check_rejects_incomplete_tanks(self):
        with self.assertRaisesRegex(RuntimeError, "18个罐"):
            check_snapshot(demo_blocks()[:-1])

    def test_snapshot_check_rejects_unknown_or_wrong_channel_values(self):
        blocks = demo_blocks()
        blocks[0] = [0x7FC0, 0] * 3
        with self.assertRaisesRegex(RuntimeError, "现场罐1"):
            check_snapshot(blocks)
        blocks = demo_blocks()
        blocks[0], blocks[9] = blocks[9], blocks[0]
        with self.assertRaisesRegex(RuntimeError, "现场罐1"):
            check_snapshot(blocks)

    def test_sample_rejects_invalid_source(self):
        with self.assertRaises(ValueError):
            sample_response(source=3)
