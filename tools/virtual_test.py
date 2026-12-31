"""两路澳科模拟器、Modbus RTU主站及18罐联测；需安装项目依赖。"""

from __future__ import annotations

import argparse
import contextlib
import logging
import math
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime

import serial
from pymodbus.client import ModbusSerialClient
from pymodbus.exceptions import ModbusException

from aoke_gateway.protocol import REALTIME_REQUEST, parse_inventory, with_crc

ROOT = Path(__file__).resolve().parents[1]
FIELD_NAMES = ("油高", "水高", "温度")


def sample_response(now: datetime | None = None, source: int = 1) -> bytes:
    """每路9罐人工合成数据，两路数值不同，便于发现本机同号罐覆盖。"""
    if source not in (1, 2):
        raise ValueError("模拟控制台编号必须为1或2")
    now = now or datetime.now()
    payload = bytearray.fromhex("01 04 09")
    payload.extend(struct.pack(">H5B", now.year, now.month, now.day, now.hour, now.minute, now.second))
    for local_id in range(1, 10):
        payload.extend((local_id, 0, 0))
        values = (0, 0, 0, source * 1000 + local_id * 10 + 0.5,
                  local_id + 0.25, 20 + source + local_id / 10, 0)
        payload.extend(struct.pack(">7f", *values))
    return with_crc(bytes(payload))


class AokeSimulator:
    def __init__(self, port: str, source: int = 1) -> None:
        sample_response(source=source)
        self.source = source
        self.connection = serial.serial_for_url(
            port, baudrate=9600, bytesize=8, parity="N", stopbits=1,
            timeout=0.1, write_timeout=1,
        )
        self.stop = threading.Event()
        self.errors: list[Exception] = []
        self.queries = 0
        self.thread = threading.Thread(target=self.run, name=f"virtual-aoke-{source}", daemon=True)

    def run(self) -> None:
        pending = bytearray()
        try:
            while not self.stop.is_set():
                pending.extend(self.connection.read(max(1, min(self.connection.in_waiting, 512))))
                while (start := pending.find(REALTIME_REQUEST)) >= 0:
                    del pending[:start + len(REALTIME_REQUEST)]
                    frame = sample_response(source=self.source)
                    if self.connection.write(frame) != len(frame):
                        raise serial.SerialTimeoutException("模拟响应未完整发送")
                    self.queries += 1
                # 仅模拟项目使用的全部罐查询，不对现场写操作应答。
                pending[:] = pending[-(len(REALTIME_REQUEST) - 1):]
        except Exception as exc:
            if not self.stop.is_set():
                self.errors.append(exc)

    def close(self) -> None:
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join(3)
        self.connection.close()
        if self.thread.is_alive():
            raise RuntimeError("模拟器线程未退出，请检查串口驱动")


class SocketWire:
    """免驱动的字节转发线，保留 RTU 帧；它不会创建 Windows COM 设备。"""

    def __init__(self) -> None:
        self.listeners = []
        self.stop = threading.Event()
        self.errors: list[Exception] = []
        try:
            for _ in range(2):
                listener = socket.socket()
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                self.listeners.append(listener)
        except Exception:
            for listener in self.listeners:
                listener.close()
            raise
        self.urls = [f"socket://127.0.0.1:{s.getsockname()[1]}" for s in self.listeners]
        self.thread = threading.Thread(target=self.run, name="virtual-wire", daemon=True)
        self.thread.start()

    def run(self) -> None:
        peers: list[socket.socket | None] = [None, None]
        try:
            while not self.stop.is_set():
                ready, _, _ = select.select(self.listeners + [p for p in peers if p], [], [], 0.1)
                for item in ready:
                    if item in self.listeners:
                        index = self.listeners.index(item)
                        connection, _ = item.accept()
                        connection.settimeout(1)
                        if peers[index] is not None:
                            connection.close()
                        else:
                            peers[index] = connection
                        continue
                    if item not in peers:
                        continue
                    index = peers.index(item)
                    try:
                        data = item.recv(4096)
                    except OSError:
                        # Windows在对端重开时可能返回RST；只释放该端，保留虚拟线。
                        data = b""
                    if not data:
                        item.close()
                        peers[index] = None
                    elif peers[1 - index] is not None:
                        try:
                            peers[1 - index].sendall(data)
                        except OSError:
                            peers[1 - index].close()
                            peers[1 - index] = None
        except Exception as exc:
            if not self.stop.is_set():
                self.errors.append(exc)
        finally:
            for peer in peers:
                if peer is not None:
                    peer.close()
            for listener in self.listeners:
                listener.close()

    def close(self) -> None:
        self.stop.set()
        self.thread.join(3)
        if self.thread.is_alive():
            raise RuntimeError("本机转发线程未退出")


def master_client(port: str) -> ModbusSerialClient:
    return ModbusSerialClient(
        port, baudrate=9600, bytesize=8, parity="N", stopbits=1, timeout=1, retries=0,
    )


