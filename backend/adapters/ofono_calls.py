"""oFono VoiceCallManager / VoiceCall adapter with simulation fallback."""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.adapters.dbus_helpers import HAS_DBUS, dbus, dbus_to_python, get_system_bus


def _map_ofono_state(ofono_state: str) -> str:
    mapping = {
        "dialing": "dialing",
        "alerting": "dialing",
        "incoming": "ringing",
        "waiting": "ringing",
        "active": "active",
        "held": "active",
        "disconnected": "ended",
    }
    return mapping.get(ofono_state.lower(), "idle")


@dataclass
class CallStateRecord:
    call_id: str
    phone_number: str
    contact_name: str = ""
    status: str = "idle"  # idle | dialing | ringing | active | ended
    is_incoming: bool = False
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    answered_at_mono: Optional[float] = None
    created_mono: float = field(default_factory=time.monotonic)
    duration_seconds: int = 0
    audio_route: str = "phone_earpiece"
    dbus_path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        dur = self.duration_seconds
        if self.status == "active" and self.answered_at_mono is not None:
            dur = max(dur, int(time.monotonic() - self.answered_at_mono))
        return {
            "call_id": self.call_id,
            "phone_number": self.phone_number,
            "contact_name": self.contact_name or self.phone_number,
            "status": self.status,
            "is_incoming": self.is_incoming,
            "started_at": self.started_at,
            "duration_seconds": dur,
            "audio_route": self.audio_route,
        }


