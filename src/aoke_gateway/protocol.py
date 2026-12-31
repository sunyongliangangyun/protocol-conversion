"""仅采集原文 §3.3 实时库存，不发送交班或时间设置命令。"""

from __future__ import annotations

import logging
import struct
import threading
import time
from dataclasses import dataclass
from datetime import datetime

import serial

LOGGER = logging.getLogger(__name__)
MAX_TANKS = 16
MAX_FRAME_SIZE = 12 + 31 * MAX_TANKS


class ProtocolError(ValueError):
    """收到的数据不能按已确认的实时库存协议解释。"""


def crc16(data: bytes) -> int:
    value = 0xFFFF
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ 0xA001 if value & 1 else value >> 1
    return value


def with_crc(data: bytes) -> bytes:
    return data + struct.pack("<H", crc16(data))


def crc_valid(frame: bytes) -> bool:
    return len(frame) >= 4 and crc16(frame[:-2]) == int.from_bytes(frame[-2:], "little")


REALTIME_REQUEST = with_crc(bytes.fromhex("01 04 00 01 00 00"))


@dataclass(frozen=True)
class TankReading:
    tank_id: int
    product: int
    status: int
    # 顺序与原文相同：体积、标准体积、空容、油高、水高、温度、水体积。
    values: tuple[float, ...]


@dataclass(frozen=True)
class Inventory:
    sampled_at: datetime
    tanks: tuple[TankReading, ...]


def parse_inventory(frame: bytes) -> Inventory:
    if len(frame) < 12 or frame[:2] != b"\x01\x04":
        raise ProtocolError("实时库存响应的地址、功能码或长度不正确")
    if not crc_valid(frame):
        raise ProtocolError("实时库存响应 CRC 错误")
    count = frame[2]
    if not 1 <= count <= MAX_TANKS:
        raise ProtocolError("实时库存罐数必须为 1～16；原文未定义零罐响应")
    if len(frame) != 12 + 31 * count:
        raise ProtocolError("实时库存响应长度与罐数不一致")
    try:
        sampled_at = datetime(int.from_bytes(frame[3:5], "big"), *frame[5:10])
    except ValueError as exc:
        raise ProtocolError(f"控制台日期时间无效：{exc}") from exc
    readings = []
    seen = set()
    for index in range(count):
        offset = 10 + 31 * index
        tank_id, product, status = frame[offset : offset + 3]
        if not 1 <= tank_id <= MAX_TANKS or tank_id in seen:
            raise ProtocolError(f"油罐编号无效或重复：{tank_id}")
        seen.add(tank_id)
        values = struct.unpack_from(">7f", frame, offset + 3)
        readings.append(TankReading(tank_id, product, status, values))
    return Inventory(sampled_at, tuple(readings))


class InventoryFramer:
    """按罐数和 CRC 定帧，允许分段到达，也允许丢弃噪声和坏帧。"""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def feed(self, data: bytes) -> bytes | None:
        self.buffer.extend(data)
        # 假帧头不能挡住位于它后面的完整好帧；缓冲区限制避免噪声无限积累。
        self.buffer = self.buffer[-2 * MAX_FRAME_SIZE :]
        start = 0
        while (start := self.buffer.find(b"\x01\x04", start)) != -1:
            if len(self.buffer) - start >= 3:
                count = self.buffer[start + 2]
                size = 12 + 31 * count
                if 1 <= count <= MAX_TANKS and len(self.buffer) - start >= size:
                    frame = bytes(self.buffer[start : start + size])
                    if crc_valid(frame):
                        del self.buffer[: start + size]
                        return frame
            start += 1
        return None


class AokeClient:
    def __init__(self, port: str, timeout: float = 2.0) -> None:
        self.port = port
        self.timeout = timeout
        self._serial: serial.SerialBase | None = None

    def close(self) -> None:
        if self._serial is not None:
            self._serial.close()
            self._serial = None

    def read_inventory(self, stop: threading.Event) -> Inventory:
        if self._serial is None:
            self._serial = serial.serial_for_url(
                self.port,
                baudrate=9600,
                bytesize=8,
                parity="N",
                stopbits=1,
                timeout=min(0.1, self.timeout),
                write_timeout=self.timeout,
            )
        connection = self._serial
        # 本端只允许这一条请求在途，先丢弃上一次超时遗留的数据。
        connection.reset_input_buffer()
        LOGGER.debug("澳科 TX %s", REALTIME_REQUEST.hex(" "))
        if connection.write(REALTIME_REQUEST) != len(REALTIME_REQUEST):
            raise serial.SerialTimeoutException("澳科查询未完整写出")
        deadline = time.monotonic() + self.timeout
        framer = InventoryFramer()
        while not stop.is_set() and time.monotonic() < deadline:
            chunk = connection.read(max(1, min(connection.in_waiting, MAX_FRAME_SIZE)))
            if chunk:
                LOGGER.debug("澳科 RX %s", chunk.hex(" "))
                if (frame := framer.feed(chunk)) is not None:
                    return parse_inventory(frame)
        raise TimeoutError("等待澳科实时库存完整响应超时或采集已停止")
