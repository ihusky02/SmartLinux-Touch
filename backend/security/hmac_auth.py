"""HMAC-SHA256 request & pairing ACK authentication helpers (`X-SmartLinux-*`)."""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from typing import Any, Dict, Mapping, Optional, Tuple

from backend.security.skeyx_store import PairedKeyRecord, SkeyxStore

AUTH_TIMESTAMP_SKEW_SECONDS = 30


def compute_pair_ack(auth_key: bytes, session_id: str, mac_pair: str, role: str) -> str:
    """Computes a role-bound HMAC-SHA256 confirmation tag for pairing ACK verification."""
    msg = f"PAIR-ACK|{role}|{session_id}|{mac_pair}".encode("utf-8")
    return hmac.new(auth_key, msg, hashlib.sha256).hexdigest()


def verify_pair_ack(auth_key: bytes, session_id: str, mac_pair: str, role: str, candidate_hex: str) -> bool:
    """Constant-time verification of a PAIR_ACK HMAC tag."""
    expected = compute_pair_ack(auth_key, session_id, mac_pair, role)
    return hmac.compare_digest(expected, candidate_hex.strip().lower())


def sign_api_request(
    auth_key: bytes,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes = b"",
) -> str:
    """Computes X-SmartLinux-Signature for authenticated REST/WS requests."""
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{method.upper()}|{path}|{timestamp}|{nonce}|{body_hash}".encode("utf-8")
    return hmac.new(auth_key, canonical, hashlib.sha256).hexdigest()


def verify_api_request(
    auth_key: bytes,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
    signature_hex: str,
) -> bool:
    """Constant-time verification of X-SmartLinux-Signature."""
    expected = sign_api_request(auth_key, method, path, timestamp, nonce, body)
    return hmac.compare_digest(expected, signature_hex.strip().lower())


def build_signed_headers(
    record: PairedKeyRecord,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    timestamp: Optional[str] = None,
    nonce: Optional[str] = None,
) -> Dict[str, str]:
    """Constructs X-SmartLinux-* headers signed with `record.auth_key`."""
    import secrets

    ts = timestamp or str(int(time.time()))
    req_nonce = nonce or secrets.token_hex(12)
    sig = sign_api_request(record.auth_key, method, path, ts, req_nonce, body)
    return {
        "X-SmartLinux-Pair-Id": record.pair_id,
        "X-SmartLinux-Timestamp": ts,
        "X-SmartLinux-Nonce": req_nonce,
        "X-SmartLinux-Signature": sig,
    }


class NonceReplayCache:
    """Bounded in-memory cache rejecting replayed `(pair_id, nonce)` pairs within the skew window."""

    def __init__(self, ttl_seconds: int = AUTH_TIMESTAMP_SKEW_SECONDS * 2, max_entries: int = 4096) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._seen: Dict[Tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def check_and_record(self, pair_id: str, nonce: str, now: Optional[float] = None) -> bool:
        """Returns True if nonce is fresh and records it; False if already seen."""
        ts = time.time() if now is None else now
        cutoff = ts - self._ttl
        key = (pair_id, nonce)
        with self._lock:
            expired = [k for k, seen_at in self._seen.items() if seen_at < cutoff]
            for k in expired:
                del self._seen[k]
            if key in self._seen:
                return False
            if len(self._seen) >= self._max_entries:
                oldest = min(self._seen, key=lambda k: self._seen[k])
                del self._seen[oldest]
            self._seen[key] = ts
            return True


def _get_header_ci(headers: Mapping[str, Any] | Any, name: str) -> str:
    val = headers.get(name) if hasattr(headers, "get") else None
    if val is not None:
        return str(val).strip()
    target = name.lower()
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v).strip()
    return ""


def authenticate_http_headers(
    store: SkeyxStore,
    method: str,
    path: str,
    headers: Any,
    raw_body: bytes,
    *,
    replay_cache: Optional[NonceReplayCache] = None,
    skew_seconds: int = AUTH_TIMESTAMP_SKEW_SECONDS,
) -> Tuple[Optional[PairedKeyRecord], Optional[Tuple[int, Dict[str, Any]]]]:
    """Validates X-SmartLinux-* headers against stored `skeyx` keys."""
    pair_id = _get_header_ci(headers, "X-SmartLinux-Pair-Id")
    timestamp = _get_header_ci(headers, "X-SmartLinux-Timestamp")
    nonce = _get_header_ci(headers, "X-SmartLinux-Nonce")
    signature = _get_header_ci(headers, "X-SmartLinux-Signature")

    if not pair_id or not timestamp or not nonce or not signature:
        return None, (401, {"code": "AUTH_HEADERS_MISSING", "error": "Brak nagłówków uwierzytelniających."})

    try:
        ts_int = int(timestamp)
    except ValueError:
        return None, (401, {"code": "AUTH_TIMESTAMP_INVALID", "error": "Nieprawidłowy znacznik czasu."})

    if abs(int(time.time()) - ts_int) > skew_seconds:
        return None, (401, {"code": "AUTH_TIMESTAMP_EXPIRED", "error": "Żądanie wygasło (różnica zegarów > 30 s)."})

    try:
        record = store.load_record(pair_id)
    except Exception:
        return None, (
            401,
            {
                "status": "key_corrupted",
                "code": "PAIR_KEY_CORRUPTED",
                "repair_required": True,
                "error": "Klucz skeyx po stronie telefonu jest nieczytelny — wymagane ponowne parowanie QR.",
            },
        )

    if record is None or not record.confirmed:
        return None, (
            401,
            {
                "status": "unpaired",
                "code": "PAIR_KEY_UNKNOWN",
                "repair_required": True,
                "error": "Telefon nie posiada klucza dla tego komputera (usunięto klucz lub przeinstalowano system).",
            },
        )

    if not verify_api_request(record.auth_key, method, path, timestamp, nonce, raw_body, signature):
        return None, (
            401,
            {
                "status": "key_mismatch",
                "code": "PAIR_KEY_MISMATCH",
                "repair_required": True,
                "error": "Niezgodność klucza skeyx — zeskanuj nowy kod QR na komputerze.",
            },
        )

    if replay_cache is not None and not replay_cache.check_and_record(pair_id, nonce):
        return None, (
            401,
            {
                "code": "AUTH_NONCE_REPLAYED",
                "error": "Powtórzone żądanie (wykryto powtórny nonce).",
            },
        )

    return record, None
