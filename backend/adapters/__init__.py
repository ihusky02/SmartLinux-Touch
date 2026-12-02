"""Ubuntu Touch system D-Bus adapters with simulation fallbacks."""

from backend.adapters.bluetooth_hfp import BluetoothHfpAdapter
from backend.adapters.contacts_eds import ContactsAdapter
from backend.adapters.device_status import DeviceStatusAdapter
from backend.adapters.history_store import HistoryStoreAdapter
from backend.adapters.notifications_bus import NotificationsBusAdapter
from backend.adapters.nuntium_mms import NuntiumMmsAdapter
from backend.adapters.ofono_calls import OfonoCallsAdapter
from backend.adapters.ofono_sms import OfonoSmsAdapter

__all__ = [
    "BluetoothHfpAdapter",
    "ContactsAdapter",
    "DeviceStatusAdapter",
    "HistoryStoreAdapter",
    "NotificationsBusAdapter",
    "NuntiumMmsAdapter",
    "OfonoCallsAdapter",
    "OfonoSmsAdapter",
]
