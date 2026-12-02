"""Ubuntu Touch notification monitor (`org.freedesktop.Notifications` / Lomiri Postal) with filtering."""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from backend.adapters.dbus_helpers import HAS_DBUS, dbus, dbus_to_python, get_session_bus
from backend.config import TouchConfig


class NotificationsBusAdapter:
    """Captures Ubuntu Touch app notifications over D-Bus and handles remote dismissal."""

    def __init__(
        self,
        config: TouchConfig,
        *,
        simulation: Optional[bool] = None,
        on_notification_posted: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_notification_dismissed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._config = config
        self._on_posted = on_notification_posted
        self._on_dismissed = on_notification_dismissed
        self._lock = threading.Lock()
        self._notifications: Dict[str, Dict[str, Any]] = {}

        self._bus: Optional[Any] = None
        self._monitor_bus: Optional[Any] = None
        self._notify_iface: Optional[Any] = None
        self._backend_mode = "simulation"

        if simulation is False or (simulation is None and HAS_DBUS):
            self._try_attach_dbus_monitor()

    @property
    def backend_mode(self) -> str:
        return self._backend_mode

    def _try_attach_dbus_monitor(self) -> None:
        bus = get_session_bus()
        if bus is None or dbus is None:
            return
        try:
            if bus.name_has_owner("org.freedesktop.Notifications"):
                self._bus = bus
                self._notify_iface = dbus.Interface(
                    bus.get_object("org.freedesktop.Notifications", "/org/freedesktop/Notifications"),
                    "org.freedesktop.Notifications",
                )

            # Use a separate private connection for D-Bus Monitoring (Becoming a monitor disables normal calls)
            mon_bus = get_session_bus(private=True)
            if mon_bus is not None:
                mon_iface = dbus.Interface(
                    mon_bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus"),
                    "org.freedesktop.DBus.Monitoring",
                )
                rules = dbus.Array(
                    [
                        "type='method_call',interface='org.freedesktop.Notifications',member='Notify'",
                        "type='signal',interface='org.freedesktop.Notifications',member='NotificationClosed'",
                        "type='method_call',interface='com.lomiri.Postal',member='Post'",
                        "type='method_call',interface='com.canonical.Postal',member='Post'",
                    ],
                    signature="s",
                )
                mon_iface.BecomeMonitor(rules, dbus.UInt32(0))
                mon_bus.add_message_filter(self._on_dbus_message)
                self._monitor_bus = mon_bus
                self._backend_mode = "dbus-monitor"
        except Exception:
            self._monitor_bus = None
            if self._notify_iface is not None:
                self._backend_mode = "dbus-notify-only"

    def _on_dbus_message(self, _conn: Any, msg: Any) -> Any:
        try:
            iface = msg.get_interface() or ""
            member = msg.get_member() or ""
            args = [dbus_to_python(a) for a in msg.get_args_list()]
            if iface == "org.freedesktop.Notifications" and member == "Notify" and len(args) >= 5:
                app_name = str(args[0] or "Ubuntu Touch")
                replaces_id = int(args[1] or 0)
                summary = str(args[3] or "")
                body = str(args[4] or "")
                hints = args[6] if len(args) > 6 and isinstance(args[6], dict) else {}
                app_id = str(hints.get("desktop-entry") or app_name)
                self.post_notification(
                    app_id=app_id,
                    app_name=app_name,
                    title=summary,
                    body=body,
                    dbus_id=replaces_id or None,
                )
            elif iface in ("com.lomiri.Postal", "com.canonical.Postal") and member == "Post" and len(args) >= 2:
                app_id = str(args[0] or "lomiri.app")
                raw_json = str(args[1] or "{}")
                import json

                try:
                    postal = json.loads(raw_json)
                except Exception:
                    postal = {}
                card = (postal.get("notification") or {}).get("card") or {}
                self.post_notification(
                    app_id=app_id,
                    app_name=app_id.split("_")[0],
                    title=str(card.get("summary") or app_id),
                    body=str(card.get("body") or ""),
                )
            elif iface == "org.freedesktop.Notifications" and member == "NotificationClosed" and args:
                dbus_id = int(args[0])
                target_id = None
                with self._lock:
                    for nid, item in self._notifications.items():
                        if item.get("dbus_id") == dbus_id and not item.get("dismissed"):
                            target_id = nid
                            break
                if target_id:
                    self.dismiss_notification(target_id, forward_dbus=False)
        except Exception:
            pass
        return None

    def _is_allowed(self, app_id: str, app_name: str) -> bool:
        if self._config.do_not_disturb or not self._config.permissions.notifications:
            return False
        mode = self._config.notification_filter_mode
        entries = {a.lower() for a in self._config.notification_filter_apps}
        candidates = {app_id.lower(), app_name.lower()}
        if mode == "whitelist":
            return bool(entries & candidates)
        if mode == "blacklist":
            return not bool(entries & candidates)
        return True

    def post_notification(
        self,
        *,
        app_id: str,
        app_name: str,
        title: str,
        body: str,
        icon_b64: str = "",
        dbus_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self._is_allowed(app_id, app_name):
            return None

        nid = f"notif_{uuid.uuid4().hex[:10]}"
        item = {
            "id": nid,
            "app_id": app_id,
            "app_name": app_name,
            "title": title,
            "body": body,
            "icon_b64": icon_b64,
            "dbus_id": dbus_id,
            "dismissed": False,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._notifications[nid] = item

        if self._on_posted is not None:
            self._on_posted(dict(item))
        return dict(item)

    def list_notifications(self, *, include_dismissed: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            items = [
                dict(n)
                for n in self._notifications.values()
                if include_dismissed or not n.get("dismissed", False)
            ]
        items.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
        return items

    def dismiss_notification(self, notif_id: str, *, forward_dbus: bool = True) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._notifications.get(notif_id)
            if item is None:
                return None
            item["dismissed"] = True
            item["dismissed_at"] = datetime.now(timezone.utc).isoformat()
            dbus_id = item.get("dbus_id")
            snapshot = dict(item)

        if forward_dbus and dbus_id and self._notify_iface is not None and dbus is not None:
            try:
                self._notify_iface.CloseNotification(dbus.UInt32(int(dbus_id)))
            except Exception:
                pass

        if self._on_dismissed is not None:
            self._on_dismissed(snapshot)
        return snapshot
