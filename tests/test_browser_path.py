import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.browser import resolve_executable
from weibo_report.app import PROJECT_ROOT, default_data_dir, migrate_legacy_data


def _chrome(root: Path, rev: str) -> Path:
    build = root / f"chromium-{rev}" / "chrome-win64"
    build.mkdir(parents=True, exist_ok=True)
    exe = build / "chrome.exe"
    exe.write_bytes(b"stub")
    return exe


class ResolveExecutableTest(unittest.TestCase):
    """The browser build Playwright expects may be missing after a bump."""

    def test_a_configured_path_wins(self):
        self.assertEqual(resolve_executable("C:/custom/chrome.exe"), "C:/custom/chrome.exe")

    def test_an_existing_local_build_is_found(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            build = _chrome(root / "ms-playwright", "1228")
            _chrome(root / "ms-playwright", "1100")
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(root)}):
                found = resolve_executable()
        self.assertEqual(found, str(build))

    def test_nothing_found_leaves_the_choice_to_playwright(self):
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": temp}):
                self.assertIsNone(resolve_executable())

    def test_bundled_beats_cache_when_frozen(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bundled = _chrome(base / "browsers", "1255")
            _chrome(base / "ms-playwright", "1228")
            fake_exe = str(base / "weibo-report.exe")
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", fake_exe), mock.patch.dict(os.environ, {"LOCALAPPDATA": str(base)}):
                self.assertEqual(resolve_executable(), str(bundled))

    def test_configured_beats_bundled_when_frozen(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            _chrome(base / "browsers", "1255")
            fake_exe = str(base / "weibo-report.exe")
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", fake_exe), mock.patch.dict(os.environ, {"LOCALAPPDATA": str(base)}):
                self.assertEqual(resolve_executable("C:/custom/chrome.exe"), "C:/custom/chrome.exe")

    def test_bundled_ignored_when_not_frozen(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            _chrome(base / "browsers", "1255")
            fake_exe = str(base / "weibo-report.exe")
            with mock.patch.object(sys, "frozen", False, create=True), mock.patch.object(sys, "executable", fake_exe), mock.patch.dict(os.environ, {"LOCALAPPDATA": str(base)}):
                self.assertIsNone(resolve_executable())


class FrozenDataDirTest(unittest.TestCase):
    def test_non_frozen_defaults_to_project_data(self):
        with mock.patch.object(sys, "frozen", False, create=True), mock.patch.dict(os.environ, {"LOCALAPPDATA": "C:/fake-local"}):
            env = {k: v for k, v in os.environ.items() if k != "WEIBO_REPORT_DATA_DIR"}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(default_data_dir(), PROJECT_ROOT / "data")

    def test_frozen_defaults_to_localappdata(self):
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.dict(os.environ, {"LOCALAPPDATA": "C:/fake-local"}):
            env = {k: v for k, v in os.environ.items() if k != "WEIBO_REPORT_DATA_DIR"}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(default_data_dir(), Path("C:/fake-local") / "WeiboBatchReport")

    def test_env_override_wins_when_frozen(self):
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.dict(os.environ, {"LOCALAPPDATA": "C:/fake-local", "WEIBO_REPORT_DATA_DIR": "D:/custom-data"}):
            self.assertEqual(default_data_dir(), Path("D:/custom-data"))

    def test_migration_copies_legacy_db_and_keeps_counts(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            legacy = base / "data" / "report.sqlite3"
            legacy.parent.mkdir(parents=True)
            conn = sqlite3.connect(legacy)
            conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
            conn.executemany("INSERT INTO tasks VALUES (?)", [(1,), (2,)])
            conn.commit(); conn.close()
            new_root = base / "WeiboBatchReport"
            fake_exe = str(base / "weibo-report.exe")
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", fake_exe):
                migrate_legacy_data(new_root)
            copied = new_root / "report.sqlite3"
            self.assertTrue(copied.is_file())
            conn = sqlite3.connect(copied)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
            conn.close()
            self.assertTrue(legacy.is_file())

    def test_migration_skips_when_new_db_exists(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            _chrome(base / "browsers", "1255")
            legacy = base / "data" / "report.sqlite3"
            legacy.parent.mkdir(parents=True)
            conn = sqlite3.connect(legacy)
            conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO tasks VALUES (1)")
            conn.commit(); conn.close()
            new_root = base / "WeiboBatchReport"
            new_root.mkdir(parents=True)
            existing = new_root / "report.sqlite3"
            conn = sqlite3.connect(existing)
            conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO tasks VALUES (99)")
            conn.commit(); conn.close()
            fake_exe = str(base / "weibo-report.exe")
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", fake_exe):
                migrate_legacy_data(new_root)
            conn = sqlite3.connect(existing)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            conn.close()

    def test_migration_is_noop_when_not_frozen(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "data").mkdir(parents=True)
            (base / "data" / "report.sqlite3").write_bytes(b"stub")
            fake_exe = str(base / "weibo-report.exe")
            with mock.patch.object(sys, "frozen", False, create=True), mock.patch.object(sys, "executable", fake_exe):
                migrate_legacy_data(base / "WeiboBatchReport")
            self.assertFalse((base / "WeiboBatchReport" / "report.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
