"""nuntium MMS D-Bus adapter with 15 MB attachment validation and local attachment store."""

from __future__ import annotations

import base64
import mimetypes
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.adapters.dbus_helpers import HAS_DBUS, dbus, dbus_to_python, get_session_bus
from backend.adapters.ofono_sms import sanitize_ofono_sms_number
from backend.config import default_data_dir

MAX_MMS_ATTACHMENT_BYTES = 15 * 1024 * 1024


def _safe_filename(name: str) -> str:
    base = Path(name).name
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "_", base)
    return cleaned or f"attachment_{uuid.uuid4().hex[:6]}.bin"


class NuntiumMmsAdapter:
    """Handles sending and receiving MMS messages via `org.ofono.mms` (`nuntium`) or simulation."""

    def __init__(
        self,
        attachments_dir: Optional[Path] = None,
        *,
        simulation: Optional[bool] = None,
        seed_demo: bool = True,
        on_mms_received: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_mms_sent: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._attachments_dir = (
            Path(attachments_dir) if attachments_dir is not None else (default_data_dir() / "mms_attachments")
        )
        self._attachments_dir.mkdir(parents=True, exist_ok=True)
        self._on_mms_received = on_mms_received
        self._on_mms_sent = on_mms_sent
        self._lock = threading.Lock()

        self._bus: Optional[Any] = None
        self._mms_service: Optional[Any] = None
        self._backend_mode = "simulation"
        self._messages: List[Dict[str, Any]] = []
        self._attachment_index: Dict[str, Dict[str, Any]] = {}

        if seed_demo:
            self._messages.append(
                {
                    "id": "mms1",
                    "recipients": ["+48 601 234 567"],
                    "subject": "Zrzut ekranu Smart-Linux",
                    "body": "Przykładowy MMS testowy w module MMS 🚀",
                    "attachments": [],
                    "is_outgoing": True,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )

        if simulation is False or (simulation is None and HAS_DBUS):
            self._try_connect_nuntium()

    @property
    def backend_mode(self) -> str:
        return self._backend_mode

    def _try_connect_nuntium(self) -> None:
        bus = get_session_bus()
        if bus is None or dbus is None:
            return
        try:
            if not bus.name_has_owner("org.ofono.mms"):
                return
            mgr = dbus.Interface(bus.get_object("org.ofono.mms", "/"), "org.ofono.mms.Manager")
            services = dbus_to_python(mgr.GetServices())
            if not services:
                return
            service_path, _props = services[0]
            self._bus = bus
            self._mms_service = dbus.Interface(
                bus.get_object("org.ofono.mms", service_path),
                "org.ofono.mms.Service",
            )
            self._backend_mode = "nuntium-dbus"
            bus.add_signal_receiver(
                self._on_dbus_mms_added,
                dbus_interface="org.ofono.mms.Service",
                signal_name="MessageAdded",
                bus_name="org.ofono.mms",
                path=service_path,
            )
        except Exception:
            self._mms_service = None
            self._backend_mode = "simulation"

    def _on_dbus_mms_added(self, msg_path: Any, props: Any) -> None:
        parsed = dbus_to_python(props) or {}
        if str(parsed.get("Status", "")).lower() != "received":
            return
        sender = str(parsed.get("Sender", "") or "Unknown")
        subject = str(parsed.get("Subject", "") or "")
        body_parts: List[str] = []
        attachments: List[Dict[str, Any]] = []
        for idx, att in enumerate(parsed.get("Attachments") or []):
            if isinstance(att, (list, tuple)) and len(att) >= 3:
                cid, mime, file_path = str(att[0]), str(att[1]), str(att[2])
                if mime.startswith("text/plain") and Path(file_path).is_file():
                    body_parts.append(Path(file_path).read_text(encoding="utf-8", errors="replace"))
                elif Path(file_path).is_file():
                    raw = Path(file_path).read_bytes()
                    attachments.append(self.store_attachment_bytes(Path(file_path).name or f"part_{idx}", mime, raw))

        mms = {
            "id": str(msg_path).rsplit("/", 1)[-1] or f"mms_{uuid.uuid4().hex[:8]}",
            "recipients": [sender],
            "subject": subject,
            "body": "\n".join(body_parts),
            "attachments": attachments,
            "is_outgoing": False,
            "timestamp": str(parsed.get("Date") or datetime.now(timezone.utc).isoformat()),
        }
        with self._lock:
            self._messages.insert(0, mms)
        if self._on_mms_received is not None:
            self._on_mms_received(mms)

    def store_attachment_bytes(self, file_name: str, mime_type: str, data: bytes) -> Dict[str, Any]:
        if len(data) > MAX_MMS_ATTACHMENT_BYTES:
            raise ValueError(f"Załącznik „{file_name}” przekracza limit 15 MB.")
        att_id = uuid.uuid4().hex[:12]
        safe_name = _safe_filename(file_name)
        guessed_mime, _ = mimetypes.guess_type(safe_name)
        resolved_mime = mime_type or guessed_mime or "application/octet-stream"

        target = self._attachments_dir / f"{att_id}_{safe_name}"
        target.write_bytes(data)
        meta = {
            "attachment_id": att_id,
            "file_name": safe_name,
            "mime_type": resolved_mime,
            "size_bytes": len(data),
            "file_path": str(target),
        }
        with self._lock:
            self._attachment_index[att_id] = meta
        return {
            "attachment_id": att_id,
            "file_name": safe_name,
            "mime_type": resolved_mime,
            "size_bytes": len(data),
        }

    def get_attachment(self, attachment_id: str) -> Optional[Tuple[Dict[str, Any], bytes]]:
        with self._lock:
            meta = self._attachment_index.get(attachment_id)
        if meta is None:
            return None
        path = Path(meta["file_path"])
        if not path.is_file():
            return None
        return dict(meta), path.read_bytes()

    def list_messages(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(m) for m in self._messages]

    def send_mms(
        self,
        recipients: List[str],
        subject: str,
        body: str,
        attachments_input: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        cleaned_recipients = [str(r).strip() for r in recipients if str(r).strip()]
        if not cleaned_recipients:
            raise ValueError("Podaj przynajmniej jednego odbiorcę MMS.")

        stored_attachments: List[Dict[str, Any]] = []
        total_bytes = 0
        dbus_parts: List[Tuple[str, str, str]] = []

        if body:
            txt_path = self._attachments_dir / f"body_{uuid.uuid4().hex[:8]}.txt"
            txt_path.write_text(body, encoding="utf-8")
            dbus_parts.append(("body.txt", "text/plain;charset=utf-8", str(txt_path)))

        for idx, item in enumerate(attachments_input or []):
            if isinstance(item, dict):
                fname = str(item.get("file_name") or item.get("filename") or f"file_{idx}.bin")
                mime = str(item.get("mime_type") or item.get("content_type") or "")
                raw_b64 = item.get("content_b64")
                raw_bytes = item.get("data")
                if isinstance(raw_bytes, (bytes, bytearray)):
                    content = bytes(raw_bytes)
                elif isinstance(raw_b64, str) and raw_b64:
                    content = base64.b64decode(raw_b64)
                else:
                    content = b""
                total_bytes += len(content)
                if total_bytes > MAX_MMS_ATTACHMENT_BYTES:
                    raise ValueError("Łączny rozmiar załączników MMS przekracza 15 MB.")
                meta = self.store_attachment_bytes(fname, mime, content)
                stored_attachments.append(meta)
                full_path = self._attachment_index[meta["attachment_id"]]["file_path"]
                dbus_parts.append((meta["file_name"], meta["mime_type"], full_path))
            elif isinstance(item, str) and item.strip():
                # Compatibility with stub callers passing filenames (e.g. HttpUbuntuTouchBridge)
                meta = self.store_attachment_bytes(item.strip(), "", b"")
                stored_attachments.append(meta)

        if not body.strip() and not stored_attachments:
            raise ValueError("Dodaj treść wiadomości lub przynajmniej jeden załącznik MMS.")

        msg_id = f"mms_{uuid.uuid4().hex[:10]}"
        if self._mms_service is not None and dbus_parts:
            sanitized_recipients = [sanitize_ofono_sms_number(r) for r in cleaned_recipients]
            try:
                if dbus is not None:
                    dbus_recips = dbus.Array([dbus.String(r) for r in sanitized_recipients], signature="s")
                    dbus_atts = dbus.Array(
                        [(dbus.String(c), dbus.String(m), dbus.String(p)) for c, m, p in dbus_parts],
                        signature="(sss)",
                    )
                    dbus_path = str(self._mms_service.SendMessage(dbus_recips, dbus_atts))
                else:
                    dbus_path = str(self._mms_service.SendMessage(sanitized_recipients, dbus_parts))
                msg_id = dbus_path.rsplit("/", 1)[-1] or msg_id
            except Exception as exc:
                raise RuntimeError(f"nuntium SendMessage error: {exc}") from exc

        mms = {
            "id": msg_id,
            "recipients": cleaned_recipients,
            "subject": subject.strip(),
            "body": body,
            "attachments": stored_attachments,
            "is_outgoing": True,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "backend_mode": self._backend_mode,
        }
        with self._lock:
            self._messages.insert(0, mms)
        if self._on_mms_sent is not None:
            self._on_mms_sent(mms)
        return mms

    def inject_incoming_mms(
        self,
        sender: str,
        subject: str,
        body: str,
        attachments: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        stored: List[Dict[str, Any]] = []
        for idx, att in enumerate(attachments or []):
            raw = att.get("data")
            if not isinstance(raw, (bytes, bytearray)):
                raw = base64.b64decode(att["content_b64"]) if att.get("content_b64") else b""
            stored.append(
                self.store_attachment_bytes(
                    str(att.get("file_name") or f"media_{idx}.bin"),
                    str(att.get("mime_type") or ""),
                    bytes(raw),
                )
            )
        mms = {
            "id": f"mms_{uuid.uuid4().hex[:10]}",
            "recipients": [sender.strip()],
            "subject": subject.strip(),
            "body": body,
            "attachments": stored,
            "is_outgoing": False,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._messages.insert(0, mms)
        if self._on_mms_received is not None:
            self._on_mms_received(mms)
        return mms
