"""Encrypted `skeyx` key storage and MAC-bound key derivation for Ubuntu Touch.

100% compatible with `/home/surface/desktop/SmartLinux/smartlinux/core/skeyx.py`.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.security.crypto_compat import (
    HAS_ARGON2ID,
    aes256_gcm_decrypt,
    aes256_gcm_encrypt,
    derive_kek_bytes,
    hkdf_sha256,
)

SCHEMA_VERSION = "smartlinux.skeyx.v1"
_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")


def normalize_mac(mac: str) -> str:
    """Validates and normalizes a MAC address to uppercase colon-separated form."""
    cleaned = mac.strip()
    if not _MAC_RE.match(cleaned):
        raise ValueError(f"Nieprawidłowy format adresu MAC: {mac!r}")
    return cleaned.replace("-", ":").upper()


def canonical_mac_pair(mac_a: str, mac_b: str) -> str:
    """Returns a deterministic, order-independent representation of two MAC addresses."""
    first, second = sorted((normalize_mac(mac_a), normalize_mac(mac_b)))
    return f"{first}|{second}"


def compute_pair_id(mac_a: str, mac_b: str) -> str:
    """Computes a stable 16-hex-character identifier for a paired MAC tuple."""
    pair = canonical_mac_pair(mac_a, mac_b)
    return hashlib.sha256(pair.encode("utf-8")).hexdigest()[:16]


def detect_local_ip() -> str:
    """Returns the primary local LAN IPv4 address (falls back to 127.0.0.1)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    return "127.0.0.1"


def detect_local_mac() -> str:
    """Detects the primary non-loopback network interface hardware MAC address."""
    net_dir = Path("/sys/class/net")
    candidates: List[Tuple[int, str]] = []

    if net_dir.is_dir():
        try:
            for iface in sorted(net_dir.iterdir()):
                name = iface.name
                if name == "lo" or name.startswith(("docker", "br-", "veth", "virbr", "tun", "tap", "rmnet", "ccmni")):
                    continue
                addr_file = iface / "address"
                state_file = iface / "operstate"
                if not addr_file.is_file():
                    continue
                raw_mac = addr_file.read_text(encoding="utf-8").strip()
                if not _MAC_RE.match(raw_mac) or raw_mac == "00:00:00:00:00:00":
                    continue
                operstate = state_file.read_text(encoding="utf-8").strip() if state_file.is_file() else ""
                priority = 0 if operstate == "up" else 1
                if name.startswith(("wlan", "wl", "usb", "rndis", "en", "eth")):
                    priority -= 2
                candidates.append((priority, normalize_mac(raw_mac)))
        except OSError:
            pass

    if candidates:
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    node = uuid.getnode()
    octets = [(node >> shift) & 0xFF for shift in range(40, -1, -8)]
    return ":".join(f"{b:02X}" for b in octets)


@dataclass(frozen=True)
class DerivedPairKeys:
    """Derived cryptographic key material bound to both devices' MAC addresses."""

    pair_id: str
    mac_pair: str
    mac_pair_hash: str
    master_key: bytes
    auth_key: bytes
    enc_key: bytes


def derive_pair_keys(
    shared_secret: bytes,
    qr_nonce: bytes,
    mac_pc: str,
    mac_phone: str,
) -> DerivedPairKeys:
    """Derives master, authentication, and encryption keys bound to both MAC addresses."""
    if len(shared_secret) < 16 or len(qr_nonce) < 16:
        raise ValueError("shared_secret i qr_nonce muszą mieć co najmniej 16 bajtów.")

    mac_pair = canonical_mac_pair(mac_pc, mac_phone)
    mac_pair_hash = hashlib.sha256(mac_pair.encode("utf-8")).hexdigest()
    pair_id = mac_pair_hash[:16]
    salt = hashlib.sha256(f"SmartLinux-MAC-BIND|{mac_pair}".encode("utf-8")).digest()

    master_key = hkdf_sha256(shared_secret + qr_nonce, 32, salt, b"SmartLinux-skeyx-v1")
    auth_key = hkdf_sha256(master_key, 32, salt, b"SmartLinux-auth-v1")
    enc_key = hkdf_sha256(master_key, 32, salt, b"SmartLinux-enc-v1")

    return DerivedPairKeys(
        pair_id=pair_id,
        mac_pair=mac_pair,
        mac_pair_hash=mac_pair_hash,
        master_key=master_key,
        auth_key=auth_key,
        enc_key=enc_key,
    )


