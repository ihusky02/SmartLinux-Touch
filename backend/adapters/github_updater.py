"""Built-in GitHub Releases updater for SmartLinux-Mobile (Ubuntu Touch arm64 .click)."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend import __github_repo__, __target_arch__, __version__
from backend.config import TouchConfig, default_data_dir

_SEMVER_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?")


def normalize_click_arch(raw_arch: Optional[str] = None) -> str:
    """Normalizes system architecture names to Ubuntu Touch Click architecture tags."""
    val = (raw_arch or platform.machine() or __target_arch__).strip().lower()
    mapping = {
        "aarch64": "arm64",
        "arm64": "arm64",
        "armv7l": "armhf",
        "armv7": "armhf",
        "armhf": "armhf",
        "x86_64": "amd64",
        "amd64": "amd64",
        "all": "all",
    }
    return mapping.get(val, __target_arch__)


def parse_version_key(version_str: str) -> Tuple[Tuple[int, ...], int, str]:
    """Parses a version/tag string into a sortable key: (numeric_tuple, is_release, prerelease).

    Stable releases sort strictly higher than prereleases of the same numeric tuple:
    e.g. `1.2.0` > `1.2.0-rc1` > `1.1.9`.
    """
    raw = (version_str or "").strip()
    m = _SEMVER_RE.match(raw)
    if not m:
        return ((0,), 0, raw)
    nums = tuple(int(part) for part in m.group(1).split("."))
    prerelease = (m.group(2) or "").strip()
    is_stable = 1 if not prerelease else 0
    return (nums, is_stable, prerelease)


def is_newer_version(latest: str, current: str) -> bool:
    """Returns True when `latest` is strictly newer than `current`."""
    l_nums, l_stable, l_pre = parse_version_key(latest)
    c_nums, c_stable, c_pre = parse_version_key(current)
    max_len = max(len(l_nums), len(c_nums))
    l_pad = l_nums + (0,) * (max_len - len(l_nums))
    c_pad = c_nums + (0,) * (max_len - len(c_nums))
    return (l_pad, l_stable, l_pre) > (c_pad, c_stable, c_pre)


def select_click_asset(
    assets: List[Dict[str, Any]],
    target_arch: str = __target_arch__,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Selects the best `.click` asset (preferring `target_arch`, then `all`) and optional SHA256 asset."""
    arch = normalize_click_arch(target_arch)
    click_assets = [
        a for a in assets if isinstance(a, dict) and str(a.get("name", "")).lower().endswith(".click")
    ]
    if not click_assets:
        return None, None

    def _score(asset: Dict[str, Any]) -> Tuple[int, str]:
        name = str(asset.get("name", "")).lower()
        if f"_{arch}.click" in name or f"-{arch}.click" in name or arch in name:
            return (3, name)
        if "_all.click" in name or "-all.click" in name:
            return (2, name)
        return (1, name)

    click_assets.sort(key=_score, reverse=True)
    chosen = click_assets[0]
    chosen_name = str(chosen.get("name", "")).lower()

    sha_asset: Optional[Dict[str, Any]] = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        aname = str(asset.get("name", "")).lower()
        if aname == f"{chosen_name}.sha256" or aname in ("sha256sums", "sha256sums.txt"):
            sha_asset = asset
            if aname == f"{chosen_name}.sha256":
                break

    return chosen, sha_asset


def extract_expected_sha256(checksum_text: str, asset_name: str) -> Optional[str]:
    """Extracts a 64-char hex SHA-256 digest matching `asset_name` (or single hash) from checksum text."""
    target = asset_name.strip().lower()
    fallback_hex: Optional[str] = None
    for line in checksum_text.splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        parts = cleaned.split()
        digest = parts[0].lower()
        if len(digest) != 64 or not all(c in "0123456789abcdef" for c in digest):
            continue
        if len(parts) == 1:
            fallback_hex = digest
        else:
            fname = parts[-1].lstrip("*").strip().lower()
            if fname == target or fname.endswith(f"/{target}"):
                return digest
            if fallback_hex is None:
                fallback_hex = digest
    return fallback_hex


