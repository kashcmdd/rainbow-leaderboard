from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import Player


def get_user(request: Request) -> dict | None:
    return request.session.get("user")


async def player_for_discord_id(db, discord_id: str) -> Player | None:
    """Look up the player row for a Discord id.

    ``players.discord_id`` has no unique constraint and older rows may share an
    id, so take the oldest match rather than raising MultipleResultsFound.
    """
    result = await db.execute(
        select(Player).where(Player.discord_id == discord_id).order_by(Player.created_at.asc())
    )
    return result.scalars().first()


def require_user(request: Request) -> dict:
    user = get_user(request)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not logged in")
    return user


async def user_is_admin(db, session_user: dict | None) -> bool:
    """Admin status from the database/allowlist, never from the session flag.

    The session copy is refreshed on admin pages and by require_admin, but a
    demoted admin must lose access immediately, not when the cookie is next
    rewritten.
    """
    if not session_user:
        return False
    if session_user.get("id") in settings.admin_discord_ids:
        return True
    player = await player_for_discord_id(db, session_user["id"])
    return bool(player and player.is_admin)


async def require_admin(request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    user = require_user(request)
    is_admin = await user_is_admin(db, user)

    if not is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not an admin")

    if user.get("is_admin") != is_admin:
        user["is_admin"] = is_admin
        request.session["user"] = user

    return user
