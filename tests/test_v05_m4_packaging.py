"""Tests for LocalCPA v0.5.0 M4: Cross-Platform Packaging Prep, Version & Zero-Dep Invariants."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from local_cpa import __version__

ROOT = Path(__file__).resolve().parents[1]


class TestPackagingAndReleasePrep(unittest.TestCase):
    def test_version_and_zero_core_dependencies(self) -> None:
        self.assertEqual(__version__, "0.5.2")
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "0.5.2"', pyproject)
        self.assertIn("dependencies = []", pyproject)

    def test_packaging_artifacts_exist_and_exclude_agpl_bloat(self) -> None:
        spec_path = ROOT / "packaging" / "local_cpa.spec"
        launcher_path = ROOT / "packaging" / "desktop_launcher.py"
        mac_script = ROOT / "packaging" / "build_macos.sh"
        win_script = ROOT / "packaging" / "build_windows.ps1"
        doc_path = ROOT / "docs" / "release-packaging.md"

        for p in (spec_path, launcher_path, mac_script, win_script, doc_path):
            self.assertTrue(p.is_file(), f"Missing packaging artifact: {p}")

        spec_txt = spec_path.read_text(encoding="utf-8")
        self.assertIn("local_cpa/static", spec_txt)
        self.assertIn("merchant_pack.json", spec_txt)
        self.assertIn('"pymupdf"', spec_txt)  # excluded from binary bundle
        self.assertIn("LocalCPA.app", spec_txt)

    def test_desktop_launcher_check_only_binds_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {"PYTHONPATH": str(ROOT / "src")}
            p = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "packaging" / "desktop_launcher.py"),
                    "--port",
                    "0",
                    "--data-dir",
                    td,
                    "--no-browser",
                    "--check-only",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertIn("desktop check OK", p.stdout)
            self.assertIn("http://127.0.0.1:", p.stdout)


if __name__ == "__main__":
    unittest.main()
