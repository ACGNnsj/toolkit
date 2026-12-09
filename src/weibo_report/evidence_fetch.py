"""Download one collected post image into the local evidence store.

The download is read-only and bounded: only the formats the real form
accepts, only below the same 10 MB conservative cap used for uploads, and
only ever written inside the artifact directory.
"""

import urllib.request
from pathlib import Path
from urllib.parse import urlsplit


# core owns the suffix gate and MaterialError; they are imported lazily
# inside download_evidence_image because core imports this module at load
# time and a top-level import here would be circular (and a copied class
# would not be the one tests assert against).
MAX_EVIDENCE_BYTES = 10 * 1024 * 1024


def default_fetch(url):
    """The production fetcher; tests inject their own."""
    return _default_fetch(url)


def _default_fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def _looks_like_image(payload, suffix):
    if suffix == ".jpg" or suffix == ".jpeg":
        return payload[:3] == b"\xff\xd8\xff"
    if suffix == ".png":
        return payload[:8] == b"\x89PNG\r\n\x1a\n"
    if suffix == ".webp":
        return payload[:4] == b"RIFF" and payload[8:12] == b"WEBP"
    if suffix == ".gif":
        return payload[:4] == b"GIF8"
    return False


def download_evidence_image(fetch, url, artifact_dir, status_id, *, allowed_suffixes=None, max_bytes=MAX_EVIDENCE_BYTES):
    """Fetch one image and return its artifact-relative path.

    Raises MaterialError for every failure the operator has to see as
    manual review rather than a silent skip.
    """
    from .core import REAL_IMAGE_SUFFIXES as _CORE_REAL_SUFFIXES
    from .core import MaterialError

    allowed_suffixes = allowed_suffixes or _CORE_REAL_SUFFIXES
    path = urlsplit(str(url or "")).path
    suffix = Path(path).suffix.lower()
    if suffix not in allowed_suffixes:
        allowed = "/".join(sorted(item.lstrip(".") for item in allowed_suffixes))
        raise MaterialError(f"证据图片只接受 {allowed}，已落待看图：{url}")
    try:
        payload = fetch(url)
    except Exception as error:
        raise MaterialError(f"取证图下载失败：{error}") from error
    if payload is None:
        raise MaterialError("取证图下载失败：空响应")
    payload = bytes(payload)
    if len(payload) > max_bytes:
        raise MaterialError("取证图超过 10 MB，已落待看图")
    if not _looks_like_image(payload, suffix):
        raise MaterialError("取证图不是可识别的图片，已落待看图")
    folder = Path(artifact_dir) / "evidence"
    folder.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(char for char in str(status_id) if char.isalnum())[:24] or "post"
    for sequence in range(1, 10000):
        name = f"collected-{safe_id}-{sequence}{suffix}"
        target = folder / name
        if not target.exists():
            break
    else:
        raise MaterialError("取证图文件名已用尽")
    resolved = target.resolve()
    if not resolved.is_relative_to(Path(artifact_dir).resolve()):
        raise MaterialError("取证图路径越界")
    target.write_bytes(payload)
    return target.relative_to(Path(artifact_dir)).as_posix()
