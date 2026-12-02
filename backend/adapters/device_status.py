"""Device status adapter (`UPower`, `/sys/class/power_supply`, `/etc/os-release`, network)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from backend.adapters.dbus_helpers import HAS_DBUS, dbus, dbus_to_python, get_system_bus
from backend.config import TouchConfig
from backend.security.skeyx_store import detect_local_ip, detect_local_mac


def _detect_os_version() -> str:
    for path in (Path("/etc/os-release"), Path("/etc/lsb-release")):
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for line in text.splitlines():
                if line.startswith("PRETTY_NAME="):
                    val = line.split("=", 1)[1].strip().strip('"')
                    if "ubuntu" in val.lower() and Path("/etc/deviceinfo").is_dir():
                        return val.replace("Ubuntu", "Ubuntu Touch")
                    return val
        except OSError:
            continue
    return "Ubuntu Touch 24.04"


def _read_sysfs_battery() -> Optional[tuple[int, bool]]:
    power_dir = Path("/sys/class/power_supply")
    if not power_dir.is_dir():
        return None
    try:
        for entry in sorted(power_dir.iterdir()):
            type_file = entry / "type"
            cap_file = entry / "capacity"
            if not cap_file.is_file():
                continue
            if type_file.is_file():
                ptype = type_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
                if ptype != "battery":
                    continue
            level = max(0, min(100, int(cap_file.read_text(encoding="utf-8").strip())))
            status_file = entry / "status"
            status_txt = status_file.read_text(encoding="utf-8", errors="ignore").strip().lower() if status_file.is_file() else ""
            return level, status_txt in ("charging", "full")
    except (OSError, ValueError):
        pass
    return None


class DeviceStatusAdapter:
    """Provides hardware, battery, OS, and network metadata for `/api/v1/device/info`."""

    def __init__(
        self,
        config: TouchConfig,
        *,
        simulation: Optional[bool] = None,
        on_status_updated: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._config = config
        self._on_status_updated = on_status_updated
        self._lock = threading.Lock()
        self._bus: Optional[Any] = None
        self._upower_props: Optional[Any] = None
        self._battery_level = 88
        self._is_charging = False
        self._backend_mode = "simulation"

        if simulation is False or (simulation is None and HAS_DBUS):
            self._try_connect_upower()

        if self._backend_mode != "upower-dbus":
            sysfs = _read_sysfs_battery()
            if sysfs is not None:
                self._battery_level, self._is_charging = sysfs
                self._backend_mode = "sysfs"

    def _try_connect_upower(self) -> None:
        bus = get_system_bus()
        if bus is None or dbus is None:
            return
        try:
            if not bus.name_has_owner("org.freedesktop.UPower"):
                return
            display_path = "/org/freedesktop/UPower/devices/DisplayDevice"
            proxy = bus.get_object("org.freedesktop.UPower", display_path)
            props_iface = dbus.Interface(proxy, "org.freedesktop.DBus.Properties")
            props = dbus_to_python(props_iface.GetAll("org.freedesktop.UPower.Device"))
            if props.get("IsPresent", True):
                self._bus = bus
                self._upower_props = props_iface
                self._battery_level = max(0, min(100, int(round(float(props.get("Percentage", 100))))))
                # UPower State: 1 = Charging, 4 = Fully charged
                self._is_charging = int(props.get("State", 0)) in (1, 4)
                self._backend_mode = "upower-dbus"
                bus.add_signal_receiver(
                    self._on_upower_properties_changed,
                    dbus_interface="org.freedesktop.DBus.Properties",
                    signal_name="PropertiesChanged",
                    bus_name="org.freedesktop.UPower",
                    path=display_path,
                )
        except Exception:
            pass

    def _on_upower_properties_changed(self, interface: str, changed: Any, _invalidated: Any) -> None:
        if interface != "org.freedesktop.UPower.Device":
            return
        parsed = dbus_to_python(changed)
        with self._lock:
            if "Percentage" in parsed:
                self._battery_level = max(0, min(100, int(round(float(parsed["Percentage"])))))
            if "State" in parsed:
                self._is_charging = int(parsed["State"]) in (1, 4)
        if self._on_status_updated is not None:
            self._on_status_updated(self.get_device_info())

    @property
    def backend_mode(self) -> str:
        return self._backend_mode

    def set_simulated_battery(self, level: int, charging: bool) -> Dict[str, Any]:
        with self._lock:
            self._battery_level = max(0, min(100, int(level)))
            self._is_charging = bool(charging)
        info = self.get_device_info()
        if self._on_status_updated is not None:
            self._on_status_updated(info)
        return info

    def refresh_battery(self) -> None:
        if self._upower_props is not None:
            try:
                props = dbus_to_python(self._upower_props.GetAll("org.freedesktop.UPower.Device"))
                with self._lock:
                    self._battery_level = max(0, min(100, int(round(float(props.get("Percentage", self._battery_level))))))
                    self._is_charging = int(props.get("State", 0)) in (1, 4)
                return
            except Exception:
                pass
        sysfs = _read_sysfs_battery()
        if sysfs is not None:
            with self._lock:
                self._battery_level, self._is_charging = sysfs

    def get_device_info(self, hfp_status: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.refresh_battery()
        with self._lock:
            battery = self._battery_level
            charging = self._is_charging
            mode = self._backend_mode

        return {
            "deviceName": self._config.device_name,
            "model": self._config.device_model,
            "osVersion": _detect_os_version(),
            "ipAddress": detect_local_ip(),
            "macAddress": detect_local_mac(),
            "port": self._config.port,
            "batteryLevel": battery,
            "isCharging": charging,
            "isConnected": True,
            "isMock": mode == "simulation",
            "backendMode": mode,
            "permissions": self._config.permissions.to_dict(),
            "bluetoothHfp": hfp_status or {},
        }
