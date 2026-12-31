"""以本机socket替代三条串口线，实际运行双路pySerial采集和PyModbus RTU栈。"""

import asyncio
import contextlib
import logging
import math
import struct
import threading
import time
import unittest
from functools import partial
from unittest.mock import patch

import serial

from aoke_gateway.app import Settings, SourceSettings, run_gateway
from aoke_gateway.protocol import REALTIME_REQUEST, crc_valid, with_crc
from tests.support import TEST_MAPS, make_inventory


class GatewayIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # socket://关闭固定等待0.3秒，不把测试通道的延迟当成事件循环故障。
        asyncio.get_running_loop().slow_callback_duration = 1.0
        self.writers = []
        self.handlers = set()
        self.source_errors = []
        self.queries = [0, 0]
        self.connections = [0, 0]
        self.drop_responses = [False, False]
        self.frames = [make_inventory(tuple(range(9, 0, -1)), value=value) for value in (10, 20)]
        self.master_ready = asyncio.get_running_loop().create_future()
        self.source_servers = [await asyncio.start_server(partial(self.source_device, source), "127.0.0.1", 0)
                               for source in range(2)]
        self.master_server = await asyncio.start_server(self.master_connected, "127.0.0.1", 0)
        serial_open = serial.serial_for_url

        def open_virtual_port(port, *args, **kwargs):
            # 保留真实串口transport和RTU收发栈，只替换物理端口。
            if port == "test-modbus":
                port = self.url(self.master_server)
            return serial_open(port, *args, **kwargs)

        port_patch = patch("serial.serial_for_url", side_effect=open_virtual_port)
        port_patch.start()
        self.addCleanup(port_patch.stop)
        settings = Settings(
            sources=tuple(SourceSettings(self.url(server), mapping)
                          for server, mapping in zip(self.source_servers, TEST_MAPS)),
            modbus_port="test-modbus", aoke_timeout=0.5, poll_interval=0.05, stale_after=1, modbus_unit=7,
        )
        self.gateway = asyncio.create_task(run_gateway(settings))
        self.addAsyncCleanup(self.close_gateway)
        self.reader, self.writer = await asyncio.wait_for(self.master_ready, 3)

    @staticmethod
    def url(server):
        return f"socket://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    def master_connected(self, reader, writer):
        self.writers.append(writer)
        if not self.master_ready.done():
            self.master_ready.set_result((reader, writer))

    async def source_device(self, source, reader, writer):
        self.handlers.add(asyncio.current_task())
        self.writers.append(writer)
        self.connections[source] += 1
        try:
            while True:
                request = await reader.readexactly(8)
                if request != REALTIME_REQUEST:
                    self.source_errors.append(request.hex(" "))
                    return
                self.queries[source] += 1
                if not self.drop_responses[source]:
                    frame = self.frames[source]
                    writer.write(frame[:7])
                    await writer.drain()
                    await asyncio.sleep(0.005)
                    writer.write(frame[7:])
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
            self.handlers.discard(asyncio.current_task())

    async def close_gateway(self):
        self.gateway.cancel()
        await asyncio.wait_for(asyncio.gather(self.gateway, return_exceptions=True), 5)
        servers = [*self.source_servers, self.master_server]
        for server in servers:
            server.close()
        for writer in self.writers:
            writer.close()
        for writer in self.writers:
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
        for server in servers:
            await server.wait_closed()
        if self.handlers:
            await asyncio.wait_for(asyncio.gather(*self.handlers, return_exceptions=True), 3)
        self.assertFalse([t for t in threading.enumerate() if t.name.startswith("aoke-poller-")])
        self.assertEqual(self.source_errors, [])

    async def exchange(self, function, address, count, unit=7):
        self.writer.write(with_crc(struct.pack(">BBHH", unit, function, address, count)))
        await self.writer.drain()
        prefix = await asyncio.wait_for(self.reader.readexactly(3), 2)
        tail_size = 2 if prefix[1] & 0x80 else prefix[2] + 2
        response = prefix + await asyncio.wait_for(self.reader.readexactly(tail_size), 2)
        self.assertTrue(crc_valid(response))
        self.assertEqual(response[0], unit)
        return response

    async def read_registers(self, function, address, count):
        response = await self.exchange(function, address, count)
        self.assertEqual(response[1], function, response.hex(" "))
        self.assertEqual(response[2], count * 2)
        return list(struct.unpack(f">{count}H", response[3:-2]))

    async def wait_for_tank(self, tank_id, expected):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            registers = await self.read_registers(4, (tank_id - 1) * 6, 6)
            values = struct.unpack(">3f", struct.pack(">6H", *registers))
            if all(math.isnan(value) if expected is None else value == expected for value in values):
                return registers
            await asyncio.sleep(0.02)
        self.fail(f"现场罐{tank_id}数据未变为{expected}")

    async def wait_for_ready(self):
        await self.wait_for_tank(1, 10)
        await self.wait_for_tank(10, 20)

    async def test_holding_register_area_is_disabled(self):
        await self.wait_for_ready()
        before = await self.read_registers(4, 0, 108)
        for address, count in ((0, 6), (0, 108), (102, 6)):
            with self.subTest(address=address, count=count):
                response = await self.exchange(3, address, count)
                self.assertEqual(response[1:3], b"\x83\x01")
        self.assertEqual(await self.read_registers(4, 0, 108), before)

    async def test_real_serial_pipeline_18_tanks_04_and_disconnect_recovery(self):
        await self.wait_for_ready()
        words = await self.read_registers(4, 0, 108)
        values = struct.unpack(">54f", struct.pack(">108H", *words))
        self.assertEqual(values, (10.0,) * 27 + (20.0,) * 27)
        other_queries = self.queries[1]
        self.drop_responses[0] = True
        with self.assertLogs("aoke_gateway.app", logging.WARNING):
            await self.wait_for_tank(1, None)
        self.assertEqual(await self.wait_for_tank(10, 20), [0x41A0, 0] * 3)
        self.assertGreater(self.queries[1], other_queries)
        self.drop_responses[0] = False
        await self.wait_for_tank(1, 10)
        self.assertGreaterEqual(self.connections[0], 2)
        self.assertEqual(await self.wait_for_tank(10, 20), [0x41A0, 0] * 3)

    async def test_second_source_failure_does_not_invalidate_first(self):
        await self.wait_for_ready()
        self.drop_responses[1] = True
        with self.assertLogs("aoke_gateway.app", logging.WARNING):
            await self.wait_for_tank(18, None)
        self.assertEqual(await self.wait_for_tank(1, 10), [0x4120, 0] * 3)
        self.drop_responses[1] = False
        await self.wait_for_tank(18, 20)
        self.assertGreaterEqual(self.connections[1], 2)

    async def test_standard_exceptions_and_write_protection(self):
        await self.wait_for_ready()
        for function, address, count, exception in (
            (4, 0, 0, 3), (4, 0, 126, 3), (4, 107, 2, 2),
            (4, 108, 1, 2), (6, 0, 0x1234, 1), (1, 0, 1, 1),
        ):
            with self.subTest(function=function, address=address, count=count):
                response = await self.exchange(function, address, count)
                self.assertEqual(response[1:3], bytes((function | 0x80, exception)))
        self.assertEqual(await self.read_registers(4, 0, 2), [0x4120, 0])
        self.assertEqual(await self.read_registers(4, 107, 1), [0])
        self.assertEqual(len(await self.read_registers(4, 0, 108)), 108)

    async def test_bad_crc_other_station_and_broadcast_do_not_reply(self):
        await self.wait_for_ready()
        valid = with_crc(struct.pack(">BBHH", 7, 4, 0, 1))
        requests = [valid[:-1] + bytes((valid[-1] ^ 1,)),
                    with_crc(struct.pack(">BBHH", 8, 4, 0, 1)),
                    with_crc(struct.pack(">BBHH", 0, 4, 0, 1))]
        for request in requests:
            self.writer.write(request)
            await self.writer.drain()
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.reader.read(1), 0.07)
        self.assertEqual(await self.read_registers(4, 0, 2), [0x4120, 0])

    async def test_fragmented_modbus_request(self):
        await self.wait_for_ready()
        request = with_crc(struct.pack(">BBHH", 7, 4, 0, 2))
        self.writer.write(request[:3])
        await self.writer.drain()
        await asyncio.sleep(0.01)
        self.writer.write(request[3:])
        await self.writer.drain()
        response = await asyncio.wait_for(self.reader.readexactly(9), 2)
        self.assertEqual(response[:7], b"\x07\x04\x04\x41\x20\x00\x00")
        self.assertTrue(crc_valid(response))

    async def test_output_disconnect_is_reported_instead_of_hanging(self):
        await self.wait_for_ready()
        self.writer.close()
        await self.writer.wait_closed()
        with self.assertRaisesRegex(RuntimeError, "RS-485 串口已断开"):
            await asyncio.wait_for(asyncio.shield(self.gateway), 3)
