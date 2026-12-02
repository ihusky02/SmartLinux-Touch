"""REST API, HMAC authentication, RFC 6455 WebSocket push, and Desktop bridge compatibility tests."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = Path("/home/surface/desktop/SmartLinux")
for p in (str(PROJECT_ROOT), str(DESKTOP_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from backend.daemon import TouchBridgeDaemon
from backend.security.hmac_auth import build_signed_headers
from backend.security.qr_pairing import PhonePairingClient
from backend.ws_server import read_ws_frame
from smartlinux.core.pairing import DesktopPairingServer
from smartlinux.core.skeyx import SkeyxStore as DesktopSkeyxStore


def _send_masked_ws_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


class ApiAndWebSocketContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.pc_store = DesktopSkeyxStore(self.tmp_path / "pc" / "skeyx")
        self.desktop_server = DesktopPairingServer(
            store=self.pc_store,
            bind_host="127.0.0.1",
            preferred_port=0,
            pc_ip="127.0.0.1",
            pc_mac="10:20:30:40:50:60",
        )
        self.daemon = TouchBridgeDaemon(
            data_dir=self.tmp_path / "phone_data",
            bind_host="127.0.0.1",
            port=0,
            simulation=True,
            phone_mac="D4:6E:0E:24:04:AA",
            phone_ip="127.0.0.1",
        )
        self.port = self.daemon.start()
        session = self.desktop_server.create_session()
        client = PhonePairingClient(
            self.daemon.skeyx_store,
            phone_mac="D4:6E:0E:24:04:AA",
            phone_ip="127.0.0.1",
            phone_port=self.port,
        )
        self.phone_rec = client.pair_from_qr_json(session.payload.to_compact_json())
        self.pc_rec = self.pc_store.load_record(self.phone_rec.pair_id)
        assert self.pc_rec is not None

    def tearDown(self) -> None:
        self.daemon.stop()
        self.desktop_server.stop()
        self._tmp.cleanup()

    def _signed_request(self, method: str, path: str, body_obj: dict | None = None) -> tuple[int, dict]:
        raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8") if body_obj is not None else b""
        headers = build_signed_headers(self.pc_rec, method, path, raw)
        if body_obj is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=raw if method in ("POST", "PUT", "PATCH", "DELETE") else None,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()

    def test_hmac_auth_enforcement_and_replay_protection(self) -> None:
        # Unauthenticated request rejected with 401
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/v1/device/info")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Replayed nonce rejected with 401 AUTH_NONCE_REPLAYED
        path = "/api/v1/device/info"
        fixed_headers = build_signed_headers(self.pc_rec, "GET", path, b"", nonce="fixed_nonce_123")
        req1 = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=fixed_headers)
        with urllib.request.urlopen(req1, timeout=3) as resp:
            self.assertEqual(resp.status, 200)
        req2 = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=fixed_headers)
        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            urllib.request.urlopen(req2, timeout=3)
        self.assertEqual(ctx2.exception.code, 401)
        body = json.loads(ctx2.exception.read().decode("utf-8"))
        ctx2.exception.close()
        self.assertEqual(body["code"], "AUTH_NONCE_REPLAYED")

        # Expired timestamp rejected
        expired_headers = build_signed_headers(
            self.pc_rec, "GET", path, b"", timestamp=str(int(time.time()) - 120)
        )
        req3 = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=expired_headers)
        with self.assertRaises(urllib.error.HTTPError) as ctx3:
            urllib.request.urlopen(req3, timeout=3)
        self.assertEqual(ctx3.exception.code, 401)
        ctx3.exception.close()

    def test_device_info_and_contacts_contract(self) -> None:
        code, info = self._signed_request("GET", "/api/v1/device/info")
        self.assertEqual(code, 200)
        # Compatible with SmartLinux HttpUbuntuTouchBridge camelCase expectations
        for key in ("deviceName", "model", "osVersion", "batteryLevel", "isCharging"):
            self.assertIn(key, info)

        code, contacts = self._signed_request("GET", "/api/v1/contacts")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(contacts["contacts"]), 1)

        code, ver = self._signed_request("POST", "/api/v1/pair/verify", {})
        self.assertEqual(code, 200)
        self.assertEqual(ver["status"], "verified")

    def test_websocket_rfc6455_push_events_and_bidirectional_ping(self) -> None:
        ws_path = "/api/v1/events"
        headers = build_signed_headers(self.pc_rec, "GET", ws_path, b"")
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")

        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            req_lines = [
                f"GET {ws_path} HTTP/1.1",
                f"Host: 127.0.0.1:{self.port}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
                *(f"{k}: {v}" for k, v in headers.items()),
                "",
                "",
            ]
            sock.sendall("\r\n".join(req_lines).encode("ascii"))

            resp_buf = bytearray()
            while b"\r\n\r\n" not in resp_buf:
                chunk = sock.recv(1)
                if not chunk:
                    break
                resp_buf.extend(chunk)
            self.assertIn(b"101 Switching Protocols", bytes(resp_buf))

            received_events: list[dict] = []
            stop_flag = threading.Event()

            def reader() -> None:
                while not stop_flag.is_set():
                    try:
                        op, payload, _fin = read_ws_frame(sock)
                    except Exception:
                        break
                    if op == 0x1:
                        received_events.append(json.loads(payload.decode("utf-8")))
                    elif op == 0x8:
                        break

            t = threading.Thread(target=reader, daemon=True)
            t.start()

            # Test bidirectional ping -> pong
            _send_masked_ws_frame(sock, 0x1, json.dumps({"type": "ping"}).encode("utf-8"))

            # Trigger all required real-time events
            self.daemon.calls.simulate_incoming("+48 601 234 567", "Anna Kowalska")
            self.daemon.calls.answer()
            self.daemon.calls.hangup()

            self.daemon.sms.inject_incoming_sms("+48 601 234 567", "Hej z Ubuntu Touch! 😊")
            self._signed_request("POST", "/api/v1/sms/send", {"to": "+48 601 234 567", "text": "Odpowiedź z PC 🚀"})
            self._signed_request("PUT", "/api/v1/sms/threads/th_601234567/draft", {"text": "Szkic 📝", "note": "Ważny wątek"})
            self.daemon.mms.inject_incoming_mms("+48 601 234 567", "Foto", "MMS test", [])
            code, threads = self._signed_request("GET", "/api/v1/sms/threads")
            self.assertEqual(code, 200)
            msg_to_delete = threads["threads"][0]["messages"][-1]["id"]
            self._signed_request("DELETE", f"/api/v1/sms/messages/{msg_to_delete}")

            notif = self.daemon.notifications.post_notification(
                app_id="dekko2", app_name="Dekko 2", title="Nowy e-mail", body="Wiadomość testowa"
            )
            assert notif is not None
            self._signed_request("POST", f"/api/v1/notifications/{notif['id']}/dismiss", {})
            self.daemon.device_status.set_simulated_battery(77, True)
            self.daemon.bluetooth_hfp.connect_hfp()

            deadline = time.monotonic() + 3.0
            expected_types = {
                "connection.ready",
                "pong",
                "call.incoming",
                "call.state_changed",
                "sms.received",
                "sms.sent",
                "sms.draft_updated",
                "sms.deleted",
                "mms.received",
                "notification.posted",
                "notification.dismissed",
                "device.status_updated",
                "bluetooth.hfp_changed",
            }
            while time.monotonic() < deadline:
                seen = {ev["type"] for ev in received_events}
                if expected_types.issubset(seen):
                    break
                time.sleep(0.05)

            stop_flag.set()
            seen_types = {ev["type"] for ev in received_events}
            self.assertTrue(expected_types.issubset(seen_types), f"Missing WS events: {expected_types - seen_types}")
        finally:
            sock.close()

    def test_desktop_http_ubuntu_touch_bridge_contract(self) -> None:
        from smartlinux.core.bridge import HttpUbuntuTouchBridge
        from smartlinux.core.models import MmsAttachment

        bridge = HttpUbuntuTouchBridge()
        bridge.configure_pair(self.pc_rec, start_websocket=False)

        dev = bridge.get_device_info()
        self.assertFalse(dev.is_mock)
        self.assertTrue(dev.is_connected)

        sent_sms = bridge.send_sms("+48 601 234 567", "Test z HttpUbuntuTouchBridge 🚀")
        self.assertEqual(sent_sms.body, "Test z HttpUbuntuTouchBridge 🚀")
        self.assertEqual(sent_sms.phone_number, "+48601234567")

        threads = bridge.list_sms_threads()
        self.assertTrue(
            any(m.body == "Test z HttpUbuntuTouchBridge 🚀" for th in threads for m in th.messages)
        )

        bridge.save_draft("+48 601 234 567", "Szkic E2E")
        self.assertTrue(any(d.text == "Szkic E2E" for d in bridge.list_drafts().values()))
        bridge.delete_draft("+48 601 234 567")

        sent_mms = bridge.send_mms(
            ["+48 601 234 567"],
            "Temat",
            "Treść MMS",
            [MmsAttachment(file_path="/tmp/test.png", file_name="test.png", mime_type="image/png", size_bytes=12)],
        )
        self.assertEqual(sent_mms.subject, "Temat")

        self.daemon.calls.simulate_incoming("+48 601 234 567", "Anna Kowalska")
        self.assertTrue(bridge.answer_call())
        self.assertTrue(bridge.end_call())
        bridge.start_call("+48 601 234 567", "Anna Kowalska")
        self.assertTrue(bridge.end_call())

    def test_non_loopback_blocked_from_local_ui_endpoints(self) -> None:
        # Simulate non-loopback client check directly
        from backend.daemon import _is_loopback_ip

        self.assertTrue(_is_loopback_ip("127.0.0.1"))
        self.assertTrue(_is_loopback_ip("::1"))
        self.assertFalse(_is_loopback_ip("192.168.1.44"))


if __name__ == "__main__":
    unittest.main()
