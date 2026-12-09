"""Locate a Chromium that Playwright can actually launch.

Playwright resolves its own browser build from the version it ships with.
After a dependency bump that build is often missing while an older one is
still on disk, and every launch then fails with "Executable doesn't exist"
-- a plain environment mismatch that should not look like a site problem.
"""

import os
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


def resolve_executable(configured: str | None = None) -> str | None:
    """Return the chrome.exe to launch, or None to let Playwright decide."""
    if configured:
        return configured
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    # Newest build wins: a matching one, when present, beats an older leftover.
    candidates = sorted(root.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None