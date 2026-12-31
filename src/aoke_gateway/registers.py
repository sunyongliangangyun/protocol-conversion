"""两台控制台汇总为18罐，按现场图片输出油高、水高、温度。"""

from __future__ import annotations

import math
import struct
import threading
import time
from dataclasses import dataclass

from .protocol import MAX_TANKS, Inventory, TankReading

TANK_COUNT = 18
TANK_BASE = 0
TANK_STRIDE = 6
REGISTER_COUNT = TANK_COUNT * TANK_STRIDE
NAN_REGISTERS = [0x7FC0, 0x0000]


def validate_tank_maps(tank_maps: tuple[dict[int, int], ...]) -> None:
    if len(tank_maps) != 2:
        raise ValueError("必须配置两台控制台的罐号映射")
    targets = []
    for mapping in tank_maps:
        if not mapping or any(not 1 <= local_id <= MAX_TANKS for local_id in mapping):
            raise ValueError("每台控制台必须配置本机罐号，范围为1～16")
        if any(not 1 <= tank_id <= TANK_COUNT for tank_id in mapping.values()):
            raise ValueError("现场罐号必须在1～18之间")
        targets.extend(mapping.values())
    if len(targets) != TANK_COUNT or set(targets) != set(range(1, TANK_COUNT + 1)):
        raise ValueError("两路映射必须完整覆盖现场1～18号罐，且现场罐号不能重复")


@dataclass(frozen=True)
class CachedTank:
    reading: TankReading
    received_at: float


class RegisterCache:
    def __init__(self, stale_after: float, tank_maps: tuple[dict[int, int], ...]) -> None:
        validate_tank_maps(tank_maps)
        self.stale_after = stale_after
        self._tank_maps = tuple(dict(mapping) for mapping in tank_maps)
        self._lock = threading.Lock()
        self._tanks: dict[int, CachedTank] = {}
        self._present: list[set[int]] = [set() for _ in tank_maps]
        self._source_ok = [False for _ in tank_maps]
        self._last_success: list[float | None] = [None for _ in tank_maps]
        self._sampled_at: list[str | None] = [None for _ in tank_maps]
        self._errors: list[str | None] = [None for _ in tank_maps]

    def update(self, source: int, inventory: Inventory, *, now: float | None = None) -> None:
        received_at = time.monotonic() if now is None else now
        with self._lock:
            mapping = self._tank_maps[source]
            self._present[source] = {tank.tank_id for tank in inventory.tanks}
            self._source_ok[source] = True
            self._last_success[source] = received_at
            self._sampled_at[source] = inventory.sampled_at.isoformat(sep=" ")
            self._errors[source] = None
            for reading in inventory.tanks:
                tank_id = mapping.get(reading.tank_id)
                if tank_id is not None:
                    self._tanks[tank_id] = CachedTank(reading, received_at)

    def mark_failure(self, source: int, error: str = "采集失败") -> None:
        with self._lock:
            self._source_ok[source] = False
            self._errors[source] = error

    def _invalid_reason(self, source: int, local_id: int, tank_id: int, current: float) -> str | None:
        if not self._source_ok[source]:
            return "通信失败" if self._errors[source] is not None else "等待首次采集"
        cached = self._tanks.get(tank_id)
        if cached is None or local_id not in self._present[source]:
            return "本轮响应缺罐"
        if current - cached.received_at > self.stale_after:
            return "数据超龄"
        if 1 <= (cached.reading.status & 0x0F) <= 9:
            return "探棒故障"
        if not all(map(math.isfinite, cached.reading.values[3:6])):
            return "数值非有限"
        return None

    def _snapshot(self, current: float) -> list[int]:
        # 调用者持锁；监控页和Modbus共用同一套失效判断。
        registers = NAN_REGISTERS * (TANK_COUNT * 3)
        for source, mapping in enumerate(self._tank_maps):
            for local_id, tank_id in mapping.items():
                if self._invalid_reason(source, local_id, tank_id, current) is not None:
                    continue
                base = TANK_BASE + (tank_id - 1) * TANK_STRIDE
                registers[base : base + TANK_STRIDE] = struct.unpack(
                    ">6H", struct.pack(">3f", *self._tanks[tank_id].reading.values[3:6]))
        return registers

    def snapshot(self, *, now: float | None = None) -> list[int]:
        current = time.monotonic() if now is None else now
        with self._lock:
            return self._snapshot(current)

    def monitor_snapshot(self, *, now: float | None = None) -> dict:
        current = time.monotonic() if now is None else now
        with self._lock:
            registers = self._snapshot(current)
            tanks = []
            sources = []
            for source, mapping in enumerate(self._tank_maps):
                last = self._last_success[source]
                age = None if last is None else max(0, current - last)
                status = ("error" if self._errors[source] else "waiting")
                if self._source_ok[source]:
                    status = "stale" if age is not None and age > self.stale_after else "ok"
                sources.append({"source": source + 1, "status": status, "age": age,
                                "sampled_at": self._sampled_at[source], "error": self._errors[source],
                                "present": sorted(self._present[source])})
                for local_id, tank_id in mapping.items():
                    reason = self._invalid_reason(source, local_id, tank_id, current)
                    cached = self._tanks.get(tank_id)
                    base = (tank_id - 1) * TANK_STRIDE
                    values = struct.unpack(">3f", struct.pack(">6H", *registers[base:base + 6]))
                    tanks.append({"tank": tank_id, "source": source + 1, "local_id": local_id,
                                  "valid": reason is None, "reason": reason,
                                  "values": [value if math.isfinite(value) else None for value in values],
                                  "addresses": [30001 + base + offset for offset in (0, 2, 4)],
                                  "age": None if cached is None else max(0, current - cached.received_at),
                                  "device_status": None if cached is None else cached.reading.status})
            return {"registers": registers, "tanks": sorted(tanks, key=lambda tank: tank["tank"]),
                    "sources": sources}
