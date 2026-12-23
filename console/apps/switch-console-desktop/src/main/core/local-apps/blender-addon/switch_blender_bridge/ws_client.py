"""Zero-dependency RFC 6455 WebSocket client for Switch Local Tool Broker."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


def default_discovery_paths() -> list[Path]:
    """Return candidate paths for Switch Console's local-broker.json."""
    paths: list[Path] = []
    env_path = os.environ.get("SWITCH_LOCAL_BROKER_FILE")
    if env_path:
        paths.append(Path(env_path))

    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        paths.append(base / "switchdash" / "local-broker.json")
        paths.append(base / "switchdash-dev" / "local-broker.json")
    elif sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        paths.append(appdata / "switchdash" / "local-broker.json")
        paths.append(appdata / "switchdash-dev" / "local-broker.json")
    else:
        xdg = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
        paths.append(xdg / "switchdash" / "local-broker.json")
        paths.append(xdg / "switchdash-dev" / "local-broker.json")
    return paths


def read_broker_discovery(explicit_path: Path | None = None) -> dict[str, Any] | None:
    """Locate and parse local-broker.json if Switch Console is running."""
    candidates = [explicit_path] if explicit_path else default_discovery_paths()
    for path in candidates:
        if path and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "port" in data and "token" in data:
                    return data
            except (OSError, ValueError):
                continue
    return None


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket connection closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _encode_client_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    mask_bit = 0x80
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    mask_key = os.urandom(4)
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


class MinimalWebSocket:
    """Pure-stdlib loopback RFC 6455 client."""

    def __init__(self, host: str, port: int, path: str, timeout: float = 10.0) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._send_lock = threading.Lock()
        self._closed = False
        self._handshake(host, port, path)
        self._sock.settimeout(None)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + WS_MAGIC_GUID).encode("ascii")).digest()
        ).decode("ascii")

        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("Connection closed during WebSocket handshake")
            response.extend(chunk)
            if len(response) > 16384:
                raise ConnectionError("WebSocket handshake response too large")

        header_bytes = bytes(response.split(b"\r\n\r\n", 1)[0])
        lines = header_bytes.decode("iso-8859-1").split("\r\n")
        if not lines or "101" not in lines[0]:
            raise ConnectionError(
                f"WebSocket upgrade rejected: {lines[0] if lines else 'empty'}"
            )

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")

    def send_text(self, text: str) -> None:
        frame = _encode_client_frame(OPCODE_TEXT, text.encode("utf-8"))
        with self._send_lock:
            if self._closed:
                raise ConnectionError("WebSocket is closed")
            self._sock.sendall(frame)

    def send_json(self, obj: dict[str, Any]) -> None:
        self.send_text(json.dumps(obj))

    def recv_text(self) -> str | None:
        fragments: list[bytes] = []
        while True:
            b1, b2 = _recv_exact(self._sock, 2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", _recv_exact(self._sock, 2))
            elif length == 127:
                (length,) = struct.unpack("!Q", _recv_exact(self._sock, 8))

            mask_key = _recv_exact(self._sock, 4) if masked else None
            payload = _recv_exact(self._sock, length) if length else b""
            if mask_key:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == OPCODE_CLOSE:
                self.close()
                return None
            if opcode == OPCODE_PING:
                with self._send_lock:
                    if not self._closed:
                        self._sock.sendall(_encode_client_frame(OPCODE_PONG, payload))
                continue
            if opcode == OPCODE_PONG:
                continue
            if opcode in (OPCODE_TEXT, OPCODE_CONTINUATION):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8")

    def close(self) -> None:
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sock.sendall(_encode_client_frame(OPCODE_CLOSE, b""))
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass


class BrokerConnectionWorker:
    """Background thread managing reverse-registration and reconnect to Switch Console."""

    def __init__(
        self,
        build_registration: Callable[[], dict[str, Any]],
        on_tool_call: Callable[[str, dict[str, Any]], None],
        discovery_path: Path | None = None,
        on_status_change: Callable[[bool, str], None] | None = None,
        on_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self._build_registration = build_registration
        self._on_tool_call = on_tool_call
        self._discovery_path = discovery_path
        self._on_status_change = on_status_change
        self._on_disconnect = on_disconnect
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws: MinimalWebSocket | None = None
        self._connected = False
        self._status_text = "Disconnected"

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def status_text(self) -> str:
        return self._status_text

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="switch-broker-ws", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        ws = self._ws
        if ws is not None:
            ws.close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._set_status(False, "Disconnected")

    def send_json(self, payload: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None or not self._connected:
            return False
        try:
            text = json.dumps(payload)
            ws.send_text(text)
            return True
        except (OSError, TypeError, ValueError):
            return False

    def send_tool_result(self, request_id: str, result: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None or not self._connected:
            return False
        try:
            text = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result})
        except (TypeError, ValueError) as exc:
            fallback = {
                "ok": False,
                "errorCode": "EXECUTION_ERROR",
                "errorMessage": f"Tool result is not JSON-serializable: {exc}",
            }
            text = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": fallback})
        try:
            ws.send_text(text)
            return True
        except OSError:
            return False

    def send_state_changed(self, params: dict[str, Any]) -> bool:
        return self.send_json(
            {"jsonrpc": "2.0", "method": "bridge.state_changed", "params": params}
        )

    def _set_status(self, connected: bool, text: str) -> None:
        self._connected = connected
        self._status_text = text
        if self._on_status_change:
            try:
                self._on_status_change(connected, text)
            except Exception:
                pass

    def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            discovery = read_broker_discovery(self._discovery_path)
            if not discovery:
                self._set_status(False, "Waiting for Switch Console...")
                self._stop_event.wait(min(backoff, 5.0))
                backoff = min(backoff * 1.5, 5.0)
                continue

            port = int(discovery["port"])
            token = str(discovery["token"])
            try:
                ws = MinimalWebSocket("127.0.0.1", port, f"/?token={token}")
                self._ws = ws
                reg = self._build_registration()
                ws.send_json(
                    {"jsonrpc": "2.0", "method": "bridge.register", "params": reg}
                )
                self._set_status(True, f"Connected (127.0.0.1:{port})")
                backoff = 1.0

                while not self._stop_event.is_set():
                    raw = ws.recv_text()
                    if raw is None:
                        break
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if msg.get("method") == "tool.call" and isinstance(
                        msg.get("id"), str
                    ):
                        self._on_tool_call(msg["id"], msg.get("params") or {})
            except Exception as exc:
                self._set_status(False, f"Reconnecting ({exc})")
            finally:
                had_connection = self._ws is not None
                if self._ws is not None:
                    self._ws.close()
                    self._ws = None
                if had_connection and self._on_disconnect is not None:
                    try:
                        self._on_disconnect()
                    except Exception:
                        pass
                if not self._stop_event.is_set():
                    self._stop_event.wait(min(backoff, 5.0))
                    backoff = min(backoff * 1.5, 5.0)
