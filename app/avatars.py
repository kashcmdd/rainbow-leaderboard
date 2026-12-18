"""Avatar upload validation and file cleanup shared by player/admin routes."""
import io
import uuid
from pathlib import Path
from urllib.parse import urlparse

from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError

AVATAR_DIR = Path(__file__).parent / "static" / "avatars"
AVATAR_URL_PREFIX = "/static/avatars/"
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
ALLOWED_FORMATS = {"PNG", "JPEG", "GIF", "WEBP"}
EXPECTED_FORMAT = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".gif": "GIF", ".webp": "WEBP"}
MAX_FILE_SIZE = 2 * 1024 * 1024  # 2MB
ALLOWED_AVATAR_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}


def validate_avatar_image(contents: bytes, ext: str) -> None:
    """Reject non-image payloads and images whose real format mismatches the suffix."""
    if not contents:
        raise HTTPException(status_code=400, detail="Empty file")
    try:
        with Image.open(io.BytesIO(contents)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise HTTPException(status_code=400, detail="Invalid image file") from None
    if fmt not in ALLOWED_FORMATS:
        raise HTTPException(status_code=400, detail="Unsupported image format")
    if fmt != EXPECTED_FORMAT.get(ext):
        raise HTTPException(status_code=400, detail="File extension does not match image content")
    if width <= 0 or height <= 0 or width > 4096 or height > 4096:
        raise HTTPException(status_code=400, detail="Image dimensions are out of range")


def save_avatar_file(player_id, contents: bytes, ext: str) -> str:
    validate_avatar_image(contents, ext)
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{player_id}_{uuid.uuid4().hex[:8]}{ext}"
    filepath = AVATAR_DIR / filename
    filepath.write_bytes(contents)
    return f"{AVATAR_URL_PREFIX}{filename}"


def delete_avatar_file(avatar_url: str | None) -> None:
    """Remove a locally uploaded avatar; external or missing URLs are ignored."""
    if not avatar_url or not isinstance(avatar_url, str):
        return
    if not avatar_url.startswith(AVATAR_URL_PREFIX):
        return
    filename = avatar_url[len(AVATAR_URL_PREFIX):]
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return
    try:
        (AVATAR_DIR / filename).unlink(missing_ok=True)
    except OSError:
        pass


def validate_avatar_url(url: str) -> str:
    """Only Discord CDN URLs are accepted as external avatars."""
    if not isinstance(url, str):
        raise HTTPException(status_code=400, detail="Invalid URL")
    url = url.strip()
    if not url or len(url) > 512:
        raise HTTPException(status_code=400, detail="URL is too long")
    if any(ch in url for ch in '<>"\'`\\ \t\r\n') or any(ord(ch) < 32 for ch in url):
        raise HTTPException(status_code=400, detail="URL contains invalid characters")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Invalid URL protocol")
    if (parsed.hostname or "").lower() not in ALLOWED_AVATAR_HOSTS:
        raise HTTPException(status_code=400, detail="Avatar URL must be hosted on the Discord CDN or uploaded")
    return url
