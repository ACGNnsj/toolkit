import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.browser import resolve_executable


class ResolveExecutableTest(unittest.TestCase):
    """The browser build Playwright expects may be missing after a bump."""

    def test_a_configured_path_wins(self):
        self.assertEqual(resolve_executable("C:/custom/chrome.exe"), "C:/custom/chrome.exe")

    def test_an_existing_local_build_is_found(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            build = root / "ms-playwright" / "chromium-1228" / "chrome-win64"
            build.mkdir(parents=True)
            (build / "chrome.exe").write_bytes(b"stub")
            older = root / "ms-playwright" / "chromium-1100" / "chrome-win64"
            older.mkdir(parents=True)
            (older / "chrome.exe").write_bytes(b"stub")
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(root)}):
                found = resolve_executable()
        self.assertEqual(found, str(build / "chrome.exe"))

    def test_nothing_found_leaves_the_choice_to_playwright(self):
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": temp}):
                self.assertIsNone(resolve_executable())


if __name__ == "__main__":
    unittest.main()