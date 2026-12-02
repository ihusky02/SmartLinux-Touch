"""Security package for Smart-Linux Touch (X25519, MAC-HKDF, skeyx, HMAC auth)."""

from backend.security.hmac_auth import (
    AUTH_TIMESTAMP_SKEW_SECONDS,
    NonceReplayCache,
    authenticate_http_headers,
    compute_pair_ack,
    sign_api_request,
    verify_api_request,
    verify_pair_ack,
)
from backend.security.qr_pairing import (
    PairingProtocolError,
    PhonePairingClient,
    QrPairingPayload,
    decode_qr_from_image,
)
from backend.security.skeyx_store import (
    SCHEMA_VERSION,
    DerivedPairKeys,
    PairedKeyRecord,
    SkeyxStore,
    canonical_mac_pair,
    compute_pair_id,
    default_phone_skeyx_dir,
    derive_pair_keys,
    detect_local_ip,
    detect_local_mac,
    normalize_mac,
)

__all__ = [
    "AUTH_TIMESTAMP_SKEW_SECONDS",
    "DerivedPairKeys",
    "NonceReplayCache",
    "PairedKeyRecord",
    "PairingProtocolError",
    "PhonePairingClient",
    "QrPairingPayload",
    "SCHEMA_VERSION",
    "SkeyxStore",
    "authenticate_http_headers",
    "canonical_mac_pair",
    "compute_pair_ack",
    "compute_pair_id",
    "decode_qr_from_image",
    "default_phone_skeyx_dir",
    "derive_pair_keys",
    "detect_local_ip",
    "detect_local_mac",
    "normalize_mac",
    "sign_api_request",
    "verify_api_request",
    "verify_pair_ack",
]
