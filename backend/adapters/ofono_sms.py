"""oFono MessageManager adapter for sending and receiving UTF-8 / Emoji SMS."""

from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from backend.adapters.dbus_helpers import HAS_DBUS, dbus, dbus_to_python, get_system_bus


def sanitize_ofono_sms_number(phone_number: str) -> str:
    """Normalizes a phone number into strict oFono SendMessage format (`+` + digits only).

    oFono's `org.ofono.MessageManager.SendMessage` rejects spaces, dashes, and parentheses
    with `org.ofono.Error.InvalidFormat: Argument format is not recognized`.
    """
    raw = phone_number.strip()
    if not raw:
        raise ValueError("Numer odbiorcy SMS jest wymagany.")
    has_plus = raw.startswith("+")
    digits = re.sub(r"\D+", "", raw)
    if not digits:
        raise ValueError(f"Nieprawidłowy numer telefonu odbiorcy: {phone_number!r}")
    return f"+{digits}" if has_plus else digits


class OfonoSmsAdapter:
    """Sends and listens for SMS messages via `org.ofono.MessageManager` with simulation fallback."""

    def __init__(
        self,
        *,
        simulation: Optional[bool] = None,
        on_sms_received: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._on_sms_received = on_sms_received
        self._lock = threading.Lock()
        self._bus: Optional[Any] = None
        self._modem_path: Optional[str] = None
        self._msg_mgr: Optional[Any] = None
        self._backend_mode = "simulation"

        if simulation is False or (simulation is None and HAS_DBUS):
            self._try_connect_ofono()

    @property
    def backend_mode(self) -> str:
        return self._backend_mode

    def _try_connect_ofono(self) -> None:
        bus = get_system_bus()
        if bus is None or dbus is None:
            return
        try:
            if not bus.name_has_owner("org.ofono"):
                return
            mgr = dbus.Interface(bus.get_object("org.ofono", "/"), "org.ofono.Manager")
            modems = dbus_to_python(mgr.GetModems())
            # Prefer an Online & Powered modem with MessageManager
            candidates = [
                (modem_path, props)
                for modem_path, props in modems
                if "org.ofono.MessageManager" in props.get("Interfaces", [])
            ]
            candidates.sort(
                key=lambda item: (
                    0 if item[1].get("Online") else 1,
                    0 if item[1].get("Powered") else 1,
                )
            )
            if not candidates:
                return
            modem_path, _props = candidates[0]
            self._bus = bus
            self._modem_path = modem_path
            self._msg_mgr = dbus.Interface(
                bus.get_object("org.ofono", modem_path),
                "org.ofono.MessageManager",
            )
            self._backend_mode = "ofono-dbus"
            bus.add_signal_receiver(
                self._on_dbus_incoming_message,
                dbus_interface="org.ofono.MessageManager",
                signal_name="IncomingMessage",
                bus_name="org.ofono",
                path=modem_path,
            )
            bus.add_signal_receiver(
                self._on_dbus_incoming_message,
                dbus_interface="org.ofono.MessageManager",
                signal_name="ImmediateMessage",
                bus_name="org.ofono",
                path=modem_path,
            )
        except Exception:
            self._msg_mgr = None
            self._backend_mode = "simulation"

    def _on_dbus_incoming_message(self, message: Any, info: Any) -> None:
        info_py = dbus_to_python(info) or {}
        sender = str(info_py.get("Sender", "") or "Unknown")
        sent_time = str(info_py.get("LocalSentTime") or info_py.get("SentTime") or datetime.now(timezone.utc).isoformat())
        payload = {
            "id": f"sms_{uuid.uuid4().hex[:10]}",
            "phone_number": sender,
            "body": str(message),
            "is_outgoing": False,
            "timestamp": sent_time,
            "attachments": [],
        }
        if self._on_sms_received is not None:
            self._on_sms_received(payload)

    def send_sms(self, phone_number: str, text: str) -> Dict[str, Any]:
        cleaned_to = sanitize_ofono_sms_number(phone_number)
        if text == "":
            raise ValueError("Treść wiadomości SMS nie może być pusta.")

        dbus_msg_path = ""
        if self._msg_mgr is not None:
            try:
                with self._lock:
                    dbus_msg_path = str(self._msg_mgr.SendMessage(cleaned_to, str(text)))
            except Exception as exc:
                raise RuntimeError(f"oFono nie mogło wysłać SMS na numer {cleaned_to}: {exc}") from exc

        msg_id = dbus_msg_path.rsplit("/", 1)[-1] if dbus_msg_path else f"sms_{uuid.uuid4().hex[:10]}"
        return {
            "id": msg_id,
            "phone_number": cleaned_to,
            "body": str(text),
            "is_outgoing": True,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "attachments": [],
            "backend_mode": self._backend_mode,
        }

    def inject_incoming_sms(self, sender: str, text: str) -> Dict[str, Any]:
        payload = {
            "id": f"sms_{uuid.uuid4().hex[:10]}",
            "phone_number": sender.strip(),
            "body": str(text),
            "is_outgoing": False,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "attachments": [],
        }
        if self._on_sms_received is not None:
            self._on_sms_received(payload)
        return payload