class OfonoCallsAdapter:
    """Manages outgoing and incoming voice calls via `org.ofono.VoiceCallManager` or simulation."""

    def __init__(
        self,
        *,
        history_sqlite_path: Optional[Path] = None,
        name_resolver: Optional[Callable[[], Dict[str, str]]] = None,
        simulation: Optional[bool] = None,
        on_call_incoming: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_call_state_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._on_call_incoming = on_call_incoming
        self._on_call_state_changed = on_call_state_changed
        self._name_resolver = name_resolver
        self._simulation = simulation
        self._ut_history_db = (
            Path(history_sqlite_path)
            if history_sqlite_path is not None
            else (Path.home() / ".local" / "share" / "history-service" / "history.sqlite")
        )
        self._lock = threading.Lock()
        self._active_call: Optional[CallStateRecord] = None
        self._history: List[CallStateRecord] = []

        self._bus: Optional[Any] = None
        self._modem_path: Optional[str] = None
        self._vcm: Optional[Any] = None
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
            candidates = [
                (modem_path, props)
                for modem_path, props in modems
                if "org.ofono.VoiceCallManager" in props.get("Interfaces", [])
            ]
            candidates.sort(
                key=lambda item: (bool(item[1].get("Online")), bool(item[1].get("Powered"))),
                reverse=True,
            )
            if candidates:
                modem_path, _props = candidates[0]
                self._bus = bus
                self._modem_path = modem_path
                self._vcm = dbus.Interface(
                    bus.get_object("org.ofono", modem_path),
                    "org.ofono.VoiceCallManager",
                )
                self._backend_mode = "ofono-dbus"
                bus.add_signal_receiver(
                    self._on_dbus_call_added,
                    dbus_interface="org.ofono.VoiceCallManager",
                    signal_name="CallAdded",
                    bus_name="org.ofono",
                    path=modem_path,
                )
                bus.add_signal_receiver(
                    self._on_dbus_call_removed,
                    dbus_interface="org.ofono.VoiceCallManager",
                    signal_name="CallRemoved",
                    bus_name="org.ofono",
                    path=modem_path,
                )
                bus.add_signal_receiver(
                    self._on_dbus_call_property_changed,
                    dbus_interface="org.ofono.VoiceCall",
                    signal_name="PropertyChanged",
                    bus_name="org.ofono",
                    path_keyword="path",
                )
                self._sync_existing_dbus_calls()
        except Exception:
            self._vcm = None
            self._backend_mode = "simulation"

    def _sync_existing_dbus_calls(self) -> None:
        if self._vcm is None:
            return
        try:
            calls = dbus_to_python(self._vcm.GetCalls())
            for call_path, props in calls:
                self._ingest_dbus_call(call_path, props, emit=False)
        except Exception:
            pass

    def _ingest_dbus_call(self, call_path: str, props: Dict[str, Any], *, emit: bool = True) -> None:
        state = _map_ofono_state(str(props.get("State", "idle")))
        number = str(props.get("LineIdentification", "") or "Unknown")
        name = str(props.get("Name", "") or number)
        is_incoming = str(props.get("State", "")).lower() in ("incoming", "waiting")
        rec = CallStateRecord(
            call_id=call_path.rsplit("/", 1)[-1] or uuid.uuid4().hex[:8],
            phone_number=number,
            contact_name=name,
            status=state,
            is_incoming=is_incoming,
            dbus_path=call_path,
        )
        if state == "active":
            rec.answered_at_mono = time.monotonic()

        with self._lock:
            self._active_call = None if state == "ended" else rec
            if not any(h.call_id == rec.call_id for h in self._history):
                self._history.insert(0, rec)

        if emit:
            payload = rec.to_dict()
            if state == "ringing" and self._on_call_incoming is not None:
                self._on_call_incoming(payload)
            if self._on_call_state_changed is not None:
                self._on_call_state_changed(payload)

    def _on_dbus_call_added(self, call_path: Any, props: Any) -> None:
        self._ingest_dbus_call(str(call_path), dbus_to_python(props), emit=True)

    def _on_dbus_call_removed(self, call_path: Any) -> None:
        path_str = str(call_path)
        payload: Optional[Dict[str, Any]] = None
        with self._lock:
            if self._active_call is not None and self._active_call.dbus_path == path_str:
                call = self._active_call
                if call.answered_at_mono is not None:
                    call.duration_seconds = max(0, int(time.monotonic() - call.answered_at_mono))
                call.status = "ended"
                payload = call.to_dict()
                self._active_call = None
        if payload is not None and self._on_call_state_changed is not None:
            self._on_call_state_changed(payload)

    def _on_dbus_call_property_changed(self, name: Any, value: Any, path: str = "") -> None:
        prop_name = str(name)
        prop_val = dbus_to_python(value)
        payload: Optional[Dict[str, Any]] = None
        with self._lock:
            call = self._active_call
            if call is None or (path and call.dbus_path and call.dbus_path != path):
                return
            if prop_name == "State":
                mapped = _map_ofono_state(str(prop_val))
                call.status = mapped
                if mapped == "active" and call.answered_at_mono is None:
                    call.answered_at_mono = time.monotonic()
                elif mapped == "ended":
                    if call.answered_at_mono is not None:
                        call.duration_seconds = max(0, int(time.monotonic() - call.answered_at_mono))
                    self._active_call = None
                payload = call.to_dict()
            elif prop_name == "LineIdentification":
                call.phone_number = str(prop_val)
                payload = call.to_dict()
        if payload is not None and self._on_call_state_changed is not None:
            self._on_call_state_changed(payload)

    def _emit_state(self, payload: Dict[str, Any]) -> None:
        if self._on_call_state_changed is not None:
            self._on_call_state_changed(payload)

    def set_audio_route_label(self, route: str) -> Optional[Dict[str, Any]]:
        payload: Optional[Dict[str, Any]] = None
        with self._lock:
            if self._active_call is not None:
                self._active_call.audio_route = route
                payload = self._active_call.to_dict()
        if payload is not None:
            self._emit_state(payload)
        return payload

    def get_active_call(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._active_call.to_dict() if self._active_call is not None else None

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
            return alias.strip() or "Nieznany"
        digits = "".join(ch for ch in s if ch.isdigit())
        if len(digits) >= 6:
            key = digits[-9:] if len(digits) >= 9 else digits
            if key in name_map:
                return name_map[key]
        if alias and alias.strip() and alias.strip() != s:
            return alias.strip()
        return s

    def _read_ut_voice_history(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Reads persistent voice call logs from Ubuntu Touch `history-service` SQLite."""
        if self._simulation is True or not self._ut_history_db.is_file():
            return []
        name_map = self._get_phone_name_map()
        try:
            conn = sqlite3.connect(f"file:{self._ut_history_db}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "voice_events" not in tables:
                    return []
                ve_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(voice_events)")}
                part_cols = (
                    {str(r[1]) for r in conn.execute("PRAGMA table_info(thread_participants)")}
                    if "thread_participants" in tables
                    else set()
                )
                has_alias = "alias" in part_cols

                participants_by_thread: Dict[str, Tuple[str, str]] = {}
                if "thread_participants" in tables:
                    q_part = (
                        "SELECT threadId, participantId, alias FROM thread_participants"
                        if has_alias
                        else "SELECT threadId, participantId FROM thread_participants"
                    )
                    for pr in conn.execute(q_part):
                        tid = str(pr["threadId"] or "")
                        pid = str(pr["participantId"] or "").strip()
                        if not tid or not pid or pid == "self":
                            continue
                        if tid not in participants_by_thread:
                            alias = str(pr["alias"] or "").strip() if has_alias else ""
                            participants_by_thread[tid] = (pid, alias)

                select_fields = [c for c in ("eventId", "threadId", "senderId", "timestamp", "duration", "missed", "remoteParticipant") if c in ve_cols]
                if not select_fields:
                    return []
                order_col = "timestamp" if "timestamp" in ve_cols else "rowid"
                rows = conn.execute(
                    f"SELECT {', '.join(select_fields)} FROM voice_events ORDER BY {order_col} DESC LIMIT ?",
                    (max(1, min(int(limit), 500)),),
                ).fetchall()

                out: List[Dict[str, Any]] = []
                for idx, row in enumerate(rows):
                    keys = row.keys()
                    ev_id = str(row["eventId"]) if "eventId" in keys and row["eventId"] else f"utcall_{idx}"
                    tid = str(row["threadId"]) if "threadId" in keys and row["threadId"] else ""
                    sender = str(row["senderId"]) if "senderId" in keys and row["senderId"] else ""
                    remote = str(row["remoteParticipant"]) if "remoteParticipant" in keys and row["remoteParticipant"] else ""
                    part_phone, part_alias = participants_by_thread.get(tid, ("", ""))

                    is_outgoing = sender == "self"
                    phone = remote or ("" if is_outgoing else sender) or part_phone or tid or "Nieznany"
                    missed = bool(row["missed"]) if "missed" in keys and row["missed"] is not None else False
                    duration = max(0, int(row["duration"] or 0)) if "duration" in keys else 0
                    ts = str(row["timestamp"]) if "timestamp" in keys and row["timestamp"] else ""
                    direction = "outgoing" if is_outgoing else ("missed" if missed else "incoming")

                    out.append(
                        {
                            "call_id": ev_id,
                            "thread_id": tid,
                            "phone_number": phone,
                            "contact_name": self._resolve_contact_label(phone, name_map, part_alias),
                            "status": "missed" if missed else "ended",
                            "direction": direction,
                            "is_incoming": not is_outgoing,
                            "missed": missed,
                            "started_at": ts,
                            "duration_seconds": duration,
                            "audio_route": "phone_earpiece",
                            "source": "ut-history-sqlite",
                        }
                    )
                return out
            finally:
                conn.close()
        except Exception:
            return []

    def get_history(self, *, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            session_items: List[Dict[str, Any]] = []
            for c in self._history:
                item = c.to_dict()
                item.setdefault("direction", "incoming" if item.get("is_incoming") else "outgoing")
                item.setdefault("missed", False)
                item.setdefault("source", "session")
                session_items.append(item)

        ut_items = self._read_ut_voice_history(limit=max(1, limit + offset))
        seen_ids = {str(item.get("call_id", "")) for item in session_items if item.get("call_id")}
        merged = list(session_items)
        for uitem in ut_items:
            cid = str(uitem.get("call_id", ""))
            if cid and cid in seen_ids:
                continue
            merged.append(uitem)

        merged.sort(key=lambda item: str(item.get("started_at", "")), reverse=True)
        start = max(0, int(offset))
        end = start + max(1, int(limit))
        return merged[start:end]

    def dial(self, phone_number: str, contact_name: str = "", *, audio_route: str = "phone_earpiece") -> Dict[str, Any]:
        raw = phone_number.strip()
        if not raw:
            raise ValueError("Numer telefonu jest wymagany.")
        has_plus = raw.startswith("+")
        dial_chars = "".join(ch for ch in raw if ch.isdigit() or ch in "*#")
        if not dial_chars:
            raise ValueError(f"Nieprawidłowy numer telefonu: {phone_number!r}")
        cleaned = f"+{dial_chars}" if has_plus else dial_chars

        dbus_path = ""
        if self._vcm is not None:
            try:
                dbus_path = str(self._vcm.Dial(cleaned, ""))
            except Exception as exc:
                raise RuntimeError(f"oFono nie mogło wykonać połączenia na {cleaned}: {exc}") from exc

        rec = CallStateRecord(
            call_id=(dbus_path.rsplit("/", 1)[-1] if dbus_path else uuid.uuid4().hex[:8]),
            phone_number=cleaned,
            contact_name=contact_name or cleaned,
            status="dialing" if self._vcm is not None else "active",
            is_incoming=False,
            answered_at_mono=(None if self._vcm is not None else time.monotonic()),
            audio_route=audio_route,
            dbus_path=dbus_path,
        )
        with self._lock:
            self._active_call = rec
            self._history.insert(0, rec)

        payload = rec.to_dict()
        self._emit_state(payload)
        return payload

    def simulate_incoming(
        self,
        phone_number: str,
        contact_name: str = "",
        *,
        audio_route: str = "phone_earpiece",
    ) -> Dict[str, Any]:
        rec = CallStateRecord(
            call_id=uuid.uuid4().hex[:8],
            phone_number=phone_number.strip(),
            contact_name=contact_name.strip() or phone_number.strip(),
            status="ringing",
            is_incoming=True,
            audio_route=audio_route,
        )
        with self._lock:
            self._active_call = rec
            self._history.insert(0, rec)

        payload = rec.to_dict()
        if self._on_call_incoming is not None:
            self._on_call_incoming(payload)
        self._emit_state(payload)
        return payload

    def answer(self, *, audio_route: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            call = self._active_call
            if call is None:
                raise RuntimeError("Brak połączenia przychodzącego do odebrania.")
            dbus_path = call.dbus_path

        if self._bus is not None and dbus is not None and dbus_path:
            vc = dbus.Interface(self._bus.get_object("org.ofono", dbus_path), "org.ofono.VoiceCall")
            vc.Answer()

        with self._lock:
            call = self._active_call
            if call is None:
                raise RuntimeError("Połączenie zakończyło się przed odebraniem.")
            call.status = "active"
            call.answered_at_mono = time.monotonic()
            if audio_route:
                call.audio_route = audio_route
            payload = call.to_dict()

        self._emit_state(payload)
        return payload

    def reject(self) -> Dict[str, Any]:
        return self._terminate_call(reason="rejected")

    def hangup(self) -> Dict[str, Any]:
        return self._terminate_call(reason="ended")

    def _terminate_call(self, *, reason: str) -> Dict[str, Any]:
        with self._lock:
            call = self._active_call
            if call is None:
                return {"status": "idle", "terminated": False}
            dbus_path = call.dbus_path

        if self._bus is not None and dbus is not None and dbus_path:
            try:
                vc = dbus.Interface(self._bus.get_object("org.ofono", dbus_path), "org.ofono.VoiceCall")
                vc.Hangup()
            except Exception:
                if self._vcm is not None:
                    self._vcm.HangupAll()
        elif self._vcm is not None:
            self._vcm.HangupAll()

        with self._lock:
            call = self._active_call
            if call is None:
                return {"status": "ended", "terminated": True}
            if call.answered_at_mono is not None:
                call.duration_seconds = max(0, int(time.monotonic() - call.answered_at_mono))
            call.status = "ended"
            payload = call.to_dict()
            payload["reason"] = reason
            self._active_call = None

        self._emit_state(payload)
        return payload
