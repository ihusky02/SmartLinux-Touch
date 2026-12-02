"""history-service + local drafts & metadata/notes store for Ubuntu Touch SMS/MMS."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.adapters.dbus_helpers import HAS_DBUS, dbus, dbus_to_python, get_session_bus
from backend.config import default_data_dir


def _normalize_phone_key(phone_number: str) -> str:
    digits = "".join(ch for ch in phone_number if ch.isdigit())
    if len(digits) >= 9:
        return digits[-9:]
    return digits or phone_number.strip().lower()


def _looks_like_phone_number(value: str) -> bool:
    s = value.strip()
    if not s:
        return False
    allowed = set("+0123456789 -().")
    return all(ch in allowed for ch in s) and any(ch.isdigit() for ch in s)


def _make_thread_id(phone_number: str) -> str:
    return f"th_{_normalize_phone_key(phone_number)}"


class HistoryStoreAdapter:
    """Reads/deletes SMS/MMS history via Ubuntu Touch `history-service` or local SQLite store,
    and manages drafts + local thread/message metadata & notes.
    """

    def __init__(
        self,
        db_path: Optional[Path] = None,
        *,
        history_sqlite_path: Optional[Path] = None,
        simulation: Optional[bool] = None,
        seed_demo: bool = True,
        name_resolver: Optional[Callable[[], Dict[str, str]]] = None,
        on_sms_deleted: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_draft_updated: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else (default_data_dir() / "messages_store.sqlite")
        self._ut_history_db = (
            Path(history_sqlite_path)
            if history_sqlite_path is not None
            else (Path.home() / ".local" / "share" / "history-service" / "history.sqlite")
        )
        self._lock = threading.Lock()
        self._name_resolver = name_resolver
        self._on_sms_deleted = on_sms_deleted
        self._on_draft_updated = on_draft_updated
        self._ut_attachment_index: Dict[str, Dict[str, Any]] = {}

        self._bus: Optional[Any] = None
        self._history_dbus: Optional[Any] = None
        self._backend_mode = "local-sqlite"

        self._simulation = simulation
        self._init_local_db(seed_demo=seed_demo)

        if simulation is False or (simulation is None and HAS_DBUS):
            self._try_connect_history_service()

        if self._ut_history_db.is_file() and simulation is not True:
            self._backend_mode = "ut-history-sqlite"

    @property
    def backend_mode(self) -> str:
        return self._backend_mode

    def _connect_local(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_local_db(self, *, seed_demo: bool) -> None:
        with self._lock:
            conn = self._connect_local()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS threads (
                        thread_id TEXT PRIMARY KEY,
                        phone_number TEXT NOT NULL,
                        phone_key TEXT NOT NULL,
                        contact_name TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS messages (
                        id TEXT PRIMARY KEY,
                        thread_id TEXT NOT NULL,
                        phone_number TEXT NOT NULL,
                        body TEXT NOT NULL,
                        is_outgoing INTEGER NOT NULL,
                        timestamp TEXT NOT NULL,
                        attachments_json TEXT NOT NULL DEFAULT '[]',
                        message_type TEXT NOT NULL DEFAULT 'sms',
                        subject TEXT NOT NULL DEFAULT '',
                        FOREIGN KEY(thread_id) REFERENCES threads(thread_id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS thread_metadata (
                        thread_id TEXT PRIMARY KEY,
                        phone_number TEXT NOT NULL,
                        draft_text TEXT NOT NULL DEFAULT '',
                        note TEXT NOT NULL DEFAULT '',
                        pinned INTEGER NOT NULL DEFAULT 0,
                        tags_json TEXT NOT NULL DEFAULT '[]',
                        custom_label TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS message_metadata (
                        message_id TEXT PRIMARY KEY,
                        note TEXT NOT NULL DEFAULT '',
                        starred INTEGER NOT NULL DEFAULT 0,
                        tags_json TEXT NOT NULL DEFAULT '[]',
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                count = conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
                has_real_ut_db = self._simulation is not True and self._ut_history_db.is_file()
                if seed_demo and count == 0 and not has_real_ut_db:
                    self._seed_initial_threads(conn)
                conn.commit()
            finally:
                conn.close()

    def _seed_initial_threads(self, conn: sqlite3.Connection) -> None:
        now = datetime.now(timezone.utc)
        t1_id = _make_thread_id("+48 601 234 567")
        t2_id = _make_thread_id("+48 690 888 111")
        conn.execute(
            "INSERT INTO threads (thread_id, phone_number, phone_key, contact_name, updated_at) VALUES (?, ?, ?, ?, ?)",
            (t1_id, "+48 601 234 567", _normalize_phone_key("+48 601 234 567"), "Anna Kowalska", (now - timedelta(minutes=15)).isoformat()),
        )
        conn.execute(
            "INSERT INTO threads (thread_id, phone_number, phone_key, contact_name, updated_at) VALUES (?, ?, ?, ?, ?)",
            (t2_id, "+48 690 888 111", _normalize_phone_key("+48 690 888 111"), "Marek Nowak", (now - timedelta(hours=2)).isoformat()),
        )
        rows = [
            ("m1", t1_id, "+48 601 234 567", "Cześć! Testujesz już Smart-Linux?", 0, (now - timedelta(minutes=18)).isoformat(), "[]", "sms", ""),
            ("m2", t1_id, "+48 601 234 567", "Tak! Moduły SMS, MMS, Połączenia i Emoji działają super 😊", 1, (now - timedelta(minutes=15)).isoformat(), "[]", "sms", ""),
            ("m3", t2_id, "+48 690 888 111", "Ubuntu Touch 24.04 Lomiri gotowy do testów 🚀", 0, (now - timedelta(hours=2)).isoformat(), "[]", "sms", ""),
        ]
        conn.executemany(
            "INSERT INTO messages (id, thread_id, phone_number, body, is_outgoing, timestamp, attachments_json, message_type, subject) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    def _try_connect_history_service(self) -> None:
        bus = get_session_bus()
        if bus is None or dbus is None:
            return
        for service, path, iface in (
            ("com.lomiri.HistoryService", "/com/lomiri/HistoryService", "com.lomiri.HistoryService"),
            ("com.canonical.HistoryService", "/com/canonical/HistoryService", "com.canonical.HistoryService"),
        ):
            try:
                if bus.name_has_owner(service):
                    self._bus = bus
                    self._history_dbus = dbus.Interface(bus.get_object(service, path), iface)
                    self._backend_mode = "history-service-dbus"
                    return
            except Exception:
                continue

    def _resolve_thread_id(self, conn: sqlite3.Connection, thread_or_phone: str) -> Optional[str]:
        row = conn.execute("SELECT thread_id FROM threads WHERE thread_id = ?", (thread_or_phone,)).fetchone()
        if row is not None:
            return str(row["thread_id"])
        key = _normalize_phone_key(thread_or_phone)
        row = conn.execute("SELECT thread_id FROM threads WHERE phone_key = ?", (key,)).fetchone()
        if row is not None:
            return str(row["thread_id"])
        meta_row = conn.execute("SELECT thread_id FROM thread_metadata WHERE thread_id = ?", (thread_or_phone,)).fetchone()
        if meta_row is not None:
            return str(meta_row["thread_id"])
        return None

    def _canonical_thread_id(self, conn: sqlite3.Connection, thread_or_phone: str) -> str:
        resolved = self._resolve_thread_id(conn, thread_or_phone)
        if resolved is not None:
            return resolved
        if _looks_like_phone_number(thread_or_phone):
            return _make_thread_id(thread_or_phone)
        return thread_or_phone

    def _get_phone_name_map(self) -> Dict[str, str]:
        if self._name_resolver is None:
            return {}
        try:
            return dict(self._name_resolver() or {})
        except Exception:
            return {}

    @staticmethod
    def _resolve_contact_label(phone: str, name_map: Dict[str, str], alias: str = "") -> str:
        s = phone.strip()
        if not s:
            return alias.strip() or ""
        if not any(ch.isalpha() for ch in s):
            digits = "".join(ch for ch in s if ch.isdigit())
            if len(digits) >= 6:
                key = digits[-9:] if len(digits) >= 9 else digits
                if key in name_map:
                    return name_map[key]
        if alias and alias.strip() and alias.strip() != s:
            return alias.strip()
        return s

    @staticmethod
    def _read_text_attachment(file_path: str, content_type: str) -> str:
        p = Path(file_path)
        if not file_path or not p.is_file():
            return ""
        try:
            raw = p.read_bytes()[: 1024 * 1024]
        except OSError:
            return ""
        charset = "utf-8"
        m = re.search(r"charset\s*=\s*([^\s;\"']+)", content_type or "", flags=re.IGNORECASE)
        if m:
            charset = m.group(1).strip()
        for enc in (charset, "utf-8", "cp1250", "latin-1"):
            try:
                return raw.decode(enc).strip()
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode("utf-8", errors="replace").strip()

    def get_ut_attachment(self, attachment_id: str) -> Optional[Tuple[Dict[str, Any], bytes]]:
        with self._lock:
            meta = self._ut_attachment_index.get(attachment_id)
        if meta is None:
            # Refresh index once if daemon just started and client asked for an attachment
            self._read_ut_sqlite_threads()
            with self._lock:
                meta = self._ut_attachment_index.get(attachment_id)
        if meta is None:
            return None
        fp = Path(meta["file_path"])
        if not fp.is_file():
            return None
        try:
            return dict(meta), fp.read_bytes()
        except OSError:
            return None

    def _read_ut_sqlite_threads(self) -> Optional[List[Dict[str, Any]]]:
        if self._simulation is True or not self._ut_history_db.is_file():
            return None
        name_map = self._get_phone_name_map()
        attachments_root = (self._ut_history_db.parent / "attachments").resolve()
        new_att_index: Dict[str, Dict[str, Any]] = {}
        try:
            conn = sqlite3.connect(f"file:{self._ut_history_db}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                thread_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(threads)")}
                part_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(thread_participants)")}
                has_chat_type = "chatType" in thread_cols
                has_alias = "alias" in part_cols
                has_attachments_table = "text_event_attachments" in tables
                has_room_info = "chat_room_info" in tables

                room_titles: Dict[str, str] = {}
                if has_room_info:
                    try:
                        for rr in conn.execute("SELECT threadId, title, roomName FROM chat_room_info"):
                            title = str(rr["title"] or rr["roomName"] or "").strip()
                            if title:
                                room_titles[str(rr["threadId"])] = title
                    except sqlite3.OperationalError:
                        pass

                # Pre-load all attachments indexed by (threadId, eventId)
                att_by_event: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
                if has_attachments_table:
                    try:
                        for ar in conn.execute(
                            "SELECT threadId, eventId, attachmentId, contentType, filePath, status FROM text_event_attachments"
                        ):
                            key = (str(ar["threadId"]), str(ar["eventId"]))
                            att_by_event.setdefault(key, []).append(
                                {
                                    "attachmentId": str(ar["attachmentId"] or ""),
                                    "contentType": str(ar["contentType"] or ""),
                                    "filePath": str(ar["filePath"] or ""),
                                    "status": int(ar["status"] or 0),
                                }
                            )
                    except sqlite3.OperationalError:
                        pass

                select_cols = "accountId, threadId, lastEventTimestamp, unreadCount"
                if has_chat_type:
                    select_cols += ", chatType"
                try:
                    threads_rows = conn.execute(
                        f"SELECT {select_cols} FROM threads WHERE type = 0 ORDER BY lastEventTimestamp DESC"
                    ).fetchall()
                except sqlite3.OperationalError:
                    threads_rows = conn.execute(
                        f"SELECT {select_cols} FROM threads ORDER BY lastEventTimestamp DESC"
                    ).fetchall()

                result: List[Dict[str, Any]] = []
                for tr in threads_rows:
                    tid = str(tr["threadId"])
                    chat_type = int(tr["chatType"] or 0) if has_chat_type else 0
                    part_query = (
                        "SELECT participantId, alias FROM thread_participants WHERE threadId = ?"
                        if has_alias
                        else "SELECT participantId FROM thread_participants WHERE threadId = ?"
                    )
                    part_rows = conn.execute(part_query, (tid,)).fetchall()
                    participants: List[str] = []
                    participant_aliases: Dict[str, str] = {}
                    for pr in part_rows:
                        pid = str(pr["participantId"] or "").strip()
                        if not pid or pid == "self":
                            continue
                        if pid not in participants:
                            participants.append(pid)
                        if has_alias and pr["alias"]:
                            participant_aliases[pid] = str(pr["alias"]).strip()

                    is_group = (chat_type == 2) or tid.startswith("mms:") or (len(participants) > 1)
                    participant_names = [
                        self._resolve_contact_label(p, name_map, participant_aliases.get(p, ""))
                        for p in participants
                    ]

                    if is_group:
                        phone = participants[0] if participants else tid
                        if tid in room_titles:
                            contact_name = room_titles[tid]
                        elif participant_names:
                            head = ", ".join(participant_names[:3])
                            extra = len(participant_names) - 3
                            contact_name = f"{head} (+{extra})" if extra > 0 else head
                        else:
                            contact_name = f"Czat grupowy ({tid})"
                    else:
                        phone = participants[0] if participants else tid
                        contact_name = (
                            participant_names[0]
                            if participant_names
                            else self._resolve_contact_label(phone, name_map)
                        )

                    events = conn.execute(
                        "SELECT eventId, senderId, timestamp, message, subject FROM text_events WHERE threadId = ? ORDER BY timestamp ASC",
                        (tid,),
                    ).fetchall()
                    msgs: List[Dict[str, Any]] = []
                    for ev in events:
                        ev_id = str(ev["eventId"])
                        raw_sender = str(ev["senderId"] or "")
                        is_out = raw_sender == "self"
                        sender_id = "" if is_out else raw_sender
                        sender_name = (
                            ""
                            if is_out
                            else self._resolve_contact_label(
                                raw_sender, name_map, participant_aliases.get(raw_sender, "")
                            )
                        )
                        body_parts: List[str] = []
                        raw_msg = str(ev["message"] or "").strip()
                        if raw_msg:
                            body_parts.append(raw_msg)
                        subject = str(ev["subject"] or "").strip()

                        msg_attachments: List[Dict[str, Any]] = []
                        for att in att_by_event.get((tid, ev_id), []):
                            ctype = att["contentType"].strip()
                            ctype_base = ctype.split(";", 1)[0].strip().lower()
                            fpath = att["filePath"].strip()
                            if ctype_base == "application/smil" or ctype_base.endswith("+smil"):
                                continue
                            if ctype_base == "text/plain":
                                txt = self._read_text_attachment(fpath, ctype)
                                if txt and txt not in body_parts:
                                    body_parts.append(txt)
                                continue

                            # Binary media attachment (image/video/audio/file)
                            fp = Path(fpath) if fpath else None
                            if fp is not None and fp.is_file():
                                try:
                                    resolved_fp = fp.resolve()
                                    if attachments_root.exists() and attachments_root not in resolved_fp.parents and resolved_fp != attachments_root:
                                        continue
                                    att_id = f"utatt_{hashlib.sha256(str(resolved_fp).encode('utf-8')).hexdigest()[:16]}"
                                    fname = resolved_fp.name or att["attachmentId"].strip("<>") or "attachment"
                                    mime = ctype_base or (mimetypes.guess_type(fname)[0] or "application/octet-stream")
                                    size = resolved_fp.stat().st_size
                                    meta = {
                                        "attachment_id": att_id,
                                        "file_name": fname,
                                        "mime_type": mime,
                                        "size_bytes": size,
                                        "file_path": str(resolved_fp),
                                        "download_url": f"/api/v1/sms/attachments/{att_id}",
                                    }
                                    new_att_index[att_id] = meta
                                    msg_attachments.append(
                                        {
                                            "id": att_id,
                                            "file_name": fname,
                                            "mime_type": mime,
                                            "size_bytes": size,
                                            "download_url": meta["download_url"],
                                        }
                                    )
                                except OSError:
                                    continue

                        body = "\n".join(body_parts).strip()
                        msgs.append(
                            {
                                "id": ev_id,
                                "thread_id": tid,
                                "phone_number": phone,
                                "sender_id": sender_id,
                                "sender_name": sender_name,
                                "body": body,
                                "is_outgoing": is_out,
                                "timestamp": str(ev["timestamp"] or ""),
                                "subject": subject,
                                "attachments": msg_attachments,
                            }
                        )

                    preview = ""
                    if msgs:
                        last = msgs[-1]
                        if last["attachments"]:
                            base_prev = f"📎 {last['body']}" if last["body"] else f"📎 {last['attachments'][0].get('file_name', 'MMS')}"
                        elif last["body"]:
                            base_prev = last["body"]
                        elif last["subject"]:
                            base_prev = last["subject"]
                        else:
                            base_prev = "[MMS]"
                        if is_group and not last["is_outgoing"] and last.get("sender_name"):
                            preview = f"{last['sender_name']}: {base_prev}"
                        else:
                            preview = base_prev

                    result.append(
                        {
                            "thread_id": tid,
                            "phone_number": phone,
                            "contact_name": contact_name,
                            "is_group": is_group,
                            "participants": participants,
                            "participant_names": participant_names,
                            "unread_count": int(tr["unreadCount"] or 0),
                            "last_message_preview": preview,
                            "updated_at": str(tr["lastEventTimestamp"] or ""),
                            "messages_count": len(msgs),
                            "messages": msgs,
                        }
                    )

                with self._lock:
                    self._ut_attachment_index.update(new_att_index)
                return result
            finally:
                conn.close()
        except Exception:
            return None

    def _load_thread_meta_map(self, conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
        rows = conn.execute("SELECT * FROM thread_metadata").fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            out[str(r["thread_id"])] = {
                "thread_id": str(r["thread_id"]),
                "phone_number": str(r["phone_number"]),
                "text": str(r["draft_text"]),
                "note": str(r["note"]),
                "pinned": bool(r["pinned"]),
                "tags": json.loads(str(r["tags_json"] or "[]")),
                "custom_label": str(r["custom_label"]),
                "updated_at": str(r["updated_at"]),
            }
        return out

    def _load_msg_meta_map(self, conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
        rows = conn.execute("SELECT * FROM message_metadata").fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            out[str(r["message_id"])] = {
                "note": str(r["note"]),
                "starred": bool(r["starred"]),
                "tags": json.loads(str(r["tags_json"] or "[]")),
                "updated_at": str(r["updated_at"]),
            }
        return out

    def list_threads(self, query: str = "") -> List[Dict[str, Any]]:
        ut_threads = self._read_ut_sqlite_threads()
        with self._lock:
            conn = self._connect_local()
            try:
                meta_map = self._load_thread_meta_map(conn)
                msg_meta_map = self._load_msg_meta_map(conn)

                if ut_threads is not None:
                    threads = ut_threads
                    # Merge messages sent/received via SmartLinux daemon that may not yet be in UT history.sqlite
                    demo_ids = {"m1", "m2", "m3"}
                    by_tid: Dict[str, Dict[str, Any]] = {str(t.get("thread_id", "")): t for t in threads}
                    by_key: Dict[str, Dict[str, Any]] = {
                        _normalize_phone_key(str(t.get("phone_number", ""))): t
                        for t in threads
                        if not t.get("is_group")
                    }
                    name_map = self._get_phone_name_map()
                    local_msgs = conn.execute(
                        "SELECT m.*, t.contact_name FROM messages m LEFT JOIN threads t ON m.thread_id = t.thread_id ORDER BY m.timestamp ASC"
                    ).fetchall()
                    for mr in local_msgs:
                        mid = str(mr["id"])
                        if mid in demo_ids:
                            continue
                        local_tid = str(mr["thread_id"])
                        phone = str(mr["phone_number"])
                        pkey = _normalize_phone_key(phone)
                        atts = json.loads(str(mr["attachments_json"] or "[]"))
                        m_item = {
                            "id": mid,
                            "thread_id": local_tid,
                            "phone_number": phone,
                            "sender_id": "" if bool(mr["is_outgoing"]) else phone,
                            "sender_name": "" if bool(mr["is_outgoing"]) else self._resolve_contact_label(phone, name_map),
                            "body": str(mr["body"]),
                            "is_outgoing": bool(mr["is_outgoing"]),
                            "timestamp": str(mr["timestamp"]),
                            "attachments": atts,
                            "message_type": str(mr["message_type"]),
                            "subject": str(mr["subject"]),
                        }
                        if mid in msg_meta_map:
                            m_item["meta"] = msg_meta_map[mid]

                        target = by_tid.get(local_tid) or by_key.get(pkey)
                        if target is None:
                            resolved_cname = self._resolve_contact_label(phone, name_map, str(mr["contact_name"] or ""))
                            target = {
                                "thread_id": local_tid,
                                "phone_number": phone,
                                "contact_name": resolved_cname,
                                "is_group": False,
                                "participants": [phone],
                                "participant_names": [resolved_cname],
                                "unread_count": 0,
                                "last_message_preview": m_item["body"],
                                "updated_at": m_item["timestamp"],
                                "messages_count": 0,
                                "messages": [],
                            }
                            threads.append(target)
                            by_tid[local_tid] = target
                            by_key[pkey] = target

                        existing_msgs = target.setdefault("messages", [])
                        dup = any(
                            str(em.get("id")) == mid
                            or (
                                bool(em.get("is_outgoing")) == m_item["is_outgoing"]
                                and str(em.get("body", "")) == m_item["body"]
                                and str(em.get("timestamp", ""))[:16] == m_item["timestamp"][:16]
                            )
                            for em in existing_msgs
                        )
                        if not dup:
                            existing_msgs.append(m_item)
                            existing_msgs.sort(key=lambda item: str(item.get("timestamp", "")))
                            target["messages_count"] = len(existing_msgs)
                            last = existing_msgs[-1]
                            target["last_message_preview"] = last["body"] or target.get("last_message_preview", "")
                            if str(last.get("timestamp", "")) > str(target.get("updated_at", "")):
                                target["updated_at"] = str(last.get("timestamp", ""))
                else:
                    t_rows = conn.execute("SELECT * FROM threads ORDER BY updated_at DESC").fetchall()
                    threads = []
                    for tr in t_rows:
                        tid = str(tr["thread_id"])
                        m_rows = conn.execute(
                            "SELECT * FROM messages WHERE thread_id = ? ORDER BY timestamp ASC",
                            (tid,),
                        ).fetchall()
                        msgs = []
                        for mr in m_rows:
                            mid = str(mr["id"])
                            atts = json.loads(str(mr["attachments_json"] or "[]"))
                            m_item = {
                                "id": mid,
                                "thread_id": tid,
                                "phone_number": str(mr["phone_number"]),
                                "body": str(mr["body"]),
                                "is_outgoing": bool(mr["is_outgoing"]),
                                "timestamp": str(mr["timestamp"]),
                                "attachments": atts,
                                "message_type": str(mr["message_type"]),
                                "subject": str(mr["subject"]),
                            }
                            if mid in msg_meta_map:
                                m_item["meta"] = msg_meta_map[mid]
                            msgs.append(m_item)

                        preview = ""
                        if msgs:
                            last = msgs[-1]
                            if last["attachments"]:
                                preview = f"📎 {last['body']}" if last["body"] else f"📎 {last['attachments'][0].get('file_name', 'MMS')}"
                            else:
                                preview = last["body"]

                        threads.append(
                            {
                                "thread_id": tid,
                                "phone_number": str(tr["phone_number"]),
                                "contact_name": str(tr["contact_name"]),
                                "unread_count": 0,
                                "last_message_preview": preview,
                                "updated_at": str(tr["updated_at"]),
                                "messages_count": len(msgs),
                                "messages": msgs,
                            }
                        )

                meta_by_phone = {
                    _normalize_phone_key(m["phone_number"]): m
                    for m in meta_map.values()
                    if m.get("phone_number")
                }
                for th in threads:
                    for m in th.get("messages", []):
                        mid = str(m.get("id", ""))
                        if mid in msg_meta_map and "meta" not in m:
                            m["meta"] = msg_meta_map[mid]
                    meta = meta_map.get(th["thread_id"]) or meta_by_phone.get(
                        _normalize_phone_key(str(th.get("phone_number", "")))
                    )
                    th["draft"] = meta["text"] if meta else ""
                    th["note"] = meta["note"] if meta else ""
                    th["pinned"] = meta["pinned"] if meta else False
                    th["tags"] = meta["tags"] if meta else []
                    th["custom_label"] = meta["custom_label"] if meta else ""

                threads.sort(key=lambda t: (bool(t.get("pinned")), str(t.get("updated_at", ""))), reverse=True)
            finally:
                conn.close()

        q = query.strip().lower()
        if not q:
            return threads
        return [
            t
            for t in threads
            if q in t["contact_name"].lower()
            or q in t["phone_number"].lower()
            or q in t["last_message_preview"].lower()
            or q in t.get("draft", "").lower()
            or q in t.get("note", "").lower()
        ]

    def get_thread_messages(self, thread_or_phone: str, *, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        threads = self.list_threads()
        norm = _normalize_phone_key(thread_or_phone)
        target = next(
            (t for t in threads if t["thread_id"] == thread_or_phone or _normalize_phone_key(t["phone_number"]) == norm),
            None,
        )
        if target is None:
            return {
                "thread_id": _make_thread_id(thread_or_phone),
                "phone_number": thread_or_phone,
                "messages": [],
                "total": 0,
                "limit": limit,
                "offset": offset,
            }
        all_msgs = target.get("messages", [])
        sliced = all_msgs[offset : offset + limit] if limit > 0 else all_msgs[offset:]
        return {
            "thread_id": target["thread_id"],
            "phone_number": target["phone_number"],
            "contact_name": target["contact_name"],
            "draft": target.get("draft", ""),
            "note": target.get("note", ""),
            "pinned": target.get("pinned", False),
            "tags": target.get("tags", []),
            "total": len(all_msgs),
            "limit": limit,
            "offset": offset,
            "messages": sliced,
        }

    def record_message(
        self,
        *,
        phone_number: str,
        body: str,
        is_outgoing: bool,
        contact_name: str = "",
        message_id: Optional[str] = None,
        timestamp: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        message_type: str = "sms",
        subject: str = "",
        clear_draft: bool = True,
    ) -> Dict[str, Any]:
        cleaned_phone = phone_number.strip()
        phone_key = _normalize_phone_key(cleaned_phone)
        ts = timestamp or datetime.now(timezone.utc).isoformat()
        mid = message_id or f"msg_{uuid.uuid4().hex[:10]}"
        atts = attachments or []

        with self._lock:
            conn = self._connect_local()
            try:
                row = conn.execute("SELECT thread_id, contact_name FROM threads WHERE phone_key = ?", (phone_key,)).fetchone()
                if row is not None:
                    tid = str(row["thread_id"])
                    resolved_name = contact_name or str(row["contact_name"])
                    conn.execute(
                        "UPDATE threads SET updated_at = ?, contact_name = ? WHERE thread_id = ?",
                        (ts, resolved_name, tid),
                    )
                else:
                    tid = _make_thread_id(cleaned_phone)
                    resolved_name = contact_name or cleaned_phone
                    conn.execute(
                        "INSERT INTO threads (thread_id, phone_number, phone_key, contact_name, updated_at) VALUES (?, ?, ?, ?, ?)",
                        (tid, cleaned_phone, phone_key, resolved_name, ts),
                    )

                conn.execute(
                    "INSERT OR REPLACE INTO messages (id, thread_id, phone_number, body, is_outgoing, timestamp, attachments_json, message_type, subject) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        mid,
                        tid,
                        cleaned_phone,
                        body,
                        1 if is_outgoing else 0,
                        ts,
                        json.dumps(atts, ensure_ascii=False),
                        message_type,
                        subject,
                    ),
                )
                if clear_draft and is_outgoing:
                    conn.execute(
                        "UPDATE thread_metadata SET draft_text = '', updated_at = ? WHERE thread_id = ?",
                        (ts, tid),
                    )
                conn.commit()
            finally:
                conn.close()

        return {
            "id": mid,
            "thread_id": tid,
            "phone_number": cleaned_phone,
            "contact_name": resolved_name,
            "body": body,
            "is_outgoing": is_outgoing,
            "timestamp": ts,
            "attachments": atts,
            "message_type": message_type,
            "subject": subject,
        }

    def delete_message(self, message_id: str) -> Tuple[bool, str]:
        ut_deleted = False
        ut_tid = ""
        if self._simulation is not True and self._ut_history_db.is_file():
            try:
                ut_conn = sqlite3.connect(str(self._ut_history_db))
                row = ut_conn.execute("SELECT threadId FROM text_events WHERE eventId = ?", (message_id,)).fetchone()
                if row is not None:
                    ut_tid = str(row[0])
                ut_conn.execute("DELETE FROM text_events WHERE eventId = ?", (message_id,))
                ut_deleted = ut_conn.total_changes > 0
                ut_conn.commit()
                ut_conn.close()
            except Exception:
                pass

        thread_id = ut_tid
        deleted = ut_deleted
        with self._lock:
            conn = self._connect_local()
            try:
                row = conn.execute("SELECT thread_id FROM messages WHERE id = ?", (message_id,)).fetchone()
                if row is not None:
                    thread_id = str(row["thread_id"])
                    conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
                    deleted = True
                conn.execute("DELETE FROM message_metadata WHERE message_id = ?", (message_id,))
                conn.commit()
            finally:
                conn.close()

        if deleted and self._on_sms_deleted is not None:
            self._on_sms_deleted({"message_id": message_id, "thread_id": thread_id, "scope": "message"})
        return deleted, thread_id

    def delete_thread(self, thread_or_phone: str) -> Tuple[bool, str]:
        ut_deleted = False
        resolved_tid = thread_or_phone
        if self._simulation is not True and self._ut_history_db.is_file():
            try:
                ut_conn = sqlite3.connect(str(self._ut_history_db))
                norm_key = _normalize_phone_key(thread_or_phone)
                matching_tids = [thread_or_phone]
                for p_row in ut_conn.execute("SELECT DISTINCT threadId, participantId FROM thread_participants").fetchall():
                    if str(p_row[0]) == thread_or_phone or _normalize_phone_key(str(p_row[1])) == norm_key:
                        if str(p_row[0]) not in matching_tids:
                            matching_tids.append(str(p_row[0]))
                for mtid in matching_tids:
                    ut_conn.execute("DELETE FROM text_events WHERE threadId = ?", (mtid,))
                    ut_conn.execute("DELETE FROM thread_participants WHERE threadId = ?", (mtid,))
                    ut_conn.execute("DELETE FROM threads WHERE threadId = ?", (mtid,))
                    if ut_conn.total_changes > 0:
                        ut_deleted = True
                        resolved_tid = mtid
                ut_conn.commit()
                ut_conn.close()
            except Exception:
                pass

        deleted = ut_deleted
        with self._lock:
            conn = self._connect_local()
            try:
                tid = self._resolve_thread_id(conn, thread_or_phone)
                if tid is not None:
                    resolved_tid = tid
                    conn.execute("DELETE FROM messages WHERE thread_id = ?", (tid,))
                    conn.execute("DELETE FROM threads WHERE thread_id = ?", (tid,))
                    deleted = True
                conn.execute("DELETE FROM thread_metadata WHERE thread_id = ?", (resolved_tid,))
                conn.commit()
            finally:
                conn.close()

        if deleted and self._on_sms_deleted is not None:
            self._on_sms_deleted({"thread_id": resolved_tid, "scope": "thread"})
        return deleted, resolved_tid

    # ------------------------------------------------------------------
    # Drafts & local thread / message metadata & notes
    # ------------------------------------------------------------------
    def list_drafts(self) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect_local()
            try:
                return list(self._load_thread_meta_map(conn).values())
            finally:
                conn.close()

    def get_draft(self, thread_or_phone: str) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect_local()
            try:
                tid = self._canonical_thread_id(conn, thread_or_phone)
                row = conn.execute("SELECT * FROM thread_metadata WHERE thread_id = ?", (tid,)).fetchone()
                if row is None:
                    return {
                        "thread_id": tid,
                        "phone_number": thread_or_phone,
                        "text": "",
                        "note": "",
                        "pinned": False,
                        "tags": [],
                        "custom_label": "",
                        "updated_at": "",
                    }
                return {
                    "thread_id": str(row["thread_id"]),
                    "phone_number": str(row["phone_number"]),
                    "text": str(row["draft_text"]),
                    "note": str(row["note"]),
                    "pinned": bool(row["pinned"]),
                    "tags": json.loads(str(row["tags_json"] or "[]")),
                    "custom_label": str(row["custom_label"]),
                    "updated_at": str(row["updated_at"]),
                }
            finally:
                conn.close()

    def upsert_draft(
        self,
        thread_or_phone: str,
        *,
        phone_number: Optional[str] = None,
        text: Optional[str] = None,
        note: Optional[str] = None,
        pinned: Optional[bool] = None,
        tags: Optional[List[str]] = None,
        custom_label: Optional[str] = None,
    ) -> Dict[str, Any]:
        ts = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect_local()
            try:
                tid = self._canonical_thread_id(conn, thread_or_phone)
                existing = conn.execute("SELECT * FROM thread_metadata WHERE thread_id = ?", (tid,)).fetchone()
                t_row = conn.execute("SELECT phone_number FROM threads WHERE thread_id = ?", (tid,)).fetchone()

                resolved_phone = phone_number or (str(t_row["phone_number"]) if t_row else (str(existing["phone_number"]) if existing else thread_or_phone))
                new_text = str(text) if text is not None else (str(existing["draft_text"]) if existing else "")
                new_note = str(note) if note is not None else (str(existing["note"]) if existing else "")
                new_pinned = bool(pinned) if pinned is not None else (bool(existing["pinned"]) if existing else False)
                new_tags = [str(x) for x in tags] if tags is not None else (json.loads(str(existing["tags_json"])) if existing else [])
                new_label = str(custom_label) if custom_label is not None else (str(existing["custom_label"]) if existing else "")

                conn.execute(
                    """
                    INSERT OR REPLACE INTO thread_metadata
                    (thread_id, phone_number, draft_text, note, pinned, tags_json, custom_label, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        resolved_phone,
                        new_text,
                        new_note,
                        1 if new_pinned else 0,
                        json.dumps(new_tags, ensure_ascii=False),
                        new_label,
                        ts,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

        result = {
            "thread_id": tid,
            "phone_number": resolved_phone,
            "text": new_text,
            "note": new_note,
            "pinned": new_pinned,
            "tags": new_tags,
            "custom_label": new_label,
            "updated_at": ts,
        }
        if self._on_draft_updated is not None:
            self._on_draft_updated(result)
        return result

    def delete_draft(self, thread_or_phone: str) -> Dict[str, Any]:
        ts = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect_local()
            try:
                tid = self._canonical_thread_id(conn, thread_or_phone)
                conn.execute(
                    "UPDATE thread_metadata SET draft_text = '', updated_at = ? WHERE thread_id = ?",
                    (ts, tid),
                )
                conn.commit()
            finally:
                conn.close()

        result = {"thread_id": tid, "text": "", "cleared": True, "updated_at": ts}
        if self._on_draft_updated is not None:
            self._on_draft_updated(result)
        return result

    def update_message_meta(
        self,
        message_id: str,
        *,
        note: Optional[str] = None,
        starred: Optional[bool] = None,
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        ts = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect_local()
            try:
                existing = conn.execute("SELECT * FROM message_metadata WHERE message_id = ?", (message_id,)).fetchone()
                new_note = str(note) if note is not None else (str(existing["note"]) if existing else "")
                new_starred = bool(starred) if starred is not None else (bool(existing["starred"]) if existing else False)
                new_tags = [str(x) for x in tags] if tags is not None else (json.loads(str(existing["tags_json"])) if existing else [])
                conn.execute(
                    "INSERT OR REPLACE INTO message_metadata (message_id, note, starred, tags_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (message_id, new_note, 1 if new_starred else 0, json.dumps(new_tags, ensure_ascii=False), ts),
                )
                conn.commit()
            finally:
                conn.close()

        return {
            "message_id": message_id,
            "note": new_note,
            "starred": new_starred,
            "tags": new_tags,
            "updated_at": ts,
        }
