"""Locate a Chromium that Playwright can actually launch.

Playwright resolves its own browser build from the version it ships with.
After a dependency bump that build is often missing while an older one is
still on disk, and every launch then fails with "Executable doesn't exist"
-- a plain environment mismatch that should not look like a site problem.
"""

import os
from pathlib import Path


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