#!/bin/sh
set -eu

# Helper script to deploy SmartLinux-Mobile (mobilesmartlinux.stanislaw, arm64, unconfined)
# + systemd --user daemon onto a physical Ubuntu Touch (20.04 Focal / 24.04 Noble) phone via ADB.

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
PROJECT_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
PKG_ID="mobilesmartlinux.stanislaw"

echo "=== SmartLinux-Mobile ($PKG_ID) — Wdrożenie na Ubuntu Touch (arm64) ==="

if ! command -v adb >/dev/null 2>&1; then
    echo "Błąd: nie znaleziono narzędzia 'adb' (sudo apt install adb)." >&2
    exit 1
fi

adb wait-for-device
echo "[1/4] Wykryto telefon przez ADB: $(adb get-serialno)"

UT_OS="$(adb shell "grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release 2>/dev/null || true" | tr '\r' ' ' | tr '\n' ' ')"
UT_FW="$(adb shell "ls /usr/share/click/frameworks/ 2>/dev/null | sed 's/\.framework$//' | tr '\n' ' ' || true" | tr '\r' ' ')"
echo "      System na telefonie: ${UT_OS:-nieznany}"
if [ -n "$UT_FW" ]; then
    echo "      Dostępne frameworki Click: $UT_FW"
fi

CLICK_FILE="$(find "$PROJECT_DIR/build" -name '*.click' 2>/dev/null | head -n 1 || true)"
if [ -n "$CLICK_FILE" ]; then
    echo "[2/4] Instalowanie pakietu Click: $CLICK_FILE"
    REMOTE_CLICK="/home/phablet/${PKG_ID}.click"
    adb push "$CLICK_FILE" "$REMOTE_CLICK"

    # Official Ubuntu Touch 20.04 / 24.04 Click installation via com.lomiri.click D-Bus
    if adb shell "command -v gdbus >/dev/null 2>&1" >/dev/null 2>&1; then
        adb shell "gdbus call --system --dest com.lomiri.click --object-path /com/lomiri/click --method com.lomiri.click.Remove '${PKG_ID}' >/dev/null 2>&1 || true"
        INSTALL_RC=0
        INSTALL_OUT="$(adb shell "gdbus call --system --dest com.lomiri.click --object-path /com/lomiri/click --method com.lomiri.click.Install '$REMOTE_CLICK'" 2>&1)" || INSTALL_RC=$?
        if [ "$INSTALL_RC" -ne 0 ] || printf '%s' "$INSTALL_OUT" | grep -qiE 'error|failed|not present|exception'; then
            echo "Błąd instalacji przez com.lomiri.click:" >&2
            echo "$INSTALL_OUT" >&2
            echo "" >&2
            echo "Wskazówka: Jeśli telefon ma Ubuntu Touch 20.04 Focal zamiast 24.04 Noble," >&2
            echo "przebuduj paczkę pod 20.04 poleceniem:" >&2
            echo "  CLICKABLE_FRAMEWORK=ubuntu-sdk-20.04.1 clickable build --arch arm64 --clean" >&2
            echo "a następnie uruchom ./scripts/install_ut_phone.sh ponownie." >&2
            adb shell "rm -f '$REMOTE_CLICK'" >/dev/null 2>&1 || true
            exit 1
        fi
        echo "      Zainstalowano pomyślnie przez com.lomiri.click: $INSTALL_OUT"
    elif adb shell "command -v pkcon >/dev/null 2>&1" >/dev/null 2>&1; then
        adb shell "pkcon install-local --allow-untrusted '$REMOTE_CLICK'"
    else
        echo "Błąd: na telefonie brak zarówno gdbus (com.lomiri.click), jak i pkcon." >&2
        exit 1
    fi
    adb shell "rm -f '$REMOTE_CLICK'" >/dev/null 2>&1 || true
else
    echo "[2/4] Brak zbudowanego pliku .click w build/ — kopiowanie źródeł do ~/.local/share/${PKG_ID}/app/"
    adb shell "mkdir -p /home/phablet/.local/share/${PKG_ID}/app"
    adb push "$PROJECT_DIR/backend" "/home/phablet/.local/share/${PKG_ID}/app/"
    adb push "$PROJECT_DIR/qml" "/home/phablet/.local/share/${PKG_ID}/app/"
    adb push "$PROJECT_DIR/assets" "/home/phablet/.local/share/${PKG_ID}/app/"
    adb push "$PROJECT_DIR/bin" "/home/phablet/.local/share/${PKG_ID}/app/"
fi

echo "[3/4] Konfiguracja usługi tła systemd --user (smartlinux-bridge.service)"
adb shell "mkdir -p /home/phablet/.config/systemd/user"
adb push "$PROJECT_DIR/backend/systemd/smartlinux-bridge.service" /home/phablet/.config/systemd/user/smartlinux-bridge.service

adb shell '
    set -e
    TARGET_UID="$(id -u phablet 2>/dev/null || id -u)"
    export XDG_RUNTIME_DIR="/run/user/${TARGET_UID}"
    export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
    if [ "$(id -u)" -eq 0 ] && command -v su >/dev/null 2>&1; then
        su - phablet -c "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS} systemctl --user daemon-reload && XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS} systemctl --user enable --now smartlinux-bridge.service && XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS} systemctl --user restart smartlinux-bridge.service"
        su - phablet -c "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS} systemctl --user status smartlinux-bridge.service --no-pager || true"
    else
        systemctl --user daemon-reload
        systemctl --user enable --now smartlinux-bridge.service
        systemctl --user restart smartlinux-bridge.service
        systemctl --user status smartlinux-bridge.service --no-pager || true
    fi
'

echo "[4/4] Weryfikacja działania demona na telefonie (http://127.0.0.1:48722/health)"
adb shell '
    sleep 1
    python3 -c "
import urllib.request
with urllib.request.urlopen(\"http://127.0.0.1:48722/health\", timeout=3) as r:
    print(\"      Odpowiedź demona:\", r.status, r.read().decode(\"utf-8\"))
" || echo "      Uwaga: demon jeszcze się uruchamia — sprawdź logi: journalctl --user -u smartlinux-bridge.service -n 30"
'

echo "Gotowe! Uruchom 'SmartLinux-Mobile' na telefonie i zeskanuj kod QR ze Smart-Linux Desktop."
