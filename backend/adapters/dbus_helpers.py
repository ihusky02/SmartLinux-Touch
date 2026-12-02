"""Safe D-Bus session/system helpers and GLib MainLoop manager for Ubuntu Touch."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

try:
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop

    HAS_DBUS = True
except ImportError:  # pragma: no cover - optional in pure unit test envs
    dbus = None  # type: ignore[assignment]
    DBusGMainLoop = None  # type: ignore[assignment]
    HAS_DBUS = False

try:
    from gi.repository import GLib

    HAS_GLIB = True
except ImportError:  # pragma: no cover
    GLib = None  # type: ignore[assignment]
    HAS_GLIB = False


_MAINLOOP_LOCK = threading.Lock()
_GLIB_LOOP: Any = None
_GLIB_THREAD: Optional[threading.Thread] = None
_DBUS_LOOP_INIT = False


def init_dbus_glib_loop() -> bool:
    """Initializes the GLib D-Bus main loop and starts a background loop thread if available."""
    global _DBUS_LOOP_INIT, _GLIB_LOOP, _GLIB_THREAD
    if not HAS_DBUS or not HAS_GLIB:
        return False

    with _MAINLOOP_LOCK:
        if not _DBUS_LOOP_INIT:
            DBusGMainLoop(set_as_default=True)
            _DBUS_LOOP_INIT = True
        if _GLIB_LOOP is None:
            _GLIB_LOOP = GLib.MainLoop()
            _GLIB_THREAD = threading.Thread(
                target=_GLIB_LOOP.run,
                name="smartlinux-dbus-glib",
                daemon=True,
            )
            _GLIB_THREAD.start()
        return True


def stop_dbus_glib_loop() -> None:
    global _GLIB_LOOP, _GLIB_THREAD
    with _MAINLOOP_LOCK:
        if _GLIB_LOOP is not None:
            try:
                _GLIB_LOOP.quit()
            except Exception:
                pass
            _GLIB_LOOP = None
        _GLIB_THREAD = None


def get_system_bus() -> Optional[Any]:
    if not HAS_DBUS:
        return None
    try:
        init_dbus_glib_loop()
        return dbus.SystemBus()
    except Exception:
        return None


def get_session_bus(*, private: bool = False) -> Optional[Any]:
    if not HAS_DBUS:
        return None
    try:
        init_dbus_glib_loop()
        return dbus.SessionBus(private=private)
    except Exception:
        return None


def dbus_to_python(value: Any) -> Any:
    """Recursively converts `dbus.*` proxy types into plain Python primitives."""
    if not HAS_DBUS:
        return value
    if isinstance(value, (dbus.String, dbus.ObjectPath, dbus.Signature)):
        return str(value)
    if isinstance(value, dbus.Boolean):
        return bool(value)
    if isinstance(value, (dbus.Byte, dbus.Int16, dbus.UInt16, dbus.Int32, dbus.UInt32, dbus.Int64, dbus.UInt64)):
        return int(value)
    if isinstance(value, dbus.Double):
        return float(value)
    if isinstance(value, dbus.Dictionary):
        return {dbus_to_python(k): dbus_to_python(v) for k, v in value.items()}
    if isinstance(value, (dbus.Array, list, tuple)):
        return [dbus_to_python(item) for item in value]
    return value


def is_ubuntu_touch_os() -> bool:
    """Returns True if running on Ubuntu Touch (Lomiri / Halium / UBPorts)."""
    for candidate in (Path("/etc/os-release"), Path("/etc/ubuntu-touch-release")):
        try:
            if candidate.is_file():
                txt = candidate.read_text(encoding="utf-8", errors="ignore").lower()
                if "ubuntu touch" in txt or "ubports" in txt or "lomiri" in txt:
                    return True
        except OSError:
            pass
    return Path("/etc/deviceinfo").is_dir() or Path("/home/phablet").is_dir()
