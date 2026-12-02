"""BlueZ D-Bus Bluetooth HFP (Hands-Free Profile) + PulseAudio/PipeWire call audio routing adapter.

Enables Ubuntu Touch to detect a paired Linux PC advertising HFP/HSP, connect the HFP
audio profile, and switch live call audio routing between the phone earpiece/mic and
the paired PC's speakers and microphone via PulseAudio/PipeWire (`pactl`).
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from backend.adapters.dbus_helpers import HAS_DBUS, dbus, dbus_to_python, get_system_bus
from backend.security.skeyx_store import normalize_mac

HFP_HF_UUID = "0000111e-0000-1000-8000-00805f9b34fb"
HFP_AG_UUID = "0000111f-0000-1000-8000-00805f9b34fb"
HSP_HS_UUID = "00001108-0000-1000-8000-00805f9b34fb"
HSP_AG_UUID = "00001112-0000-1000-8000-00805f9b34fb"
HFP_UUIDS = (HFP_HF_UUID, HFP_AG_UUID, HSP_HS_UUID, HSP_AG_UUID)


@dataclass
class BluetoothHfpDevice:
    address: str
    name: str
    paired: bool
    connected: bool
    hfp_supported: bool
    uuids: List[str]
    dbus_path: str = ""
    icon: str = "computer"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "address": self.address,
            "name": self.name,
            "paired": self.paired,
            "connected": self.connected,
            "hfp_supported": self.hfp_supported,
            "uuids": list(self.uuids),
            "icon": self.icon,
            "dbus_path": self.dbus_path,
        }


def _run_pactl(args: List[str]) -> tuple[int, str]:
    pactl = shutil.which("pactl")
    if not pactl:
        return 127, ""
    try:
        proc = subprocess.run([pactl, *args], capture_output=True, text=True, timeout=3)
        return proc.returncode, proc.stdout
    except Exception:
        return 1, ""


class BluetoothHfpAdapter:
    """Discovers paired PC with BlueZ HFP profile and switches call audio routing."""

    def __init__(
        self,
        *,
        simulation: Optional[bool] = None,
        preferred_mac: str = "",
        pactl_runner: Optional[Callable[[List[str]], tuple[int, str]]] = None,
        on_hfp_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._on_hfp_changed = on_hfp_changed
        self._pactl = pactl_runner or _run_pactl
        self._preferred_mac = self._safe_norm_mac(preferred_mac)

        self._bus: Optional[Any] = None
        self._adapter_powered = True
        self._backend_mode = "simulation"
        self._devices: Dict[str, BluetoothHfpDevice] = {}
        self._active_pc_mac: str = ""
        self._audio_routed_to_pc = False
        self._active_profile = "off"

        if simulation is False or (simulation is None and HAS_DBUS):
            self._try_connect_bluez()

        if self._backend_mode == "simulation":
            self._seed_simulated_pc()

    @staticmethod
    def _safe_norm_mac(mac: str) -> str:
        if not mac or not mac.strip():
            return ""
        try:
            return normalize_mac(mac)
        except ValueError:
            return mac.strip().upper()

    def _seed_simulated_pc(self) -> None:
        mac = self._preferred_mac or "10:20:30:40:50:60"
        self._devices = {
            mac: BluetoothHfpDevice(
                address=mac,
                name="Ubuntu Desktop (HFP)",
                paired=True,
                connected=False,
                hfp_supported=True,
                uuids=[HFP_HF_UUID, HFP_AG_UUID],
                icon="computer",
            )
        }

    def register_paired_pc_hint(self, name: str, mac_hint: str = "") -> None:
        """Updates simulated/hinted PC entry after QR pairing when running in simulation mode."""
        with self._lock:
            if self._backend_mode != "simulation":
                return
            mac = self._safe_norm_mac(mac_hint) or self._preferred_mac or "10:20:30:40:50:60"
            existing = self._devices.get(mac)
            self._devices[mac] = BluetoothHfpDevice(
                address=mac,
                name=f"{name} (HFP)",
                paired=True,
                connected=existing.connected if existing else False,
                hfp_supported=True,
                uuids=[HFP_HF_UUID, HFP_AG_UUID],
                icon="computer",
            )

    def _try_connect_bluez(self) -> None:
        bus = get_system_bus()
        if bus is None or dbus is None:
            return
        try:
            if not bus.name_has_owner("org.bluez"):
                return
            om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            objs = dbus_to_python(om.GetManagedObjects())
            adapters = [ifaces["org.bluez.Adapter1"] for ifaces in objs.values() if "org.bluez.Adapter1" in ifaces]
            if not adapters:
                return

            self._bus = bus
            self._backend_mode = "bluez-dbus"
            self._adapter_powered = any(bool(a.get("Powered", False)) for a in adapters)
            self._refresh_bluez_objects(objs)

            bus.add_signal_receiver(
                self._on_bluez_properties_changed,
                dbus_interface="org.freedesktop.DBus.Properties",
                signal_name="PropertiesChanged",
                bus_name="org.bluez",
                path_keyword="path",
            )
        except Exception:
            self._bus = None
            self._backend_mode = "simulation"

    def _refresh_bluez_objects(self, objs: Optional[Dict[str, Any]] = None) -> None:
        if self._bus is None or dbus is None:
            return
        if objs is None:
            om = dbus.Interface(self._bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            objs = dbus_to_python(om.GetManagedObjects())

        found: Dict[str, BluetoothHfpDevice] = {}
        active_mac = ""
        for path, ifaces in objs.items():
            if "org.bluez.Adapter1" in ifaces:
                self._adapter_powered = bool(ifaces["org.bluez.Adapter1"].get("Powered", True))
            dev = ifaces.get("org.bluez.Device1")
            if not dev or not bool(dev.get("Paired", False)):
                continue
            addr = self._safe_norm_mac(str(dev.get("Address", "")))
            if not addr:
                continue
            uuids = [str(u).lower() for u in (dev.get("UUIDs") or [])]
            hfp_ok = any(u in HFP_UUIDS for u in uuids)
            connected = bool(dev.get("Connected", False))
            device = BluetoothHfpDevice(
                address=addr,
                name=str(dev.get("Alias") or dev.get("Name") or addr),
                paired=True,
                connected=connected,
                hfp_supported=hfp_ok,
                uuids=uuids,
                dbus_path=path,
                icon=str(dev.get("Icon") or "computer"),
            )
            found[addr] = device
            if connected and hfp_ok:
                active_mac = addr

        with self._lock:
            self._devices = found
            self._active_pc_mac = active_mac
            if not active_mac:
                self._audio_routed_to_pc = False
                self._active_profile = "off"

    def _on_bluez_properties_changed(self, interface: str, changed: Any, _inv: Any, path: str = "") -> None:
        if interface not in ("org.bluez.Device1", "org.bluez.Adapter1"):
            return
        try:
            self._refresh_bluez_objects()
        except Exception:
            return
        self._emit_changed()

    def _emit_changed(self) -> None:
        if self._on_hfp_changed is not None:
            self._on_hfp_changed(self.get_status())

    @property
    def backend_mode(self) -> str:
        return self._backend_mode

    def list_devices(self) -> List[Dict[str, Any]]:
        if self._backend_mode == "bluez-dbus":
            try:
                self._refresh_bluez_objects()
            except Exception:
                pass
        with self._lock:
            return [d.to_dict() for d in self._devices.values()]

    def _pick_target_device(self, mac: str = "") -> Optional[BluetoothHfpDevice]:
        target = self._safe_norm_mac(mac) if mac else self._preferred_mac
        if target and target in self._devices:
            return self._devices[target]
        hfp_devs = [d for d in self._devices.values() if d.hfp_supported]
        computers = [d for d in hfp_devs if "computer" in d.icon.lower()]
        if computers:
            return computers[0]
        if hfp_devs:
            return hfp_devs[0]
        if self._devices:
            return next(iter(self._devices.values()))
        return None

    def connect_hfp(self, mac: str = "") -> Dict[str, Any]:
        with self._lock:
            dev = self._pick_target_device(mac)
            if dev is None:
                raise RuntimeError("Nie znaleziono sparowanego komputera Bluetooth z profilem HFP.")
            dbus_path = dev.dbus_path
            addr = dev.address

        if self._backend_mode == "bluez-dbus" and self._bus is not None and dbus is not None and dbus_path:
            dev_iface = dbus.Interface(self._bus.get_object("org.bluez", dbus_path), "org.bluez.Device1")
            connected_ok = False
            last_err: Optional[Exception] = None
            for uuid_candidate in (HFP_HF_UUID, HFP_AG_UUID, HSP_HS_UUID):
                if uuid_candidate in dev.uuids or not dev.uuids:
                    try:
                        dev_iface.ConnectProfile(uuid_candidate)
                        connected_ok = True
                        break
                    except Exception as exc:
                        last_err = exc
                        continue
            if not connected_ok:
                try:
                    dev_iface.Connect()
                except Exception as exc:
                    msg = str(exc or last_err or "")
                    if "not-powered" in msg.lower() or "notready" in msg.lower():
                        raise RuntimeError("Adapter Bluetooth na telefonie jest wyłączony — włącz Bluetooth w Ustawieniach.") from exc
                    raise RuntimeError(f"Nie udało się połączyć Bluetooth HFP z PC: {msg}") from exc
            self._refresh_bluez_objects()

        with self._lock:
            if addr in self._devices:
                self._devices[addr].connected = True
            self._active_pc_mac = addr
            self._active_profile = "hfp_connected"
        status = self.get_status()
        self._emit_changed()
        return status

    def disconnect_hfp(self, mac: str = "") -> Dict[str, Any]:
        self.route_audio_to_pc(False)
        with self._lock:
            target = self._safe_norm_mac(mac) or self._active_pc_mac
            dev = self._devices.get(target) if target else self._pick_target_device()
            dbus_path = dev.dbus_path if dev else ""
            addr = dev.address if dev else target

        if self._backend_mode == "bluez-dbus" and self._bus is not None and dbus is not None and dbus_path:
            try:
                dev_iface = dbus.Interface(self._bus.get_object("org.bluez", dbus_path), "org.bluez.Device1")
                dev_iface.Disconnect()
            except Exception:
                pass

        with self._lock:
            if addr and addr in self._devices:
                self._devices[addr].connected = False
            if self._active_pc_mac == addr or not addr:
                self._active_pc_mac = ""
            self._audio_routed_to_pc = False
            self._active_profile = "off"

        status = self.get_status()
        self._emit_changed()
        return status

    def _apply_pulseaudio_route(self, mac: str, to_pc: bool) -> str:
        """Switches PulseAudio/PipeWire card profiles and droid SCO ports when available."""
        mac_under = mac.replace(":", "_")
        card_prefix = f"bluez_card.{mac_under}"

        rc, cards_out = self._pactl(["list", "cards", "short"])
        if rc != 0:
            return "handsfree_head_unit" if to_pc else "phone_earpiece"

        bluez_card = ""
        droid_card = ""
        for line in cards_out.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            cname = parts[1]
            if cname == card_prefix or cname.startswith("bluez_card."):
                bluez_card = cname
            elif "droid" in cname:
                droid_card = cname

        chosen_profile = "handsfree_head_unit" if to_pc else "phone_earpiece"
        if bluez_card and to_pc:
            for profile in ("handsfree_head_unit", "headset_head_unit", "headset_head_unit_msbc", "hfp_hf", "a2dp_sink"):
                p_rc, _ = self._pactl(["set-card-profile", bluez_card, profile])
                if p_rc == 0:
                    chosen_profile = profile
                    break
        elif bluez_card and not to_pc:
            self._pactl(["set-card-profile", bluez_card, "a2dp_sink"])

        # Ubuntu Touch droid audio routing (voicecall Bluetooth SCO port vs phone earpiece)
        if droid_card:
            rc_s, sinks_out = self._pactl(["list", "sinks", "short"])
            if rc_s == 0:
                for line in sinks_out.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and not parts[1].startswith("bluez_") and "droid" in line.lower():
                        port = "output-bluetooth_sco" if to_pc else "output-earpiece"
                        self._pactl(["set-sink-port", parts[1], port])
            rc_src, srcs_out = self._pactl(["list", "sources", "short"])
            if rc_src == 0:
                for line in srcs_out.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and not parts[1].startswith("bluez_") and "droid" in line.lower():
                        port = "input-bluetooth_sco" if to_pc else "input-builtin_mic"
                        self._pactl(["set-source-port", parts[1], port])

        if to_pc:
            rc_s, sinks_out = self._pactl(["list", "sinks", "short"])
            if rc_s == 0:
                for line in sinks_out.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].startswith("bluez_"):
                        self._pactl(["set-default-sink", parts[1]])
                        break
            rc_src, srcs_out = self._pactl(["list", "sources", "short"])
            if rc_src == 0:
                for line in srcs_out.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].startswith("bluez_"):
                        self._pactl(["set-default-source", parts[1]])
                        break

        return chosen_profile

    def route_audio_to_pc(self, enabled: bool, mac: str = "") -> Dict[str, Any]:
        if enabled:
            with self._lock:
                already_connected = bool(self._active_pc_mac)
            if not already_connected:
                self.connect_hfp(mac)

        with self._lock:
            target_mac = self._safe_norm_mac(mac) or self._active_pc_mac

        if enabled and not target_mac:
            raise RuntimeError("Brak aktywnego połączenia Bluetooth HFP z komputerem.")

        if enabled:
            profile = self._apply_pulseaudio_route(target_mac, True)
            with self._lock:
                self._audio_routed_to_pc = True
                self._active_profile = profile
        else:
            if target_mac:
                self._apply_pulseaudio_route(target_mac, False)
            with self._lock:
                self._audio_routed_to_pc = False
                self._active_profile = "hfp_connected" if self._active_pc_mac else "off"

        status = self.get_status()
        self._emit_changed()
        return status

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            active_dev = self._devices.get(self._active_pc_mac) if self._active_pc_mac else None
            is_conn = active_dev is not None and active_dev.connected
            return {
                "available": self._adapter_powered or self._backend_mode == "simulation",
                "adapter_powered": self._adapter_powered,
                "backend_mode": self._backend_mode,
                "connected": is_conn,
                "hfp_connected": is_conn,
                "audio_routed": self._audio_routed_to_pc,
                "audio_routed_to_pc": self._audio_routed_to_pc,
                "active_route": "bluetooth_hfp_pc" if self._audio_routed_to_pc else "phone_earpiece",
                "active_profile": self._active_profile,
                "device_name": active_dev.name if active_dev else "",
                "device_mac": active_dev.address if active_dev else "",
                "active_device": active_dev.to_dict() if active_dev else None,
                "paired_devices": [d.to_dict() for d in self._devices.values()],
            }