def read_words(client: ModbusSerialClient, function: int, address: int, count: int) -> list[int]:
    if function != 4:
        raise ValueError("本项目仅使用3区输入寄存器，读取功能码必须为04")
    response = client.read_input_registers(address, count=count, device_id=1)
    if response.isError():
        raise RuntimeError(f"功能码{function:02d} 地址{address} 读取失败：{response}")
    if len(response.registers) != count:
        raise RuntimeError("返回的寄存器数量不正确")
    return response.registers


def decode_values(words: list[int]) -> tuple[float, ...]:
    return struct.unpack(">3f", struct.pack(">6H", *words))


def read_tanks(client: ModbusSerialClient, function: int) -> list[list[int]]:
    words = read_words(client, function, 0, 108)
    return [words[base:base + 6] for base in range(0, 108, 6)]


def read_and_print(client: ModbusSerialClient, function: int) -> list[list[int]]:
    blocks = read_tanks(client, function)
    print(f"{function:02d} 读取18罐，零基地址0～107；每罐油高、水高、温度各为ABCD浮点。")
    for tank_id, block in enumerate(blocks, 1):
        values = decode_values(block)
        print(f"  罐{tank_id}：" + "，".join(f"{name}={value:.6g}" for name, value in zip(FIELD_NAMES, values)))
    return blocks


def check_snapshot(blocks: list[list[int]]) -> None:
    if len(blocks) != 18 or any(len(block) != 6 for block in blocks):
        raise RuntimeError("没有读齐18个罐，每罐应为6个寄存器")
    for source in (1, 2):
        expected = parse_inventory(sample_response(source=source))
        for tank in expected.tanks:
            tank_id = (source - 1) * 9 + tank.tank_id
            values = decode_values(blocks[tank_id - 1])
            if not all(math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
                       for a, b in zip(values, tank.values[3:6])):
                raise RuntimeError(f"现场罐{tank_id}的三项浮点映射不正确或数据尚未有效")


def smoke(use_socket: bool) -> None:
    """仅清理本次进程和通道，不修改系统虚拟COM配置。"""
    with contextlib.ExitStack() as stack:
        source_wires = []
        if use_socket:
            for _ in range(2):
                wire = SocketWire()
                stack.callback(wire.close)
                source_wires.append(wire)
            aoke_ports = [wire.urls[0] for wire in source_wires]
            simulator_ports = [wire.urls[1] for wire in source_wires]
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            # 固定版本PyModbus串口服务器的本机测试入口，帧仍为RTU，含CRC。
            modbus_port = master_port = f"socket://127.0.0.1:{port}"
            print("免驱动模式：两路232本机字节通道 + RTU over TCP（含CRC，无MBAP），不创建COM口。", flush=True)
        else:
            aoke_ports, simulator_ports = ["COM10", "COM12"], ["COM11", "COM13"]
            modbus_port, master_port = "COM20", "COM21"
            print("虚拟COM模式：需预先创建COM10↔COM11、COM12↔COM13、COM20↔COM21。", flush=True)
        print("演示分配为9+9，全部为人工合成数据，不代表现场实测。", flush=True)
        simulators = []
        source_args = []
        for source, (aoke_port, simulator_port) in enumerate(zip(aoke_ports, simulator_ports), 1):
            print(f"控制台{source}模拟器 {simulator_port} ↔ 网关 {aoke_port}", flush=True)
            simulator = AokeSimulator(simulator_port, source)
            stack.callback(simulator.close)
            simulators.append(simulator)
            simulator.thread.start()
            mapping = ",".join(f"{i}:{(source - 1) * 9 + i}" for i in range(1, 10))
            source_args.extend(("--aoke-port", aoke_port, "--aoke-map", mapping))
        print(f"网关 {modbus_port} ↔ Modbus主站 {master_port}，站号1，9600 8N1", flush=True)
        client = master_client(master_port)
        stack.callback(client.close)
        if not use_socket and not client.connect():
            raise RuntimeError(f"主站端口无法打开：{master_port}")
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "aoke_gateway", *source_args,
                 "--modbus-port", modbus_port, "--poll-interval", "0.3",
                 "--aoke-timeout", "0.5", "--log-level", "WARNING"],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            try:
                deadline = time.monotonic() + 12
                while True:
                    if process.poll() is not None:
                        raise RuntimeError(f"网关提前退出，退出码 {process.returncode}")
                    for simulator in simulators:
                        if simulator.errors:
                            raise RuntimeError(f"模拟器错误：{simulator.errors[0]}")
                    try:
                        if client.connect():
                            check_snapshot(read_tanks(client, 4))
                            break
                    except (RuntimeError, OSError, ModbusException):
                        pass
                    if time.monotonic() >= deadline:
                        raise RuntimeError("12秒内未取得18罐有效数据，请检查三组串口配对和占用")
                    time.sleep(0.1)
                check_snapshot(read_and_print(client, 4))
                holding = client.read_holding_registers(0, count=108, device_id=1)
                if not holding.isError() or getattr(holding, "exception_code", None) != 1:
                    raise RuntimeError("03保持寄存器读取没有返回标准异常01")
                invalid = client.read_input_registers(108, count=1, device_id=1)
                if not invalid.isError() or getattr(invalid, "exception_code", None) != 2:
                    raise RuntimeError("非法地址108没有返回标准异常02")
                if any(simulator.queries < 1 for simulator in simulators):
                    raise RuntimeError("存在没有收到澳科查询的模拟控制台")
                if any(wire.errors for wire in source_wires):
                    raise RuntimeError("本机转发线发生错误")
                print("PASS：两路独立采集、18罐三项浮点映射、04读取3区、03禁用、非法地址108异常02。", flush=True)
            except Exception:
                log.flush()
                log.seek(0)
                print("网关日志：\n" + log.read(), file=sys.stderr)
                raise
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


