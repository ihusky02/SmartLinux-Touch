"""Tests for SMS (UTF-8/Emoji), history delete, drafts & local notes, MMS (15MB/binary), EDS, and notifications."""

from __future__ import annotations

import base64
import json
import sqlite3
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

from backend.adapters.contacts_eds import ContactsAdapter
from backend.adapters.nuntium_mms import MAX_MMS_ATTACHMENT_BYTES
from backend.daemon import TouchBridgeDaemon
from backend.security.hmac_auth import build_signed_headers
from backend.security.qr_pairing import PhonePairingClient
from smartlinux.core.pairing import DesktopPairingServer
from smartlinux.core.skeyx import SkeyxStore as DesktopSkeyxStore


class SmsMmsNotificationsTests(unittest.TestCase):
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

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
        headers = build_signed_headers(self.pc_rec, method, path, raw)
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=raw if method in ("POST", "PUT", "PATCH", "DELETE") else None,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read()
            finally:
                exc.close()

    def test_sms_emoji_drafts_local_notes_and_deletion(self) -> None:
        emoji_text = "Zażółć gęślą jaźń 😊🚀🐧❤️‍🔥🇵🇱"
        code, raw = self._req("POST", "/api/v1/sms/send", {"to": "+48 601 234 567", "text": emoji_text})
        self.assertEqual(code, 200)
        sent = json.loads(raw.decode("utf-8"))
        self.assertEqual(sent["body"], emoji_text)
        tid = sent["thread_id"]
        mid = sent["id"]

        # Edit draft and local thread note/tags/pinned
        code, raw = self._req(
            "PUT",
            f"/api/v1/sms/threads/{tid}/draft",
            {
                "text": "Szkic odpowiedzi ✍️",
                "note": "Priorytetowy kontakt służbowy",
                "pinned": True,
                "tags": ["praca", "ważne"],
                "custom_label": "VIP",
            },
        )
        self.assertEqual(code, 200)
        draft = json.loads(raw.decode("utf-8"))
        self.assertEqual(draft["text"], "Szkic odpowiedzi ✍️")
        self.assertEqual(draft["note"], "Priorytetowy kontakt służbowy")
        self.assertTrue(draft["pinned"])

        # Edit local message metadata/note
        code, raw = self._req(
            "PATCH",
            f"/api/v1/sms/messages/{mid}/meta",
            {"note": "Potwierdzenie wysyłki", "starred": True, "tags": ["archiwum"]},
        )
        self.assertEqual(code, 200)
        msg_meta = json.loads(raw.decode("utf-8"))
        self.assertTrue(msg_meta["starred"])
        self.assertEqual(msg_meta["note"], "Potwierdzenie wysyłki")

        # Read thread messages & confirm metadata overlay
        code, raw = self._req("GET", f"/api/v1/sms/threads/{tid}/messages?limit=20&offset=0")
        self.assertEqual(code, 200)
        th_msgs = json.loads(raw.decode("utf-8"))
        self.assertEqual(th_msgs["draft"], "Szkic odpowiedzi ✍️")
        self.assertEqual(th_msgs["note"], "Priorytetowy kontakt służbowy")
        matching = [m for m in th_msgs["messages"] if m["id"] == mid][0]
        self.assertEqual(matching["meta"]["note"], "Potwierdzenie wysyłki")

        # Delete draft
        code, _ = self._req("DELETE", f"/api/v1/sms/threads/{tid}/draft")
        self.assertEqual(code, 200)
        code, raw = self._req("GET", f"/api/v1/sms/threads/{tid}/draft")
        self.assertEqual(json.loads(raw.decode("utf-8"))["text"], "")

        # Delete single message
        code, _ = self._req("DELETE", f"/api/v1/sms/messages/{mid}")
        self.assertEqual(code, 200)
        code, raw = self._req("GET", f"/api/v1/sms/threads/{tid}/messages")
        ids_left = [m["id"] for m in json.loads(raw.decode("utf-8"))["messages"]]
        self.assertNotIn(mid, ids_left)

        # Delete whole thread
        code, _ = self._req("DELETE", f"/api/v1/sms/threads/{tid}")
        self.assertEqual(code, 200)
        code, raw = self._req("GET", "/api/v1/sms/threads")
        self.assertNotIn(tid, [t["thread_id"] for t in json.loads(raw.decode("utf-8"))["threads"]])

    def test_mms_multipart_binary_upload_download_and_size_limit(self) -> None:
        png_stub = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-png-content"
        boundary = "----SmartLinuxBoundary12345"
        mp_body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="recipients"\r\n\r\n'
            f"+48 601 234 567\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="subject"\r\n\r\n'
            f"Zdjęcie testowe\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="body"\r\n\r\n'
            f"Załącznik z Ubuntu Touch 📸\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="photo.png"\r\n'
            f"Content-Type: image/png\r\n\r\n"
        ).encode("utf-8") + png_stub + f"\r\n--{boundary}--\r\n".encode("utf-8")

        headers = build_signed_headers(self.pc_rec, "POST", "/api/v1/mms/send", mp_body)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v1/mms/send",
            data=mp_body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            mms = json.loads(resp.read().decode("utf-8"))

        self.assertEqual(len(mms["attachments"]), 1)
        att_id = mms["attachments"][0]["attachment_id"]
        code, dl_bytes = self._req("GET", f"/api/v1/mms/attachments/{att_id}")
        self.assertEqual(code, 200)
        self.assertEqual(dl_bytes, png_stub)

        # Exceeding 15 MB is rejected cleanly
        with self.assertRaises(ValueError):
            self.daemon.mms.store_attachment_bytes("huge.bin", "application/octet-stream", b"x" * (MAX_MMS_ATTACHMENT_BYTES + 1))

    def test_notifications_filtering_and_dismissal(self) -> None:
        # Configure blacklist filter
        self.daemon.config.notification_filter_mode = "blacklist"
        self.daemon.config.notification_filter_apps = ["noisy.app"]

        blocked = self.daemon.notifications.post_notification(
            app_id="noisy.app", app_name="Noisy", title="Spam", body="Ignored"
        )
        self.assertIsNone(blocked)

        allowed = self.daemon.notifications.post_notification(
            app_id="teleports.ubports", app_name="TELEports", title="Wiadomość", body="Hej!"
        )
        self.assertIsNotNone(allowed)
        assert allowed is not None

        code, raw = self._req("GET", "/api/v1/notifications")
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(raw.decode("utf-8"))["notifications"]), 1)

        code, _ = self._req("POST", f"/api/v1/notifications/{allowed['id']}/dismiss", {})
        self.assertEqual(code, 200)
        code, raw = self._req("GET", "/api/v1/notifications")
        self.assertEqual(len(json.loads(raw.decode("utf-8"))["notifications"]), 0)

    def test_eds_vcard_sqlite_parsing(self) -> None:
        eds_db = self.tmp_path / "contacts.db"
        conn = sqlite3.connect(str(eds_db))
        conn.execute("CREATE TABLE folder_id (uid TEXT PRIMARY KEY, vcard TEXT)")
        conn.execute(
            "INSERT INTO folder_id VALUES (?, ?)",
            ("u1", "BEGIN:VCARD\nFN:Jan Testowy\nTEL;TYPE=CELL:+48 500 600 700\nEMAIL:jan@ut.org\nEND:VCARD"),
        )
        conn.commit()
        conn.close()

        adapter = ContactsAdapter(eds_db_path=eds_db, simulation=False)
        contacts = adapter.list_contacts()
        self.assertEqual(adapter.backend_mode, "eds-sqlite")
        self.assertEqual(contacts[0]["name"], "Jan Testowy")
        self.assertEqual(adapter.resolve_name("+48500600700"), "Jan Testowy")

    def test_ut_history_sqlite_read_draft_overlay_and_delete(self) -> None:
        from backend.adapters.history_store import HistoryStoreAdapter

        ut_db = self.tmp_path / "history.sqlite"
        conn = sqlite3.connect(str(ut_db))
        conn.executescript(
            """
            CREATE TABLE threads (accountId TEXT, threadId TEXT, type INT, lastEventId TEXT, lastEventTimestamp TEXT, unreadCount INT);
            CREATE TABLE thread_participants (accountId TEXT, threadId TEXT, type INT, participantId TEXT);
            CREATE TABLE text_events (accountId TEXT, threadId TEXT, eventId TEXT, senderId TEXT, timestamp TEXT, newEvent INT, message TEXT, messageType INT, messageStatus INT, readTimestamp TEXT, subject TEXT);
            """
        )
        conn.execute("INSERT INTO threads VALUES ('ofono/ofono/account0', 'ut_t1', 0, 'ev2', '2026-12-02T07:00:00Z', 1)")
        conn.execute("INSERT INTO thread_participants VALUES ('ofono/ofono/account0', 'ut_t1', 0, '+48601234567')")
        conn.execute("INSERT INTO text_events VALUES ('ofono/ofono/account0', 'ut_t1', 'ev1', '+48601234567', '2026-12-02T06:58:00Z', 0, 'Hej UT 😊', 0, 0, '', '')")
        conn.execute("INSERT INTO text_events VALUES ('ofono/ofono/account0', 'ut_t1', 'ev2', 'self', '2026-12-02T07:00:00Z', 0, 'Działa! 🚀', 0, 0, '', '')")
        conn.commit()
        conn.close()

        store = HistoryStoreAdapter(
            db_path=self.tmp_path / "meta.sqlite",
            history_sqlite_path=ut_db,
            simulation=False,
            seed_demo=False,
        )
        self.assertEqual(store.backend_mode, "ut-history-sqlite")

        store.upsert_draft("ut_t1", phone_number="+48601234567", text="Roboczy szkic", note="Notatka UT")
        store.update_message_meta("ev1", note="Ważne info", starred=True)

        threads = store.list_threads()
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["draft"], "Roboczy szkic")
        self.assertEqual(threads[0]["messages"][0]["meta"]["note"], "Ważne info")
        self.assertFalse(threads[0]["messages"][0]["is_outgoing"])
        self.assertTrue(threads[0]["messages"][1]["is_outgoing"])

        deleted_msg, resolved_tid = store.delete_message("ev1")
        self.assertTrue(deleted_msg)
        self.assertEqual(resolved_tid, "ut_t1")
        self.assertEqual(len(store.list_threads()[0]["messages"]), 1)

        deleted_th, _ = store.delete_thread("ut_t1")
        self.assertTrue(deleted_th)
        self.assertEqual(len(store.list_threads()), 0)

    def test_ofono_number_sanitization_and_desktop_draft_endpoints(self) -> None:
        from backend.adapters.ofono_sms import sanitize_ofono_sms_number

        self.assertEqual(sanitize_ofono_sms_number("+48 601-234 (567)"), "+48601234567")
        self.assertEqual(sanitize_ofono_sms_number("0048 500 600 700"), "0048500600700")
        with self.assertRaises(ValueError):
            sanitize_ofono_sms_number("   ---   ")

        # Sending SMS with spaces normalizes recipient for oFono
        code, raw = self._req("POST", "/api/v1/sms/send", {"to": "+48 601 234 567", "text": "Test formatowania"})
        self.assertEqual(code, 200)
        sent = json.loads(raw.decode("utf-8"))
        self.assertEqual(sent["phone_number"], "+48601234567")

        # Desktop-compatible PUT /api/v1/sms/drafts and DELETE /api/v1/sms/drafts/{phone}
        code, raw = self._req("PUT", "/api/v1/sms/drafts", {"phone_number": "+48601234567", "text": "Szkic PC"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["text"], "Szkic PC")

        code, raw = self._req("DELETE", "/api/v1/sms/drafts/%2B48601234567")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["text"], "")

    def test_ut_group_mms_text_attachments_and_contact_name_resolution(self) -> None:
        from backend.adapters.history_store import HistoryStoreAdapter

        # Create EDS contacts.db with regular, quoted-printable, and folder_id_phone_list entries
        eds_db = self.tmp_path / "contacts.db"
        econn = sqlite3.connect(str(eds_db))
        econn.executescript(
            """
            CREATE TABLE folder_id (uid TEXT PRIMARY KEY, full_name TEXT, vcard TEXT);
            CREATE TABLE folder_id_phone_list (uid TEXT, value TEXT);
            """
        )
        econn.execute(
            "INSERT INTO folder_id VALUES (?, ?, ?)",
            (
                "u1",
                "Jan Kowalski",
                "BEGIN:VCARD\nVERSION:3.0\nFN:Jan Kowalski\nTEL;TYPE=CELL:+48 515 001 755\nEND:VCARD",
            ),
        )
        econn.execute(
            "INSERT INTO folder_id VALUES (?, ?, ?)",
            (
                "u2",
                "Łukasz Nowak",
                "BEGIN:VCARD\nVERSION:3.0\nFN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:=C5=81ukasz Nowak\nitem1.TEL:728955383\nEND:VCARD",
            ),
        )
        econn.execute(
            "INSERT INTO folder_id VALUES (?, ?, ?)",
            ("u3", "Kasia Zielińska", "BEGIN:VCARD\nVERSION:3.0\nEND:VCARD"),
        )
        econn.execute("INSERT INTO folder_id_phone_list VALUES ('u3', '+48665136643')")
        econn.commit()
        econn.close()

        contacts = ContactsAdapter(eds_db_path=eds_db, simulation=False)
        self.assertEqual(contacts.resolve_name("+48515001755"), "Jan Kowalski")
        self.assertEqual(contacts.resolve_name("+48 728 955 383"), "Łukasz Nowak")
        self.assertEqual(contacts.resolve_name("+48665136643"), "Kasia Zielińska")
        # Alphanumeric sender must not be corrupted
        self.assertEqual(contacts.resolve_name("Alior Bank"), "Alior Bank")

        # Create UT history.sqlite with a group MMS chat whose text lives in text_event_attachments
        ut_dir = self.tmp_path / "history-service"
        att_dir = ut_dir / "attachments" / "grp1"
        att_dir.mkdir(parents=True, exist_ok=True)
        txt_file = att_dir / "text_1.txt"
        txt_file.write_text("Hej ekipa, spotykamy się o 18:00! 🎉", encoding="utf-8")
        smil_file = att_dir / "smil.smil"
        smil_file.write_text("<smil><body><par/></body></smil>", encoding="utf-8")
        img_file = att_dir / "photo.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")

        ut_db = ut_dir / "history.sqlite"
        conn = sqlite3.connect(str(ut_db))
        conn.executescript(
            """
            CREATE TABLE threads (accountId TEXT, threadId TEXT, type INT, lastEventId TEXT, lastEventTimestamp TEXT, unreadCount INT, chatType INT);
            CREATE TABLE thread_participants (accountId TEXT, threadId TEXT, type INT, participantId TEXT, alias TEXT);
            CREATE TABLE text_events (accountId TEXT, threadId TEXT, eventId TEXT, senderId TEXT, timestamp TEXT, newEvent INT, message TEXT, messageType INT, messageStatus INT, readTimestamp TEXT, subject TEXT);
            CREATE TABLE text_event_attachments (accountId TEXT, threadId TEXT, eventId TEXT, attachmentId TEXT, contentType TEXT, filePath TEXT, status INT);
            """
        )
        conn.execute(
            "INSERT INTO threads VALUES ('ofono/ofono/account0', 'mms:group123', 0, 'ev1', '2026-12-02T11:05:00Z', 0, 2)"
        )
        conn.execute(
            "INSERT INTO threads VALUES ('ofono/ofono/account0', '+48665136643', 0, 'ev2', '2026-12-02T10:00:00Z', 0, 1)"
        )
        conn.execute("INSERT INTO thread_participants VALUES ('ofono/ofono/account0', 'mms:group123', 0, '+48515001755', '')")
        conn.execute("INSERT INTO thread_participants VALUES ('ofono/ofono/account0', 'mms:group123', 0, '+48728955383', '')")
        conn.execute("INSERT INTO thread_participants VALUES ('ofono/ofono/account0', 'mms:group123', 0, '+48665136643', '')")
        conn.execute("INSERT INTO thread_participants VALUES ('ofono/ofono/account0', '+48665136643', 0, '+48665136643', '')")
        conn.execute(
            "INSERT INTO text_events VALUES ('ofono/ofono/account0', 'mms:group123', 'ev1', '+48515001755', '2026-12-02T11:05:00Z', 0, '', 1, 0, '', '')"
        )
        conn.execute(
            "INSERT INTO text_events VALUES ('ofono/ofono/account0', '+48665136643', 'ev2', '+48665136643', '2026-12-02T10:00:00Z', 0, 'Ok', 0, 0, '', '')"
        )
        conn.execute(
            "INSERT INTO text_event_attachments VALUES ('ofono/ofono/account0', 'mms:group123', 'ev1', '<smil>', 'application/smil;charset=utf-8', ?, 1)",
            (str(smil_file),),
        )
        conn.execute(
            "INSERT INTO text_event_attachments VALUES ('ofono/ofono/account0', 'mms:group123', 'ev1', '<txt>', 'text/plain;charset=utf-8', ?, 1)",
            (str(txt_file),),
        )
        conn.execute(
            "INSERT INTO text_event_attachments VALUES ('ofono/ofono/account0', 'mms:group123', 'ev1', '<img>', 'image/png', ?, 1)",
            (str(img_file),),
        )
        conn.commit()
        conn.close()

        store = HistoryStoreAdapter(
            db_path=self.tmp_path / "meta_group.sqlite",
            history_sqlite_path=ut_db,
            simulation=False,
            seed_demo=False,
            name_resolver=contacts.build_phone_name_map,
        )
        threads = store.list_threads()
        self.assertEqual(len(threads), 2)

        grp = next(t for t in threads if t["thread_id"] == "mms:group123")
        self.assertTrue(grp["is_group"])
        self.assertEqual(len(grp["participants"]), 3)
        self.assertIn("Jan Kowalski", grp["contact_name"])
        self.assertIn("Łukasz Nowak", grp["contact_name"])
        self.assertEqual(grp["messages"][0]["body"], "Hej ekipa, spotykamy się o 18:00! 🎉")
        self.assertEqual(grp["messages"][0]["sender_name"], "Jan Kowalski")
        # SMIL and text/plain are excluded from binary attachments; PNG remains downloadable
        self.assertEqual(len(grp["messages"][0]["attachments"]), 1)
        att_meta = grp["messages"][0]["attachments"][0]
        self.assertEqual(att_meta["file_name"], "photo.png")
        fetched = store.get_ut_attachment(att_meta["id"])
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched[1], b"\x89PNG\r\n\x1a\nFAKEPNG")

        one_to_one = next(t for t in threads if t["thread_id"] == "+48665136643")
        self.assertFalse(one_to_one["is_group"])
        self.assertEqual(one_to_one["contact_name"], "Kasia Zielińska")


if __name__ == "__main__":
    unittest.main()
