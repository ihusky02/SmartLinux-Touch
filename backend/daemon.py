"""Smart-Linux Touch Bridge Daemon (REST HTTP + RFC 6455 WebSocket + Ubuntu Touch D-Bus)."""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from backend import __app_id__, __target_arch__, __version__
from backend.adapters import (
    BluetoothHfpAdapter,
    ContactsAdapter,
    DeviceStatusAdapter,
    FileTransferAdapter,
    GitHubUpdaterAdapter,
    HistoryStoreAdapter,
    NotificationsBusAdapter,
    NuntiumMmsAdapter,
    OfonoCallsAdapter,
    OfonoSmsAdapter,
)
from backend.adapters.file_transfer import MAX_FILE_TRANSFER_BYTES
from backend.config import ConfigStore, DEFAULT_DAEMON_PORT, TouchConfig, default_data_dir
from backend.security import (
    NonceReplayCache,
    PairingProtocolError,
    PhonePairingClient,
    SkeyxStore,
    authenticate_http_headers,
    default_phone_skeyx_dir,
)
from backend.security.qr_pairing import QrNotFoundError, decode_qr_from_image
from backend.security.skeyx_store import detect_local_ip, detect_local_mac
from backend.ws_server import (
    WebSocketClient,
    WebSocketHub,
    compute_websocket_accept,
    serve_websocket_loop,
)

MAX_JSON_BODY = 2 * 1024 * 1024
MAX_MULTIPART_BODY = 20 * 1024 * 1024
MAX_FILE_UPLOAD_BODY = MAX_FILE_TRANSFER_BYTES + 2 * 1024 * 1024


def _is_loopback_ip(addr: str) -> bool:
    return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def _parse_multipart_form(content_type: str, body: bytes) -> Tuple[Dict[str, List[str]], List[Dict[str, Any]]]:
    """Parses `multipart/form-data` using stdlib `email.parser` (Python 3.8..3.14 safe)."""
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + body
    msg = BytesParser(policy=email_default_policy).parsebytes(raw_msg)
    fields: Dict[str, List[str]] = {}
    files: List[Dict[str, Any]] = []

    if not msg.is_multipart():
        return fields, files

    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files.append(
                {
                    "field": name,
                    "file_name": filename,
                    "mime_type": part.get_content_type() or "application/octet-stream",
                    "data": payload,
                }
            )
        else:
            charset = part.get_content_charset() or "utf-8"
            fields.setdefault(name, []).append(payload.decode(charset, errors="replace"))
    return fields, files


