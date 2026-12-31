import math
import struct
import unittest
from dataclasses import replace

from aoke_gateway.protocol import parse_inventory
from aoke_gateway.registers import RegisterCache
from tests.support import SINGLE, TEST_MAPS, make_inventory


def float_at(registers, address):
    return struct.unpack(">f", struct.pack(">2H", *registers[address:address + 2]))[0]


class RegisterTests(unittest.TestCase):
    def setUp(self):
        self.cache = RegisterCache(stale_after=10, tank_maps=TEST_MAPS)

    def assert_unknown(self, registers, tank_id):
        base = (tank_id - 1) * 6
        for address in range(base, base + 6, 2):
            self.assertTrue(math.isnan(float_at(registers, address)))

    def test_picture_first_tank_addresses(self):
        inventory = parse_inventory(SINGLE)
        self.cache.update(0, inventory, now=100)
        expected = struct.unpack(">6H", struct.pack(">3f", *inventory.tanks[0].values[3:6]))
        registers = self.cache.snapshot(now=100)
        self.assertEqual(registers[:6], list(expected))
        self.assertEqual(registers[:2], [0x4449, 0xE666])
        self.assertAlmostEqual(float_at(registers, 0), 807.6, places=3)
        self.assertAlmostEqual(float_at(registers, 2), 260.7, places=3)
        self.assertAlmostEqual(float_at(registers, 4), 21.9, places=4)

    def test_initial_values_are_54_unknown_floats_in_108_registers(self):
        registers = self.cache.snapshot(now=100)
        self.assertEqual(len(registers), 108)
        for tank_id in range(1, 19):
            self.assert_unknown(registers, tank_id)

    def test_all_18_tanks_field_order_and_last_register_pair(self):
        for source, mapping in enumerate(TEST_MAPS):
            readings = []
            template = parse_inventory(SINGLE)
            for local_id, tank_id in reversed(list(mapping.items())):
                values = (9999.0, 8888.0, 7777.0, tank_id + 0.5, tank_id + 0.25, -tank_id - 0.5, 6666.0)
                readings.append(replace(template.tanks[0], tank_id=local_id, values=values))
            self.cache.update(source, replace(template, tanks=tuple(readings)), now=100)
        registers = self.cache.snapshot(now=100)
        for tank_id in range(1, 19):
            base = (tank_id - 1) * 6
            self.assertEqual([float_at(registers, base + offset) for offset in (0, 2, 4)],
                             [tank_id + 0.5, tank_id + 0.25, -tank_id - 0.5])
        self.assertEqual(float_at(registers, 106), -18.5)

    def test_same_local_id_on_two_sources_never_overwrites_other_source(self):
        self.cache.update(0, parse_inventory(make_inventory(value=123)), now=100)
        self.cache.update(1, parse_inventory(make_inventory(value=456)), now=100)
        registers = self.cache.snapshot(now=100)
        self.assertEqual(float_at(registers, 0), 123)
        self.assertEqual(float_at(registers, 54), 456)
        self.cache.update(0, parse_inventory(make_inventory(value=789)), now=101)
        registers = self.cache.snapshot(now=101)
        self.assertEqual(float_at(registers, 0), 789)
        self.assertEqual(float_at(registers, 54), 456)

    def test_mapping_supports_16_plus_2_and_out_of_order_local_ids(self):
        maps = ({**{i: i + 1 for i in range(1, 16)}, 16: 1}, {7: 17, 16: 18})
        cache = RegisterCache(10, maps)
        cache.update(0, parse_inventory(make_inventory((16, 2), value=11)), now=100)
        cache.update(1, parse_inventory(make_inventory((16, 7), value=22)), now=100)
        registers = cache.snapshot(now=100)
        self.assertEqual(float_at(registers, 0), 11)
        self.assertEqual(float_at(registers, 12), 11)
        self.assertEqual(float_at(registers, 96), 22)
        self.assertEqual(float_at(registers, 102), 22)
        self.assert_unknown(registers, 2)

    def test_failure_invalidates_only_its_source_and_recovery_works(self):
        self.cache.update(0, parse_inventory(SINGLE), now=100)
        self.cache.update(1, parse_inventory(make_inventory(value=22)), now=100)
        self.cache.mark_failure(0)
        registers = self.cache.snapshot(now=101)
        self.assert_unknown(registers, 1)
        self.assertEqual(float_at(registers, 54), 22)
        self.cache.update(0, parse_inventory(SINGLE), now=102)
        self.assertAlmostEqual(float_at(self.cache.snapshot(now=102), 0), 807.6, places=3)

    def test_age_expires_independently_without_another_poll(self):
        self.cache.update(0, parse_inventory(SINGLE), now=100)
        self.cache.update(1, parse_inventory(make_inventory(value=22)), now=105)
        self.assertAlmostEqual(float_at(self.cache.snapshot(now=110), 0), 807.6, places=3)
        registers = self.cache.snapshot(now=110.1)
        self.assert_unknown(registers, 1)
        self.assertEqual(float_at(registers, 54), 22)

    def test_disappearing_tank_is_unknown_without_affecting_other_source(self):
        self.cache.update(0, parse_inventory(make_inventory((1, 2))), now=100)
        self.cache.update(1, parse_inventory(make_inventory(value=22)), now=100)
        self.cache.update(0, parse_inventory(SINGLE), now=105)
        registers = self.cache.snapshot(now=106)
        self.assert_unknown(registers, 2)
        self.assertEqual(float_at(registers, 54), 22)
        self.assertAlmostEqual(float_at(registers, 0), 807.6, places=3)

    def test_fault_or_nonfinite_data_is_unknown_but_alarm_is_valid(self):
        for status, value, valid in ((1, 0, False), (0x11, 0, False), (0x0E, 1, True),
                                     (0, float("nan"), False), (0, float("inf"), False)):
            with self.subTest(status=status, value=value):
                self.cache.update(0, parse_inventory(make_inventory(status=status, value=value)), now=100)
                registers = self.cache.snapshot(now=100)
                if valid:
                    self.assertEqual(float_at(registers, 0), 1)
                else:
                    self.assert_unknown(registers, 1)

    def test_failure_before_first_success_does_not_invalidate_healthy_source(self):
        self.cache.update(1, parse_inventory(make_inventory(value=22)), now=100)
        self.cache.mark_failure(0)
        registers = self.cache.snapshot(now=100)
        self.assert_unknown(registers, 1)
        self.assertEqual(float_at(registers, 54), 22)

    def test_unmapped_local_tanks_are_not_misidentified_by_record_position(self):
        self.cache.update(0, parse_inventory(make_inventory((16, 1), value=33)), now=100)
        registers = self.cache.snapshot(now=100)
        self.assertEqual(float_at(registers, 0), 33)
        self.assert_unknown(registers, 16)

    def test_rejects_overlapping_or_incomplete_site_maps(self):
        for maps in ((TEST_MAPS[0], {**TEST_MAPS[1], 1: 1}),
                     (TEST_MAPS[0], {1: 10}), (TEST_MAPS[0],),
                     ({0: 1}, TEST_MAPS[1]), (TEST_MAPS[0], {1: 19})):
            with self.subTest(maps=maps), self.assertRaises(ValueError):
                RegisterCache(10, maps)
