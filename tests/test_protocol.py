import struct
import unittest
from datetime import datetime

from aoke_gateway.protocol import (
    InventoryFramer, ProtocolError, REALTIME_REQUEST, crc_valid, parse_inventory, with_crc,
)
from tests.support import ALL, SINGLE, make_inventory


class ProtocolTests(unittest.TestCase):
    def test_request_matches_manufacturer_example(self):
        self.assertEqual(REALTIME_REQUEST, bytes.fromhex("01 04 00 01 00 00 A1 CA"))

    def test_single_manufacturer_response(self):
        inventory = parse_inventory(SINGLE)
        self.assertEqual(inventory.sampled_at, datetime(2005, 9, 22, 15, 38, 35))
        tank, = inventory.tanks
        self.assertEqual((tank.tank_id, tank.product, tank.status), (1, 90, 14))
        for actual, expected in zip(tank.values, (6374, 6389, 22137, 807.6, 260.7, 21.9, 1489)):
            self.assertAlmostEqual(actual, expected, places=3)

    def test_all_manufacturer_response(self):
        tanks = parse_inventory(ALL).tanks
        self.assertEqual([tank.tank_id for tank in tanks], [1, 2, 3, 4])
        self.assertEqual(tanks[1].values[0], 25734)
        self.assertEqual(tanks[2].status, 1)

    def test_every_fragment_boundary(self):
        for cut in range(1, len(ALL)):
            with self.subTest(cut=cut):
                framer = InventoryFramer()
                self.assertIsNone(framer.feed(ALL[:cut]))
                self.assertEqual(framer.feed(ALL[cut:]), ALL)

    def test_noise_corruption_and_false_large_header_do_not_hide_good_frame(self):
        damaged = bytearray(SINGLE)
        damaged[14] ^= 1
        framer = InventoryFramer()
        data = b"noise\x01\x04\x10" + damaged + ALL
        self.assertEqual(framer.feed(data), ALL)

    def test_largest_response_and_out_of_order_ids(self):
        frame = make_inventory(tuple(range(16, 0, -1)))
        self.assertEqual(len(frame), 508)
        framer = InventoryFramer()
        self.assertIsNone(framer.feed(frame[:256]))
        self.assertEqual(framer.feed(frame[256:]), frame)
        self.assertEqual(parse_inventory(frame).tanks[0].tank_id, 16)

    def test_rejects_crc_length_address_and_function_errors(self):
        variants = [SINGLE[:-1], with_crc(SINGLE[1:-2]), with_crc(b"\x02\x04" + SINGLE[2:-2]),
                    with_crc(b"\x01\x03" + SINGLE[2:-2]), SINGLE[:-2] + b"\x00\x00"]
        for frame in variants:
            with self.subTest(frame=frame.hex()), self.assertRaises(ProtocolError):
                parse_inventory(frame)

    def test_rejects_zero_count_duplicate_and_invalid_tank(self):
        for ids in ((), (1, 1), (0,), (17,)):
            with self.subTest(ids=ids), self.assertRaises(ProtocolError):
                parse_inventory(make_inventory(ids))

    def test_rejects_invalid_calendar_date(self):
        frame = bytearray(SINGLE[:-2])
        frame[5] = 13
        with self.assertRaises(ProtocolError):
            parse_inventory(with_crc(bytes(frame)))

    def test_nonfinite_values_are_preserved_for_quality_handling(self):
        inventory = parse_inventory(make_inventory(value=float("nan")))
        self.assertEqual(struct.pack(">f", inventory.tanks[0].values[0]), b"\x7f\xc0\x00\x00")

    def test_noise_buffer_is_bounded(self):
        framer = InventoryFramer()
        self.assertIsNone(framer.feed(b"x" * 10000))
        self.assertLessEqual(len(framer.buffer), 1016)
        self.assertFalse(crc_valid(b""))
