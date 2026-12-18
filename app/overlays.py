"""Shared access check for read-only OBS/browser overlays."""
import secrets

from fastapi import HTTPException, Request

from app.config import settings


def _provided_token(request: Request) -> str:
    token = request.headers.get("X-Overlay-Token")
    if token:
        return token.strip()
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.query_params.get("token") or "").strip()


async def require_overlay_access(request: Request) -> None:
    """Enforce the optional shared overlay token.

    Overlays are public read-only views by default. Setting OVERLAY_TOKEN
    restricts them to browser sources/API clients that present the shared
    token via X-Overlay-Token, Authorization: Bearer, or ?token=.
    """
    expected = (settings.overlay_token or "").strip()
    if not expected:
        return
    provided = _provided_token(request)
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=401,
            detail="A valid overlay token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
