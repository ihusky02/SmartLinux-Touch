"""Tests for oFono voice calls, BlueZ Bluetooth HFP audio routing, and permission gates."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import List

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = Path("/home/surface/desktop/SmartLinux")
for p in (str(PROJECT_ROOT), str(DESKTOP_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from backend.adapters.bluetooth_hfp import BluetoothHfpAdapter
from backend.daemon import TouchBridgeDaemon
from backend.security.hmac_auth import build_signed_headers
from backend.security.qr_pairing import PhonePairingClient
from smartlinux.core.pairing import DesktopPairingServer
from smartlinux.core.skeyx import SkeyxStore as DesktopSkeyxStore


class CallsAndBluetoothHfpTests(unittest.TestCase):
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
        rec = client.pair_from_qr_json(session.payload.to_compact_json())
        self.pc_rec = self.pc_store.load_record(rec.pair_id)
        assert self.pc_rec is not None

    def tearDown(self) -> None:
        self.daemon.stop()
        self.desktop_server.stop()
        self._tmp.cleanup()

    def _call_api(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        headers = build_signed_headers(self.pc_rec, method, path, raw)
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=raw if method == "POST" else None,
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

    def test_call_lifecycle_with_bluetooth_hfp_auto_routing(self) -> None:
        # Connect Bluetooth HFP first
        code, hfp = self._call_api("POST", "/api/v1/bluetooth/hfp/connect", {})
        self.assertEqual(code, 200)
        self.assertTrue(hfp["hfp_connected"])

        # Incoming call -> Answer -> should auto-route audio to PC HFP
        self.daemon.calls.simulate_incoming("+48 601 234 567", "Anna Kowalska")
        code, active = self._call_api("GET", "/api/v1/calls/active")
        self.assertEqual(code, 200)
        self.assertEqual(active["active_call"]["status"], "ringing")

        code, ans = self._call_api("POST", "/api/v1/calls/answer", {})
        self.assertEqual(code, 200)
        self.assertEqual(ans["status"], "active")
        self.assertEqual(ans["audio_route"], "bluetooth_hfp_pc")

        # Toggle audio route back to phone earpiece mid-call, then back to PC
        code, route_off = self._call_api("POST", "/api/v1/bluetooth/hfp/route", {"route_to_pc": False})
        self.assertEqual(code, 200)
        self.assertFalse(route_off["audio_routed_to_pc"])
        self.assertEqual(self.daemon.calls.get_active_call()["audio_route"], "phone_earpiece")

        code, route_on = self._call_api("POST", "/api/v1/bluetooth/hfp/route", {"route_to_pc": True})
        self.assertEqual(code, 200)
        self.assertTrue(route_on["audio_routed_to_pc"])

        # Hangup restores SCO route while keeping HFP paired/connected
        code, ended = self._call_api("POST", "/api/v1/calls/hangup", {})
        self.assertEqual(code, 200)
        self.assertEqual(ended["status"], "ended")
        self.assertFalse(self.daemon.bluetooth_hfp.get_status()["audio_routed_to_pc"])

        # Incoming -> Reject
        self.daemon.calls.simulate_incoming("+48 690 888 111", "Marek Nowak")
        code, rej = self._call_api("POST", "/api/v1/calls/reject", {})
        self.assertEqual(code, 200)
        self.assertEqual(rej["reason"], "rejected")

        # Outgoing Dial
        code, dialed = self._call_api("POST", "/api/v1/calls/dial", {"number": "+48 515 333 444"})
        self.assertEqual(code, 200)
        self.assertEqual(dialed["contact_name"], "Kasia Wiśniewska")
        self.assertEqual(dialed["audio_route"], "bluetooth_hfp_pc")

    def test_pulseaudio_pactl_commands_for_hfp_audio_routing(self) -> None:
        recorded_cmds: List[List[str]] = []

        def fake_pactl(args: List[str]) -> tuple[int, str]:
            recorded_cmds.append(args)
            if args == ["list", "cards", "short"]:
                return 0, "0\tdroid_card.primary\tmodule-droid-card.c\n1\tbluez_card.10_20_30_40_50_60\tmodule-bluez5-device.c\n"
            if args == ["list", "sinks", "short"]:
                return 0, "0\tsink.primary\tdroid\n1\tbluez_sink.10_20_30_40_50_60.handsfree_head_unit\tbluez5\n"
            if args == ["list", "sources", "short"]:
                return 0, "0\tsource.primary\tdroid\n1\tbluez_source.10_20_30_40_50_60.handsfree_head_unit\tbluez5\n"
            return 0, ""

        hfp = BluetoothHfpAdapter(simulation=True, preferred_mac="10:20:30:40:50:60", pactl_runner=fake_pactl)
        st = hfp.route_audio_to_pc(True)
        self.assertTrue(st["audio_routed_to_pc"])
        self.assertIn(["set-card-profile", "bluez_card.10_20_30_40_50_60", "handsfree_head_unit"], recorded_cmds)
        self.assertIn(["set-sink-port", "sink.primary", "output-bluetooth_sco"], recorded_cmds)
        self.assertIn(["set-source-port", "source.primary", "input-bluetooth_sco"], recorded_cmds)

        st2 = hfp.route_audio_to_pc(False)
        self.assertFalse(st2["audio_routed_to_pc"])
        self.assertIn(["set-sink-port", "sink.primary", "output-earpiece"], recorded_cmds)
        self.assertIn(["set-source-port", "source.primary", "input-builtin_mic"], recorded_cmds)

    def test_permission_toggle_blocks_calls_and_hfp(self) -> None:
        local_req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v1/local/permissions",
            data=json.dumps({"calls": False, "bluetooth_hfp": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(local_req, timeout=3) as resp:
            self.assertEqual(resp.status, 200)

        code, res = self._call_api("POST", "/api/v1/calls/dial", {"number": "+48 601 234 567"})
        self.assertEqual(code, 403)
        self.assertEqual(res["code"], "PERMISSION_DISABLED")

        code2, res2 = self._call_api("GET", "/api/v1/bluetooth/hfp")
        self.assertEqual(code2, 403)
        self.assertEqual(res2["code"], "PERMISSION_DISABLED")


if __name__ == "__main__":
    unittest.main()