def web_demo(web_port: int) -> None:
    """操作台使用真实网关和两路协议模拟器，不需要COM驱动。"""
    from aoke_gateway.web import GatewayController, GatewayHTTPServer

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with contextlib.ExitStack() as stack:
        sources = []
        for source in (1, 2):
            wire = SocketWire()
            stack.callback(wire.close)
            simulator = AokeSimulator(wire.urls[1], source)
            stack.callback(simulator.close)
            simulator.thread.start()
            sources.append({"port": wire.urls[0], "tank_map": ",".join(
                f"{i}:{(source - 1) * 9 + i}" for i in range(1, 10))})
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            output = f"socket://127.0.0.1:{reservation.getsockname()[1]}"
        controller = GatewayController()
        stack.callback(controller.close)
        server = stack.enter_context(GatewayHTTPServer(("127.0.0.1", web_port), controller))
        controller.start({"sources": sources, "modbus_port": output, "poll_interval": "1",
                          "aoke_timeout": "0.5", "stale_after": "5"})
        stop_master = threading.Event()

        def poll_master():
            client = master_client(output)
            try:
                while not stop_master.wait(1):
                    if controller.snapshot()["state"] != "running":
                        client.close()
                        continue
                    try:
                        if client.connect():
                            read_tanks(client, 4)
                    except (OSError, RuntimeError, ModbusException):
                        client.close()
            finally:
                client.close()

        master_thread = threading.Thread(target=poll_master, name="virtual-web-master", daemon=True)
        master_thread.start()

        def close_master():
            stop_master.set()
            master_thread.join(4)
            if master_thread.is_alive():
                raise RuntimeError("测试主站未退出")

        # finally先发停止信号；依次关闭主站、网关、模拟器和本机通道。
        stack.callback(close_master)
        print(f"\n免COM操作台：http://127.0.0.1:{web_port}", flush=True)
        print("两路模拟控制台 + 原网关 + 每秒04读取的测试主站；全部为9+9固定合成数据，非现场实测。", flush=True)
        print("可在网页中停止、重新启动；不要修改这次随机分配的socket端口。按Ctrl+C关闭全部测试组件。\n", flush=True)
        try:
            server.serve_forever(poll_interval=0.2)
        finally:
            controller.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="两路澳科模拟器、Modbus RTU主站及18罐联测")
    commands = parser.add_subparsers(dest="command", required=True)
    simulator_parser = commands.add_parser("simulator", help="模拟一台澳科控制台，9600 8N1，9罐合成数据")
    simulator_parser.add_argument("--port", default="COM11")
    simulator_parser.add_argument("--source", type=int, choices=(1, 2), default=1)
    master_parser = commands.add_parser("master", help="04读取3区18罐，站号1，9600 8N1")
    master_parser.add_argument("--port", default="COM21")
    master_parser.add_argument("--function", type=int, choices=(4,), default=4)
    smoke_parser = commands.add_parser("smoke", help="启动两台模拟器、网关和主站，检查后退出")
    smoke_parser.add_argument("--socket", action="store_true", help="免驱动运行，不创建系统COM口")
    web_parser = commands.add_parser("web", help="免COM启动真实网页网关、两台模拟器和04测试主站")
    web_parser.add_argument("--port", type=int, default=8765, help="本机网页端口，默认8765")
    args = parser.parse_args()
    try:
        if args.command == "smoke":
            smoke(args.socket)
        elif args.command == "web":
            if not 1 <= args.port <= 65535:
                raise ValueError("网页端口必须为1～65535")
            web_demo(args.port)
        elif args.command == "simulator":
            simulator = AokeSimulator(args.port, args.source)
            try:
                simulator.thread.start()
                print(f"模拟控制台{args.source}：{args.port}，9600 8N1；9罐固定合成数据，时间为本机当前时间。", flush=True)
                print("此为测试数据，不代表现场测量；按 Ctrl+C 停止。", flush=True)
                while simulator.thread.is_alive():
                    simulator.thread.join(0.2)
                if simulator.errors:
                    raise simulator.errors[0]
            finally:
                simulator.close()
        else:
            client = master_client(args.port)
            try:
                if not client.connect():
                    raise RuntimeError(f"端口无法打开：{args.port}")
                read_and_print(client, args.function)
            finally:
                client.close()
    except KeyboardInterrupt:
        print("已停止")
    except (OSError, RuntimeError, ValueError, ModbusException) as exc:
        print(f"测试失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
