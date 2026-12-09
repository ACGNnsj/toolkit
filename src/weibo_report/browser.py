"""Locate a Chromium that Playwright can actually launch.

Playwright resolves its own browser build from the version it ships with.
After a dependency bump that build is often missing while an older one is
still on disk, and every launch then fails with "Executable doesn't exist"
-- a plain environment mismatch that should not look like a site problem.
"""

import os
import sys
from pathlib import Path


def ensure_temp_dir(base: Path) -> Path:
    """Point TMP/TEMP at a writable folder before Playwright needs one.

    Playwright makes its artifact directory under the system temp; a locked
    down machine refuses mkdtemp there, and the launch then fails with EPERM
    before any click happens. A folder inside the data directory is always
    writable by the same user the app runs as.
    """
    folder = Path(base) / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    # Only the environment is touched: Playwright's driver is a child
    # process and reads TMPDIR/TMP/TEMP, while rewriting tempfile.tempdir
    # here would silently move every later mkdtemp in this process too.
    for name in ("TMPDIR", "TMP", "TEMP"):
        os.environ[name] = str(folder)
    return folder


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _exe_dir() -> Path | None:
    exe = getattr(sys, "executable", "") or ""
    if not exe:
        return None
    return Path(exe).parent


def _newest_chrome(root: Path):
    for candidate in sorted(root.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True):
        if candidate.is_file():
            return candidate
    return None


def resolve_executable(configured: str | None = None) -> str | None:
    """Return the chrome.exe to launch, or None to let Playwright decide.

    Order: explicit env config, then (frozen only) the Chromium bundled
    next to the exe under browsers/, then the newest system-cache build.
    """
    if configured:
        return configured
    if _is_frozen():
        exe_dir = _exe_dir()
        if exe_dir is not None:
            bundled = _newest_chrome(exe_dir / "browsers")
            if bundled is not None:
                return str(bundled)
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    cached = _newest_chrome(root)
    if cached is not None:
        return str(cached)
    return None
