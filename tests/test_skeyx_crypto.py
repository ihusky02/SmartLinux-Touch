"""Cryptographic parity and skeyx storage tests (including pure-Python fallback verification)."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = Path("/home/surface/desktop/SmartLinux")
for p in (str(PROJECT_ROOT), str(DESKTOP_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from backend.security.crypto_compat import PureAESGCM, pure_hkdf_sha256, pure_x25519
from backend.security.hmac_auth import (
    NonceReplayCache,
    compute_pair_ack,
    sign_api_request,
    verify_api_request,
    verify_pair_ack,
)
from backend.security.skeyx_store import (
    PairedKeyRecord,
    SkeyxStore,
    canonical_mac_pair,
    derive_pair_keys,
    normalize_mac,
)
from smartlinux.core.skeyx import SkeyxStore as DesktopSkeyxStore
from smartlinux.core.skeyx import derive_pair_keys as desktop_derive_pair_keys


class SkeyxCryptoTests(unittest.TestCase):
    def test_pure_python_x25519_matches_cryptography(self) -> None:
        a_priv = X25519PrivateKey.generate()
        b_priv = X25519PrivateKey.generate()

        a_priv_raw = a_priv.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        a_pub_raw = a_priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        b_pub_raw = b_priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)

        basepoint = (9).to_bytes(32, "little")
        self.assertEqual(pure_x25519(a_priv_raw, basepoint), a_pub_raw)
        self.assertEqual(pure_x25519(a_priv_raw, b_pub_raw), a_priv.exchange(X25519PublicKey.from_public_bytes(b_pub_raw)))

    def test_pure_python_hkdf_and_aesgcm_match_cryptography(self) -> None:
        ikm = os.urandom(64)
        salt = os.urandom(32)
        info = b"SmartLinux-skeyx-v1"
        expected_hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(ikm)
        self.assertEqual(pure_hkdf_sha256(ikm, 32, salt, info), expected_hkdf)

        key = os.urandom(32)
        nonce = os.urandom(12)
        aad = b"smartlinux.skeyx.v1|pair123|hash"
        for pt in (b"", b"hello", b'{"msg":"Czesc \xf0\x9f\x98\x8a"}', os.urandom(137)):
            ct_pure = PureAESGCM(key).encrypt(nonce, pt, aad)
            ct_ref = AESGCM(key).encrypt(nonce, pt, aad)
            self.assertEqual(ct_pure, ct_ref)
            self.assertEqual(PureAESGCM(key).decrypt(nonce, ct_ref, aad), pt)
            self.assertEqual(AESGCM(key).decrypt(nonce, ct_pure, aad), pt)

        with self.assertRaises(Exception):
            PureAESGCM(key).decrypt(nonce, ct_pure[:-1] + bytes([ct_pure[-1] ^ 0xFF]), aad)

    def test_mac_bound_derivation_identical_to_desktop_smartlinux(self) -> None:
        self.assertEqual(normalize_mac("aa-bb-cc-dd-ee-ff"), "AA:BB:CC:DD:EE:FF")
        self.assertEqual(
            canonical_mac_pair("d4:6e:0e:24:04:aa", "10:20:30:40:50:60"),
            canonical_mac_pair("10-20-30-40-50-60", "D4:6E:0E:24:04:AA"),
        )
        shared = b"\x33" * 32
        nonce = b"\x77" * 32
        touch_keys = derive_pair_keys(shared, nonce, "10:20:30:40:50:60", "D4:6E:0E:24:04:AA")
        desk_keys = desktop_derive_pair_keys(shared, nonce, "10:20:30:40:50:60", "D4:6E:0E:24:04:AA")

        self.assertEqual(touch_keys.pair_id, desk_keys.pair_id)
        self.assertEqual(touch_keys.master_key, desk_keys.master_key)
        self.assertEqual(touch_keys.auth_key, desk_keys.auth_key)
        self.assertEqual(touch_keys.enc_key, desk_keys.enc_key)

    def test_skeyx_store_permissions_encryption_and_desktop_interoperability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skeyx_dir = Path(tmp) / "phone" / ".local" / "share" / "smartlinux.ihusky02" / "skeyx"
            shared_secret = b"test-local-secret-32-bytes-01234"
            touch_store = SkeyxStore(skeyx_dir, local_secret=shared_secret)
            desk_store = DesktopSkeyxStore(skeyx_dir, local_secret=shared_secret)

            keys = derive_pair_keys(b"\x11" * 32, b"\x22" * 32, "10:20:30:40:50:60", "D4:6E:0E:24:04:AA")
            import base64

            rec = PairedKeyRecord(
                pair_id=keys.pair_id,
                role="phone",
                device_name="Surface-PC",
                device_model="Ubuntu Desktop",
                peer_ip="192.168.1.50",
                peer_port=48721,
                mac_pc="10:20:30:40:50:60",
                mac_phone="D4:6E:0E:24:04:AA",
                mac_pair_hash=keys.mac_pair_hash,
                master_key_b64=base64.b64encode(keys.master_key).decode("ascii"),
                auth_key_b64=base64.b64encode(keys.auth_key).decode("ascii"),
                enc_key_b64=base64.b64encode(keys.enc_key).decode("ascii"),
                paired_at="2026-12-02T07:55:00+00:00",
                confirmed=True,
                key_generation=1,
            )
            saved_path = touch_store.save_record(rec)
            self.assertEqual(stat.S_IMODE(os.stat(skeyx_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(saved_path).st_mode), 0o600)

            raw = saved_path.read_text(encoding="utf-8")
            self.assertNotIn(rec.master_key_b64, raw)
            self.assertNotIn("10:20:30:40:50:60", raw)
            env = json.loads(raw)
            self.assertEqual(env["schema"], "smartlinux.skeyx.v1")

            # Desktop SmartLinux SkeyxStore can decrypt the file saved by SmartLinux-Touch
            loaded_by_desktop = desk_store.load_record(keys.pair_id)
            self.assertIsNotNone(loaded_by_desktop)
            assert loaded_by_desktop is not None
            self.assertEqual(loaded_by_desktop.master_key, keys.master_key)
            self.assertEqual(loaded_by_desktop.auth_key, keys.auth_key)

            # Corrupted detection & wipe
            other_secret_store = SkeyxStore(skeyx_dir, local_secret=b"different-machine-secret-999")
            self.assertEqual(len(other_secret_store.list_corrupted_files()), 1)
            self.assertEqual(other_secret_store.wipe_all_records(), 1)
            self.assertIsNone(touch_store.load_record(keys.pair_id))

    def test_hmac_and_replay_cache(self) -> None:
        auth_key = os.urandom(32)
        tag = compute_pair_ack(auth_key, "sid-1", "AA:BB:CC:DD:EE:01|AA:BB:CC:DD:EE:02", "phone")
        self.assertTrue(verify_pair_ack(auth_key, "sid-1", "AA:BB:CC:DD:EE:01|AA:BB:CC:DD:EE:02", "phone", tag))
        self.assertFalse(verify_pair_ack(auth_key, "sid-1", "AA:BB:CC:DD:EE:01|AA:BB:CC:DD:EE:02", "desktop", tag))

        sig = sign_api_request(auth_key, "POST", "/api/v1/sms/send", "1796020000", "abc", b'{"text":"Hi"}')
        self.assertTrue(verify_api_request(auth_key, "POST", "/api/v1/sms/send", "1796020000", "abc", b'{"text":"Hi"}', sig))

        cache = NonceReplayCache(ttl_seconds=60)
        self.assertTrue(cache.check_and_record("p1", "n1", now=1000.0))
        self.assertFalse(cache.check_and_record("p1", "n1", now=1010.0))
        self.assertTrue(cache.check_and_record("p1", "n1", now=1070.0))

    def test_pure_python_scrypt_fallback_interoperates_with_desktop(self) -> None:
        from unittest.mock import patch
        import base64
        import backend.security.crypto_compat as cc
        import backend.security.skeyx_store as sk

        with tempfile.TemporaryDirectory() as tmp:
            skeyx_dir = Path(tmp) / "phone_fallback" / "skeyx"
            secret = b"shared-fallback-secret-0123456789"
            with (
                patch.object(cc, "HAS_CRYPTOGRAPHY", False),
                patch.object(cc, "HAS_ARGON2ID", False),
                patch.object(sk, "HAS_ARGON2ID", False),
            ):
                priv, pub = cc.generate_x25519_keypair()
                peer_priv, peer_pub = cc.generate_x25519_keypair()
                shared_a = cc.x25519_exchange(priv, peer_pub)
                shared_b = cc.x25519_exchange(peer_priv, pub)
                self.assertEqual(shared_a, shared_b)

                keys = derive_pair_keys(shared_a, b"\x55" * 32, "10:20:30:40:50:60", "D4:6E:0E:24:04:AA")
                store = SkeyxStore(skeyx_dir, local_secret=secret)
                rec = PairedKeyRecord(
                    pair_id=keys.pair_id,
                    role="phone",
                    device_name="Fallback-PC",
                    device_model="Ubuntu Desktop",
                    peer_ip="127.0.0.1",
                    peer_port=48721,
                    mac_pc="10:20:30:40:50:60",
                    mac_phone="D4:6E:0E:24:04:AA",
                    mac_pair_hash=keys.mac_pair_hash,
                    master_key_b64=base64.b64encode(keys.master_key).decode("ascii"),
                    auth_key_b64=base64.b64encode(keys.auth_key).decode("ascii"),
                    enc_key_b64=base64.b64encode(keys.enc_key).decode("ascii"),
                    paired_at="2026-12-02T08:00:00+00:00",
                    confirmed=True,
                    key_generation=1,
                )
                saved = store.save_record(rec)
                env = json.loads(saved.read_text(encoding="utf-8"))
                self.assertEqual(env["kdf"], "Scrypt")

                reloaded = store.load_record(keys.pair_id)
                self.assertIsNotNone(reloaded)
                assert reloaded is not None
                self.assertEqual(reloaded.master_key, keys.master_key)

            # Standard SkeyxStore (with cryptography AESGCM) can also decrypt the Scrypt+PureAESGCM file
            std_loaded = SkeyxStore(skeyx_dir, local_secret=secret).load_record(keys.pair_id)
            self.assertIsNotNone(std_loaded)
            assert std_loaded is not None
            self.assertEqual(std_loaded.master_key, keys.master_key)


if __name__ == "__main__":
    unittest.main()