@dataclass
class PairedKeyRecord:
    """Decrypted representation of a paired device record stored inside `skeyx/`."""

    pair_id: str
    role: str  # "desktop" or "phone"
    device_name: str
    device_model: str
    peer_ip: str
    peer_port: int
    mac_pc: str
    mac_phone: str
    mac_pair_hash: str
    master_key_b64: str
    auth_key_b64: str
    enc_key_b64: str
    paired_at: str
    confirmed: bool = False
    key_generation: int = 1
    cipher: str = "AES-256-GCM"
    kdf: str = "Argon2id"
    file_path: str = ""

    @property
    def master_key(self) -> bytes:
        return base64.b64decode(self.master_key_b64)

    @property
    def auth_key(self) -> bytes:
        return base64.b64decode(self.auth_key_b64)

    @property
    def enc_key(self) -> bytes:
        return base64.b64decode(self.enc_key_b64)


def default_phone_skeyx_dir() -> Path:
    """Default `skeyx` folder path on Ubuntu Touch."""
    override = os.environ.get("SMARTLINUX_SKEYX_DIR")
    if override:
        return Path(override)
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
    return base / "mobilesmartlinux.stanislaw" / "skeyx"


class SkeyxStore:
    """Encrypted at-rest key store inside `~/.local/share/mobilesmartlinux.stanislaw/skeyx/`."""

    def __init__(self, skeyx_dir: Optional[Path] = None, local_secret: Optional[bytes] = None) -> None:
        self.skeyx_dir = Path(skeyx_dir) if skeyx_dir is not None else default_phone_skeyx_dir()
        self._explicit_secret = local_secret

    def ensure_dir(self) -> Path:
        self.skeyx_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.skeyx_dir, 0o700)
        except OSError:
            pass
        return self.skeyx_dir

    def _get_or_create_local_secret(self) -> bytes:
        if self._explicit_secret is not None:
            return self._explicit_secret

        self.ensure_dir()
        seed_file = self.skeyx_dir / ".device_vault.seed"
        if seed_file.is_file():
            seed_bytes = seed_file.read_bytes()
        else:
            seed_bytes = secrets.token_bytes(32)
            self._atomic_write_bytes(seed_file, seed_bytes)

        machine_id = b""
        for candidate in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
            try:
                if candidate.is_file():
                    machine_id = candidate.read_text(encoding="utf-8").strip().encode("utf-8")
                    break
            except OSError:
                continue

        return hashlib.sha256(seed_bytes + b"|" + machine_id).digest()

    def _derive_kek(self, salt: bytes, kdf_name: str) -> bytes:
        secret = self._get_or_create_local_secret()
        return derive_kek_bytes(secret, salt, kdf_name)

    def _record_path(self, pair_id: str) -> Path:
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", pair_id)
        if not safe_id:
            raise ValueError("Nieprawidłowy identyfikator pair_id.")
        return self.skeyx_dir / f"pair_{safe_id}.skeyx"

    @staticmethod
    def _atomic_write_bytes(target: Path, data: bytes) -> None:
        tmp_path = target.with_suffix(target.suffix + f".{secrets.token_hex(4)}.tmp")
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            os.chmod(target, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def save_record(self, record: PairedKeyRecord) -> Path:
        """Encrypts and atomically saves a PairedKeyRecord into `skeyx/pair_<id>.skeyx`."""
        self.ensure_dir()
        salt = secrets.token_bytes(16)
        nonce = secrets.token_bytes(12)
        kdf_name = "Argon2id" if HAS_ARGON2ID else "Scrypt"
        kek = self._derive_kek(salt, kdf_name)

        secret_payload: Dict[str, Any] = {
            "pair_id": record.pair_id,
            "role": record.role,
            "device_name": record.device_name,
            "device_model": record.device_model,
            "peer_ip": record.peer_ip,
            "peer_port": int(record.peer_port),
            "mac_pc": normalize_mac(record.mac_pc),
            "mac_phone": normalize_mac(record.mac_phone),
            "mac_pair_hash": record.mac_pair_hash,
            "master_key_b64": record.master_key_b64,
            "auth_key_b64": record.auth_key_b64,
            "enc_key_b64": record.enc_key_b64,
            "paired_at": record.paired_at,
            "confirmed": record.confirmed,
            "key_generation": int(record.key_generation),
        }
        aad = f"{SCHEMA_VERSION}|{record.pair_id}|{record.mac_pair_hash}".encode("utf-8")
        plaintext = json_dumps_compact(secret_payload).encode("utf-8")
        encrypted = aes256_gcm_encrypt(kek, nonce, plaintext, aad)
        ciphertext, tag = encrypted[:-16], encrypted[-16:]

        envelope = {
            "schema": SCHEMA_VERSION,
            "pair_id": record.pair_id,
            "key_generation": int(record.key_generation),
            "created_at": record.paired_at or datetime.now(timezone.utc).isoformat(),
            "confirmed": record.confirmed,
            "cipher": "AES-256-GCM",
            "kdf": kdf_name,
            "salt_b64": base64.b64encode(salt).decode("ascii"),
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
            "tag_b64": base64.b64encode(tag).decode("ascii"),
            "peer_hint": {
                "device_name": record.device_name,
                "device_model": record.device_model,
                "mac_pair_hash": f"sha256:{record.mac_pair_hash}",
            },
        }

        import json

        target = self._record_path(record.pair_id)
        raw_bytes = (json.dumps(envelope, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self._atomic_write_bytes(target, raw_bytes)
        record.file_path = str(target)
        record.kdf = kdf_name
        return target

    def load_record(self, pair_id: str) -> Optional[PairedKeyRecord]:
        target = self._record_path(pair_id)
        if not target.is_file():
            return None
        return self._load_from_file(target)

    def _load_from_file(self, path: Path) -> PairedKeyRecord:
        import json

        envelope = json.loads(path.read_text(encoding="utf-8"))
        if envelope.get("schema") != SCHEMA_VERSION:
            raise ValueError(f"Nieobsługiwany schemat pliku skeyx: {envelope.get('schema')!r}")

        pair_id = str(envelope["pair_id"])
        kdf_name = str(envelope.get("kdf", "Argon2id"))
        salt = base64.b64decode(envelope["salt_b64"])
        nonce = base64.b64decode(envelope["nonce_b64"])
        ciphertext = base64.b64decode(envelope["ciphertext_b64"])
        tag = base64.b64decode(envelope["tag_b64"])
        mac_pair_hash = str(envelope["peer_hint"]["mac_pair_hash"])
        if mac_pair_hash.startswith("sha256:"):
            mac_pair_hash = mac_pair_hash[len("sha256:") :]

        kek = self._derive_kek(salt, kdf_name)
        aad = f"{SCHEMA_VERSION}|{pair_id}|{mac_pair_hash}".encode("utf-8")
        plaintext = aes256_gcm_decrypt(kek, nonce, ciphertext + tag, aad)
        data = json.loads(plaintext.decode("utf-8"))

        return PairedKeyRecord(
            pair_id=data["pair_id"],
            role=data["role"],
            device_name=data["device_name"],
            device_model=data["device_model"],
            peer_ip=data["peer_ip"],
            peer_port=int(data["peer_port"]),
            mac_pc=data["mac_pc"],
            mac_phone=data["mac_phone"],
            mac_pair_hash=data["mac_pair_hash"],
            master_key_b64=data["master_key_b64"],
            auth_key_b64=data["auth_key_b64"],
            enc_key_b64=data["enc_key_b64"],
            paired_at=data["paired_at"],
            confirmed=bool(data.get("confirmed", False)),
            key_generation=int(data.get("key_generation", envelope.get("key_generation", 1))),
            cipher=str(envelope.get("cipher", "AES-256-GCM")),
            kdf=kdf_name,
            file_path=str(path),
        )

    def mark_confirmed(self, pair_id: str) -> Optional[PairedKeyRecord]:
        rec = self.load_record(pair_id)
        if rec is None:
            return None
        rec.confirmed = True
        self.save_record(rec)
        return rec

    @staticmethod
    def _secure_unlink(path: Path) -> bool:
        if not path.is_file():
            return False
        try:
            size = path.stat().st_size
            if size > 0:
                with open(path, "r+b") as handle:
                    handle.write(secrets.token_bytes(size))
                    handle.flush()
                    os.fsync(handle.fileno())
        except OSError:
            pass
        path.unlink(missing_ok=True)
        return True

    def delete_record(self, pair_id: str) -> bool:
        return self._secure_unlink(self._record_path(pair_id))

    def wipe_all_records(self, *, reset_vault_seed: bool = False) -> int:
        if not self.skeyx_dir.is_dir():
            return 0
        removed = 0
        for path in sorted(self.skeyx_dir.glob("pair_*.skeyx")):
            if self._secure_unlink(path):
                removed += 1
        if reset_vault_seed:
            self._secure_unlink(self.skeyx_dir / ".device_vault.seed")
        return removed

    def list_corrupted_files(self) -> List[Path]:
        if not self.skeyx_dir.is_dir():
            return []
        corrupted: List[Path] = []
        for path in sorted(self.skeyx_dir.glob("pair_*.skeyx")):
            try:
                self._load_from_file(path)
            except Exception:
                corrupted.append(path)
        return corrupted

    def peek_envelope_generation(self, pair_id: str) -> int:
        import json

        target = self._record_path(pair_id)
        if not target.is_file():
            return 0
        try:
            envelope = json.loads(target.read_text(encoding="utf-8"))
            return max(0, int(envelope.get("key_generation", 1)))
        except Exception:
            return 0

    def list_records(self) -> List[PairedKeyRecord]:
        if not self.skeyx_dir.is_dir():
            return []
        records: List[PairedKeyRecord] = []
        for path in sorted(self.skeyx_dir.glob("pair_*.skeyx")):
            try:
                records.append(self._load_from_file(path))
            except Exception:
                continue
        records.sort(key=lambda r: r.paired_at, reverse=True)
        return records


def json_dumps_compact(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
