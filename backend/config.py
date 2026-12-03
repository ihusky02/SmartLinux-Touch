"""Persistent configuration and feature permission switches for Smart-Linux Touch."""

from __future__ import annotations

import json
import os
import socket
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend import __app_id__, __github_repo__

DEFAULT_DAEMON_PORT = 48722


def default_data_dir() -> Path:
    """Returns the persistent data directory for SmartLinux-Mobile."""
    override = os.environ.get("SMARTLINUX_TOUCH_DATA_DIR")
    if override:
        return Path(override)
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
    return base / __app_id__


@dataclass
class PermissionSettings:
    """User-controlled permission toggles exposed in the Lomiri UI."""

    calls: bool = True
    sms_mms: bool = True
    notifications: bool = True
    bluetooth_hfp: bool = True
    files: bool = True

    def to_dict(self) -> Dict[str, bool]:
        return {
            "calls": bool(self.calls),
            "sms_mms": bool(self.sms_mms),
            "notifications": bool(self.notifications),
            "bluetooth_hfp": bool(self.bluetooth_hfp),
            "files": bool(self.files),
        }


@dataclass
class TouchConfig:
    """Runtime settings for the Ubuntu Touch companion daemon."""

    port: int = DEFAULT_DAEMON_PORT
    bind_host: str = "0.0.0.0"
    device_name: str = ""
    device_model: str = ""
    permissions: PermissionSettings = field(default_factory=PermissionSettings)
    auto_route_hfp: bool = True
    simulation_fallback: bool = True
    notification_filter_mode: str = "all"  # "all" | "whitelist" | "blacklist"
    notification_filter_apps: List[str] = field(default_factory=list)
    do_not_disturb: bool = False
    bluetooth_preferred_mac: str = ""
    auto_check_updates: bool = True
    github_repo: str = __github_repo__
    files_root: str = ""

    def __post_init__(self) -> None:
        if not self.device_name:
            self.device_name = _detect_device_name()
        if not self.device_model:
            self.device_model = _detect_device_model()
        if self.notification_filter_mode not in ("all", "whitelist", "blacklist"):
            self.notification_filter_mode = "all"
        if not self.github_repo or "/" not in self.github_repo:
            self.github_repo = __github_repo__
        self.port = max(1, min(65535, int(self.port)))

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["permissions"] = self.permissions.to_dict()
        return data

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> TouchConfig:
        perm_raw = raw.get("permissions") or {}
        perms = PermissionSettings(
            calls=bool(perm_raw.get("calls", True)),
            sms_mms=bool(perm_raw.get("sms_mms", True)),
            notifications=bool(perm_raw.get("notifications", True)),
            bluetooth_hfp=bool(perm_raw.get("bluetooth_hfp", True)),
            files=bool(perm_raw.get("files", True)),
        )
        apps_raw = raw.get("notification_filter_apps") or []
        return cls(
            port=int(raw.get("port", DEFAULT_DAEMON_PORT)),
            bind_host=str(raw.get("bind_host", "0.0.0.0")),
            device_name=str(raw.get("device_name", "")),
            device_model=str(raw.get("device_model", "")),
            permissions=perms,
            auto_route_hfp=bool(raw.get("auto_route_hfp", True)),
            simulation_fallback=bool(raw.get("simulation_fallback", True)),
            notification_filter_mode=str(raw.get("notification_filter_mode", "all")),
            notification_filter_apps=[str(a).strip() for a in apps_raw if str(a).strip()],
            do_not_disturb=bool(raw.get("do_not_disturb", False)),
            bluetooth_preferred_mac=str(raw.get("bluetooth_preferred_mac", "")).strip().upper(),
            auto_check_updates=bool(raw.get("auto_check_updates", True)),
            github_repo=str(raw.get("github_repo", __github_repo__)).strip() or __github_repo__,
            files_root=str(raw.get("files_root", "")).strip(),
        )


def _detect_device_name() -> str:
    for candidate in (Path("/etc/deviceinfo/pretty_name"), Path("/etc/hostname")):
        try:
            if candidate.is_file():
                val = candidate.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            pass
    return socket.gethostname() or "Ubuntu Touch"


def _detect_device_model() -> str:
    for candidate in (
        Path("/etc/deviceinfo/product"),
        Path("/sys/devices/virtual/dmi/id/product_name"),
        Path("/proc/device-tree/model"),
    ):
        try:
            if candidate.is_file():
                val = candidate.read_text(encoding="utf-8", errors="ignore").replace("\x00", "").strip()
                if val:
                    return f"{val} · Ubuntu Touch"
        except OSError:
            pass
    return "Ubuntu Touch · Lomiri"


class ConfigStore:
    """Thread-safe JSON persistence for TouchConfig."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else (default_data_dir() / "config.json")
        self._lock = threading.Lock()

    def load(self) -> TouchConfig:
        with self._lock:
            try:
                if self.path.is_file():
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        return TouchConfig.from_dict(raw)
            except Exception:
                pass
            return TouchConfig()

    def save(self, config: TouchConfig) -> Path:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
            return self.path
