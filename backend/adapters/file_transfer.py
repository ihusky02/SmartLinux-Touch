"""Unconfined file browsing and bidirectional file transfer adapter for SmartLinux-Mobile."""

from __future__ import annotations

import mimetypes
import os
import re
import secrets
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.config import TouchConfig

MAX_FILE_TRANSFER_BYTES = 100 * 1024 * 1024  # 100 MiB safety cap for HTTP transfer
_QUICK_FOLDER_NAMES = ("Downloads", "Pictures", "Documents", "Music", "Videos")


def _safe_filename(name: str) -> str:
    base = Path(name).name.strip()
    cleaned = re.sub(r"[\x00/\\]", "_", base)
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("Nieprawidłowa nazwa pliku.")
    return cleaned


class FileTransferAdapter:
    """Safe unconfined filesystem access inside the user's home/configured root directory."""

    def __init__(
        self,
        config: TouchConfig,
        *,
        root_dir: Optional[Path] = None,
        protected_dirs: Optional[List[Path]] = None,
        on_files_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._config = config
        self._explicit_root = Path(root_dir).resolve() if root_dir is not None else None
        self._protected_dirs = [Path(p).resolve() for p in (protected_dirs or [])]
        self._on_files_changed = on_files_changed
        self._lock = threading.Lock()

    @property
    def backend_mode(self) -> str:
        return "unconfined-fs"

    @property
    def root_dir(self) -> Path:
        if self._explicit_root is not None:
            return self._explicit_root
        configured = (getattr(self._config, "files_root", "") or "").strip()
        if configured:
            p = Path(configured).expanduser()
            if p.is_dir():
                return p.resolve()
        return Path.home().resolve()

    def _is_protected(self, resolved: Path) -> bool:
        for pdir in self._protected_dirs:
            if resolved == pdir or pdir in resolved.parents:
                return True
        if resolved.name == ".device_vault.seed" or resolved.suffix == ".skeyx":
            return True
        return False

    def _resolve_rel(self, rel_path: str = "", *, must_exist: bool = False) -> Path:
        root = self.root_dir
        raw = (rel_path or "").strip()
        if raw.startswith("/"):
            # Allow passing either relative path ("Downloads/a.jpg") or path inside root
            candidate_abs = Path(raw)
            try:
                rel_from_root = candidate_abs.resolve().relative_to(root)
                raw = str(rel_from_root)
            except Exception as exc:
                raise PermissionError("Dostęp poza dozwolonym katalogiem głównym jest zablokowany.") from exc

        cleaned = raw.lstrip("/")
        target = (root / cleaned).resolve() if cleaned else root
        if target != root and root not in target.parents:
            raise PermissionError("Wykryto próbę wyjścia poza katalog główny (path traversal).")
        if self._is_protected(target):
            raise PermissionError("Dostęp do zaszyfrowanego magazynu kluczy skeyx jest zablokowany.")
        if must_exist and not target.exists():
            raise FileNotFoundError(f"Ścieżka nie istnieje: {cleaned or '/'}")
        return target

    def _to_rel_str(self, target: Path) -> str:
        root = self.root_dir
        if target == root:
            return ""
        return target.relative_to(root).as_posix()

    def _entry_dict(self, item: Path) -> Dict[str, Any]:
        st = item.stat()
        is_dir = item.is_dir()
        mime = "inode/directory" if is_dir else (mimetypes.guess_type(item.name)[0] or "application/octet-stream")
        return {
            "name": item.name,
            "path": self._to_rel_str(item),
            "is_dir": is_dir,
            "size_bytes": 0 if is_dir else int(st.st_size),
            "mime_type": mime,
            "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
        }

    def get_storage_info(self) -> Dict[str, Any]:
        root = self.root_dir
        root.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(str(root))
        quick: List[Dict[str, str]] = []
        for folder_name in _QUICK_FOLDER_NAMES:
            candidate = root / folder_name
            if candidate.is_dir():
                quick.append({"name": folder_name, "path": folder_name})
        return {
            "root": str(root),
            "total_bytes": int(usage.total),
            "used_bytes": int(usage.used),
            "free_bytes": int(usage.free),
            "quick_folders": quick,
        }

    def list_dir(self, rel_path: str = "", *, show_hidden: bool = False) -> Dict[str, Any]:
        target = self._resolve_rel(rel_path, must_exist=True)
        if not target.is_dir():
            raise ValueError("Podana ścieżka nie jest katalogiem.")

        entries: List[Dict[str, Any]] = []
        for child in target.iterdir():
            if not show_hidden and child.name.startswith("."):
                continue
            try:
                resolved_child = child.resolve()
            except OSError:
                continue
            if resolved_child != self.root_dir and self.root_dir not in resolved_child.parents:
                continue
            if self._is_protected(resolved_child):
                continue
            try:
                entries.append(self._entry_dict(child))
            except OSError:
                continue

        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        rel_cur = self._to_rel_str(target)
        parent_rel = "" if target == self.root_dir else self._to_rel_str(target.parent)
        return {
            "root": str(self.root_dir),
            "path": rel_cur,
            "parent": parent_rel,
            "count": len(entries),
            "entries": entries,
            "storage": self.get_storage_info(),
        }

    def read_file(self, rel_path: str, *, max_bytes: int = MAX_FILE_TRANSFER_BYTES) -> Tuple[Dict[str, Any], bytes]:
        if not (rel_path or "").strip():
            raise ValueError("Wymagana jest ścieżka pliku.")
        target = self._resolve_rel(rel_path, must_exist=True)
        if not target.is_file():
            raise FileNotFoundError(f"Plik nie istnieje: {rel_path}")
        size = target.stat().st_size
        if size > max_bytes:
            raise ValueError(f"Plik przekracza limit transferu ({max_bytes // (1024 * 1024)} MB).")
        meta = self._entry_dict(target)
        return meta, target.read_bytes()

    def write_file(
        self,
        rel_dir: str,
        file_name: str,
        data: bytes,
        *,
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        if len(data) > MAX_FILE_TRANSFER_BYTES:
            raise ValueError(f"Plik przekracza limit transferu ({MAX_FILE_TRANSFER_BYTES // (1024 * 1024)} MB).")

        safe_name = _safe_filename(file_name)
        dir_str = (rel_dir or "").strip()
        if not dir_str:
            downloads = self.root_dir / "Downloads"
            if downloads.is_dir():
                dir_str = "Downloads"

        dest_dir = self._resolve_rel(dir_str, must_exist=False)
        dest_dir.mkdir(parents=True, exist_ok=True)
        if not dest_dir.is_dir():
            raise ValueError("Ścieżka docelowa nie jest katalogiem.")

        dest = self._resolve_rel(f"{self._to_rel_str(dest_dir)}/{safe_name}" if dir_str else safe_name, must_exist=False)
        if dest.exists() and not overwrite:
            raise FileExistsError(f"Plik już istnieje: {self._to_rel_str(dest)}")

        with self._lock:
            tmp = dest.with_name(f".{dest.name}.{secrets.token_hex(4)}.tmp")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, dest)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        meta = self._entry_dict(dest)
        self._emit_changed("uploaded", meta)
        return meta

    def create_dir(self, rel_path: str) -> Dict[str, Any]:
        if not (rel_path or "").strip():
            raise ValueError("Wymagana jest nazwa katalogu.")
        target = self._resolve_rel(rel_path, must_exist=False)
        target.mkdir(parents=True, exist_ok=True)
        meta = self._entry_dict(target)
        self._emit_changed("mkdir", meta)
        return meta

    def delete_path(self, rel_path: str) -> Dict[str, Any]:
        if not (rel_path or "").strip():
            raise ValueError("Nie można usunąć katalogu głównego.")
        target = self._resolve_rel(rel_path, must_exist=True)
        if target == self.root_dir:
            raise PermissionError("Nie można usunąć katalogu głównego.")
        rel = self._to_rel_str(target)
        was_dir = target.is_dir()
        if was_dir:
            try:
                target.rmdir()
            except OSError as exc:
                raise ValueError("Katalog nie jest pusty — usuń najpierw jego zawartość.") from exc
        else:
            target.unlink()
        info = {"status": "deleted", "path": rel, "is_dir": was_dir}
        self._emit_changed("deleted", info)
        return info

    def _emit_changed(self, action: str, data: Dict[str, Any]) -> None:
        if self._on_files_changed is not None:
            try:
                self._on_files_changed({"action": action, **data})
            except Exception:
                pass
