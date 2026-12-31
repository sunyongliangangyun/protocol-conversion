"""网页启动的仍是真实双路采集/RTU栈；本机socket只替代物理线。"""

import contextlib
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import logging
import math
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch

import serial

from aoke_gateway.protocol import parse_inventory
from aoke_gateway.registers import RegisterCache
from aoke_gateway.web import GatewayController, GatewayHTTPServer, config_dict, parse_config
from tests.support import TEST_MAPS, make_inventory
from tools.virtual_test import AokeSimulator, SocketWire, master_client, read_words


def config(source_ports=("COM10", "COM12"), output="COM20"):
    return {"sources": [{"port": port, "tank_map": ",".join(f"{a}:{b}" for a, b in mapping.items())}
                        for port, mapping in zip(source_ports, TEST_MAPS)],
            "modbus_port": output, "aoke_timeout": 0.3, "poll_interval": 0.05, "stale_after": 2}


class WebConfigTests(unittest.TestCase):
    def test_uses_existing_cli_validation_and_round_trips(self):
        settings = parse_config(config())
        self.assertEqual(settings, parse_config(config_dict(settings)))
        for key, value in (("modbus_unit", 0), ("aoke_timeout", "nan"), ("stale_after", "inf"),
                           ("modbus_port", "COM10"), ("modbus_parity", "X"), ("modbus_stopbits", 3)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                parse_config({**config(), key: value})

    def test_bad_json_shapes_and_maps_are_errors_without_system_exit(self):
        for payload in ([], None, {}, {"sources": []}, {"sources": [None, None]},
                        {**config(), "sources": [{"port": "COM1", "tank_map": "1:1"}] * 2},
                        {**config(), "modbus_unit": True}, {**config(), "modbus_port": {}}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_config(payload)


class MonitorCacheTests(unittest.TestCase):
    def test_monitor_and_modbus_share_values_invalid_reasons_and_expiry(self):
        cache = RegisterCache(10, TEST_MAPS)
        self.assertEqual(cache.monitor_snapshot(now=100)["tanks"][0]["reason"], "等待首次采集")
        for source in (0, 1):
            cache.update(source, parse_inventory(make_inventory(tuple(range(1, 10)), value=source + 1)), now=100)
        for now in (100, 110, 110.01):
            snapshot = cache.monitor_snapshot(now=now)
            self.assertEqual(snapshot["registers"], cache.snapshot(now=now))
            json.dumps(snapshot, allow_nan=False)
            for tank in snapshot["tanks"]:
                base = (tank["tank"] - 1) * 6
                raw = struct.unpack(">3f", struct.pack(">6H", *snapshot["registers"][base:base + 6]))
                self.assertEqual(tank["values"], [None if math.isnan(v) else v for v in raw])
                self.assertEqual(tank["valid"], now <= 110)
        cache.mark_failure(0, "测试超时")
        snapshot = cache.monitor_snapshot(now=101)
        self.assertEqual(snapshot["sources"][0]["error"], "测试超时")
        self.assertEqual(snapshot["tanks"][0]["values"], [None] * 3)
        self.assertTrue(snapshot["tanks"][9]["valid"])

    def test_reports_missing_probe_fault_and_nonfinite_without_json_nan(self):
        cache = RegisterCache(10, TEST_MAPS)
        for status, value, reason in ((1, 1, "探棒故障"), (0, float("nan"), "数值非有限")):
            cache.update(0, parse_inventory(make_inventory(status=status, value=value)), now=100)
            data = cache.monitor_snapshot(now=100)
            self.assertEqual(data["tanks"][0]["reason"], reason)
            self.assertEqual(data["tanks"][1]["reason"], "本轮响应缺罐")
            json.dumps(data, allow_nan=False)


class WebGatewayTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.controller = GatewayController()
        self.stack.callback(self.controller.close)
        self.server = GatewayHTTPServer(("127.0.0.1", 0), self.controller)
        self.server_thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        self.server_thread.start()

        def close_server():
            self.server.shutdown()
            self.server.server_close()
            self.server_thread.join(3)

        self.stack.callback(close_server)
        logger = logging.getLogger("aoke_gateway")
        previous_level = logger.level
        logger.setLevel(logging.INFO)
        self.addCleanup(logger.setLevel, previous_level)

    def request(self, path, payload=None, *, token=True, host=None, raw=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            headers = {}
            if host:
                headers["Host"] = host
            if token:
                headers["X-Gateway-Token"] = self.server.token
            if payload is not None or raw is not None:
                headers["Content-Type"] = "application/json"
                body = raw if raw is not None else json.dumps(payload).encode()
                connection.request("POST", path, body, headers)
            else:
                connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            body = response.read()
            return response.status, json.loads(body) if "application/json" in response.getheader("Content-Type", "") else body
        finally:
            connection.close()

    def wait_state(self, predicate, timeout=7):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code, state = self.request("/api/state")
            self.assertEqual(code, 200)
            if predicate(state):
                return state
            time.sleep(0.03)
        self.fail(f"状态未达预期：{state}")

    def bench(self):
        wires, simulators = [], []
        for source in (1, 2):
            wire = SocketWire()
            self.stack.callback(wire.close)
            simulator = AokeSimulator(wire.urls[1], source)
            self.stack.callback(simulator.close)
            simulator.thread.start()
            wires.append(wire)
            simulators.append(simulator)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            output = f"socket://127.0.0.1:{reservation.getsockname()[1]}"
        # 退出时先释放网关，再关闭测试通道。
        self.stack.callback(self.controller.close)
        return config([wire.urls[0] for wire in wires], output), wires, simulators

    def test_http_validation_static_assets_and_local_control(self):
        self.assertIn(b"app.js", self.request("/")[1])
        self.assertEqual(self.request("/app.js")[0], 200)
        self.assertEqual(self.request("/style.css")[0], 200)
        self.assertEqual(self.request("/api/ports")[0], 200)
        self.assertEqual(self.request("/../../pyproject.toml")[0], 404)
        self.assertEqual(self.request("/api/start", config(), token=False)[0], 403)
        self.assertEqual(self.request("/api/state", host="external.invalid")[0], 403)
        self.assertEqual(self.request("/api/start", raw=b"{")[0], 400)
        self.assertEqual(self.request("/api/start", [])[0], 400)
        self.assertEqual(self.request("/api/start", {**config(), "modbus_unit": 0})[0], 400)
        self.assertEqual(self.request("/api/state")[1]["state"], "stopped")
        logging.getLogger("aoke_gateway.web").info("配置校验后后台仍可服务")

    def test_actual_http_start_04_values_03_rejection_stop_and_restart(self):
        payload, wires, simulators = self.bench()
        self.assertEqual(self.request("/api/start", payload)[0], 202)
        data = self.wait_state(lambda s: s["state"] == "running" and all(t["valid"] for t in s["tanks"]))
        self.assertEqual(len(data["tanks"]), 18)
        self.assertEqual(data["tanks"][0]["values"][0], 1010.5)
        self.assertEqual(data["tanks"][9]["values"][0], 2010.5)
        self.assertEqual(self.request("/api/start", payload)[0], 409)
        client = master_client(payload["modbus_port"])
        try:
            self.assertTrue(client.connect())
            self.assertEqual(read_words(client, 4, 0, 108), data["registers"])
            response = client.read_holding_registers(0, count=108, device_id=1)
            self.assertEqual(response.exception_code, 1)
            data = self.wait_state(lambda s: s["output"]["tx_packets"] >= 2)
            self.assertGreater(data["output"]["rx_chunks"], 0)
            self.assertTrue(data["logs"])
            self.assertEqual(self.request("/api/stop", {})[0], 202)
            stopped = self.wait_state(lambda s: s["state"] == "stopped")
            self.assertTrue(all(t["values"] == [None] * 3 for t in stopped["tanks"]))
            self.assertFalse(stopped["output"]["connected"])
            self.assertFalse([t for t in threading.enumerate() if t.name.startswith("aoke-poller-")])
        finally:
            client.close()
        self.assertEqual(self.request("/api/start", payload)[0], 202)
        self.wait_state(lambda s: s["state"] == "running" and all(t["valid"] for t in s["tanks"]))
        self.assertTrue(all(s.queries > 0 for s in simulators))
        self.assertFalse(any(w.errors for w in wires))

    def test_source_failure_isolated_and_recovery_visible(self):
        payload, wires, simulators = self.bench()
        self.request("/api/start", payload)
        self.wait_state(lambda s: len(s["tanks"]) == 18 and all(t["valid"] for t in s["tanks"]))
        simulators[0].close()
        data = self.wait_state(lambda s: s["sources"][0]["status"] == "error")
        self.assertEqual(data["state"], "running")
        self.assertTrue(all(t["values"] == [None] * 3 for t in data["tanks"][:9]))
        self.assertTrue(all(t["valid"] for t in data["tanks"][9:]))
        replacement = AokeSimulator(wires[0].urls[1], 1)
        self.stack.callback(replacement.close)
        replacement.thread.start()
        self.wait_state(lambda s: all(t["valid"] for t in s["tanks"]))

    def test_concurrent_start_only_creates_one_gateway(self):
        payload, _, _ = self.bench()
        with ThreadPoolExecutor(max_workers=2) as executor:
            calls = [executor.submit(self.request, "/api/start", payload) for _ in range(2)]
            self.assertEqual(sorted(call.result()[0] for call in calls), [202, 409])
        self.wait_state(lambda s: s["state"] == "running")
        self.assertEqual(len([t for t in threading.enumerate() if t.name.startswith("aoke-poller-")]), 2)

    def test_output_disconnect_stops_gateway_and_invalidates_display(self):
        payload, _, _ = self.bench()
        self.request("/api/start", payload)
        self.wait_state(lambda s: s["state"] == "running")
        client = master_client(payload["modbus_port"])
        self.assertTrue(client.connect())
        read_words(client, 4, 0, 2)
        client.close()
        data = self.wait_state(lambda s: s["state"] == "error")
        self.assertIn("RS-485 串口已断开", data["error"])
        self.assertTrue(all(not t["valid"] for t in data["tanks"]))

    def test_output_open_failure_is_visible_and_does_not_query_sources(self):
        with patch("serial.serial_for_url", side_effect=serial.SerialException("测试输出不可用")), \
                patch("aoke_gateway.app.AokeClient") as client:
            self.assertEqual(self.request("/api/start", config())[0], 202)
            state = self.wait_state(lambda s: s["state"] == "error")
            self.assertTrue(state["error"])
            client.assert_not_called()
        self.assertEqual(self.request("/api/state")[0], 200)

    def test_unexpected_collector_error_stops_the_actual_gateway(self):
        payload, _, _ = self.bench()
        with patch("aoke_gateway.app.AokeClient.read_inventory", side_effect=ValueError("测试采集线程崩溃")):
            self.request("/api/start", payload)
            state = self.wait_state(lambda s: s["state"] == "error")
            self.assertIn("采集线程异常退出", state["error"])
            self.assertFalse(state["output"]["connected"])

    def test_log_buffer_is_bounded(self):
        logger = logging.getLogger("aoke_gateway.web")
        for index in range(350):
            logger.info("测试日志%d", index)
        logs = self.request("/api/state")[1]["logs"]
        self.assertEqual(len(logs), 300)
        self.assertIn("349", logs[-1]["message"])


if __name__ == "__main__":
    unittest.main()
