"""Evolution Data Server (EDS) / address-book-service contacts adapter with simulation fallback."""

from __future__ import annotations

import quopri
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _normalize_phone_lookup_key(phone_number: str) -> str:
    """Normalizes a phone number into a lookup key (last 9 digits when >= 9 digits)."""
    s = phone_number.strip()
    if not s:
        return ""
    # Skip alphanumeric sender IDs (e.g. 'Alior Bank', 'LeroyMerlin', 'MediaExpert')
    if any(ch.isalpha() for ch in s):
        return ""
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) < 6:
        return ""
    return digits[-9:] if len(digits) >= 9 else digits


def _unfold_vcard_lines(vcard: str) -> List[str]:
    """Unfolds RFC 2426 / 6350 folded vCard lines (continuation lines starting with space or tab)."""
    unfolded: List[str] = []
    for raw_line in vcard.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw_line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += raw_line[1:]
        else:
            unfolded.append(raw_line)
    return unfolded


def _decode_vcard_value(params: str, value: str) -> str:
    upper = params.upper()
    if "ENCODING=QUOTED-PRINTABLE" in upper or "QUOTED-PRINTABLE" in upper:
        charset = "utf-8"
        m = re.search(r"CHARSET=([^;:]+)", params, flags=re.IGNORECASE)
        if m:
            charset = m.group(1).strip().strip('"')
        try:
            return quopri.decodestring(value.encode("ascii", errors="ignore")).decode(charset, errors="replace").strip()
        except Exception:
            pass
    # Unescape common vCard escapes
    return value.replace(r"\,", ",").replace(r"\;", ";").replace(r"\n", " ").replace(r"\N", " ").strip()


