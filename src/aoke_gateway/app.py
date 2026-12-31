"""两路澳科RS-232独立采集，一路RS-485汇总18罐Modbus RTU应答。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import threading
import time
from dataclasses import dataclass

import serial
from pymodbus.constants import ExcCodes
from pymodbus.datastore import ModbusServerContext
from pymodbus.datastore.context import ModbusBaseDeviceContext
from pymodbus.server import ModbusSerialServer

from .protocol import MAX_TANKS, AokeClient, ProtocolError
from .registers import REGISTER_COUNT, TANK_COUNT, RegisterCache, validate_tank_maps

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceSettings:
    port: str
    tank_map: dict[int, int]


@dataclass(frozen=True)
class Settings:
    sources: tuple[SourceSettings, ...]
    modbus_port: str
    aoke_timeout: float = 2.0
    poll_interval: float = 2.0
    stale_after: float = 10.0
    modbus_unit: int = 1
    modbus_baudrate: int = 9600
    modbus_parity: str = "N"
    modbus_stopbits: int = 1


class GatewayRuntime:
    """一个运行实例的真实缓存、停止信号和输出收发计数。"""

    def __init__(self, settings: Settings) -> None:
        self.cache = RegisterCache(settings.stale_after, tuple(source.tank_map for source in settings.sources))
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.collectors: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._connected = False
        self._rx = self._tx = 0
        self._last_rx: float | None = None
        self._last_tx: float | None = None
        self._error: str | None = None

    def connection(self, connected: bool) -> None:
        with self._lock:
            self._connected = connected

    def packet(self, sending: bool, data: bytes) -> bytes:
        with self._lock:
            if sending:
                self._tx += 1
                self._last_tx = time.time()
            else:
                self._rx += 1
                self._last_rx = time.time()
        return trace_modbus(sending, data)

    def fail(self, message: str) -> None:
        with self._lock:
            self._error = message
        self.stop.set()

    def output_snapshot(self) -> dict:
        with self._lock:
            return {"connected": self._connected, "rx_chunks": self._rx, "tx_packets": self._tx,
                    "last_rx": self._last_rx, "last_tx": self._last_tx, "error": self._error}


class ReadOnlyContext(ModbusBaseDeviceContext):
    def __init__(self, cache: RegisterCache) -> None:
        self.cache = cache

    def getValues(self, func_code, address, count=1):
        if func_code != 4:
            return ExcCodes.ILLEGAL_FUNCTION
        if not 1 <= count <= 125:
            return ExcCodes.ILLEGAL_VALUE
        end = address + count
        if not 0 <= address < end <= REGISTER_COUNT:
            return ExcCodes.ILLEGAL_ADDRESS
        # 基类直接交付 PDU 零基地址，避开 ModbusDeviceContext 的隐式加一。
        return self.cache.snapshot()[address:end]

    def setValues(self, func_code, address, values):
        return ExcCodes.ILLEGAL_FUNCTION


def collect_forever(settings: Settings, source: int, cache: RegisterCache, stop: threading.Event) -> None:
    source_settings = settings.sources[source]
    client = AokeClient(source_settings.port, settings.aoke_timeout)
    try:
        while not stop.is_set():
            try:
                inventory = client.read_inventory(stop)
                if stop.is_set():
                    break
                cache.update(source, inventory)
                LOGGER.info("控制台%d[%s]采集成功：%d个罐，控制台时间 %s",
                            source + 1, source_settings.port, len(inventory.tanks), inventory.sampled_at)
            except (ProtocolError, TimeoutError, serial.SerialException, OSError) as exc:
                if stop.is_set():
                    break
                cache.mark_failure(source, str(exc))
                LOGGER.warning("控制台%d[%s]采集失败，对应现场罐输出NaN：%s",
                               source + 1, source_settings.port, exc)
                client.close()
            if stop.wait(settings.poll_interval):
                break
    finally:
        client.close()


def trace_modbus(sending: bool, data: bytes) -> bytes:
    LOGGER.debug("Modbus %s %s", "TX" if sending else "RX", data.hex(" "))
    return data


async def run_gateway(settings: Settings, runtime: GatewayRuntime | None = None) -> None:
    runtime = runtime or GatewayRuntime(settings)
    cache = runtime.cache
    output_lost = asyncio.Event()

    def trace_connection(connected: bool) -> None:
        runtime.connection(connected)
        if not connected:
            output_lost.set()

    server = ModbusSerialServer(
        ModbusServerContext(devices={settings.modbus_unit: ReadOnlyContext(cache)}, single=False),
        port=settings.modbus_port,
        baudrate=settings.modbus_baudrate,
        bytesize=8,
        parity=settings.modbus_parity,
        stopbits=settings.modbus_stopbits,
        ignore_missing_devices=True,
        broadcast_enable=True,
        trace_packet=runtime.packet,
        trace_connect=trace_connection,
    )
    stop = runtime.stop

    def collect(source: int) -> None:
        try:
            collect_forever(settings, source, cache, stop)
        except Exception as exc:
            cache.mark_failure(source, str(exc))
            LOGGER.exception("控制台%d采集线程异常退出", source + 1)
            runtime.fail(f"控制台{source + 1}采集线程异常退出：{exc}")

    collectors = [threading.Thread(
        target=collect, args=(index,),
        name=f"aoke-poller-{index + 1}", daemon=True,
    ) for index in range(len(settings.sources))]
    runtime.collectors = collectors
    try:
        # 先确认输出端能打开，避免输出配置错误时仍不断请求现场设备。
        await server.serve_forever(background=True)
        runtime.connection(True)
        LOGGER.info(
            "Modbus RTU 已启动：%s，%d 8%s%d，站号 %d，3区输入寄存器仅04读取",
            settings.modbus_port, settings.modbus_baudrate,
            settings.modbus_parity, settings.modbus_stopbits, settings.modbus_unit,
        )
        for index, collector in enumerate(collectors):
            source = settings.sources[index]
            LOGGER.info("控制台%d[%s]本机罐号→现场罐号：%s", index + 1, source.port, source.tank_map)
            collector.start()
        runtime.ready.set()
        while not stop.is_set():
            try:
                await asyncio.wait_for(output_lost.wait(), 0.2)
            except asyncio.TimeoutError:
                continue
            if not stop.is_set():
                raise RuntimeError("RS-485 串口已断开，请恢复连接后重新启动网关")
        if error := runtime.output_snapshot()["error"]:
            raise RuntimeError(error)
    finally:
        stop.set()
        runtime.connection(False)
        try:
            await server.shutdown()
        finally:
            await asyncio.gather(*(asyncio.to_thread(collector.join, settings.aoke_timeout * 2 + 1)
                                   for collector in collectors if collector.ident is not None))
            for collector in collectors:
                if collector.is_alive():
                    LOGGER.error("采集线程%s未在预期时间内退出，请检查串口驱动", collector.name)
            if any(collector.is_alive() for collector in collectors):
                raise RuntimeError("采集线程未退出，请检查串口驱动并关闭程序后重试")


def positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("必须为大于 0 的有限数值")
    return number


def integer_range(lower: int, upper: int):
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("必须为十进制整数") from exc
        if not lower <= number <= upper:
            raise argparse.ArgumentTypeError(f"必须在 {lower}～{upper} 之间")
        return number
    return parse


def parse_tank_map(value: str) -> dict[int, int]:
    mapping = {}
    try:
        for pair in value.split(","):
            local_id, tank_id = (int(part.strip()) for part in pair.split(":"))
            if not 1 <= local_id <= MAX_TANKS or not 1 <= tank_id <= TANK_COUNT or local_id in mapping:
                raise ValueError
            mapping[local_id] = tank_id
    except ValueError as exc:
        raise argparse.ArgumentTypeError("映射格式为本机罐号:现场罐号，逗号分隔；本机1～16、现场1～18，本机号不能重复") from exc
    return mapping


def parse_args(argv: list[str] | None = None, *, parser: argparse.ArgumentParser | None = None) -> tuple[Settings, str]:
    parser = parser or argparse.ArgumentParser(description="两路澳科RS-232汇总18罐，转标准Modbus RTU从站")
    parser.add_argument("--aoke-port", action="append", required=True, help="给出两次，分别指定两台控制台串口")
    parser.add_argument("--aoke-map", action="append", type=parse_tank_map, required=True,
                        help="给出两次，与输入端口按次序对应，例如1:1,2:2；必须完整覆盖现场18罐")
    parser.add_argument("--modbus-port", required=True, help="RS-485 串口，例如 COM4 或 /dev/ttyUSB1")
    parser.add_argument("--aoke-timeout", type=positive_float, default=2.0, help="澳科单次响应超时秒数，默认 2")
    parser.add_argument("--poll-interval", type=positive_float, default=2.0, help="每轮采集结束后的等待秒数，默认 2")
    parser.add_argument("--stale-after", type=positive_float, default=10.0, help="缓存超龄秒数，默认 10")
    parser.add_argument("--modbus-unit", type=integer_range(1, 247), default=1, help="Modbus 站号，默认 1")
    parser.add_argument("--modbus-baudrate", type=integer_range(300, 115200), default=9600)
    parser.add_argument("--modbus-parity", choices=("N", "E", "O"), default="N")
    parser.add_argument("--modbus-stopbits", type=int, choices=(1, 2), default=1, help="默认1，按现场图片使用8N1")
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO")
    args = parser.parse_args(argv)
    if len(args.aoke_port) != 2:
        parser.error("必须用两个--aoke-port分别指定两台控制台")
    try:
        validate_tank_maps(tuple(args.aoke_map))
    except ValueError as exc:
        parser.error(str(exc))
    args.aoke_port = [port.strip() for port in args.aoke_port]
    args.modbus_port = args.modbus_port.strip()
    ports = [*args.aoke_port, args.modbus_port]
    if not all(ports):
        parser.error("三个串口名称不能为空")
    if os.name == "nt":
        identities = [name.casefold().removeprefix("\\\\.\\") for name in ports]
    else:
        identities = [os.path.realpath(name) for name in ports]
    if len(set(identities)) != len(ports):
        parser.error("两路澳科输入和Modbus输出必须使用三个不同的串口")
    args.sources = tuple(SourceSettings(port, mapping) for port, mapping in zip(args.aoke_port, args.aoke_map))
    del args.aoke_port
    del args.aoke_map
    log_level = args.log_level
    del args.log_level
    return Settings(**vars(args)), log_level


def main(argv: list[str] | None = None) -> int:
    settings, log_level = parse_args(argv)
    logging.basicConfig(level=log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        asyncio.run(run_gateway(settings))
    except KeyboardInterrupt:
        LOGGER.info("已停止")
    except (OSError, RuntimeError, serial.SerialException) as exc:
        LOGGER.error("网关未能运行：%s", exc)
        return 1
    return 0
