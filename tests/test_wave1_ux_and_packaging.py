"""Wave 1D tests: Local-Privacy Trust Badge (Item #8) & README/Packaging Polish (Item #14)."""

from __future__ import annotations

from pathlib import Path
import re
import unittest

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None


REPO_ROOT = Path(__file__).resolve().parents[1]


class TestWave1UXAndPackaging(unittest.TestCase):
    def test_upload_dropzones_have_local_privacy_trust_badge(self) -> None:
        html = (REPO_ROOT / "src" / "local_cpa" / "static" / "index.html").read_text(
            encoding="utf-8"
        )
        expected_badge = "100% Local (127.0.0.1) · Zero bytes uploaded · IRC § 7216-safe"
        self.assertIn("100% Local", html)
        self.assertIn("127.0.0.1", html)
        self.assertIn("IRC § 7216", html)
        # Expect the trust badge beside all three upload dropzones:
        # agent statement dropzone, classic CSV/PDF dropzone, and receipt dropzone.
        self.assertGreaterEqual(
            html.count(expected_badge),
            3,
            "Expected local-privacy trust badge beside all 3 upload dropzones.",
        )

        # Ensure each dropzone is closely followed by the trust badge.
        for dropzone_id in ("ag-dropzone", "csv-dropzone", "receipt-dropzone"):
            idx = html.find(f'id="{dropzone_id}"')
            self.assertNotEqual(idx, -1, f"Missing dropzone #{dropzone_id}")
            snippet = html[idx : idx + 500]
            self.assertIn(
                expected_badge,
                snippet,
                f"Dropzone #{dropzone_id} is missing adjacent privacy trust badge.",
            )

    def test_styles_define_privacy_trust_badge_without_external_urls(self) -> None:
        css = (REPO_ROOT / "src" / "local_cpa" / "static" / "styles.css").read_text(
            encoding="utf-8"
        )
        self.assertIn(".privacy-trust-badge", css)
        self.assertNotRegex(css, r"https?://")

    def test_pyproject_python_classifiers_and_zero_core_dependencies(self) -> None:
        pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        if tomllib is not None:
            data = tomllib.loads(pyproject_text)
            project = data["project"]
            classifiers = project["classifiers"]
            self.assertIn("Programming Language :: Python :: 3.13", classifiers)
            self.assertIn("Programming Language :: Python :: 3.14", classifiers)
            self.assertEqual(project["dependencies"], [])
            self.assertEqual(
                project["urls"]["Repository"], "https://github.com/mfzeidan/localcpa"
            )
        else:  # pragma: no cover
            self.assertIn('"Programming Language :: Python :: 3.13"', pyproject_text)
            self.assertIn('"Programming Language :: Python :: 3.14"', pyproject_text)
            self.assertRegex(pyproject_text, r"(?m)^dependencies\s*=\s*\[\s*\]\s*$")

    def test_readme_and_contributing_polish(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("PYTHONPATH=src python3 -m unittest discover -s tests -v", readme)
        self.assertIn("PYTHONPATH=src python3 -m local_cpa", readme)
        self.assertTrue(
            re.search(r"Who It's For", readme, re.IGNORECASE),
            "README.md missing 'Who it's for' section.",
        )
        self.assertTrue(
            re.search(r"What It's Not", readme, re.IGNORECASE),
            "README.md missing 'What it's not' section.",
        )
        self.assertIn("https://github.com/mfzeidan/localcpa", readme)
        self.assertIn("local-cpa", readme)
        self.assertIn("needs_review", readme)
        self.assertIn("ask_client", readme)
        self.assertIn("missing W-9", readme)

        contributing_path = REPO_ROOT / "CONTRIBUTING.md"
        if contributing_path.exists():
            contributing = contributing_path.read_text(encoding="utf-8")
            self.assertIn(
                "PYTHONPATH=src python3 -m unittest discover -s tests -v", contributing
            )


if __name__ == "__main__":
    unittest.main()