class GitHubUpdaterAdapter:
    """Checks GitHub Releases for newer `.click` packages, downloads them, and triggers UT install."""

    def __init__(
        self,
        config: TouchConfig,
        *,
        current_version: str = __version__,
        target_arch: str = __target_arch__,
        updates_dir: Optional[Path] = None,
        simulation: Optional[bool] = None,
        fetch_json_fn: Optional[Callable[[str, float], Dict[str, Any]]] = None,
        download_bytes_fn: Optional[Callable[[str, float], bytes]] = None,
        on_update_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._config = config
        self._current_version = current_version
        self._target_arch = normalize_click_arch(target_arch)
        self._updates_dir = Path(updates_dir) if updates_dir is not None else (default_data_dir() / "updates")
        self._simulation = simulation
        self._fetch_json_fn = fetch_json_fn
        self._download_bytes_fn = download_bytes_fn
        self._on_update_status = on_update_status
        self._lock = threading.Lock()

        self._state: Dict[str, Any] = {
            "current_version": self._current_version,
            "latest_version": "",
            "update_available": False,
            "repo": self._get_repo(),
            "target_arch": self._target_arch,
            "release_name": "",
            "release_notes": "",
            "release_url": f"https://github.com/{self._get_repo()}/releases",
            "published_at": "",
            "asset_name": "",
            "asset_url": "",
            "asset_size": 0,
            "asset_sha256_url": "",
            "downloaded_path": "",
            "downloaded_sha256": "",
            "checking": False,
            "downloading": False,
            "installing": False,
            "last_checked_at": "",
            "last_error": "",
            "install_message": "",
        }

    def _get_repo(self) -> str:
        raw = (getattr(self._config, "github_repo", "") or __github_repo__).strip()
        raw = re.sub(r"^https?://github\.com/", "", raw)
        raw = re.sub(r"\.git$", "", raw).strip("/")
        return raw if "/" in raw else __github_repo__

    @property
    def backend_mode(self) -> str:
        return "github-releases"

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            snap["repo"] = self._get_repo()
            return snap

    def _emit_status(self) -> None:
        if self._on_update_status is not None:
            try:
                self._on_update_status(self.get_status())
            except Exception:
                pass

    def _http_get_json(self, url: str, timeout: float = 10.0) -> Dict[str, Any]:
        if self._fetch_json_fn is not None:
            return self._fetch_json_fn(url, timeout)
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"SmartLinux-Mobile/{self._current_version}",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _http_download_bytes(self, url: str, timeout: float = 60.0) -> bytes:
        if self._download_bytes_fn is not None:
            return self._download_bytes_fn(url, timeout)
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/octet-stream",
                "User-Agent": f"SmartLinux-Mobile/{self._current_version}",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def check_for_updates(self, *, timeout: float = 10.0) -> Dict[str, Any]:
        """Queries GitHub Releases API for the latest release and updates local state."""
        repo = self._get_repo()
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"

        with self._lock:
            self._state["checking"] = True
            self._state["repo"] = repo
            self._state["last_error"] = ""

        try:
            release = self._http_get_json(api_url, timeout)
        except urllib.error.HTTPError as exc:
            msg = (
                "Brak opublikowanych wydań w repozytorium GitHub."
                if exc.code == 404
                else f"Błąd GitHub API (HTTP {exc.code}): {exc.reason}"
            )
            with self._lock:
                self._state["checking"] = False
                self._state["last_checked_at"] = datetime.now(timezone.utc).isoformat()
                self._state["last_error"] = msg
            self._emit_status()
            return self.get_status()
        except Exception as exc:
            with self._lock:
                self._state["checking"] = False
                self._state["last_checked_at"] = datetime.now(timezone.utc).isoformat()
                self._state["last_error"] = f"Nie udało się sprawdzić aktualizacji: {exc}"
            self._emit_status()
            return self.get_status()

        tag = str(release.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV")
        assets = release.get("assets") if isinstance(release.get("assets"), list) else []
        click_asset, sha_asset = select_click_asset(assets, self._target_arch)
        newer = bool(latest_ver) and is_newer_version(latest_ver, self._current_version)

        with self._lock:
            self._state.update(
                {
                    "checking": False,
                    "repo": repo,
                    "latest_version": latest_ver,
                    "update_available": newer,
                    "release_name": str(release.get("name") or tag or latest_ver),
                    "release_notes": str(release.get("body") or "").strip(),
                    "release_url": str(release.get("html_url") or f"https://github.com/{repo}/releases"),
                    "published_at": str(release.get("published_at") or ""),
                    "asset_name": str(click_asset.get("name", "")) if click_asset else "",
                    "asset_url": str(click_asset.get("browser_download_url", "")) if click_asset else "",
                    "asset_size": int(click_asset.get("size", 0) or 0) if click_asset else 0,
                    "asset_sha256_url": str(sha_asset.get("browser_download_url", "")) if sha_asset else "",
                    "last_checked_at": datetime.now(timezone.utc).isoformat(),
                    "last_error": "",
                }
            )
        self._emit_status()
        return self.get_status()

    def download_update(self, *, timeout: float = 90.0) -> Dict[str, Any]:
        """Downloads the latest selected `.click` package and verifies SHA-256 if published."""
        snap = self.get_status()
        if not snap.get("asset_url"):
            snap = self.check_for_updates()
        asset_url = str(snap.get("asset_url") or "").strip()
        asset_name = str(snap.get("asset_name") or "").strip()
        sha_url = str(snap.get("asset_sha256_url") or "").strip()

        if not asset_url or not asset_name:
            raise RuntimeError("Brak pakietu .click (arm64) w najnowszym wydaniu GitHub Releases.")

        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(asset_name).name)
        if not safe_name.endswith(".click"):
            safe_name += ".click"

        with self._lock:
            self._state["downloading"] = True
            self._state["last_error"] = ""

        try:
            payload = self._http_download_bytes(asset_url, timeout)
            if not payload:
                raise RuntimeError("Pobrany plik .click jest pusty.")
            actual_sha256 = hashlib.sha256(payload).hexdigest()

            if sha_url:
                sha_raw = self._http_download_bytes(sha_url, 20.0).decode("utf-8", errors="replace")
                expected = extract_expected_sha256(sha_raw, asset_name)
                if expected and expected.lower() != actual_sha256.lower():
                    raise ValueError(
                        f"Niezgodność sumy SHA-256 dla {asset_name} (oczekiwano {expected[:12]}..., otrzymano {actual_sha256[:12]}...)."
                    )

            self._updates_dir.mkdir(parents=True, exist_ok=True)
            dest = self._updates_dir / safe_name
            tmp = dest.with_suffix(".click.tmp")
            tmp.write_bytes(payload)
            os.replace(tmp, dest)
        except Exception as exc:
            with self._lock:
                self._state["downloading"] = False
                self._state["last_error"] = str(exc)
            self._emit_status()
            raise

        with self._lock:
            self._state["downloading"] = False
            self._state["downloaded_path"] = str(dest)
            self._state["downloaded_sha256"] = actual_sha256
            self._state["asset_size"] = len(payload)
            self._state["last_error"] = ""
        self._emit_status()
        return self.get_status()

    def install_update(self, *, click_path: Optional[str] = None) -> Dict[str, Any]:
        """Installs a downloaded `.click` package via `com.lomiri.click` / `pkcon` / `click`."""
        target_str = click_path or str(self.get_status().get("downloaded_path") or "")
        if not target_str:
            status = self.download_update()
            target_str = str(status.get("downloaded_path") or "")

        target = Path(target_str)
        if not target.is_file():
            raise RuntimeError(f"Nie znaleziono pobranego pakietu .click: {target}")

        with self._lock:
            self._state["installing"] = True
            self._state["last_error"] = ""
            self._state["install_message"] = ""

        try:
            if self._simulation is True:
                msg = f"Tryb symulacji: gotowy do instalacji pakiet {target.name}."
                with self._lock:
                    self._state["installing"] = False
                    self._state["install_message"] = msg
                self._emit_status()
                return {"status": "simulated", "installed": False, "path": str(target), "message": msg}

            install_msg = self._run_ut_installer(target)
            # Restart user daemon cleanly if running under systemd --user
            systemctl = shutil.which("systemctl")
            if systemctl:
                try:
                    subprocess.Popen(
                        [systemctl, "--user", "restart", "smartlinux-bridge.service"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    pass
        except Exception as exc:
            with self._lock:
                self._state["installing"] = False
                self._state["last_error"] = str(exc)
            self._emit_status()
            raise

        with self._lock:
            self._state["installing"] = False
            self._state["install_message"] = install_msg
            self._state["update_available"] = False
        self._emit_status()
        return {"status": "installed", "installed": True, "path": str(target), "message": install_msg}

    @staticmethod
    def _run_ut_installer(click_file: Path) -> str:
        gdbus = shutil.which("gdbus")
        if gdbus:
            res = subprocess.run(
                [
                    gdbus,
                    "call",
                    "--system",
                    "--dest",
                    "com.lomiri.click",
                    "--object-path",
                    "/com/lomiri/click",
                    "--method",
                    "com.lomiri.click.Install",
                    str(click_file),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            combined = (res.stdout or "") + " " + (res.stderr or "")
            if res.returncode == 0 and not re.search(r"error|failed|exception", combined, re.IGNORECASE):
                return f"Zainstalowano {click_file.name} przez com.lomiri.click."

        pkcon = shutil.which("pkcon")
        if pkcon:
            res = subprocess.run(
                [pkcon, "install-local", "--allow-untrusted", str(click_file)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode == 0:
                return f"Zainstalowano {click_file.name} przez pkcon."

        click_bin = shutil.which("click")
        if click_bin:
            res = subprocess.run(
                [click_bin, "install", "--allow-unauthenticated", str(click_file)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode == 0:
                return f"Zainstalowano {click_file.name} przez click."

        raise RuntimeError(
            "Brak narzędzia instalacyjnego Ubuntu Touch (com.lomiri.click / pkcon / click). "
            f"Plik pobrano do: {click_file}"
        )
