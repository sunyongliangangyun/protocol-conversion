import json
import struct
from pathlib import Path

from aoke_gateway.protocol import with_crc

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "inventory.json").read_text(encoding="utf-8"))
SINGLE = bytes.fromhex(FIXTURES["single"]["response"])
ALL = bytes.fromhex(FIXTURES["all"]["response"])


def make_inventory(ids=(1,), *, status=0, value=1.0):
    data = bytearray.fromhex("01 04")
    data.append(len(ids))
    data.extend(bytes.fromhex("07 EA 0B 0E 0C 00 00"))
    for tank_id in ids:
        data.extend(bytes((tank_id, 0xF6, status)))
        data.extend(struct.pack(">7f", *([value] * 7)))
    return with_crc(bytes(data))

# 仅用于模拟测试；现场分配必须由启动参数明确给出。
TEST_MAPS = ({i: i for i in range(1, 10)}, {i: i + 9 for i in range(1, 10)})


def gateway_args(source_ports=("COM3", "COM4"), modbus_port="COM5", tank_maps=TEST_MAPS):
    args = []
    for port, mapping in zip(source_ports, tank_maps):
        args.extend(("--aoke-port", port, "--aoke-map",
                     ",".join(f"{local_id}:{tank_id}" for local_id, tank_id in mapping.items())))
    return [*args, "--modbus-port", modbus_port]
