"""本机网页操作台；串口仍只由原网关采集与RTU服务持有。"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import json
import logging
from pathlib import Path
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from serial.tools import list_ports

from .app import GatewayRuntime, Settings, parse_args, run_gateway

LOGGER = logging.getLogger(__name__)


class ConfigurationParser(argparse.ArgumentParser):
    def error(self, message):
        # 网页配置错误交给HTTP返回，不能让argparse退出后台进程。
        raise ValueError(message)


def parse_config(payload: dict) -> Settings:
    if not isinstance(payload, dict):
        raise ValueError("配置必须为JSON对象")
    sources = payload.get("sources")
    if not isinstance(sources, list) or len(sources) != 2:
        raise ValueError("必须配置两路控制台")
    argv = []
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("控制台配置必须包含串口和罐号映射")
        for key, option in (("port", "aoke-port"), ("tank_map", "aoke-map")):
            value = source.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 2048:
                raise ValueError("每路控制台的串口与罐号映射不能为空，且长度不能超过2048")
            argv.append(f"--{option}={value}")
    fields = ("modbus_port", "aoke_timeout", "poll_interval", "stale_after", "modbus_unit",
              "modbus_baudrate", "modbus_parity", "modbus_stopbits")
    for key in fields:
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError(f"{key}必须为字符串或数值")
        argv.append(f"--{key.replace('_', '-')}={value}")
    return parse_args(argv, parser=ConfigurationParser())[0]


def config_dict(settings: Settings) -> dict:
    return {
        "sources": [{"port": source.port, "tank_map": ",".join(f"{a}:{b}" for a, b in source.tank_map.items())}
                    for source in settings.sources],
        **{key: getattr(settings, key) for key in (
            "modbus_port", "aoke_timeout", "poll_interval", "stale_after", "modbus_unit",
            "modbus_baudrate", "modbus_parity", "modbus_stopbits")},
    }


class LogBuffer(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self._entries = deque(maxlen=300)
        self._sequence = 0

    def emit(self, record):
        self._sequence += 1
        self._entries.append({"id": self._sequence, "time": record.created,
                              "level": record.levelname, "message": record.getMessage()[:2000]})

    def snapshot(self):
        with self.lock:
            return list(self._entries)


class GatewayController:
    def __init__(self):
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._runtime: GatewayRuntime | None = None
        self._settings: Settings | None = None
        self._state = "stopped"
        self._error: str | None = None
        self._started_at: float | None = None
        self._closed = False
        self.logs = LogBuffer()
        logging.getLogger("aoke_gateway").addHandler(self.logs)

    def start(self, payload: dict) -> None:
        settings = parse_config(payload)
        with self._lock:
            if self._closed:
                raise RuntimeError("操作台正在关闭，不能启动网关")
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("网关正在运行或释放串口，请先停止并等待完成")
            if self._runtime and any(t.is_alive() for t in self._runtime.collectors):
                raise RuntimeError("上次采集线程尚未退出，请检查串口驱动并关闭程序后重试")
            self._settings = settings
            self._runtime = GatewayRuntime(settings)
            self._state, self._error = "starting", None
            self._started_at = time.time()
            self._thread = threading.Thread(target=self._run, args=(settings, self._runtime),
                                            name="aoke-web-gateway", daemon=True)
            self._thread.start()

    def _run(self, settings: Settings, runtime: GatewayRuntime) -> None:
        error = None
        try:
            asyncio.run(run_gateway(settings, runtime))
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            LOGGER.exception("网关已停止：%s", error)
        finally:
            with self._lock:
                self._state = "error" if error else "stopped"
                self._error = error
            LOGGER.info("网关运行结束")

    def stop(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._state = "stopping"
                self._runtime.stop.set()
                LOGGER.info("收到停止请求，正在释放串口")

    def snapshot(self) -> dict:
        with self._lock:
            runtime, settings = self._runtime, self._settings
            state = self._state
            if state == "starting" and runtime:
                if runtime.stop.is_set():
                    state = "stopping"
                elif runtime.ready.is_set():
                    state = "running"
            data = runtime.cache.monitor_snapshot() if runtime else {"tanks": [], "sources": [], "registers": []}
            output = runtime.output_snapshot() if runtime else {
                "connected": False, "rx_chunks": 0, "tx_packets": 0, "last_rx": None, "last_tx": None}
            active = state == "running"
            if not active:
                # 已停止的历史值不能继续伪装成可用的实时数据。
                for tank in data["tanks"]:
                    tank.update(valid=False, reason="网关未运行", values=[None, None, None])
                for source in data["sources"]:
                    source["status"] = "offline"
                data["registers"] = []
            return {"state": state, "error": self._error, "started_at": self._started_at,
                    "config": config_dict(settings) if settings else None,
                    "output": output, **data, "logs": self.logs.snapshot(), "server_time": time.time()}

    def close(self) -> None:
        try:
            with self._lock:
                self._closed = True
            self.stop()
            with self._lock:
                thread, settings = self._thread, self._settings
            if thread is not None:
                thread.join((settings.aoke_timeout * 2 + 5) if settings else 5)
                if thread.is_alive():
                    raise RuntimeError("网关线程未退出，请检查串口驱动")
        finally:
            logging.getLogger("aoke_gateway").removeHandler(self.logs)
            self.logs.close()


class GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, controller: GatewayController):
        self.controller = controller
        self.token = secrets.token_urlsafe(32)
        super().__init__(address, GatewayHandler)


class GatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # 每秒状态轮询不写入业务日志。
        pass

    def _local_request(self) -> bool:
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update(("127.0.0.1", "localhost"))
        return self.headers.get("Host", "") in allowed

    def _send(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value):
        self._send(status, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        if not self._local_request():
            self._json(403, {"error": "仅允许本机访问"})
            return
        if self.path == "/api/state":
            self._json(200, {**self.server.controller.snapshot(), "token": self.server.token})
        elif self.path == "/api/ports":
            try:
                self._json(200, {"ports": [{"device": port.device, "description": port.description}
                                          for port in list_ports.comports()]})
            except OSError as exc:
                self._json(500, {"error": f"读取串口列表失败：{exc}"})
        elif self.path in ("/", "/app.js", "/style.css"):
            filename, mime = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                              "/style.css": ("style.css", "text/css")}[self.path]
            self._send(200, (Path(__file__).parent / "static" / filename).read_bytes(), f"{mime}; charset=utf-8")
        else:
            self._json(404, {"error": "地址不存在"})

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                raise ValueError("请求体必须为1～16384字节")
            # 先消费有界请求体；Windows关闭尚有未读数据的连接可能丢弃错误响应。
            body = self.rfile.read(size)
            if not self._local_request() or not secrets.compare_digest(
                    self.headers.get("X-Gateway-Token", ""), self.server.token):
                self._json(403, {"error": "请求校验失败，请刷新页面"})
                return
            if self.path not in ("/api/start", "/api/stop"):
                self._json(404, {"error": "地址不存在"})
                return
            if self.headers.get_content_type() != "application/json":
                raise ValueError("请求必须使用application/json")
            payload = json.loads(body)
            if self.path == "/api/start":
                self.server.controller.start(payload)
            else:
                self.server.controller.stop()
            self._json(202, {"ok": True})
        except (ValueError, UnicodeDecodeError) as exc:
            self._json(400, {"error": str(exc)})
        except RuntimeError as exc:
            self._json(409, {"error": str(exc)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="澳科双路232转Modbus RTU本机网页操作台")
    parser.add_argument("--port", type=int, default=8765, help="本机网页端口，默认8765")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("网页端口必须为1～65535")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    controller = GatewayController()
    try:
        with GatewayHTTPServer(("127.0.0.1", args.port), controller) as server:
            LOGGER.info("本机操作台：http://127.0.0.1:%d；按Ctrl+C停止网页和网关", args.port)
            server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        LOGGER.error("操作台启动失败：%s", exc)
        return 1
    finally:
        controller.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
