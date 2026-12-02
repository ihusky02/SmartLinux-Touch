"""Cryptographic primitives with `cryptography` primary backend and pure-Python RFC fallback.

Ensures 100% compatibility with SmartLinux Desktop (`cryptography`: X25519, HKDF-SHA256,
AES-256-GCM, Argon2id/Scrypt) even on Ubuntu Touch images where `python3-cryptography`
is not pre-installed.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Tuple

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover - exercised explicitly via pure fallback tests
    HAS_CRYPTOGRAPHY = False
    X25519PrivateKey = None  # type: ignore[assignment]
    X25519PublicKey = None  # type: ignore[assignment]
    AESGCM = None  # type: ignore[assignment]
    HKDF = None  # type: ignore[assignment]

try:
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

    HAS_ARGON2ID = True
except ImportError:  # pragma: no cover
    HAS_ARGON2ID = False
    Argon2id = None  # type: ignore[assignment]


class InvalidCryptoTag(Exception):
    """Raised when AES-256-GCM authentication tag verification fails."""


# ---------------------------------------------------------------------------
# Pure-Python RFC 7748 X25519
# ---------------------------------------------------------------------------
_P = (1 << 255) - 19
_A24 = 121665


def _clamp_scalar(k: bytes) -> int:
    if len(k) != 32:
        raise ValueError("X25519 scalar must be 32 bytes")
    arr = bytearray(k)
    arr[0] &= 248
    arr[31] &= 127
    arr[31] |= 64
    return int.from_bytes(arr, "little")


def _decode_u_coord(u: bytes) -> int:
    if len(u) != 32:
        raise ValueError("X25519 u-coordinate must be 32 bytes")
    arr = bytearray(u)
    arr[31] &= 0x7F
    return int.from_bytes(arr, "little") % _P


def _cswap(swap: int, x2: int, x3: int) -> Tuple[int, int]:
    if swap:
        return x3, x2
    return x2, x3


def pure_x25519(scalar_bytes: bytes, u_bytes: bytes) -> bytes:
    """RFC 7748 X25519 scalar multiplication in pure Python."""
    k = _clamp_scalar(scalar_bytes)
    u = _decode_u_coord(u_bytes)

    x1 = u
    x2, z2 = 1, 0
    x3, z3 = u, 1
    swap = 0

    for t in range(254, -1, -1):
        kt = (k >> t) & 1
        swap ^= kt
        x2, x3 = _cswap(swap, x2, x3)
        z2, z3 = _cswap(swap, z2, z3)
        swap = kt

        A = (x2 + z2) % _P
        AA = (A * A) % _P
        B = (x2 - z2) % _P
        BB = (B * B) % _P
        E = (AA - BB) % _P
        C = (x3 + z3) % _P
        D = (x3 - z3) % _P
        DA = (D * A) % _P
        CB = (C * B) % _P
        x3 = pow((DA + CB) % _P, 2, _P)
        z3 = (x1 * pow((DA - CB) % _P, 2, _P)) % _P
        x2 = (AA * BB) % _P
        z2 = (E * (AA + _A24 * E)) % _P

    x2, x3 = _cswap(swap, x2, x3)
    z2, z3 = _cswap(swap, z2, z3)
    res = (x2 * pow(z2, _P - 2, _P)) % _P
    out = res.to_bytes(32, "little")
    if out == b"\x00" * 32:
        raise ValueError("X25519 produced an invalid all-zero shared secret")
    return out


_X25519_BASEPOINT = (9).to_bytes(32, "little")


def generate_x25519_keypair() -> Tuple[bytes, bytes]:
    """Returns `(private_raw_32B, public_raw_32B)`."""
    if HAS_CRYPTOGRAPHY:
        priv = X25519PrivateKey.generate()
        priv_bytes = priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return priv_bytes, pub_bytes

    priv_bytes = secrets.token_bytes(32)
    pub_bytes = pure_x25519(priv_bytes, _X25519_BASEPOINT)
    return priv_bytes, pub_bytes


def x25519_exchange(private_bytes: bytes, peer_public_bytes: bytes) -> bytes:
    """Computes the 32-byte X25519 ECDH shared secret."""
    if HAS_CRYPTOGRAPHY:
        priv = X25519PrivateKey.from_private_bytes(private_bytes)
        pub = X25519PublicKey.from_public_bytes(peer_public_bytes)
        return priv.exchange(pub)
    return pure_x25519(private_bytes, peer_public_bytes)


# ---------------------------------------------------------------------------
# RFC 5869 HKDF-SHA256
# ---------------------------------------------------------------------------
def pure_hkdf_sha256(ikm: bytes, length: int, salt: bytes, info: bytes) -> bytes:
    """Pure-Python RFC 5869 HKDF-SHA256."""
    actual_salt = salt if salt else (b"\x00" * 32)
    prk = hmac.new(actual_salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    t = b""
    counter = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes((counter,)), hashlib.sha256).digest()
        okm.extend(t)
        counter += 1
    return bytes(okm[:length])


def hkdf_sha256(ikm: bytes, length: int, salt: bytes, info: bytes) -> bytes:
    if HAS_CRYPTOGRAPHY:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=length,
            salt=salt,
            info=info,
        ).derive(ikm)
    return pure_hkdf_sha256(ikm, length, salt, info)


# ---------------------------------------------------------------------------
# Pure-Python AES-256-GCM (FIPS 197 + NIST SP 800-38D)
# ---------------------------------------------------------------------------
_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1) & 0xFF


def _aes256_key_schedule(key: bytes) -> list[list[int]]:
    if len(key) != 32:
        raise ValueError("AES-256 key must be 32 bytes")
    w = [list(key[i : i + 4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        temp = list(w[i - 1])
        if i % 8 == 0:
            temp = [_SBOX[temp[1]], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
            temp[0] ^= _RCON[(i // 8) - 1]
        elif i % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        w.append([w[i - 8][j] ^ temp[j] for j in range(4)])
    return w


def _aes256_encrypt_block(w: list[list[int]], block: bytes) -> bytes:
    s = [[block[r + 4 * c] for c in range(4)] for r in range(4)]

    def add_round_key(rnd: int) -> None:
        base = rnd * 4
        for c in range(4):
            wc = w[base + c]
            for r in range(4):
                s[r][c] ^= wc[r]

    add_round_key(0)
    for rnd in range(1, 15):
        for r in range(4):
            for c in range(4):
                s[r][c] = _SBOX[s[r][c]]
        s[1] = [s[1][1], s[1][2], s[1][3], s[1][0]]
        s[2] = [s[2][2], s[2][3], s[2][0], s[2][1]]
        s[3] = [s[3][3], s[3][0], s[3][1], s[3][2]]
        if rnd < 14:
            for c in range(4):
                a0, a1, a2, a3 = s[0][c], s[1][c], s[2][c], s[3][c]
                t = a0 ^ a1 ^ a2 ^ a3
                s[0][c] ^= t ^ _xtime(a0 ^ a1)
                s[1][c] ^= t ^ _xtime(a1 ^ a2)
                s[2][c] ^= t ^ _xtime(a2 ^ a3)
                s[3][c] ^= t ^ _xtime(a3 ^ a0)
        add_round_key(rnd)

    return bytes(s[r][c] for c in range(4) for r in range(4))


def _gf128_mul(x: int, y: int) -> int:
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ 0xE1000000000000000000000000000000
        else:
            v >>= 1
    return z


def _ghash(h_int: int, aad: bytes, ciphertext: bytes) -> bytes:
    y = 0
    for data in (aad, ciphertext):
        padded_len = ((len(data) + 15) // 16) * 16
        buf = data + b"\x00" * (padded_len - len(data))
        for i in range(0, len(buf), 16):
            blk = int.from_bytes(buf[i : i + 16], "big")
            y = _gf128_mul(y ^ blk, h_int)
    len_block = ((len(aad) * 8) << 64) | (len(ciphertext) * 8)
    y = _gf128_mul(y ^ len_block, h_int)
    return y.to_bytes(16, "big")


class PureAESGCM:
    """Pure-Python AES-256-GCM implementation matching cryptography.AESGCM."""

    def __init__(self, key: bytes) -> None:
        self._w = _aes256_key_schedule(key)
        self._h_int = int.from_bytes(_aes256_encrypt_block(self._w, b"\x00" * 16), "big")

    def _j0(self, nonce: bytes) -> bytes:
        if len(nonce) == 12:
            return nonce + b"\x00\x00\x00\x01"
        return _ghash(self._h_int, b"", nonce)

    def _gctr(self, icb: bytes, data: bytes) -> bytes:
        out = bytearray()
        counter = int.from_bytes(icb[12:16], "big")
        prefix = icb[:12]
        for i in range(0, len(data), 16):
            cb = prefix + (counter & 0xFFFFFFFF).to_bytes(4, "big")
            keystream = _aes256_encrypt_block(self._w, cb)
            chunk = data[i : i + 16]
            out.extend(a ^ b for a, b in zip(chunk, keystream))
            counter += 1
        return bytes(out)

    @staticmethod
    def _inc32(block: bytes) -> bytes:
        c = (int.from_bytes(block[12:16], "big") + 1) & 0xFFFFFFFF
        return block[:12] + c.to_bytes(4, "big")

    def encrypt(self, nonce: bytes, data: bytes, associated_data: bytes = b"") -> bytes:
        aad = associated_data or b""
        j0 = self._j0(nonce)
        ciphertext = self._gctr(self._inc32(j0), data)
        s = _ghash(self._h_int, aad, ciphertext)
        t0 = _aes256_encrypt_block(self._w, j0)
        tag = bytes(a ^ b for a, b in zip(s, t0))
        return ciphertext + tag

    def decrypt(self, nonce: bytes, data: bytes, associated_data: bytes = b"") -> bytes:
        if len(data) < 16:
            raise InvalidCryptoTag("Ciphertext too short")
        aad = associated_data or b""
        ciphertext, tag = data[:-16], data[-16:]
        j0 = self._j0(nonce)
        s = _ghash(self._h_int, aad, ciphertext)
        t0 = _aes256_encrypt_block(self._w, j0)
        expected_tag = bytes(a ^ b for a, b in zip(s, t0))
        if not hmac.compare_digest(expected_tag, tag):
            raise InvalidCryptoTag("AES-GCM authentication tag mismatch")
        return self._gctr(self._inc32(j0), ciphertext)


def aes256_gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    if HAS_CRYPTOGRAPHY:
        return AESGCM(key).encrypt(nonce, plaintext, aad)
    return PureAESGCM(key).encrypt(nonce, plaintext, aad)


def aes256_gcm_decrypt(key: bytes, nonce: bytes, ciphertext_and_tag: bytes, aad: bytes) -> bytes:
    if HAS_CRYPTOGRAPHY:
        return AESGCM(key).decrypt(nonce, ciphertext_and_tag, aad)
    return PureAESGCM(key).decrypt(nonce, ciphertext_and_tag, aad)


def derive_kek_bytes(secret: bytes, salt: bytes, kdf_name: str) -> bytes:
    """Derives a 32-byte Key Encryption Key using Argon2id (preferred) or Scrypt."""
    if kdf_name == "Argon2id" and HAS_ARGON2ID:
        kdf = Argon2id(
            salt=salt,
            length=32,
            iterations=2,
            lanes=2,
            memory_cost=65536,
        )
        return kdf.derive(secret)
    if kdf_name == "Argon2id" and not HAS_ARGON2ID:
        raise RuntimeError("Ten rekord skeyx wymaga Argon2id (zainstaluj python3-cryptography >= 42).")
    return hashlib.scrypt(secret, salt=salt, n=2**14, r=8, p=1, dklen=32)
