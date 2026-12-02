# Smart-Linux Touch (`smartlinux.ihusky02`)

Aplikacja towarzysząca oraz usługa mostka dla **Ubuntu Touch (24.04 Noble / 20.04 Focal, Lomiri)** zapewniająca bezpieczną, dwukierunkową integrację z aplikacją desktopową **Smart-Linux** (`io.github.ihusky02.smartlinux`).

## Architektura i bezpieczeństwo

- **Parowanie QR + `skeyx`:** wymiana `X25519` + 256-bitowy `qr_nonce` + `HKDF-SHA256` z solą `SHA256("SmartLinux-MAC-BIND|" + sorted_mac_pair)`. Zaszyfrowany zapis (`AES-256-GCM` + `Argon2id`, fallback `Scrypt` oraz czysto-pythonowy fallback kryptograficzny) w `~/.local/share/smartlinux.ihusky02/skeyx/` (`chmod 700/600`). Obsługuje `key_generation`, reinstalację OS na PC lub telefonie (`/api/v1/pair/verify`) i zdalne rozparowanie (`DELETE /api/v1/pair`).
- **REST HTTP + WebSocket push (RFC 6455):** serwer w czystym Pythonie (`backend/daemon.py`, `backend/ws_server.py`) z obowiązkowym uwierzytelnianiem `X-SmartLinux-*` (HMAC-SHA256, okno czasowe ±30 s, ochrona `NonceReplayCache`). Lokalne endpointy UI (`/api/v1/local/*`) akceptują wyłącznie połączenia z `127.0.0.1` / `::1`.
- **Uprawnienia i cykl życia Lomiri (`smartlinux.apparmor` + `systemd --user`):**
  - Pakiet `.click` używa profilu `unconfined` (koniecznego do bezpośredniego dostępu D-Bus do `oFono`, `BlueZ`, `history-service`, `nuntium` i powiadomień).
  - Do ciągłej pracy w tle po zminimalizowaniu okna QML służy jednostka `backend/systemd/smartlinux-bridge.service` (`systemctl --user enable --now smartlinux-bridge.service`).

## Integracja podsystemów Ubuntu Touch

| Funkcja | Podsystem Ubuntu Touch | Interfejs / Mechanizm |
| --- | --- | --- |
| Połączenia głosowe | `oFono` | `org.ofono.VoiceCallManager`, `org.ofono.VoiceCall` (`Dial`, `Answer`, `Hangup`, `CallAdded`, `CallRemoved`, `PropertyChanged`) |
| Audio rozmów na PC | `BlueZ` + PulseAudio/PipeWire | `org.bluez.Device1` (`ConnectProfile` HFP `0x111E`/`0x111F`) + `pactl` (`handsfree_head_unit`, `output-bluetooth_sco`, `input-bluetooth_sco`) |
| Wysyłanie / odbiór SMS | `oFono` | `org.ofono.MessageManager` (`SendMessage` UTF-8/Emoji, `IncomingMessage`) |
| Historia, usuwanie, szkice i notatki | `history-service` + SQLite | `com.lomiri.HistoryService` / `com.canonical.HistoryService` / `history.sqlite` + lokalna baza szkiców i metadanych |
| Wiadomości MMS | `nuntium` | `org.ofono.mms.Manager` / `Service` / `Message` (załączniki do 15 MB, `multipart/form-data` i JSON) |
| Kontakty | `address-book-service` / EDS | `~/.local/share/evolution/addressbook/system/contacts.db` (vCard) |
| Powiadomienia | Freedesktop / Lomiri Postal | Monitor D-Bus (`org.freedesktop.Notifications`, `com.lomiri.Postal`, `com.canonical.Postal`) + `CloseNotification` |

## Wdrożenie na fizyczny telefon Ubuntu Touch

### 1. Zbudowanie pakietu `.click` przez Clickable
```bash
cd /home/surface/desktop/SmartLinux-Touch

# Ubuntu Touch 24.04 Noble (domyślnie):
clickable build

# Jeśli telefon działa na Ubuntu Touch 20.04 Focal:
CLICKABLE_FRAMEWORK=ubuntu-sdk-20.04.1 clickable build
```

### 2. Instalacja na telefonie (ADB lub SSH)
```bash
# Automatyczna instalacja .click (lub źródeł) oraz usługi systemd --user:
./scripts/install_ut_phone.sh
```
Alternatywnie ręcznie przez `clickable install` (lub `gdbus` + `com.lomiri.click`) oraz włączenie usługi tła z poprawnym `XDG_RUNTIME_DIR`:
```bash
clickable install
adb shell "mkdir -p ~/.config/systemd/user"
adb push backend/systemd/smartlinux-bridge.service /home/phablet/.config/systemd/user/
adb shell 'UID_N=$(id -u phablet); XDG_RUNTIME_DIR=/run/user/$UID_N DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$UID_N/bus systemctl --user daemon-reload && XDG_RUNTIME_DIR=/run/user/$UID_N DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$UID_N/bus systemctl --user enable --now smartlinux-bridge.service'
```

### 3. Parowanie QR ze Smart-Linux Desktop
1. Upewnij się, że PC i telefon są w tej samej sieci Wi-Fi (lub połączone przez USB Tethering).
2. Na komputerze uruchom **Smart-Linux** i przejdź do zakładki **Parowanie**.
3. Na telefonie otwórz **Smart-Linux Touch** → **Skanuj kod QR** (aparatem lub wklejając JSON).
4. Oba urządzenia utworzą zaszyfrowane pliki w `skeyx/`.

### 4. Konfiguracja Bluetooth HFP (rozmowy przez głośniki i mikrofon PC)
1. Na komputerze Ubuntu upewnij się, że działa stos Bluetooth audio (PipeWire/WirePlumber z HFP lub PulseAudio + `ofono`/`bluez`):
   ```bash
   systemctl --user status pipewire wireplumber
   ```
2. Sparuj komputer z telefonem w **Ustawienia → Bluetooth** na obu urządzeniach.
3. W **Smart-Linux Touch** na ekranie głównym kliknij **Połącz HFP z PC**, a następnie włącz **Audio → PC (HFP)** (lub zostaw włączoną opcję automatycznego kierowania w *Ustawieniach*).

## Testy automatyczne

```bash
python3 -m unittest discover -s tests -v
```