class TouchBridgeDaemon:
    """Main service coordinating pairing, REST/WebSocket API, and Ubuntu Touch D-Bus adapters."""

    def __init__(
        self,
        *,
        config_store: Optional[ConfigStore] = None,
        skeyx_store: Optional[SkeyxStore] = None,
        data_dir: Optional[Path] = None,
        files_root: Optional[Path] = None,
        history_sqlite_path: Optional[Path] = None,
        bind_host: Optional[str] = None,
        port: Optional[int] = None,
        simulation: Optional[bool] = None,
        enable_mdns: bool = False,
        phone_mac: Optional[str] = None,
        phone_ip: Optional[str] = None,
    ) -> None:
        base_data = Path(data_dir) if data_dir is not None else default_data_dir()
        self.data_dir = base_data
        self.config_store = config_store or ConfigStore(base_data / "config.json")
        self.config: TouchConfig = self.config_store.load()
        if bind_host is not None:
            self.config.bind_host = bind_host
        if port is not None:
            self.config.port = int(port)

        self.skeyx_store = skeyx_store or SkeyxStore(
            default_phone_skeyx_dir() if data_dir is None else (base_data / "skeyx")
        )
        self.skeyx_store.ensure_dir()

        self._phone_mac = phone_mac or detect_local_mac()
        self._phone_ip = phone_ip or detect_local_ip()
        self._simulation = simulation
        self._enable_mdns = enable_mdns
        self._mdns_proc: Optional[subprocess.Popen[Any]] = None

        self._replay_cache = NonceReplayCache()
        self.ws_hub = WebSocketHub()
        self._activity_log: Deque[Dict[str, Any]] = deque(maxlen=60)
        self._activity_lock = threading.Lock()

        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._bound_port: int = 0

        # Adapters
        self.device_status = DeviceStatusAdapter(
            self.config,
            simulation=simulation,
            on_status_updated=self._on_device_status_updated,
        )
        self.contacts = ContactsAdapter(simulation=simulation)
        self.bluetooth_hfp = BluetoothHfpAdapter(
            simulation=simulation,
            preferred_mac=self.config.bluetooth_preferred_mac,
            on_hfp_changed=self._on_hfp_changed,
        )
        self.calls = OfonoCallsAdapter(
            history_sqlite_path=history_sqlite_path,
            name_resolver=self.contacts.build_phone_name_map,
            simulation=simulation,
            on_call_incoming=self._on_call_incoming,
            on_call_state_changed=self._on_call_state_changed,
        )
        self.history = HistoryStoreAdapter(
            db_path=base_data / "messages_store.sqlite",
            history_sqlite_path=history_sqlite_path,
            simulation=simulation,
            name_resolver=self.contacts.build_phone_name_map,
            on_sms_deleted=self._on_sms_deleted,
            on_draft_updated=self._on_draft_updated,
        )
        self.sms = OfonoSmsAdapter(
            simulation=simulation,
            on_sms_received=self._on_sms_received,
        )
        self.mms = NuntiumMmsAdapter(
            attachments_dir=base_data / "mms_attachments",
            simulation=simulation,
            on_mms_received=self._on_mms_received,
            on_mms_sent=self._on_mms_sent,
        )
        self.notifications = NotificationsBusAdapter(
            self.config,
            simulation=simulation,
            on_notification_posted=self._on_notification_posted,
            on_notification_dismissed=self._on_notification_dismissed,
        )
        self.files = FileTransferAdapter(
            self.config,
            root_dir=files_root,
            protected_dirs=[self.skeyx_store.skeyx_dir],
            on_files_changed=self._on_files_changed,
        )
        self.updater = GitHubUpdaterAdapter(
            self.config,
            current_version=__version__,
            target_arch=__target_arch__,
            updates_dir=base_data / "updates",
            simulation=simulation,
            on_update_status=self._on_update_status,
        )

    @property
    def listen_port(self) -> int:
        return self._bound_port or self.config.port

    @property
    def is_running(self) -> bool:
        return self._httpd is not None

    def _log_event(self, event_type: str, summary: str, data: Optional[Dict[str, Any]] = None) -> None:
        entry = {
            "type": event_type,
            "summary": summary,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data or {},
        }
        with self._activity_lock:
            self._activity_log.appendleft(entry)

    def _emit_ws(self, event_type: str, summary: str, data: Dict[str, Any], *, permission_flag: Optional[bool] = None) -> None:
        self._log_event(event_type, summary, data)
        if permission_flag is False:
            return
        self.ws_hub.broadcast_event(event_type, data)

    # ------------------------------------------------------------------
    # Adapter event callbacks -> WebSocket push
    # ------------------------------------------------------------------
    def _on_device_status_updated(self, info: Dict[str, Any]) -> None:
        self._emit_ws("device.status_updated", f"Bateria {info.get('batteryLevel')}%", info)

    def _on_hfp_changed(self, status: Dict[str, Any]) -> None:
        route = status.get("active_route", "phone_earpiece")
        self._emit_ws(
            "bluetooth.hfp_changed",
            f"Bluetooth HFP: {route}",
            status,
            permission_flag=self.config.permissions.bluetooth_hfp,
        )
        if self.calls.get_active_call() is not None:
            self.calls.set_audio_route_label(route)

    def _on_call_incoming(self, call: Dict[str, Any]) -> None:
        resolved = self.contacts.resolve_name(str(call.get("phone_number", "")))
        call["contact_name"] = resolved
        self._emit_ws(
            "call.incoming",
            f"Połączenie przychodzące: {resolved}",
            call,
            permission_flag=self.config.permissions.calls,
        )

    def _on_call_state_changed(self, call: Dict[str, Any]) -> None:
        status = call.get("status", "")
        if status == "ended" and self.bluetooth_hfp.get_status().get("audio_routed_to_pc"):
            self.bluetooth_hfp.route_audio_to_pc(False)
        self._emit_ws(
            "call.state_changed",
            f"Połączenie ({status}): {call.get('contact_name') or call.get('phone_number')}",
            call,
            permission_flag=self.config.permissions.calls,
        )
        if status == "ended":
            self._emit_ws(
                "call.history_updated",
                f"Zapisano w historii połączeń: {call.get('contact_name') or call.get('phone_number')}",
                call,
                permission_flag=self.config.permissions.calls,
            )

    def _on_sms_received(self, msg: Dict[str, Any]) -> None:
        sender = str(msg.get("phone_number", ""))
        cname = self.contacts.resolve_name(sender)
        saved = self.history.record_message(
            phone_number=sender,
            body=str(msg.get("body", "")),
            is_outgoing=False,
            contact_name=cname,
            message_id=str(msg.get("id") or ""),
            timestamp=str(msg.get("timestamp") or ""),
            message_type="sms",
        )
        self._emit_ws(
            "sms.received",
            f"SMS od {cname}: {saved['body'][:40]}",
            saved,
            permission_flag=self.config.permissions.sms_mms,
        )

    def _on_sms_deleted(self, info: Dict[str, Any]) -> None:
        self._emit_ws(
            "sms.deleted",
            f"Usunięto ({info.get('scope')}): {info.get('message_id') or info.get('thread_id')}",
            info,
            permission_flag=self.config.permissions.sms_mms,
        )
        if info.get("scope") == "thread":
            self.ws_hub.broadcast_event("thread.deleted", info)

    def _on_draft_updated(self, draft: Dict[str, Any]) -> None:
        self._emit_ws(
            "sms.draft_updated",
            f"Zaktualizowano szkic/notatkę ({draft.get('thread_id')})",
            draft,
            permission_flag=self.config.permissions.sms_mms,
        )

    def _on_mms_received(self, mms: Dict[str, Any]) -> None:
        sender = (mms.get("recipients") or [""])[0]
        cname = self.contacts.resolve_name(sender)
        self.history.record_message(
            phone_number=sender,
            body=str(mms.get("body", "")),
            is_outgoing=False,
            contact_name=cname,
            message_id=str(mms.get("id") or ""),
            timestamp=str(mms.get("timestamp") or ""),
            attachments=mms.get("attachments") or [],
            message_type="mms",
            subject=str(mms.get("subject", "")),
        )
        self._emit_ws(
            "mms.received",
            f"MMS od {cname}",
            mms,
            permission_flag=self.config.permissions.sms_mms,
        )

    def _on_mms_sent(self, mms: Dict[str, Any]) -> None:
        for recipient in mms.get("recipients", []):
            self.history.record_message(
                phone_number=recipient,
                body=str(mms.get("body", "")),
                is_outgoing=True,
                contact_name=self.contacts.resolve_name(recipient),
                message_id=f"{mms.get('id')}_{recipient}",
                timestamp=str(mms.get("timestamp") or ""),
                attachments=mms.get("attachments") or [],
                message_type="mms",
                subject=str(mms.get("subject", "")),
            )
        self._emit_ws(
            "mms.sent",
            f"Wysłano MMS do {', '.join(mms.get('recipients', []))}",
            mms,
            permission_flag=self.config.permissions.sms_mms,
        )

    def _on_notification_posted(self, notif: Dict[str, Any]) -> None:
        self._emit_ws(
            "notification.posted",
            f"Powiadomienie [{notif.get('app_name')}]: {notif.get('title')}",
            notif,
            permission_flag=self.config.permissions.notifications,
        )

    def _on_notification_dismissed(self, notif: Dict[str, Any]) -> None:
        self._emit_ws(
            "notification.dismissed",
            f"Odrzucono powiadomienie: {notif.get('id')}",
            notif,
            permission_flag=self.config.permissions.notifications,
        )

    def _on_files_changed(self, info: Dict[str, Any]) -> None:
        self._emit_ws(
            "files.changed",
            f"Pliki ({info.get('action')}): {info.get('path') or info.get('name')}",
            info,
            permission_flag=self.config.permissions.files,
        )

    def _on_update_status(self, status: Dict[str, Any]) -> None:
        summary = (
            f"Dostępna aktualizacja v{status.get('latest_version')}"
            if status.get("update_available")
            else f"Aktualizacje sprawdzone (v{status.get('current_version')})"
        )
        self._emit_ws("app.update_status", summary, status)

    # ------------------------------------------------------------------
    # Pairing helper & Local state snapshot
    # ------------------------------------------------------------------
    def _build_pairing_client(self) -> PhonePairingClient:
        return PhonePairingClient(
            phone_store=self.skeyx_store,
            phone_name=self.config.device_name,
            phone_model=self.config.device_model,
            phone_mac=self._phone_mac,
            phone_ip=self._phone_ip,
            phone_port=self.listen_port,
        )

    def get_local_state(self) -> Dict[str, Any]:
        records = self.skeyx_store.list_records()
        corrupted = [str(p) for p in self.skeyx_store.list_corrupted_files()]
        hfp = self.bluetooth_hfp.get_status()
        with self._activity_lock:
            activity = list(self._activity_log)
        return {
            "app_id": __app_id__,
            "arch": __target_arch__,
            "version": __version__,
            "device": self.device_status.get_device_info(hfp_status=hfp),
            "config": self.config.to_dict(),
            "permissions": self.config.permissions.to_dict(),
            "skeyx_dir": str(self.skeyx_store.skeyx_dir),
            "paired_devices": [
                {
                    "pair_id": r.pair_id,
                    "device_name": r.device_name,
                    "device_model": r.device_model,
                    "peer_ip": r.peer_ip,
                    "peer_port": r.peer_port,
                    "mac_pc": r.mac_pc,
                    "mac_phone": r.mac_phone,
                    "paired_at": r.paired_at,
                    "confirmed": r.confirmed,
                    "key_generation": r.key_generation,
                    "cipher": r.cipher,
                    "kdf": r.kdf,
                    "file_path": r.file_path,
                }
                for r in records
            ],
            "corrupted_skeyx_files": corrupted,
            "websocket_clients": self.ws_hub.connected_peers(),
            "websocket_client_count": self.ws_hub.client_count,
            "bluetooth_hfp": hfp,
            "active_call": self.calls.get_active_call(),
            "call_history_count": len(self.calls.get_history(limit=50)),
            "notifications_count": len(self.notifications.list_notifications()),
            "storage": self.files.get_storage_info(),
            "update_status": self.updater.get_status(),
            "adapters": {
                "calls": self.calls.backend_mode,
                "sms": self.sms.backend_mode,
                "history": self.history.backend_mode,
                "mms": self.mms.backend_mode,
                "contacts": self.contacts.backend_mode,
                "bluetooth_hfp": self.bluetooth_hfp.backend_mode,
                "notifications": self.notifications.backend_mode,
                "device_status": self.device_status.backend_mode,
                "files": self.files.backend_mode,
                "updater": self.updater.backend_mode,
            },
            "recent_events": activity,
        }

    # ------------------------------------------------------------------
    # Server lifecycle
    # ------------------------------------------------------------------
    def start(self) -> int:
        if self._httpd is not None:
            return self._bound_port

        handler_cls = self._build_handler_class()
        try:
            httpd = ThreadingHTTPServer((self.config.bind_host, self.config.port), handler_cls)
        except OSError:
            httpd = ThreadingHTTPServer((self.config.bind_host, 0), handler_cls)
        httpd.daemon_threads = True

        self._httpd = httpd
        self._bound_port = int(httpd.server_address[1])
        self._thread = threading.Thread(target=httpd.serve_forever, name="smartlinux-touch-daemon", daemon=True)
        self._thread.start()

        if self._enable_mdns:
            self._start_mdns()

        if self.config.auto_check_updates and self._simulation is not True:
            def _bg_update_check() -> None:
                time.sleep(3.0)
                if self.is_running:
                    self.updater.check_for_updates()

            threading.Thread(target=_bg_update_check, name="smartlinux-update-check", daemon=True).start()

        self._log_event(
            "daemon.started",
            f"Serwer uruchomiony na {self.config.bind_host}:{self._bound_port}",
            {"port": self._bound_port},
        )
        return self._bound_port

    def _start_mdns(self) -> None:
        avahi = shutil.which("avahi-publish-service")
        if not avahi:
            return
        try:
            self._mdns_proc = subprocess.Popen(
                [avahi, self.config.device_name, "_smartlinux._tcp", str(self._bound_port)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self._mdns_proc = None

    def stop(self) -> None:
        self.ws_hub.close_all()
        if self._mdns_proc is not None:
            try:
                self._mdns_proc.terminate()
                self._mdns_proc.wait(timeout=2)
            except Exception:
                pass
            self._mdns_proc = None

        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # WebSocket incoming commands from paired PC
    # ------------------------------------------------------------------
    def _handle_ws_client_message(self, client: WebSocketClient, msg: Dict[str, Any]) -> None:
        mtype = str(msg.get("type", ""))
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        if mtype == "ping":
            client.send_json({"type": "pong", "timestamp": datetime.now(timezone.utc).isoformat()})
        elif mtype == "notifications.dismiss" and self.config.permissions.notifications:
            nid = str(data.get("id", ""))
            if nid:
                self.notifications.dismiss_notification(nid)

    # ------------------------------------------------------------------
    # Business dispatchers with permission enforcement
    # ------------------------------------------------------------------
    def _require_perm(self, enabled: bool, feature_name: str) -> Optional[Tuple[int, Dict[str, Any]]]:
        if enabled:
            return None
        return 403, {
            "code": "PERMISSION_DISABLED",
            "feature": feature_name,
            "error": f"Moduł '{feature_name}' jest wyłączony w ustawieniach uprawnień na telefonie.",
        }

    def _route_call_to_hfp_if_ready(self, explicit_route: Optional[bool] = None) -> str:
        if not self.config.permissions.bluetooth_hfp:
            return "phone_earpiece"
        hfp = self.bluetooth_hfp.get_status()
        should_route = explicit_route if explicit_route is not None else (self.config.auto_route_hfp and hfp.get("hfp_connected"))
        if should_route:
            try:
                st = self.bluetooth_hfp.route_audio_to_pc(True)
                return str(st.get("active_route", "bluetooth_hfp_pc"))
            except Exception:
                return "phone_earpiece"
        return "phone_earpiece"

    # ------------------------------------------------------------------
    # HTTP Request Handler
    # ------------------------------------------------------------------
    def _build_handler_class(self) -> type[BaseHTTPRequestHandler]:
        daemon = self

        class _TouchApiHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: Any) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _send_bytes(self, code: int, content_type: str, data: bytes, filename: str = "") -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                if filename:
                    self.send_header("Content-Disposition", f'inline; filename="{filename}"')
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def _read_body(self, max_bytes: int = MAX_JSON_BODY) -> Optional[bytes]:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"error": "Invalid Content-Length"})
                    return None
                if length < 0 or length > max_bytes:
                    self._send_json(413, {"error": "Payload too large"})
                    return None
                return self.rfile.read(length) if length > 0 else b""

            def _parse_json_bytes(self, raw: bytes, *, allow_empty: bool = False) -> Optional[Dict[str, Any]]:
                if not raw:
                    return {} if allow_empty else None
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    if not isinstance(obj, dict):
                        return None
                    return obj
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None

            def _require_hmac(self, method: str, raw_body: bytes) -> bool:
                record, err = authenticate_http_headers(
                    daemon.skeyx_store,
                    method,
                    self.path,
                    self.headers,
                    raw_body,
                    replay_cache=daemon._replay_cache,
                )
                if err is not None or record is None:
                    code, payload = err or (401, {"error": "Unauthorized"})
                    self._send_json(code, payload)
                    return False
                self._auth_record = record
                return True

            def _require_loopback(self) -> bool:
                client_ip = self.client_address[0] if self.client_address else ""
                if not _is_loopback_ip(client_ip):
                    self._send_json(403, {"code": "LOOPBACK_ONLY", "error": "Local UI endpoints only accept localhost."})
                    return False
                return True

            def _handle_ws_upgrade(self, clean_path: str) -> None:
                is_local_ws = clean_path == "/api/v1/local/events"
                if is_local_ws:
                    if not self._require_loopback():
                        return
                    pair_id = "local-ui"
                else:
                    if not self._require_hmac("GET", b""):
                        return
                    pair_id = self._auth_record.pair_id

                ws_key = self.headers.get("Sec-WebSocket-Key", "")
                if not ws_key:
                    self._send_json(400, {"error": "Missing Sec-WebSocket-Key"})
                    return

                accept = compute_websocket_accept(ws_key)
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                self.wfile.flush()

                remote = self.client_address[0] if self.client_address else ""
                ws_client = WebSocketClient(self.connection, pair_id, remote)
                daemon.ws_hub.register(ws_client)
                ws_client.send_json(
                    {
                        "type": "connection.ready",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "data": {
                            "pair_id": pair_id,
                            "permissions": daemon.config.permissions.to_dict(),
                            "bluetooth_hfp": daemon.bluetooth_hfp.get_status(),
                        },
                    }
                )
                # Take over socket lifetime cleanly from BaseHTTPRequestHandler
                self.close_connection = True
                serve_websocket_loop(ws_client, daemon.ws_hub, daemon._handle_ws_client_message)

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                clean_path = unquote(parts.path)
                query_params = parse_qs(parts.query)

                if clean_path == "/health":
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "service": __app_id__,
                            "version": __version__,
                            "arch": __target_arch__,
                        },
                    )
                    return

                upgrade = (self.headers.get("Upgrade") or "").lower()
                if upgrade == "websocket" and clean_path in ("/api/v1/events", "/api/v1/local/events"):
                    self._handle_ws_upgrade(clean_path)
                    return

                if clean_path == "/api/v1/local/state":
                    if not self._require_loopback():
                        return
                    self._send_json(200, daemon.get_local_state())
                    return

                if clean_path == "/api/v1/local/updates/status":
                    if not self._require_loopback():
                        return
                    self._send_json(200, daemon.updater.get_status())
                    return

                if clean_path == "/api/v1/local/calls/history":
                    if not self._require_loopback():
                        return
                    limit = int((query_params.get("limit") or ["100"])[0])
                    offset = int((query_params.get("offset") or ["0"])[0])
                    self._send_json(200, {"history": daemon.calls.get_history(limit=limit, offset=offset)})
                    return

                if clean_path == "/api/v1/local/files/list":
                    if not self._require_loopback():
                        return
                    rel_path = (query_params.get("path") or [""])[0]
                    show_hidden = (query_params.get("hidden") or ["0"])[0] in ("1", "true", "yes")
                    try:
                        self._send_json(200, daemon.files.list_dir(rel_path, show_hidden=show_hidden))
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except FileNotFoundError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if not self._require_hmac("GET", b""):
                    return

                if clean_path == "/api/v1/device/info":
                    hfp = daemon.bluetooth_hfp.get_status()
                    self._send_json(200, daemon.device_status.get_device_info(hfp_status=hfp))
                elif clean_path == "/api/v1/calls/active":
                    if err := daemon._require_perm(daemon.config.permissions.calls, "calls"):
                        self._send_json(*err)
                        return
                    self._send_json(
                        200,
                        {
                            "active_call": daemon.calls.get_active_call(),
                            "bluetooth_hfp": daemon.bluetooth_hfp.get_status(),
                        },
                    )
                elif clean_path == "/api/v1/calls/history":
                    if err := daemon._require_perm(daemon.config.permissions.calls, "calls"):
                        self._send_json(*err)
                        return
                    limit = int((query_params.get("limit") or ["100"])[0])
                    offset = int((query_params.get("offset") or ["0"])[0])
                    self._send_json(200, {"history": daemon.calls.get_history(limit=limit, offset=offset)})
                elif clean_path == "/api/v1/updates/status":
                    self._send_json(200, daemon.updater.get_status())
                elif clean_path == "/api/v1/files/storage":
                    if err := daemon._require_perm(daemon.config.permissions.files, "files"):
                        self._send_json(*err)
                        return
                    self._send_json(200, daemon.files.get_storage_info())
                elif clean_path == "/api/v1/files/list":
                    if err := daemon._require_perm(daemon.config.permissions.files, "files"):
                        self._send_json(*err)
                        return
                    rel_path = (query_params.get("path") or [""])[0]
                    show_hidden = (query_params.get("hidden") or ["0"])[0] in ("1", "true", "yes")
                    try:
                        self._send_json(200, daemon.files.list_dir(rel_path, show_hidden=show_hidden))
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except FileNotFoundError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                elif clean_path == "/api/v1/files/download":
                    if err := daemon._require_perm(daemon.config.permissions.files, "files"):
                        self._send_json(*err)
                        return
                    rel_path = (query_params.get("path") or [""])[0]
                    try:
                        meta, data = daemon.files.read_file(rel_path)
                        self._send_bytes(200, meta["mime_type"], data, meta["name"])
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except FileNotFoundError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                elif clean_path == "/api/v1/bluetooth/hfp":
                    if err := daemon._require_perm(daemon.config.permissions.bluetooth_hfp, "bluetooth_hfp"):
                        self._send_json(*err)
                        return
                    self._send_json(200, daemon.bluetooth_hfp.get_status())
                elif clean_path == "/api/v1/sms/threads":
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    q = (query_params.get("q") or [""])[0]
                    self._send_json(200, {"threads": daemon.history.list_threads(q)})
                elif clean_path.startswith("/api/v1/sms/threads/") and clean_path.endswith("/messages"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    tid = clean_path[len("/api/v1/sms/threads/") : -len("/messages")].strip("/")
                    limit = int((query_params.get("limit") or ["50"])[0])
                    offset = int((query_params.get("offset") or ["0"])[0])
                    self._send_json(200, daemon.history.get_thread_messages(tid, limit=limit, offset=offset))
                elif clean_path == "/api/v1/sms/drafts":
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    self._send_json(200, {"drafts": daemon.history.list_drafts()})
                elif clean_path.startswith("/api/v1/sms/threads/") and clean_path.endswith("/draft"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    tid = clean_path[len("/api/v1/sms/threads/") : -len("/draft")].strip("/")
                    self._send_json(200, daemon.history.get_draft(tid))
                elif clean_path.startswith("/api/v1/sms/attachments/"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    att_id = clean_path[len("/api/v1/sms/attachments/") :].strip("/")
                    found = daemon.history.get_ut_attachment(att_id)
                    if found is None:
                        self._send_json(404, {"error": "Attachment not found"})
                        return
                    meta, data = found
                    self._send_bytes(200, meta["mime_type"], data, meta["file_name"])
                elif clean_path == "/api/v1/mms/messages":
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    self._send_json(200, {"messages": daemon.mms.list_messages()})
                elif clean_path.startswith("/api/v1/mms/attachments/"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    att_id = clean_path[len("/api/v1/mms/attachments/") :].strip("/")
                    found = daemon.mms.get_attachment(att_id)
                    if found is None:
                        self._send_json(404, {"error": "Attachment not found"})
                        return
                    meta, data = found
                    self._send_bytes(200, meta["mime_type"], data, meta["file_name"])
                elif clean_path == "/api/v1/contacts":
                    self._send_json(200, {"contacts": daemon.contacts.list_contacts()})
                elif clean_path == "/api/v1/notifications":
                    if err := daemon._require_perm(daemon.config.permissions.notifications, "notifications"):
                        self._send_json(*err)
                        return
                    self._send_json(200, {"notifications": daemon.notifications.list_notifications()})
                else:
                    self._send_json(404, {"error": "Not Found"})

            def do_POST(self) -> None:  # noqa: N802
                clean_path = unquote(urlsplit(self.path).path)
                is_multipart = "multipart/form-data" in (self.headers.get("Content-Type") or "").lower()
                if clean_path == "/api/v1/files/upload":
                    max_len = MAX_FILE_UPLOAD_BODY
                elif is_multipart:
                    max_len = MAX_MULTIPART_BODY
                else:
                    max_len = MAX_JSON_BODY
                raw_body = self._read_body(max_len)
                if raw_body is None:
                    return

                # Local UI endpoints (loopback only)
                if clean_path.startswith("/api/v1/local/"):
                    if not self._require_loopback():
                        return
                    body = self._parse_json_bytes(raw_body, allow_empty=True)
                    if body is None:
                        self._send_json(400, {"error": "Invalid JSON body"})
                        return
                    self._handle_local_post(clean_path, body)
                    return

                if not self._require_hmac("POST", raw_body):
                    return

                if clean_path == "/api/v1/pair/verify":
                    rec = self._auth_record
                    self._send_json(
                        200,
                        {
                            "status": "verified",
                            "pair_id": rec.pair_id,
                            "key_generation": rec.key_generation,
                            "repair_required": False,
                        },
                    )
                    return

                if clean_path == "/api/v1/mms/send":
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    self._handle_mms_send(raw_body, is_multipart)
                    return

                if clean_path == "/api/v1/files/upload":
                    if err := daemon._require_perm(daemon.config.permissions.files, "files"):
                        self._send_json(*err)
                        return
                    self._handle_file_upload(raw_body, is_multipart)
                    return

                body = self._parse_json_bytes(raw_body, allow_empty=True)
                if body is None:
                    self._send_json(400, {"error": "Invalid JSON body"})
                    return

                if clean_path == "/api/v1/calls/dial":
                    if err := daemon._require_perm(daemon.config.permissions.calls, "calls"):
                        self._send_json(*err)
                        return
                    number = str(body.get("number") or body.get("phone_number") or "").strip()
                    if not number:
                        self._send_json(400, {"error": "Brak pola 'number'"})
                        return
                    explicit_hfp = body.get("route_hfp") if "route_hfp" in body else None
                    route = daemon._route_call_to_hfp_if_ready(explicit_hfp)
                    cname = str(body.get("contact_name") or "") or daemon.contacts.resolve_name(number)
                    try:
                        rec = daemon.calls.dial(number, cname, audio_route=route)
                        self._send_json(200, rec)
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    except RuntimeError as exc:
                        self._send_json(502, {"error": str(exc)})
                elif clean_path == "/api/v1/calls/answer":
                    if err := daemon._require_perm(daemon.config.permissions.calls, "calls"):
                        self._send_json(*err)
                        return
                    explicit_hfp = body.get("route_hfp") if "route_hfp" in body else None
                    route = daemon._route_call_to_hfp_if_ready(explicit_hfp)
                    try:
                        rec = daemon.calls.answer(audio_route=route)
                        self._send_json(200, rec)
                    except RuntimeError as exc:
                        self._send_json(409, {"error": str(exc)})
                elif clean_path == "/api/v1/calls/reject":
                    if err := daemon._require_perm(daemon.config.permissions.calls, "calls"):
                        self._send_json(*err)
                        return
                    self._send_json(200, daemon.calls.reject())
                elif clean_path == "/api/v1/calls/hangup":
                    if err := daemon._require_perm(daemon.config.permissions.calls, "calls"):
                        self._send_json(*err)
                        return
                    self._send_json(200, daemon.calls.hangup())
                elif clean_path == "/api/v1/bluetooth/hfp/connect":
                    if err := daemon._require_perm(daemon.config.permissions.bluetooth_hfp, "bluetooth_hfp"):
                        self._send_json(*err)
                        return
                    try:
                        st = daemon.bluetooth_hfp.connect_hfp(str(body.get("mac", "")))
                        self._send_json(200, st)
                    except RuntimeError as exc:
                        self._send_json(404, {"error": str(exc)})
                elif clean_path == "/api/v1/bluetooth/hfp/disconnect":
                    if err := daemon._require_perm(daemon.config.permissions.bluetooth_hfp, "bluetooth_hfp"):
                        self._send_json(*err)
                        return
                    st = daemon.bluetooth_hfp.disconnect_hfp(str(body.get("mac", "")))
                    self._send_json(200, st)
                elif clean_path == "/api/v1/bluetooth/hfp/route":
                    if err := daemon._require_perm(daemon.config.permissions.bluetooth_hfp, "bluetooth_hfp"):
                        self._send_json(*err)
                        return
                    route_pc = bool(body.get("route_to_pc", body.get("enabled", True)))
                    try:
                        st = daemon.bluetooth_hfp.route_audio_to_pc(route_pc, str(body.get("mac", "")))
                        self._send_json(200, st)
                    except RuntimeError as exc:
                        self._send_json(409, {"error": str(exc)})
                elif clean_path == "/api/v1/sms/send":
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    to = str(body.get("to") or body.get("phone_number") or "").strip()
                    text = str(body.get("text") or body.get("body") or "")
                    try:
                        sent = daemon.sms.send_sms(to, text)
                        cname = daemon.contacts.resolve_name(sent["phone_number"])
                        saved = daemon.history.record_message(
                            phone_number=sent["phone_number"],
                            body=text,
                            is_outgoing=True,
                            contact_name=cname,
                            message_id=sent["id"],
                            timestamp=sent["timestamp"],
                        )
                        daemon._emit_ws("sms.sent", f"SMS do {cname}", saved, permission_flag=True)
                        self._send_json(200, saved)
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    except RuntimeError as exc:
                        self._send_json(502, {"error": str(exc)})
                elif clean_path.startswith("/api/v1/sms/threads/") and clean_path.endswith("/draft"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    tid = clean_path[len("/api/v1/sms/threads/") : -len("/draft")].strip("/")
                    res = daemon.history.upsert_draft(
                        tid,
                        phone_number=body.get("phone_number"),
                        text=body.get("text"),
                        note=body.get("note"),
                        pinned=body.get("pinned"),
                        tags=body.get("tags"),
                        custom_label=body.get("custom_label"),
                    )
                    self._send_json(200, res)
                elif clean_path.startswith("/api/v1/notifications/") and clean_path.endswith("/dismiss"):
                    if err := daemon._require_perm(daemon.config.permissions.notifications, "notifications"):
                        self._send_json(*err)
                        return
                    nid = clean_path[len("/api/v1/notifications/") : -len("/dismiss")].strip("/")
                    dismissed = daemon.notifications.dismiss_notification(nid)
                    if dismissed is None:
                        self._send_json(404, {"error": "Notification not found"})
                        return
                    self._send_json(200, {"status": "dismissed", "notification": dismissed})
                elif clean_path == "/api/v1/files/mkdir":
                    if err := daemon._require_perm(daemon.config.permissions.files, "files"):
                        self._send_json(*err)
                        return
                    try:
                        meta = daemon.files.create_dir(str(body.get("path", "")))
                        self._send_json(200, meta)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                elif clean_path == "/api/v1/updates/check":
                    self._send_json(200, daemon.updater.check_for_updates())
                else:
                    self._send_json(404, {"error": "Not Found"})

            def _handle_file_upload(self, raw_body: bytes, is_multipart: bool) -> None:
                try:
                    if is_multipart:
                        fields, files = _parse_multipart_form(self.headers.get("Content-Type", ""), raw_body)
                        if not files:
                            self._send_json(400, {"error": "Brak pliku w formularzu multipart."})
                            return
                        rel_dir = (fields.get("dir") or fields.get("path") or [""])[0]
                        overwrite = (fields.get("overwrite") or ["true"])[0].lower() not in ("0", "false", "no")
                        uploaded = []
                        for fitem in files:
                            meta = daemon.files.write_file(
                                rel_dir,
                                str(fitem["file_name"]),
                                bytes(fitem["data"]),
                                overwrite=overwrite,
                            )
                            uploaded.append(meta)
                        self._send_json(200, {"status": "uploaded", "file": uploaded[0], "files": uploaded})
                    else:
                        body = self._parse_json_bytes(raw_body, allow_empty=False)
                        if body is None:
                            self._send_json(400, {"error": "Invalid JSON body"})
                            return
                        rel_dir = str(body.get("dir") or body.get("path") or "")
                        file_name = str(body.get("file_name") or body.get("name") or "")
                        raw_b64 = str(body.get("data_b64") or "")
                        if not file_name:
                            self._send_json(400, {"error": "Brak pola 'file_name'"})
                            return
                        try:
                            data = base64.b64decode(raw_b64.encode("ascii"), validate=True) if raw_b64 else b""
                        except Exception as exc:
                            self._send_json(400, {"error": f"Nieprawidłowe dane base64: {exc}"})
                            return
                        overwrite = bool(body.get("overwrite", True))
                        meta = daemon.files.write_file(rel_dir, file_name, data, overwrite=overwrite)
                        self._send_json(200, {"status": "uploaded", "file": meta})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except FileExistsError as exc:
                    self._send_json(409, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})

            def _handle_mms_send(self, raw_body: bytes, is_multipart: bool) -> None:
                if is_multipart:
                    fields, files = _parse_multipart_form(self.headers.get("Content-Type", ""), raw_body)
                    recipients: List[str] = []
                    for r_entry in fields.get("recipients", []) + fields.get("to", []):
                        recipients.extend(p.strip() for p in r_entry.split(",") if p.strip())
                    subject = (fields.get("subject") or [""])[0]
                    text_body = (fields.get("body") or fields.get("text") or [""])[0]
                    attachments = files
                else:
                    body = self._parse_json_bytes(raw_body, allow_empty=False)
                    if body is None:
                        self._send_json(400, {"error": "Invalid JSON body"})
                        return
                    raw_rec = body.get("recipients") or []
                    if isinstance(raw_rec, str):
                        recipients = [p.strip() for p in raw_rec.split(",") if p.strip()]
                    else:
                        recipients = [str(p).strip() for p in raw_rec if str(p).strip()]
                    subject = str(body.get("subject", ""))
                    text_body = str(body.get("body", ""))
                    attachments = body.get("attachments") or []

                try:
                    mms = daemon.mms.send_mms(recipients, subject, text_body, attachments)
                    self._send_json(200, mms)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(502, {"error": str(exc)})

            def _handle_local_post(self, clean_path: str, body: Dict[str, Any]) -> None:
                if clean_path == "/api/v1/local/pair/scan":
                    qr_json = str(body.get("qr_json", "")).strip()
                    override_host = body.get("override_host")
                    client = daemon._build_pairing_client()
                    try:
                        rec = client.pair_from_qr_json(qr_json, override_host=override_host)
                        daemon.bluetooth_hfp.register_paired_pc_hint(rec.device_name)
                        daemon._log_event("pair.completed", f"Sparowano z {rec.device_name} (ID: {rec.pair_id})", {"pair_id": rec.pair_id})
                        self._send_json(
                            200,
                            {
                                "status": "paired",
                                "pair_id": rec.pair_id,
                                "device_name": rec.device_name,
                                "key_generation": rec.key_generation,
                                "file_path": rec.file_path,
                            },
                        )
                    except PairingProtocolError as exc:
                        self._send_json(400, {"error": str(exc)})
                elif clean_path == "/api/v1/local/pair/verify":
                    pair_id = str(body.get("pair_id", "")).strip()
                    rec = daemon.skeyx_store.load_record(pair_id) if pair_id else None
                    if rec is None:
                        recs = daemon.skeyx_store.list_records()
                        rec = recs[0] if recs else None
                    if rec is None:
                        self._send_json(404, {"error": "Brak sparowanego klucza w skeyx."})
                        return
                    client = daemon._build_pairing_client()
                    res = client.verify_pairing(rec)
                    self._send_json(200, res)
                elif clean_path == "/api/v1/local/pair/wipe":
                    client = daemon._build_pairing_client()
                    for rec in daemon.skeyx_store.list_records():
                        try:
                            client.remote_unpair(rec)
                        except Exception:
                            pass
                    removed = daemon.skeyx_store.wipe_all_records(reset_vault_seed=True)
                    daemon._log_event("pair.wiped", f"Wyczyszczono klucze skeyx ({removed})")
                    self._send_json(200, {"status": "wiped", "removed": removed})
                elif clean_path == "/api/v1/local/permissions":
                    p = daemon.config.permissions
                    if "calls" in body:
                        p.calls = bool(body["calls"])
                    if "sms_mms" in body:
                        p.sms_mms = bool(body["sms_mms"])
                    if "notifications" in body:
                        p.notifications = bool(body["notifications"])
                    if "bluetooth_hfp" in body:
                        p.bluetooth_hfp = bool(body["bluetooth_hfp"])
                    if "files" in body:
                        p.files = bool(body["files"])
                    daemon.config_store.save(daemon.config)
                    daemon._emit_ws("permissions.changed", "Zaktualizowano uprawnienia na telefonie", p.to_dict())
                    self._send_json(200, {"permissions": p.to_dict()})
                elif clean_path == "/api/v1/local/settings":
                    if "port" in body:
                        daemon.config.port = max(1, min(65535, int(body["port"])))
                    if "device_name" in body and str(body["device_name"]).strip():
                        daemon.config.device_name = str(body["device_name"]).strip()
                    if "auto_route_hfp" in body:
                        daemon.config.auto_route_hfp = bool(body["auto_route_hfp"])
                    if "simulation_fallback" in body:
                        daemon.config.simulation_fallback = bool(body["simulation_fallback"])
                    if "do_not_disturb" in body:
                        daemon.config.do_not_disturb = bool(body["do_not_disturb"])
                    if "notification_filter_mode" in body:
                        mode = str(body["notification_filter_mode"])
                        if mode in ("all", "whitelist", "blacklist"):
                            daemon.config.notification_filter_mode = mode
                    if "notification_filter_apps" in body and isinstance(body["notification_filter_apps"], list):
                        daemon.config.notification_filter_apps = [str(a).strip() for a in body["notification_filter_apps"] if str(a).strip()]
                    if "bluetooth_preferred_mac" in body:
                        daemon.config.bluetooth_preferred_mac = str(body["bluetooth_preferred_mac"]).strip().upper()
                    if "auto_check_updates" in body:
                        daemon.config.auto_check_updates = bool(body["auto_check_updates"])
                    if "github_repo" in body and str(body["github_repo"]).strip():
                        daemon.config.github_repo = str(body["github_repo"]).strip()
                    if "files_root" in body:
                        daemon.config.files_root = str(body["files_root"]).strip()
                    daemon.config_store.save(daemon.config)
                    self._send_json(200, {"config": daemon.config.to_dict()})
                elif clean_path == "/api/v1/local/updates/check":
                    self._send_json(200, daemon.updater.check_for_updates())
                elif clean_path == "/api/v1/local/updates/download":
                    try:
                        self._send_json(200, daemon.updater.download_update())
                    except (RuntimeError, ValueError) as exc:
                        self._send_json(400, {"error": str(exc)})
                elif clean_path == "/api/v1/local/updates/install":
                    try:
                        click_path = str(body.get("path", "")).strip() or None
                        self._send_json(200, daemon.updater.install_update(click_path=click_path))
                    except (RuntimeError, ValueError) as exc:
                        self._send_json(400, {"error": str(exc)})
                elif clean_path == "/api/v1/local/bluetooth/hfp":
                    action = str(body.get("action", "status"))
                    mac = str(body.get("mac", ""))
                    try:
                        if action == "connect":
                            self._send_json(200, daemon.bluetooth_hfp.connect_hfp(mac))
                        elif action == "disconnect":
                            self._send_json(200, daemon.bluetooth_hfp.disconnect_hfp(mac))
                        elif action == "route":
                            self._send_json(200, daemon.bluetooth_hfp.route_audio_to_pc(bool(body.get("route_to_pc", True)), mac))
                        else:
                            self._send_json(200, daemon.bluetooth_hfp.get_status())
                    except RuntimeError as exc:
                        self._send_json(409, {"error": str(exc)})
                elif clean_path == "/api/v1/local/qr/decode":
                    img_path = str(body.get("image_path", ""))
                    try:
                        decoded = decode_qr_from_image(img_path)
                        self._send_json(200, {"found": True, "qr_json": decoded})
                    except QrNotFoundError as exc:
                        self._send_json(200, {"found": False, "qr_json": "", "message": str(exc)})
                    except PairingProtocolError as exc:
                        self._send_json(400, {"found": False, "error": str(exc)})
                elif clean_path.startswith("/api/v1/local/simulate/"):
                    ev = clean_path[len("/api/v1/local/simulate/") :]
                    if ev == "call":
                        num = str(body.get("number", "+48 601 234 567"))
                        cname = str(body.get("contact_name", "")) or daemon.contacts.resolve_name(num)
                        self._send_json(200, daemon.calls.simulate_incoming(num, cname))
                    elif ev == "sms":
                        num = str(body.get("from", "+48 601 234 567"))
                        txt = str(body.get("text", "Hej! Test powiadomienia SMS z Ubuntu Touch 😊🐧"))
                        self._send_json(200, daemon.sms.inject_incoming_sms(num, txt))
                    elif ev == "notification":
                        notif = daemon.notifications.post_notification(
                            app_id=str(body.get("app_id", "teleports.ubports")),
                            app_name=str(body.get("app_name", "TELEports")),
                            title=str(body.get("title", "Nowa wiadomość na Ubuntu Touch")),
                            body=str(body.get("body", "Przykładowe powiadomienie przekazane do zasobnika PC 🚀")),
                        )
                        self._send_json(200, {"notification": notif})
                    else:
                        self._send_json(404, {"error": "Unknown simulation event"})
                else:
                    self._send_json(404, {"error": "Not Found"})

            def do_PUT(self) -> None:  # noqa: N802
                clean_path = unquote(urlsplit(self.path).path)
                raw_body = self._read_body(MAX_JSON_BODY)
                if raw_body is None:
                    return
                if not self._require_hmac("PUT", raw_body):
                    return
                body = self._parse_json_bytes(raw_body, allow_empty=False)
                if body is None:
                    self._send_json(400, {"error": "Invalid JSON body"})
                    return

                if clean_path == "/api/v1/sms/drafts":
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    phone_or_tid = str(body.get("thread_id") or body.get("phone_number") or "").strip()
                    if not phone_or_tid:
                        self._send_json(400, {"error": "Brak pola 'phone_number' lub 'thread_id'"})
                        return
                    res = daemon.history.upsert_draft(
                        phone_or_tid,
                        phone_number=body.get("phone_number"),
                        text=body.get("text"),
                        note=body.get("note"),
                        pinned=body.get("pinned"),
                        tags=body.get("tags"),
                        custom_label=body.get("custom_label"),
                    )
                    self._send_json(200, res)
                elif clean_path.startswith("/api/v1/sms/threads/") and clean_path.endswith("/draft"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    tid = clean_path[len("/api/v1/sms/threads/") : -len("/draft")].strip("/")
                    res = daemon.history.upsert_draft(
                        tid,
                        phone_number=body.get("phone_number"),
                        text=body.get("text"),
                        note=body.get("note"),
                        pinned=body.get("pinned"),
                        tags=body.get("tags"),
                        custom_label=body.get("custom_label"),
                    )
                    self._send_json(200, res)
                else:
                    self._send_json(404, {"error": "Not Found"})

            def do_PATCH(self) -> None:  # noqa: N802
                clean_path = unquote(urlsplit(self.path).path)
                raw_body = self._read_body(MAX_JSON_BODY)
                if raw_body is None:
                    return
                if not self._require_hmac("PATCH", raw_body):
                    return
                body = self._parse_json_bytes(raw_body, allow_empty=False)
                if body is None:
                    self._send_json(400, {"error": "Invalid JSON body"})
                    return

                if clean_path.startswith("/api/v1/sms/messages/") and clean_path.endswith("/meta"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    mid = clean_path[len("/api/v1/sms/messages/") : -len("/meta")].strip("/")
                    res = daemon.history.update_message_meta(
                        mid,
                        note=body.get("note"),
                        starred=body.get("starred"),
                        tags=body.get("tags"),
                    )
                    self._send_json(200, res)
                else:
                    self._send_json(404, {"error": "Not Found"})

            def do_DELETE(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                clean_path = unquote(parts.path)
                query_params = parse_qs(parts.query)
                raw_body = self._read_body(MAX_JSON_BODY)
                if raw_body is None:
                    return

                if clean_path.startswith("/api/v1/local/pair/"):
                    if not self._require_loopback():
                        return
                    pair_id = clean_path[len("/api/v1/local/pair/") :].strip("/")
                    rec = daemon.skeyx_store.load_record(pair_id)
                    notified = False
                    if rec is not None:
                        notified = daemon._build_pairing_client().remote_unpair(rec)
                    else:
                        daemon.skeyx_store.delete_record(pair_id)
                    daemon._emit_ws("pair.unpaired", f"Rozparowano urządzenie {pair_id}", {"pair_id": pair_id})
                    self._send_json(200, {"status": "unpaired", "pair_id": pair_id, "pc_notified": notified})
                    return

                if not self._require_hmac("DELETE", raw_body):
                    return

                if clean_path == "/api/v1/pair":
                    rec = self._auth_record
                    daemon.skeyx_store.delete_record(rec.pair_id)
                    daemon._emit_ws("pair.unpaired", f"Komputer rozparował {rec.pair_id}", {"pair_id": rec.pair_id})
                    self._send_json(200, {"status": "unpaired", "pair_id": rec.pair_id, "repair_required": True})
                elif clean_path.startswith("/api/v1/sms/messages/"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    mid = clean_path[len("/api/v1/sms/messages/") :].strip("/")
                    deleted, tid = daemon.history.delete_message(mid)
                    if not deleted:
                        self._send_json(404, {"error": "Message not found"})
                        return
                    self._send_json(200, {"status": "deleted", "message_id": mid, "thread_id": tid})
                elif clean_path.startswith("/api/v1/sms/drafts/"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    tid = clean_path[len("/api/v1/sms/drafts/") :].strip("/")
                    self._send_json(200, daemon.history.delete_draft(tid))
                elif clean_path.startswith("/api/v1/sms/threads/") and clean_path.endswith("/draft"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    tid = clean_path[len("/api/v1/sms/threads/") : -len("/draft")].strip("/")
                    self._send_json(200, daemon.history.delete_draft(tid))
                elif clean_path.startswith("/api/v1/sms/threads/"):
                    if err := daemon._require_perm(daemon.config.permissions.sms_mms, "sms_mms"):
                        self._send_json(*err)
                        return
                    tid = clean_path[len("/api/v1/sms/threads/") :].strip("/")
                    deleted, resolved = daemon.history.delete_thread(tid)
                    if not deleted:
                        self._send_json(404, {"error": "Thread not found"})
                        return
                    self._send_json(200, {"status": "deleted", "thread_id": resolved})
                elif clean_path == "/api/v1/files":
                    if err := daemon._require_perm(daemon.config.permissions.files, "files"):
                        self._send_json(*err)
                        return
                    rel_path = (query_params.get("path") or [""])[0]
                    if not rel_path and raw_body:
                        body = self._parse_json_bytes(raw_body, allow_empty=True)
                        if isinstance(body, dict):
                            rel_path = str(body.get("path", ""))
                    try:
                        self._send_json(200, daemon.files.delete_path(rel_path))
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except FileNotFoundError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                else:
                    self._send_json(404, {"error": "Not Found"})

        return _TouchApiHandler


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Smart-Linux Touch Bridge Daemon")
    parser.add_argument("--host", default=None, help="Bind host (default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help=f"Listen port (default {DEFAULT_DAEMON_PORT})")
    parser.add_argument("--simulation", action="store_true", help="Force simulation mode without D-Bus")
    parser.add_argument("--no-mdns", action="store_true", help="Disable avahi mDNS advertisement")
    args = parser.parse_args(argv)

    daemon = TouchBridgeDaemon(
        bind_host=args.host,
        port=args.port,
        simulation=True if args.simulation else None,
        enable_mdns=not args.no_mdns,
    )
    bound = daemon.start()
    print(f"Smart-Linux Touch daemon listening on {daemon.config.bind_host}:{bound}", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        daemon.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
