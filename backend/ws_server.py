"""Pure-Python RFC 6455 WebSocket server handler and client hub (zero external deps)."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def compute_websocket_accept(sec_websocket_key: str) -> str:
    raw = (sec_websocket_key.strip() + WS_GUID).encode("ascii")
    return base64.b64encode(hashlib.sha1(raw).digest()).decode("ascii")


def encode_ws_frame(opcode: int, payload: bytes = b"") -> bytes:
    """Encodes an unmasked server-to-client RFC 6455 frame."""
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket connection closed by peer")
        buf.extend(chunk)
    return bytes(buf)


def read_ws_frame(sock: socket.socket) -> Tuple[int, bytes, bool]:
    """Reads a single RFC 6455 frame, returning `(opcode, payload, fin)`."""
    first2 = _recv_exact(sock, 2)
    b1, b2 = first2[0], first2[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F

    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]

    if length > 16 * 1024 * 1024:
        raise ValueError("WebSocket frame exceeds 16 MB limit")

    mask_key = _recv_exact(sock, 4) if masked else b""
    payload = _recv_exact(sock, length) if length > 0 else b""
    if masked and payload:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload, fin


class WebSocketClient:
    """Thread-safe connected WebSocket client wrapper."""

    def __init__(self, conn: socket.socket, pair_id: str, remote_addr: str) -> None:
        self.client_id = uuid.uuid4().hex[:8]
        self.conn = conn
        self.pair_id = pair_id
        self.remote_addr = remote_addr
        self.connected_at = datetime.now(timezone.utc).isoformat()
        self._send_lock = threading.Lock()
        self.closed = False

    def send_frame(self, opcode: int, payload: bytes = b"") -> bool:
        if self.closed:
            return False
        frame = encode_ws_frame(opcode, payload)
        with self._send_lock:
            if self.closed:
                return False
            try:
                self.conn.sendall(frame)
                return True
            except OSError:
                self.closed = True
                return False

    def send_json(self, obj: Dict[str, Any]) -> bool:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return self.send_frame(OP_TEXT, raw)

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
        try:
            self.send_frame(OP_CLOSE, payload)
        except Exception:
            pass
        self.closed = True
        try:
            self.conn.close()
        except OSError:
            pass


class WebSocketHub:
    """Manages active RFC 6455 WebSocket clients and broadcasts push events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: Dict[str, WebSocketClient] = {}

    def register(self, client: WebSocketClient) -> None:
        with self._lock:
            self._clients[client.client_id] = client

    def unregister(self, client_id: str) -> None:
        with self._lock:
            client = self._clients.pop(client_id, None)
        if client is not None:
            client.closed = True

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def connected_peers(self) -> List[Dict[str, str]]:
        with self._lock:
            return [
                {
                    "client_id": c.client_id,
                    "pair_id": c.pair_id,
                    "remote_addr": c.remote_addr,
                    "connected_at": c.connected_at,
                }
                for c in self._clients.values()
            ]

    def broadcast_event(self, event_type: str, data: Dict[str, Any]) -> int:
        envelope = {
            "type": event_type,
            "event": event_type,
            "event_id": uuid.uuid4().hex[:12],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
            "payload": data,
        }
        with self._lock:
            clients = list(self._clients.values())

        delivered = 0
        dead_ids: List[str] = []
        for client in clients:
            if client.send_json(envelope):
                delivered += 1
            else:
                dead_ids.append(client.client_id)

        if dead_ids:
            with self._lock:
                for cid in dead_ids:
                    self._clients.pop(cid, None)
        return delivered

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            client.close(1001, "Server shutting down")


def serve_websocket_loop(
    client: WebSocketClient,
    hub: WebSocketHub,
    on_message: Optional[Callable[[WebSocketClient, Dict[str, Any]], None]] = None,
) -> None:
    """Reads frames from a connected WebSocket client until disconnect."""
    fragment_buf = bytearray()
    fragment_opcode: Optional[int] = None
    try:
        client.conn.settimeout(60.0)
        while not client.closed:
            try:
                opcode, payload, fin = read_ws_frame(client.conn)
            except socket.timeout:
                if not client.send_frame(OP_PING, b"keepalive"):
                    break
                continue
            except (EOFError, OSError, ValueError):
                break

            if opcode == OP_CLOSE:
                client.close(1000, "bye")
                break
            if opcode == OP_PING:
                client.send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue

            if opcode in (OP_TEXT, OP_BINARY):
                if fin:
                    msg_bytes = payload
                else:
                    fragment_opcode = opcode
                    fragment_buf = bytearray(payload)
                    continue
            elif opcode == OP_CONT:
                if fragment_opcode is None:
                    continue
                fragment_buf.extend(payload)
                if not fin:
                    continue
                msg_bytes = bytes(fragment_buf)
                fragment_opcode = None
                fragment_buf.clear()
            else:
                continue

            if on_message is not None and msg_bytes:
                try:
                    parsed = json.loads(msg_bytes.decode("utf-8"))
                    if isinstance(parsed, dict):
                        on_message(client, parsed)
                except Exception:
                    pass
    finally:
        hub.unregister(client.client_id)
        try:
            client.conn.close()
        except OSError:
            pass
