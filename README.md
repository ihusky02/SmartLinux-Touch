# SmartLinux-Mobile (`mobilesmartlinux.stanislaw`)

Pełna wersja **`unconfined`** aplikacji towarzyszącej oraz usługi tła dla **Ubuntu Touch (`arm64`, 24.04 Noble / 20.04 Focal, Lomiri)** zapewniająca dwukierunkową integrację z aplikacją desktopową **Smart-Linux** (`https://github.com/ihusky02/SmartLinux`).

Dystrybuowana przez **GitHub Releases** (`https://github.com/ihusky02/SmartLinux-Touch`) z wbudowanym sprawdzaniem, weryfikacją SHA-256 i instalacją aktualizacji `.click` bezpośrednio w aplikacji.

## Funkcje (v1.0.0, `unconfined`)

- **Parowanie QR + szyfrowany magazyn `skeyx`**: pełna zgodność z desktopowym SmartLinux (`X25519` + 256-bitowy `qr_nonce` + `HKDF-SHA256` powiązany z adresami MAC obu urządzeń, zapis `AES-256-GCM` + `Argon2id` w `~/.local/share/mobilesmartlinux.stanislaw/skeyx/`).
- **REST HTTP + WebSocket push (RFC 6455)**: port domyślny `48722`, obowiązkowe podpisy `X-SmartLinux-*` (HMAC-SHA256, okno czasowe ±30 s, ochrona `NonceReplayCache`).
- **Wiadomości SMS, MMS, szkice i załączniki**: `oFono` (`SendMessage` / `IncomingMessage`), `history-service` (`history.sqlite`), `nuntium` (załączniki do 15 MB).
- **Połączenia głosowe, historia połączeń i Bluetooth HFP**: `oFono` (`VoiceCallManager`), trwała historia połączeń czytana z bazy `history-service` (`voice_events`, `GET /api/v1/calls/history`), kierowanie audio rozmów na komputer przez `BlueZ` HFP + PulseAudio/PipeWire.
- **Powiadomienia innych aplikacji**: monitor D-Bus (`org.freedesktop.Notifications`, `com.lomiri.Postal`, `com.canonical.Postal`), filtrowanie aplikacji, tryb DND i zdalne odrzucanie.
- **Dostęp i transfer plików (`unconfined`)**: przeglądanie katalogów, pobieranie, wysyłanie (`multipart/form-data` i JSON Base64), tworzenie katalogów i usuwanie w obrębie katalogu domowego z ochroną przed path traversal i blokadą dostępu do kluczy `skeyx` (`/api/v1/files/*`).
- **Usługa w tle `systemd --user`**: jednostka [smartlinux-bridge.service](backend/systemd/smartlinux-bridge.service) automatycznie konfigurowana przy uruchomieniu aplikacji, utrzymująca połączenie po zminimalizowaniu UI.
- **Wbudowany aktualizator GitHub Releases**: sprawdzanie `ihusky02/SmartLinux-Touch` (automatycznie lub ręcznie w ekranie *Aktualizacje*), wybór paczki `.click` dla `arm64`, weryfikacja `.sha256` / `SHA256SUMS` oraz instalacja przez `com.lomiri.click` / `pkcon` / `click`.

## Budowanie paczki `.click` (`arm64`)

```bash
# Ubuntu Touch 24.04 Noble (domyślnie, arch=arm64):
clickable build --arch arm64 --clean

# Ubuntu Touch 20.04 Focal:
CLICKABLE_FRAMEWORK=ubuntu-sdk-20.04.1 clickable build --arch arm64 --clean
```

Automatyczne wydania realizuje workflow [.github/workflows/release-click.yml](.github/workflows/release-click.yml) po wypchnięciu taga `v*` (np. `git tag v1.0.1 && git push origin v1.0.1`).

## Instalacja na telefonie (ADB)

```bash
./scripts/install_ut_phone.sh
```

## Testy automatyczne

```bash
python3 -m unittest discover -s tests -v
```

## Licencja

Copyright (C) 2026 Stanisław Tlołka — GNU General Public License v3 (`GPL-3.0-only`).
