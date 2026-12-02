"""End-to-end QR pairing tests between SmartLinux-Touch and SmartLinux DesktopPairingServer."""

from __future__ import annotations

import json
import sys
import tempfile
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
from backend.security.qr_pairing import PairingProtocolError, PhonePairingClient
from backend.security.skeyx_store import SkeyxStore
from smartlinux.core.pairing import DesktopPairingServer
from smartlinux.core.skeyx import SkeyxStore as DesktopSkeyxStore


class PairingFlowIntegrationTests(unittest.TestCase):
    def test_end_to_end_pairing_between_touch_daemon_and_desktop_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pc_store = DesktopSkeyxStore(Path(tmp) / "pc" / "skeyx")
            daemon = TouchBridgeDaemon(
                data_dir=Path(tmp) / "phone_data",
                bind_host="127.0.0.1",
                port=0,
                simulation=True,
                phone_mac="D4:6E:0E:24:04:AA",
                phone_ip="127.0.0.1",
            )
            desktop_server = DesktopPairingServer(
                store=pc_store,
                bind_host="127.0.0.1",
                preferred_port=0,
                pc_name="Surface-Ubuntu",
                pc_ip="127.0.0.1",
                pc_mac="10:20:30:40:50:60",
            )
            try:
                daemon.start()
                session = desktop_server.create_session(ttl_seconds=120)
                qr_json = session.payload.to_compact_json()

                # Trigger pairing through the local QML API endpoint /api/v1/local/pair/scan
                req = urllib.request.Request(
                    f"http://127.0.0.1:{daemon.listen_port}/api/v1/local/pair/scan",
                    data=json.dumps({"qr_json": qr_json}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    scan_res = json.loads(resp.read().decode("utf-8"))

                self.assertEqual(scan_res["status"], "paired")
                self.assertEqual(scan_res["key_generation"], 1)

                pair_id = scan_res["pair_id"]
                pc_rec = pc_store.load_record(pair_id)
                phone_rec = daemon.skeyx_store.load_record(pair_id)
                self.assertIsNotNone(pc_rec)
                self.assertIsNotNone(phone_rec)
                assert pc_rec is not None and phone_rec is not None
                self.assertEqual(pc_rec.master_key, phone_rec.master_key)
                self.assertEqual(pc_rec.auth_key, phone_rec.auth_key)
                self.assertTrue(pc_rec.confirmed)
                self.assertTrue(phone_rec.confirmed)

                # Verify key via /api/v1/local/pair/verify
                ver_req = urllib.request.Request(
                    f"http://127.0.0.1:{daemon.listen_port}/api/v1/local/pair/verify",
                    data=json.dumps({"pair_id": pair_id}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(ver_req, timeout=5) as resp:
                    ver_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(ver_res["status"], "verified")
                self.assertFalse(ver_res["repair_required"])

                # Verify desktop can also call DELETE /api/v1/pair on phone daemon
                phone_rec.peer_ip = "127.0.0.1"
                pc_rec.peer_ip = "127.0.0.1"
                pc_rec.peer_port = daemon.listen_port
                unpaired_ok = desktop_server.notify_peer_unpair_best_effort(pc_rec)
                self.assertTrue(unpaired_ok)
                self.assertIsNone(daemon.skeyx_store.load_record(pair_id))
            finally:
                daemon.stop()
                desktop_server.stop()

    def test_os_reinstall_rotation_and_expired_qr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pc_store = DesktopSkeyxStore(Path(tmp) / "pc" / "skeyx")
            old_phone_store = SkeyxStore(Path(tmp) / "phone_old" / "skeyx")
            fresh_phone_store = SkeyxStore(Path(tmp) / "phone_fresh" / "skeyx")

            server = DesktopPairingServer(
                store=pc_store,
                bind_host="127.0.0.1",
                preferred_port=0,
                pc_ip="127.0.0.1",
                pc_mac="10:20:30:40:50:60",
            )
            try:
                # Expired QR rejected
                expired = server.create_session(ttl_seconds=-10)
                c1 = PhonePairingClient(old_phone_store, phone_mac="D4:6E:0E:24:04:AA")
                with self.assertRaises(PairingProtocolError):
                    c1.pair_from_qr_json(expired.payload.to_compact_json())

                # Valid pairing gen 1
                rec1 = c1.pair_from_qr_json(server.create_session().payload.to_compact_json())
                self.assertEqual(rec1.key_generation, 1)

                # Fresh phone OS reinstall -> key rotation gen 2
                c2 = PhonePairingClient(fresh_phone_store, phone_mac="D4:6E:0E:24:04:AA")
                rec2 = c2.pair_from_qr_json(server.create_session().payload.to_compact_json())
                self.assertEqual(rec2.key_generation, 2)
                self.assertNotEqual(rec1.master_key, rec2.master_key)

                # Old phone key rejected with PAIR_KEY_MISMATCH
                mismatch = c1.verify_pairing(rec1, host="127.0.0.1", port=server.listen_port)
                self.assertEqual(mismatch["code"], "PAIR_KEY_MISMATCH")
                self.assertTrue(mismatch["repair_required"])

                # Remote unpair from phone deletes both sides
                self.assertTrue(c2.remote_unpair(rec2, host="127.0.0.1", port=server.listen_port))
                self.assertIsNone(pc_store.load_record(rec2.pair_id))
                self.assertIsNone(fresh_phone_store.load_record(rec2.pair_id))
            finally:
                server.stop()

    def test_libzbar_decodes_real_desktop_qr_ppm_and_png_images(self) -> None:
        import struct
        import zlib
        from backend.security.qr_pairing import QrNotFoundError, decode_qr_from_image
        from smartlinux.core.qrcode_svg import encode_qr_matrix

        def write_ppm(path: Path, matrix: list[list[int]], scale: int = 6, border: int = 4) -> None:
            n = len(matrix)
            size = (n + 2 * border) * scale
            rgb = bytearray(size * size * 3)
            for y in range(size):
                mr = y // scale - border
                for x in range(size):
                    mc = x // scale - border
                    dark = 0 <= mr < n and 0 <= mc < n and matrix[mr][mc] == 1
                    val = 15 if dark else 245
                    off = (y * size + x) * 3
                    rgb[off] = val
                    rgb[off + 1] = val
                    rgb[off + 2] = val
            path.write_bytes(f"P6\n{size} {size}\n255\n".encode("ascii") + bytes(rgb))

        def write_png_rgb(path: Path, matrix: list[list[int]], scale: int = 6, border: int = 4) -> None:
            n = len(matrix)
            size = (n + 2 * border) * scale
            raw_rows = bytearray()
            for y in range(size):
                raw_rows.append(0)  # Filter type 0 (None)
                mr = y // scale - border
                for x in range(size):
                    mc = x // scale - border
                    dark = 0 <= mr < n and 0 <= mc < n and matrix[mr][mc] == 1
                    val = 30 if dark else 225  # Slightly lower contrast to test real-world lighting
                    raw_rows.extend((val, val, val))

            def png_chunk(ctype: bytes, data: bytes) -> bytes:
                return struct.pack("!I", len(data)) + ctype + data + struct.pack("!I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

            ihdr = struct.pack("!IIBBBBB", size, size, 8, 2, 0, 0, 0)
            png = (
                b"\x89PNG\r\n\x1a\n"
                + png_chunk(b"IHDR", ihdr)
                + png_chunk(b"IDAT", zlib.compress(bytes(raw_rows)))
                + png_chunk(b"IEND", b"")
            )
            path.write_bytes(png)

        with tempfile.TemporaryDirectory() as tmp:
            pc_store = DesktopSkeyxStore(Path(tmp) / "pc" / "skeyx")
            server = DesktopPairingServer(
                store=pc_store,
                bind_host="127.0.0.1",
                preferred_port=0,
                pc_name="Surface-Ubuntu",
                pc_ip="127.0.0.1",
                pc_mac="10:20:30:40:50:60",
            )
            try:
                session = server.create_session(ttl_seconds=120)
                expected_json = session.payload.to_compact_json()
                matrix = encode_qr_matrix(expected_json, ecc="L")

                ppm_path = Path(tmp) / "qr.ppm"
                png_path = Path(tmp) / "qr.png"
                blank_path = Path(tmp) / "blank.pgm"
                write_ppm(ppm_path, matrix)
                write_png_rgb(png_path, matrix)
                blank_path.write_bytes(b"P5\n64 64\n255\n" + bytes([128] * (64 * 64)))

                self.assertEqual(decode_qr_from_image(str(ppm_path)), expected_json)
                self.assertEqual(decode_qr_from_image(str(png_path)), expected_json)
                with self.assertRaises(QrNotFoundError):
                    decode_qr_from_image(str(blank_path))
            finally:
                server.stop()


if __name__ == "__main__":
    unittest.main()
