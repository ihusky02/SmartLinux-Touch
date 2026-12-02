"""Packaging & Clickable structure validation tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ClickablePackagingTests(unittest.TestCase):
    def test_required_clickable_and_qml_files_exist_and_are_valid(self) -> None:
        required = [
            "clickable.yaml",
            "CMakeLists.txt",
            "manifest.json.in",
            "smartlinux.apparmor",
            "smartlinux.desktop.in",
            "assets/logo.svg",
            "bin/smartlinux-touch",
            "qml/Main.qml",
            "qml/PairQrPage.qml",
            "qml/PairedDevicesPage.qml",
            "qml/PermissionsPage.qml",
            "qml/SettingsPage.qml",
            "qml/ApiClient.js",
            "backend/daemon.py",
            "backend/ws_server.py",
            "backend/systemd/smartlinux-bridge.service",
        ]
        for rel in required:
            self.assertTrue((PROJECT_ROOT / rel).is_file(), f"Missing required file: {rel}")

        apparmor = json.loads((PROJECT_ROOT / "smartlinux.apparmor").read_text(encoding="utf-8"))
        self.assertEqual(apparmor["template"], "unconfined")
        self.assertIn("policy_version", apparmor)

        # Ensure Lomiri.Components 1.3 (UT 20.04 & 24.04 compatible) is used rather than legacy Ubuntu.Components
        for qml_file in (PROJECT_ROOT / "qml").glob("*.qml"):
            content = qml_file.read_text(encoding="utf-8")
            self.assertIn("import Lomiri.Components 1.3", content)
            self.assertNotIn("import Ubuntu.Components", content)

    def test_cmake_install_produces_valid_click_layout(self) -> None:
        cmake = shutil.which("cmake")
        if not cmake:
            self.skipTest("cmake not installed")

        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "build"
            idir = Path(tmp) / "install"
            bdir.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            env["ARCH"] = "all"
            env["CLICK_FRAMEWORK"] = "ubuntu-touch-24.04-1.x"

            res_cfg = subprocess.run(
                [cmake, "-DCMAKE_INSTALL_PREFIX:PATH=/.", str(PROJECT_ROOT)],
                cwd=bdir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_cfg.returncode, 0, res_cfg.stderr)

            res_inst = subprocess.run(
                [cmake, "--install", str(bdir), "--prefix", str(idir)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_inst.returncode, 0, res_inst.stderr)

            manifest = json.loads((idir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["name"], "smartlinux.ihusky02")
            self.assertEqual(manifest["architecture"], "all")
            self.assertEqual(manifest["framework"], "ubuntu-touch-24.04-1.x")
            self.assertTrue((idir / "smartlinux.desktop").is_file())
            self.assertTrue((idir / "smartlinux.apparmor").is_file())
            self.assertTrue((idir / "bin" / "smartlinux-touch").is_file())
            self.assertTrue(os.access(idir / "bin" / "smartlinux-touch", os.X_OK))
            self.assertTrue((idir / "qml" / "Main.qml").is_file())
            self.assertTrue((idir / "backend" / "daemon.py").is_file())
            self.assertTrue((idir / "assets" / "logo.svg").is_file())


if __name__ == "__main__":
    unittest.main()
