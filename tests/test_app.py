import contextlib
import io
import os
import unittest
from unittest.mock import Mock, patch

import serial

from aoke_gateway.app import ReadOnlyContext, main, parse_args
from tests.support import TEST_MAPS, gateway_args


class InputRegisterContextTests(unittest.TestCase):
    def test_only_input_register_reads_are_enabled(self):
        cache = Mock()
        cache.snapshot.return_value = list(range(108))
        context = ReadOnlyContext(cache)
        self.assertEqual(context.getValues(4, 0, 108), list(range(108)))
        for function in (1, 2, 3, 6, 16, 23):
            with self.subTest(function=function):
                self.assertEqual(context.getValues(function, 0, 2), 1)
        for function in (6, 16, 23):
            with self.subTest(write_function=function):
                self.assertEqual(context.setValues(function, 0, [0x1234]), 1)
        cache.snapshot.assert_called_once_with()


class ArgumentTests(unittest.TestCase):
    def assert_invalid(self, argv):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            parse_args(argv)
        self.assertEqual(raised.exception.code, 2)

    def test_picture_defaults_and_explicit_source_maps(self):
        settings, level = parse_args(gateway_args())
        self.assertEqual((settings.modbus_baudrate, settings.modbus_parity, settings.modbus_stopbits),
                         (9600, "N", 1))
        self.assertEqual(settings.modbus_unit, 1)
        self.assertEqual(settings.modbus_port, "COM5")
        self.assertEqual([source.port for source in settings.sources], ["COM3", "COM4"])
        self.assertEqual(tuple(source.tank_map for source in settings.sources), TEST_MAPS)
        self.assertEqual(level, "INFO")

    def test_linux_ports_and_explicit_serial_options(self):
        settings, _ = parse_args(gateway_args(("/dev/ttyUSB0", "/dev/ttyUSB1"), "/dev/ttyUSB2") +
                                 ["--modbus-parity", "E", "--modbus-stopbits", "2", "--modbus-unit", "247"])
        self.assertEqual((settings.modbus_parity, settings.modbus_stopbits, settings.modbus_unit), ("E", 2, 247))

    def test_allows_16_plus_2_distribution_and_local_number_16(self):
        maps = ({i: i for i in range(1, 17)}, {7: 17, 16: 18})
        settings, _ = parse_args(gateway_args(tank_maps=maps))
        self.assertEqual(settings.sources[1].tank_map, {7: 17, 16: 18})

    def test_rejects_same_port_or_invalid_values(self):
        for options in (["--modbus-unit", "0"], ["--modbus-unit", "248"],
                        ["--poll-interval", "0"], ["--aoke-timeout", "nan"],
                        ["--stale-after", "inf"], ["--modbus-port", "COM3"],
                        ["--modbus-port", "COM4"]):
            with self.subTest(options=options):
                self.assert_invalid(gateway_args() + options)
        self.assert_invalid(gateway_args(("COM3", "COM3")))
        self.assert_invalid(gateway_args(("COM3", " ")))
        if os.name == "nt":
            self.assert_invalid(gateway_args(("com3", "COM3")))
            self.assert_invalid(gateway_args(("COM3", "COM4"), "\\\\.\\COM3"))

    def test_requires_two_sources_and_two_maps(self):
        self.assert_invalid(gateway_args() + ["--aoke-port", "COM6"])
        self.assert_invalid(gateway_args()[:4] + ["--modbus-port", "COM5"])
        args = gateway_args()
        self.assert_invalid(args[:6] + args[8:])

    def test_rejects_bad_duplicate_incomplete_or_out_of_range_maps(self):
        for value in ("", "1", "1:1:2", "a:1", "0:1", "17:1", "1:0", "1:19",
                      "1:1,1:2", "1:1", "1:1,2:1,3:3,4:4,5:5,6:6,7:7,8:8,9:9"):
            with self.subTest(mapping=value):
                args = gateway_args()
                args[3] = value
                self.assert_invalid(args)
        maps = (TEST_MAPS[0], {**TEST_MAPS[1], 1: 1})
        self.assert_invalid(gateway_args(tank_maps=maps))

    def test_output_open_failure_returns_nonzero_without_querying_aoke(self):
        with patch("serial.serial_for_url", side_effect=serial.SerialException("test port unavailable")), \
                patch("aoke_gateway.app.AokeClient") as client, self.assertLogs(level="WARNING"):
            code = main(gateway_args())
        self.assertEqual(code, 1)
        client.assert_not_called()
