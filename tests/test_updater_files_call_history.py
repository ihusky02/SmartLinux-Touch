"""Tests for GitHub Releases updater, UT SQLite call history, and unconfined file transfer APIs."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

from backend.adapters.github_updater import (
    GitHubUpdaterAdapter,
    extract_expected_sha256,
    is_newer_version,
    select_click_asset,
)
from backend.adapters.ofono_calls import OfonoCallsAdapter
from backend.config import TouchConfig
from backend.daemon import TouchBridgeDaemon
from backend.security.hmac_auth import build_signed_headers
from backend.security.skeyx_store import PairedKeyRecord, SkeyxStore


def _make_record(pair_id: str = "aabbccdd11223344", auth_byte: int = 0x55) -> PairedKeyRecord:
    return PairedKeyRecord(
        pair_id=pair_id,
        role="phone",
        device_name="Ubuntu-PC",
        device_model="Ubuntu Desktop",
        peer_ip="127.0.0.1",
        peer_port=48721,
        mac_pc="10:20:30:40:50:60",
        mac_phone="AA:BB:CC:DD:EE:FF",
        mac_pair_hash="deadbeef",
        master_key_b64=base64.b64encode(bytes([0x11]) * 32).decode("ascii"),
        auth_key_b64=base64.b64encode(bytes([auth_byte]) * 32).decode("ascii"),
        enc_key_b64=base64.b64encode(bytes([0x33]) * 32).decode("ascii"),
        paired_at="2026-12-03T12:00:00Z",
        confirmed=True,
        key_generation=1,
    )


def _http_call(
    port: int,
    method: str,
    path: str,
    *,
    record: PairedKeyRecord | None = None,
    body_obj: Any = None,
    raw_body: bytes | None = None,
    content_type: str = "application/json; charset=utf-8",
) -> Tuple[int, bytes]:
    if raw_body is None:
        raw = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
    else:
        raw = raw_body
    headers: Dict[str, str] = {}
    if raw:
        headers["Content-Type"] = content_type
    if record is not None:
        headers.update(build_signed_headers(record, method, path, raw))
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=raw if method in ("POST", "PUT", "PATCH", "DELETE") else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        finally:
            exc.close()


class GitHubUpdaterTests(unittest.TestCase):
    def test_semver_comparison_and_arm64_asset_selection(self) -> None:
        self.assertTrue(is_newer_version("v1.0.1", "1.0.0"))
        self.assertTrue(is_newer_version("1.2.0", "1.2.0-rc1"))
        self.assertFalse(is_newer_version("v1.0.0", "1.0.0"))
        self.assertFalse(is_newer_version("0.9.9", "1.0.0"))

        assets = [
            {"name": "mobilesmartlinux.stanislaw_1.1.0_amd64.click", "browser_download_url": "https://ex/amd64.click", "size": 100},
            {"name": "mobilesmartlinux.stanislaw_1.1.0_all.click", "browser_download_url": "https://ex/all.click", "size": 100},
            {"name": "mobilesmartlinux.stanislaw_1.1.0_arm64.click", "browser_download_url": "https://ex/arm64.click", "size": 200},
            {"name": "mobilesmartlinux.stanislaw_1.1.0_arm64.click.sha256", "browser_download_url": "https://ex/arm64.sha256", "size": 90},
        ]
        chosen, sha = select_click_asset(assets, "arm64")
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["name"], "mobilesmartlinux.stanislaw_1.1.0_arm64.click")
        self.assertIsNotNone(sha)
        assert sha is not None
        self.assertEqual(sha["name"], "mobilesmartlinux.stanislaw_1.1.0_arm64.click.sha256")

        h = "a" * 64
        self.assertEqual(
            extract_expected_sha256(f"{h}  mobilesmartlinux.stanislaw_1.1.0_arm64.click\n", "mobilesmartlinux.stanislaw_1.1.0_arm64.click"),
            h,
        )

    def test_updater_check_download_sha256_verify_and_simulated_install(self) -> None:
        click_bytes = b"FAKE-ARM64-CLICK-ARCHIVE-BYTES"
        good_sha = hashlib.sha256(click_bytes).hexdigest()
        release_json = {
            "tag_name": "v1.1.0",
            "name": "SmartLinux-Mobile 1.1.0",
            "body": "Dodano nowe funkcje.",
            "html_url": "https://github.com/ihusky02/SmartLinux-Touch/releases/tag/v1.1.0",
            "published_at": "2026-12-03T12:00:00Z",
            "assets": [
                {
                    "name": "mobilesmartlinux.stanislaw_1.1.0_arm64.click",
                    "browser_download_url": "https://github.com/ihusky02/SmartLinux-Touch/releases/download/v1.1.0/mobilesmartlinux.stanislaw_1.1.0_arm64.click",
                    "size": len(click_bytes),
                },
                {
                    "name": "SHA256SUMS",
                    "browser_download_url": "https://github.com/ihusky02/SmartLinux-Touch/releases/download/v1.1.0/SHA256SUMS",
                    "size": 120,
                },
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            cfg = TouchConfig(github_repo="ihusky02/SmartLinux-Touch")
            updater = GitHubUpdaterAdapter(
                cfg,
                current_version="1.0.0",
                target_arch="arm64",
                updates_dir=Path(tmp) / "updates",
                simulation=True,
                fetch_json_fn=lambda _u, _t: release_json,
                download_bytes_fn=lambda u, _t: (
                    f"{good_sha}  mobilesmartlinux.stanislaw_1.1.0_arm64.click\n".encode("utf-8")
                    if u.endswith("SHA256SUMS")
                    else click_bytes
                ),
            )

            st = updater.check_for_updates()
            self.assertTrue(st["update_available"])
            self.assertEqual(st["latest_version"], "1.1.0")
            self.assertEqual(st["asset_name"], "mobilesmartlinux.stanislaw_1.1.0_arm64.click")

            dl = updater.download_update()
            self.assertTrue(Path(dl["downloaded_path"]).is_file())
            self.assertEqual(dl["downloaded_sha256"], good_sha)

            inst = updater.install_update()
            self.assertEqual(inst["status"], "simulated")

            # Tampered checksum must fail
            bad_updater = GitHubUpdaterAdapter(
                cfg,
                current_version="1.0.0",
                target_arch="arm64",
                updates_dir=Path(tmp) / "updates_bad",
                simulation=True,
                fetch_json_fn=lambda _u, _t: release_json,
                download_bytes_fn=lambda u, _t: (
                    f"{'0' * 64}  mobilesmartlinux.stanislaw_1.1.0_arm64.click\n".encode("utf-8")
                    if u.endswith("SHA256SUMS")
                    else click_bytes
                ),
            )
            bad_updater.check_for_updates()
            with self.assertRaises(ValueError):
                bad_updater.download_update()


class CallHistoryAndFileTransferApiTests(unittest.TestCase):
    def _create_ut_history_sqlite(self, db_path: Path) -> None:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
                CREATE TABLE threads (
                    accountId TEXT,
                    threadId TEXT PRIMARY KEY,
                    type INTEGER,
                    lastEventTimestamp TEXT,
                    unreadCount INTEGER
                );
                CREATE TABLE thread_participants (
                    accountId TEXT,
                    threadId TEXT,
                    participantId TEXT,
                    alias TEXT
                );
                CREATE TABLE voice_events (
                    accountId TEXT,
                    threadId TEXT,
                    eventId TEXT PRIMARY KEY,
                    senderId TEXT,
                    timestamp TEXT,
                    duration INTEGER,
                    missed INTEGER,
                    remoteParticipant TEXT
                );
                INSERT INTO threads VALUES ('ofono/ofono/account0', 'call_th_1', 1, '2026-12-03T10:00:00Z', 0);
                INSERT INTO thread_participants VALUES ('ofono/ofono/account0', 'call_th_1', '+48601234567', 'Anna UT');
                INSERT INTO voice_events VALUES ('ofono/ofono/account0', 'call_th_1', 've_1', 'self', '2026-12-03T09:15:00Z', 145, 0, '+48601234567');
                INSERT INTO voice_events VALUES ('ofono/ofono/account0', 'call_th_1', 've_2', '+48601234567', '2026-12-03T10:00:00Z', 0, 1, '+48601234567');
                """
            )
            conn.commit()
        finally:
            conn.close()

    def test_ut_voice_events_merged_into_call_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdb = Path(tmp) / "history.sqlite"
            self._create_ut_history_sqlite(hdb)
            adapter = OfonoCallsAdapter(
                history_sqlite_path=hdb,
                name_resolver=lambda: {"601234567": "Anna Kowalska"},
                simulation=False,
            )
            hist = adapter.get_history(limit=10)
            self.assertEqual(len(hist), 2)
            self.assertEqual(hist[0]["call_id"], "ve_2")
            self.assertEqual(hist[0]["direction"], "missed")
            self.assertTrue(hist[0]["missed"])
            self.assertEqual(hist[0]["contact_name"], "Anna Kowalska")

            self.assertEqual(hist[1]["call_id"], "ve_1")
            self.assertEqual(hist[1]["direction"], "outgoing")
            self.assertEqual(hist[1]["duration_seconds"], 145)

    def test_daemon_file_transfer_permissions_traversal_and_updates_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "data"
            files_root = Path(tmp) / "phone_home"
            (files_root / "Downloads").mkdir(parents=True)
            (files_root / "Downloads" / "sample.txt").write_text("Hello Ubuntu Touch!", encoding="utf-8")

            skeyx = SkeyxStore(base / "skeyx", local_secret=b"unit-test-secret-32-bytes-long!!")
            rec = _make_record()
            skeyx.save_record(rec)

            daemon = TouchBridgeDaemon(
                data_dir=base,
                skeyx_store=skeyx,
                files_root=files_root,
                bind_host="127.0.0.1",
                port=0,
                simulation=True,
                enable_mdns=False,
            )
            port = daemon.start()
            try:
                # 1. Health check reports mobilesmartlinux.stanislaw + arm64
                code, raw = _http_call(port, "GET", "/health")
                self.assertEqual(code, 200)
                health = json.loads(raw.decode("utf-8"))
                self.assertEqual(health["service"], "mobilesmartlinux.stanislaw")
                self.assertEqual(health["arch"], "arm64")

                # 2. List files & download existing file
                code, raw = _http_call(port, "GET", "/api/v1/files/list?path=Downloads", record=rec)
                self.assertEqual(code, 200)
                listing = json.loads(raw.decode("utf-8"))
                self.assertEqual(listing["count"], 1)
                self.assertEqual(listing["entries"][0]["name"], "sample.txt")

                code, raw = _http_call(port, "GET", "/api/v1/files/download?path=Downloads/sample.txt", record=rec)
                self.assertEqual(code, 200)
                self.assertEqual(raw.decode("utf-8"), "Hello Ubuntu Touch!")

                # 3. Upload file via JSON base64 & mkdir & delete
                code, raw = _http_call(port, "POST", "/api/v1/files/mkdir", record=rec, body_obj={"path": "Documents/SmartLinux"})
                self.assertEqual(code, 200)

                payload_bytes = b"Binary payload from PC 12345"
                code, raw = _http_call(
                    port,
                    "POST",
                    "/api/v1/files/upload",
                    record=rec,
                    body_obj={
                        "dir": "Documents/SmartLinux",
                        "file_name": "notes.bin",
                        "data_b64": base64.b64encode(payload_bytes).decode("ascii"),
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual((files_root / "Documents" / "SmartLinux" / "notes.bin").read_bytes(), payload_bytes)

                # 4. Path traversal must be blocked (403)
                code, _raw = _http_call(
                    port,
                    "GET",
                    "/api/v1/files/download?path=" + urllib.parse.quote("../../etc/passwd", safe=""),
                    record=rec,
                )
                self.assertEqual(code, 403)

                # 5. Delete uploaded file
                code, raw = _http_call(
                    port,
                    "DELETE",
                    "/api/v1/files?path=Documents/SmartLinux/notes.bin",
                    record=rec,
                )
                self.assertEqual(code, 200)
                self.assertFalse((files_root / "Documents" / "SmartLinux" / "notes.bin").exists())

                # 6. Disabling `files` permission immediately returns 403 PERMISSION_DISABLED
                code, _raw = _http_call(port, "POST", "/api/v1/local/permissions", body_obj={"files": False})
                self.assertEqual(code, 200)
                code, raw = _http_call(port, "GET", "/api/v1/files/list", record=rec)
                self.assertEqual(code, 403)
                self.assertEqual(json.loads(raw.decode("utf-8"))["code"], "PERMISSION_DISABLED")

                # 7. Updates status endpoint available locally and via HMAC
                code, raw = _http_call(port, "GET", "/api/v1/local/updates/status")
                self.assertEqual(code, 200)
                upd = json.loads(raw.decode("utf-8"))
                self.assertEqual(upd["repo"], "ihusky02/SmartLinux-Touch")
                self.assertEqual(upd["target_arch"], "arm64")

                code, raw = _http_call(port, "GET", "/api/v1/updates/status", record=rec)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(raw.decode("utf-8"))["current_version"], "1.0.0")
            finally:
                daemon.stop()


if __name__ == "__main__":
    unittest.main()