def _parse_vcard_entries(vcards: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
    contacts: List[Dict[str, Any]] = []
    for uid, vcard in vcards:
        name = ""
        n_fallback = ""
        phones: List[str] = []
        email = ""
        for raw_line in _unfold_vcard_lines(vcard):
            line = raw_line.strip()
            if ":" not in line:
                continue
            head, value = line.split(":", 1)
            # Strip optional vCard group prefix (e.g. 'item1.TEL;TYPE=CELL')
            if "." in head.split(";", 1)[0]:
                head = head.split(".", 1)[1]
            prop_name = head.split(";", 1)[0].upper()
            params = head[len(prop_name) :]

            if prop_name == "FN":
                decoded = _decode_vcard_value(params, value)
                if decoded:
                    name = decoded
            elif prop_name == "N" and not n_fallback:
                decoded = _decode_vcard_value(params, value)
                parts = [p.strip() for p in decoded.split(";") if p.strip()]
                if len(parts) >= 2:
                    n_fallback = f"{parts[1]} {parts[0]}".strip()
                elif parts:
                    n_fallback = parts[0]
            elif prop_name == "TEL":
                tel = _decode_vcard_value(params, value)
                if tel and tel not in phones:
                    phones.append(tel)
            elif prop_name == "EMAIL" and not email:
                email = _decode_vcard_value(params, value)

        resolved_name = name or n_fallback
        if resolved_name or phones:
            contacts.append(
                {
                    "id": uid,
                    "name": resolved_name or (phones[0] if phones else uid),
                    "phone_numbers": phones,
                    "email": email,
                }
            )
    contacts.sort(key=lambda c: c["name"].lower())
    return contacts


class ContactsAdapter:
    """Reads contacts from Ubuntu Touch EDS (`contacts.db` / EBook) or simulation list."""

    def __init__(
        self,
        *,
        eds_db_path: Optional[Path] = None,
        simulation: Optional[bool] = None,
    ) -> None:
        self._explicit_db_path = Path(eds_db_path) if eds_db_path is not None else None
        self._eds_root = Path.home() / ".local" / "share" / "evolution" / "addressbook"
        self._eds_db_path = (
            self._explicit_db_path
            if self._explicit_db_path is not None
            else (self._eds_root / "system" / "contacts.db")
        )
        self._simulation = simulation
        self._backend_mode = "simulation"
        self._lock = threading.Lock()
        self._cache_sig: Tuple[Tuple[str, int, int], ...] = ()
        self._cached_contacts: Optional[List[Dict[str, Any]]] = None
        self._cached_phone_map: Optional[Dict[str, str]] = None

        self._demo_contacts: List[Dict[str, Any]] = [
            {"id": "c1", "name": "Anna Kowalska", "phone_numbers": ["+48 601 234 567", "+48 502 111 222"], "email": "anna@example.com"},
            {"id": "c2", "name": "Marek Nowak", "phone_numbers": ["+48 690 888 111"], "email": "marek@example.com"},
            {"id": "c3", "name": "Kasia Wiśniewska", "phone_numbers": ["+48 515 333 444"], "email": ""},
            {"id": "c4", "name": "Piotr Zieliński", "phone_numbers": ["+48 721 555 999", "+48 32 100 20 30"], "email": ""},
            {"id": "c5", "name": "Serwis Ubuntu Touch", "phone_numbers": ["+48 600 000 024"], "email": ""},
        ]

        if simulation is not True and self._discover_db_paths():
            self._backend_mode = "eds-sqlite"

    @property
    def backend_mode(self) -> str:
        return self._backend_mode

    def _discover_db_paths(self) -> List[Path]:
        if self._explicit_db_path is not None:
            return [self._explicit_db_path] if self._explicit_db_path.is_file() else []
        paths: List[Path] = []
        if self._eds_db_path.is_file():
            paths.append(self._eds_db_path)
        if self._eds_root.is_dir():
            for candidate in sorted(self._eds_root.glob("*/contacts.db")):
                if candidate.is_file() and candidate not in paths:
                    paths.append(candidate)
        return paths

    def _read_db_file(self, db_path: Path) -> List[Dict[str, Any]]:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(folder_id)")}
            has_full_name = "full_name" in cols
            query = "SELECT uid, vcard, full_name FROM folder_id" if has_full_name else "SELECT uid, vcard FROM folder_id"
            rows = conn.execute(query).fetchall()
            full_names: Dict[str, str] = {}
            vcards: List[Tuple[str, str]] = []
            for r in rows:
                uid = str(r[0])
                if r[1]:
                    vcards.append((uid, str(r[1])))
                if has_full_name and r[2]:
                    full_names[uid] = str(r[2]).strip()

            parsed = _parse_vcard_entries(vcards)
            by_uid = {c["id"]: c for c in parsed}

            # Supplement with folder_id_phone_list if present (handles EDS normalized/indexed phones)
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "folder_id_phone_list" in tables:
                for uid_raw, val_raw in conn.execute("SELECT uid, value FROM folder_id_phone_list"):
                    uid = str(uid_raw)
                    val = str(val_raw or "").strip()
                    if not val:
                        continue
                    entry = by_uid.get(uid)
                    if entry is None:
                        cname = full_names.get(uid) or val
                        entry = {"id": uid, "name": cname, "phone_numbers": [val], "email": ""}
                        parsed.append(entry)
                        by_uid[uid] = entry
                    elif val not in entry["phone_numbers"]:
                        # Only append if normalized digits are not already represented
                        new_key = _normalize_phone_lookup_key(val)
                        existing_keys = {_normalize_phone_lookup_key(p) for p in entry["phone_numbers"]}
                        if not new_key or new_key not in existing_keys:
                            entry["phone_numbers"].append(val)

            # Fill missing names from EDS full_name column
            for c in parsed:
                if c["id"] in full_names and full_names[c["id"]]:
                    if not c["name"] or c["name"] == c["id"] or c["name"] in c["phone_numbers"]:
                        c["name"] = full_names[c["id"]]

            return parsed
        finally:
            conn.close()

    def _load_cached(self) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
        if self._simulation is True:
            contacts = [dict(c) for c in self._demo_contacts]
            return contacts, self._build_map_from_contacts(contacts)

        db_paths = self._discover_db_paths()
        if not db_paths:
            contacts = [dict(c) for c in self._demo_contacts]
            return contacts, self._build_map_from_contacts(contacts)

        sig_parts: List[Tuple[str, int, int]] = []
        for p in db_paths:
            try:
                st = p.stat()
                sig_parts.append((str(p), int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                continue
        sig = tuple(sig_parts)

        with self._lock:
            if self._cached_contacts is not None and self._cached_phone_map is not None and sig == self._cache_sig:
                return self._cached_contacts, self._cached_phone_map

        all_contacts: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        for db_path in db_paths:
            try:
                for c in self._read_db_file(db_path):
                    cid = str(c["id"])
                    if cid not in seen_ids:
                        seen_ids.add(cid)
                        all_contacts.append(c)
            except Exception:
                continue

        if all_contacts:
            all_contacts.sort(key=lambda c: str(c.get("name", "")).lower())
            phone_map = self._build_map_from_contacts(all_contacts)
            with self._lock:
                self._backend_mode = "eds-sqlite"
                self._cache_sig = sig
                self._cached_contacts = all_contacts
                self._cached_phone_map = phone_map
            return all_contacts, phone_map

        contacts = [dict(c) for c in self._demo_contacts]
        return contacts, self._build_map_from_contacts(contacts)

    @staticmethod
    def _build_map_from_contacts(contacts: List[Dict[str, Any]]) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        for c in contacts:
            name = str(c.get("name") or "").strip()
            if not name:
                continue
            for num in c.get("phone_numbers", []):
                key = _normalize_phone_lookup_key(str(num))
                if key and key not in mapping:
                    mapping[key] = name
        return mapping

    def list_contacts(self) -> List[Dict[str, Any]]:
        contacts, _ = self._load_cached()
        return [dict(c, phone_numbers=list(c.get("phone_numbers", []))) for c in contacts]

    def build_phone_name_map(self) -> Dict[str, str]:
        _, phone_map = self._load_cached()
        return dict(phone_map)

    def resolve_name(self, phone_number: str) -> str:
        key = _normalize_phone_lookup_key(phone_number)
        if not key:
            return phone_number
        _, phone_map = self._load_cached()
        return phone_map.get(key, phone_number)
