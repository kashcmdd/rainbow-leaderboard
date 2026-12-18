import csv
import io
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.avatars import (
    ALLOWED_EXTENSIONS,
    MAX_FILE_SIZE,
    delete_avatar_file,
    save_avatar_file,
    validate_avatar_image,
)
from app.config import settings
from app.csrf import csrf_protect
from app.database import get_db
from app.deps import player_for_discord_id, require_admin
from app.merge import merge_players
from app.models import (
    AuditLog,
    ClaimRequest,
    Match,
    Player,
    Rating,
    RatingHistory,
    Season,
    SeasonSnapshot,
    Team,
    TeamMember,
)
from app.ranks import RANKS, recalculate_top_positions
from app.ratelimit import rate_limit
from app.routers.matches import (
    _apply_result,
    _day_end,
    _day_start,
    _validate_scores,
    reverse_match_result,
)
from app.schemas import is_valid_username
from app.schemas_admin import MatchUpdate, NotesUpdate

router = APIRouter(prefix="/api/admin", tags=["admin"])

async def _log_audit(db: AsyncSession, admin_user: dict, action: str, target_id: str = None, target_name: str = None, details: str = None):
    entry = AuditLog(
        admin_id=admin_user["id"],
        admin_name=admin_user["username"],
        action=action,
        # The column is VARCHAR; path params arrive as UUID objects.
        target_id=str(target_id) if target_id is not None else None,
        target_name=target_name,
        details=details,
    )
    db.add(entry)
    await db.flush()


def _reset_rating(rating: Rating) -> None:
    rating.elo = settings.starting_elo
    rating.wins = 0
    rating.losses = 0
    rating.matches_played = 0
    rating.streak = 0
    rating.top_position = None
    rating.rd = settings.starting_rd
    rating.volatility = settings.starting_volatility
    rating.rd_updated_at = datetime.now(timezone.utc)


def _uuid_list(values) -> list[uuid.UUID]:
    parsed = []
    for value in values:
        try:
            parsed.append(uuid.UUID(str(value)))
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail=f"Invalid player id: {value}") from None
    return parsed


async def _discard_matches(db: AsyncSession, matches) -> None:
    """Remove matches and withdraw the points each one awarded."""
    for match in matches:
        await reverse_match_result(db, match)
        await db.execute(sa_delete(RatingHistory).where(RatingHistory.match_id == match.id))
        await db.delete(match)


@router.get("/check")
async def check_admin(request: Request, db: AsyncSession = Depends(get_db)):
    user = request.session.get("user")
    if not user:
        return {"is_admin": False}
    discord_id = user["id"]
    is_admin = discord_id in settings.admin_discord_ids
    if not is_admin:
        player = await player_for_discord_id(db, discord_id)
        is_admin = player is not None and player.is_admin
    if user.get("is_admin") != is_admin:
        user["is_admin"] = is_admin
        request.session["user"] = user
    return {"is_admin": is_admin}


@router.get("/stats")
async def get_admin_stats(db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin)):
    total_players = (await db.execute(select(func.count(Player.id)))).scalar() or 0
    total_matches = (await db.execute(select(func.count(Match.id)))).scalar() or 0
    total_ratings = (await db.execute(select(func.count(Rating.id)))).scalar() or 0

    avg_elo = (await db.execute(select(func.avg(Rating.elo)))).scalar() or 0
    highest_elo = (await db.execute(select(func.max(Rating.elo)))).scalar() or 0

    seven_days_ago = datetime.now(timezone.utc) - timedelta(days=7)
    active_rows = await db.execute(
        select(Player.id)
        .join(TeamMember, TeamMember.player_id == Player.id)
        .join(
            Match,
            or_(Match.team_a_id == TeamMember.team_id, Match.team_b_id == TeamMember.team_id),
        )
        .where(
            Match.played_at >= seven_days_ago,
            Match.status == "confirmed",
        )
        .distinct()
    )
    active_player_ids = {str(pid) for pid in active_rows.scalars().all()}

    distribution = {name: 0 for name, _, _ in RANKS}
    all_ratings = (await db.execute(select(Rating.elo))).scalars().all()
    for elo in all_ratings:
        for name, threshold, _ in reversed(RANKS):
            if elo >= threshold:
                distribution[name] += 1
                break
        else:
            distribution["Unranked"] = distribution.get("Unranked", 0) + 1

    rank_color_map = {name: color for name, _, color in RANKS}
    return {
        "total_players": total_players,
        "total_matches": total_matches,
        "total_ratings": total_ratings,
        "active_players": len(active_player_ids),
        "avg_elo": round(avg_elo),
        "highest_elo": highest_elo,
        "owner_ids": settings.admin_discord_ids,
        "is_owner": admin_user["id"] in settings.admin_discord_ids,
        "distribution": [{"rank": k, "count": v, "color": rank_color_map.get(k, "#666666")} for k, v in distribution.items() if v > 0],
    }




@router.get("/integrity")
async def integrity_report(db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin)):
    now = datetime.now(timezone.utc)
    week = now - timedelta(days=7)
    matches = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .where(Match.status == "confirmed", Match.played_at >= week)
        .order_by(Match.played_at.desc())
    )).scalars().all()

    def label(team):
        if team.name and team.name.upper() != "TBD":
            return team.name
        names = [m.player.username for m in team.members if m.player]
        return " + ".join(names) if names else "Unknown"

    pairs = {}
    reporters = {}
    for m in matches:
        a_name = label(m.team_a)
        b_name = label(m.team_b)
        pair = " vs ".join(sorted([a_name, b_name]))
        winner = a_name if m.winner_team_id == m.team_a_id else b_name
        rec = pairs.setdefault(pair, {"pair": pair, "count": 0, "recent": 0, "winners": set(), "last": m.played_at})
        rec["count"] += 1
        rec["winners"].add(winner)
        if m.played_at >= now - timedelta(hours=24):
            rec["recent"] += 1
        if m.played_at >= rec["last"]:
            rec["last"] = m.played_at
        if m.reported_by_name and m.played_at >= now - timedelta(hours=1):
            reporters[m.reported_by_name] = reporters.get(m.reported_by_name, 0) + 1

    repeats = [
        {"pair": r["pair"], "count": r["recent"], "last_played": r["last"].isoformat()}
        for r in pairs.values() if r["recent"] > 3
    ]
    lopsided = [
        {"pair": r["pair"], "matches": r["count"], "winner": next(iter(r["winners"]))}
        for r in pairs.values() if r["count"] >= 5 and len(r["winners"]) == 1
    ]
    volume = [
        {"reporter": name, "count": count}
        for name, count in reporters.items() if count > 5
    ]
    repeats.sort(key=lambda r: -r["count"])
    lopsided.sort(key=lambda r: -r["matches"])
    volume.sort(key=lambda r: -r["count"])
    return {"repeat_pairings": repeats, "lopsided": lopsided, "reporter_volume": volume, "window_days": 7}

@router.get("/matches")
async def get_recent_matches(
    limit: int = Query(50, ge=1, le=200),
    status: str | None = Query(None, description="confirmed, pending, disputed, scheduled, or 'open'"),
    player_id: uuid.UUID | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    q = (
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .order_by(Match.played_at.desc())
        .limit(limit)
    )
    if status:
        if status == "open":
            q = q.where(Match.status.in_(("pending", "disputed")))
        elif status in ("confirmed", "pending", "disputed", "scheduled"):
            q = q.where(Match.status == status)
        else:
            raise HTTPException(status_code=400, detail="Unknown status filter")
    else:
        q = q.where(Match.status != "scheduled")
    if player_id:
        team_ids = select(TeamMember.team_id).where(TeamMember.player_id == player_id)
        q = q.where(or_(Match.team_a_id.in_(team_ids), Match.team_b_id.in_(team_ids)))
    if date_from:
        q = q.where(Match.played_at >= _day_start(date_from))
    if date_to:
        q = q.where(Match.played_at <= _day_end(date_to))

    matches = (await db.execute(q)).scalars().all()
    out = []
    for m in matches:
        def team_name(team):
            if team.name and team.name.upper() != "TBD":
                return team.name
            return " + ".join(mem.player.username for mem in team.members if mem.player) or "TBD"
        a_name = team_name(m.team_a)
        b_name = team_name(m.team_b)
        w_name = a_name if m.winner_team_id == m.team_a_id else b_name if m.winner_team_id else None
        out.append({
            "id": str(m.id),
            "format": m.format,
            "score_a": m.score_a,
            "score_b": m.score_b,
            "team_a_name": a_name,
            "team_b_name": b_name,
            "winner_name": w_name,
            "status": m.status,
            "reported_by_name": m.reported_by_name,
            "confirmed_by": m.confirmed_by,
            "dispute_reason": m.dispute_reason,
            "tournament_id": str(m.tournament_id) if m.tournament_id else None,
            "played_at": m.played_at.isoformat(),
        })
    return out


@router.post("/players/{player_id}/merge")
async def admin_merge_players(player_id: uuid.UUID, body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    target = await db.get(Player, player_id)
    if not target:
        raise HTTPException(status_code=404, detail="Player not found")
    try:
        source_id = uuid.UUID(str(body.get("source_id")))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="source_id is required") from None
    if source_id == player_id:
        raise HTTPException(status_code=400, detail="Cannot merge a player into themselves")
    source = await db.get(Player, source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Source player not found")

    source_name = source.username
    await merge_players(db, target, source)
    await _log_audit(
        db, admin_user, "merge_players", target_id=player_id, target_name=target.username,
        details=f"absorbed {source_name} ({source_id})",
    )
    await db.commit()
    await recalculate_top_positions(db)
    await db.commit()
    return {"status": "ok", "id": str(target.id), "username": target.username}


@router.get("/claim-requests")
async def list_claim_requests(db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin)):
    rows = (await db.execute(
        select(ClaimRequest, Player)
        .join(Player, Player.id == ClaimRequest.player_id)
        .where(ClaimRequest.status == "pending")
        .order_by(ClaimRequest.created_at.asc())
    )).all()
    return [{
        "id": str(req.id),
        "player_id": str(req.player_id),
        "player_name": player.username,
        "discord_id": req.discord_id,
        "discord_name": req.discord_name,
        "created_at": req.created_at.isoformat() if req.created_at else None,
    } for req, player in rows]


@router.post("/claim-requests/{request_id}/approve")
async def approve_claim_request(request_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(60, 60))):
    claim = (await db.execute(
        select(ClaimRequest).where(ClaimRequest.id == request_id).with_for_update()
    )).scalar_one_or_none()
    if not claim:
        raise HTTPException(status_code=404, detail="Claim request not found")
    if claim.status != "pending":
        raise HTTPException(status_code=409, detail="This claim request is no longer pending")
    target = await db.get(Player, claim.player_id)
    if not target:
        raise HTTPException(status_code=404, detail="Player not found")
    if target.discord_id:
        claim.status = "rejected"
        claim.resolved_at = datetime.now(timezone.utc)
        claim.resolved_by = admin_user["username"]
        await db.commit()
        raise HTTPException(status_code=409, detail="This player is already linked to a Discord account")
    current = await player_for_discord_id(db, claim.discord_id)
    if current and current.is_banned:
        raise HTTPException(status_code=400, detail="The requesting account is banned")
    if current and current.id != target.id:
        await merge_players(db, target, current)
    if not target.discord_id:
        target.discord_id = claim.discord_id
    claim.status = "approved"
    claim.resolved_at = datetime.now(timezone.utc)
    claim.resolved_by = admin_user["username"]
    await _log_audit(
        db, admin_user, "approve_claim", target_id=target.id, target_name=target.username,
        details=f"linked Discord id {claim.discord_id}",
    )
    await db.commit()
    await recalculate_top_positions(db)
    await db.commit()
    return {"status": "approved", "player_id": str(target.id), "username": target.username}


@router.post("/claim-requests/{request_id}/reject")
async def reject_claim_request(request_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(60, 60))):
    claim = (await db.execute(
        select(ClaimRequest).where(ClaimRequest.id == request_id).with_for_update()
    )).scalar_one_or_none()
    if not claim:
        raise HTTPException(status_code=404, detail="Claim request not found")
    if claim.status != "pending":
        raise HTTPException(status_code=409, detail="This claim request is no longer pending")
    target = await db.get(Player, claim.player_id)
    claim.status = "rejected"
    claim.resolved_at = datetime.now(timezone.utc)
    claim.resolved_by = admin_user["username"]
    await _log_audit(
        db, admin_user, "reject_claim", target_id=claim.player_id,
        target_name=target.username if target else None,
        details=f"Discord id {claim.discord_id}",
    )
    await db.commit()
    return {"status": "rejected"}


@router.delete("/matches/{match_id}")
async def delete_match(match_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), __: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    match = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members),
            selectinload(Match.team_b).selectinload(Team.members),
        )
        .where(Match.id == match_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    was_confirmed = match.status == "confirmed"
    details = f"{match.format} {match.score_a}-{match.score_b} removed"
    if was_confirmed:
        # Deleting the record must also withdraw the points it awarded.
        await reverse_match_result(db, match)
    await db.execute(sa_delete(RatingHistory).where(RatingHistory.match_id == match_id))
    await _log_audit(db, admin_user, "delete_match", target_id=match_id, details=details)
    await db.delete(match)
    await db.commit()

    if was_confirmed and match.format == "1v1":
        await recalculate_top_positions(db)
        await db.commit()
    return {"status": "deleted"}


@router.post("/bulk/reset-stats")
async def bulk_reset_stats(body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    player_ids = _uuid_list(body.get("player_ids", []))
    for pid in player_ids:
        team_ids = select(TeamMember.team_id).where(TeamMember.player_id == pid)
        matches = (await db.execute(
            select(Match)
            .options(selectinload(Match.team_a), selectinload(Match.team_b))
            .where(or_(Match.team_a_id.in_(team_ids), Match.team_b_id.in_(team_ids)))
        )).scalars().all()
        await _discard_matches(db, matches)
        ratings = await db.execute(select(Rating).where(Rating.player_id == pid))
        for r in ratings.scalars().all():
            _reset_rating(r)
    await db.commit()
    await recalculate_top_positions(db)
    await db.commit()
    return {"status": "ok", "reset_count": len(player_ids)}


@router.post("/bulk/delete")
async def bulk_delete_players(body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    player_ids = _uuid_list(body.get("player_ids", []))
    for pid in player_ids:
        player = await db.get(Player, pid)
        if player:
            delete_avatar_file(player.avatar_url)
            await _log_audit(db, admin_user, "bulk_delete_player", target_id=pid, target_name=player.username)
            await db.delete(player)
    await db.commit()
    await recalculate_top_positions(db)
    await db.commit()
    return {"status": "ok", "deleted_count": len(player_ids)}


@router.post("/bulk/clear-avatar")
async def bulk_clear_avatar(body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    player_ids = _uuid_list(body.get("player_ids", []))
    for pid in player_ids:
        player = await db.get(Player, pid)
        if player:
            delete_avatar_file(player.avatar_url)
            player.avatar_url = None
            await _log_audit(db, admin_user, "clear_avatar", target_id=pid, target_name=player.username)
    await db.commit()
    return {"status": "ok", "cleared_count": len(player_ids)}


@router.post("/clear-leaderboard")
async def clear_leaderboard(db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    await db.execute(sa_delete(RatingHistory))
    await db.execute(sa_delete(Match))
    await db.execute(sa_delete(Rating))
    await _log_audit(db, admin_user, "clear_leaderboard")
    await db.commit()
    return {"status": "cleared"}


@router.post("/reset-leaderboard")
async def reset_leaderboard(db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    await db.execute(sa_delete(RatingHistory))
    await db.execute(sa_delete(Match))
    await db.execute(sa_update(Rating).values(
        elo=settings.starting_elo,
        wins=0,
        losses=0,
        matches_played=0,
        streak=0,
        top_position=None,
        rd=settings.starting_rd,
        volatility=settings.starting_volatility,
        rd_updated_at=datetime.now(timezone.utc),
    ))
    await _log_audit(db, admin_user, "reset_leaderboard")
    await db.commit()
    return {"status": "reset"}


@router.post("/players/{player_id}/reset-stats")
async def reset_player_stats(player_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    """Reset a player by deleting every match they played.

    This intentionally also removes those matches from their opponents' records
    and reverses the ratings each opponent earned or lost in them.
    """
    result = await db.execute(select(Rating).where(Rating.player_id == player_id))
    ratings = result.scalars().all()
    if not ratings:
        raise HTTPException(status_code=404, detail="No ratings found for this player")

    team_ids = select(TeamMember.team_id).where(TeamMember.player_id == player_id)
    matches = (await db.execute(
        select(Match)
        .options(selectinload(Match.team_a), selectinload(Match.team_b))
        .where(or_(Match.team_a_id.in_(team_ids), Match.team_b_id.in_(team_ids)))
    )).scalars().all()
    await _discard_matches(db, matches)

    for r in ratings:
        _reset_rating(r)
    await _log_audit(db, admin_user, "reset_player_stats", target_id=player_id)
    await db.commit()
    await recalculate_top_positions(db)
    await db.commit()
    return {"status": "reset"}


@router.post("/clear-all-player-stats")
async def clear_all_player_stats(db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    await db.execute(sa_delete(RatingHistory))
    await db.execute(sa_delete(Match))
    await db.execute(sa_update(Rating).values(
        elo=settings.starting_elo,
        wins=0,
        losses=0,
        matches_played=0,
        streak=0,
        top_position=None,
        rd=settings.starting_rd,
        volatility=settings.starting_volatility,
        rd_updated_at=datetime.now(timezone.utc),
    ))
    await _log_audit(db, admin_user, "clear_all_player_stats")
    await db.commit()
    return {"status": "cleared"}


@router.post("/players/{player_id}/toggle-admin")
async def toggle_admin(player_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    pid = player_id
    player = await db.get(Player, pid)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")
    if player.discord_id in settings.admin_discord_ids:
        raise HTTPException(status_code=403, detail="Cannot change owner's admin status")
    player.is_admin = not player.is_admin
    status = "granted" if player.is_admin else "revoked"
    await _log_audit(db, admin_user, f"admin_{status}", target_id=player_id, target_name=player.username)
    await db.commit()
    return {"status": "ok", "is_admin": player.is_admin, "player_id": player_id, "username": player.username}


@router.get("/audit-log")
async def get_audit_log(limit: int = Query(100, ge=1, le=500), db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin)):
    result = await db.execute(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
    )
    entries = result.scalars().all()
    return [{
        "id": str(e.id),
        "admin_name": e.admin_name,
        "action": e.action,
        "target_id": e.target_id,
        "target_name": e.target_name,
        "details": e.details,
        "created_at": e.created_at.isoformat(),
    } for e in entries]


@router.post("/clear-audit-log")
async def clear_audit_log(db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    if admin_user["id"] not in settings.admin_discord_ids:
        raise HTTPException(status_code=403, detail="Only the owner can clear the audit log")
    await db.execute(sa_delete(AuditLog))
    await _log_audit(db, admin_user, "clear_audit_log")
    await db.commit()
    return {"status": "cleared"}


@router.post("/players/{player_id}/adjust-elo")
async def adjust_elo(player_id: uuid.UUID, body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    pid = player_id
    player = await db.get(Player, pid)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")

    amount = body.get("amount")
    raw_reason = body.get("reason", "")
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
    if amount is None or isinstance(amount, bool) or not isinstance(amount, int):
        raise HTTPException(status_code=400, detail="Invalid amount")
    if abs(amount) > 100000:
        raise HTTPException(status_code=400, detail="Amount is too large")
    if not reason:
        raise HTTPException(status_code=400, detail="Reason is required")
    if len(reason) > 500:
        raise HTTPException(status_code=400, detail="Reason is too long")

    rating = (await db.execute(
        select(Rating).where(Rating.player_id == player_id, Rating.format == "1v1")
    )).scalar_one_or_none()
    if not rating:
        raise HTTPException(status_code=404, detail="No 1v1 rating found for this player")

    now = datetime.now(timezone.utc)
    old_elo = rating.elo
    rating.elo = max(rating.elo + amount, settings.rating_floor)
    rating.rd_updated_at = now
    rating.last_active = now
    rating.last_updated = now
    db.add(RatingHistory(
        rating_id=rating.id,
        player_id=player_id,
        elo_before=old_elo,
        elo_after=rating.elo,
        match_id=None,
    ))
    await _log_audit(db, admin_user, "elo_adjustment",
                     target_id=player_id, target_name=player.username,
                     details=f"{old_elo} -> {rating.elo} ({amount:+d}) - {reason}")
    await db.commit()
    await recalculate_top_positions(db)
    await db.commit()
    return {"status": "ok", "old_elo": old_elo, "new_elo": rating.elo, "amount": amount}


@router.post("/players/{player_id}/toggle-ban")
async def toggle_ban(player_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    pid = player_id
    player = await db.get(Player, pid)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")
    if player.discord_id in settings.admin_discord_ids:
        raise HTTPException(status_code=403, detail="Cannot ban the owner")
    player.is_banned = not player.is_banned
    status = "banned" if player.is_banned else "unbanned"
    await _log_audit(db, admin_user, f"player_{status}", target_id=player_id, target_name=player.username)
    await db.commit()
    return {"status": "ok", "is_banned": player.is_banned, "player_id": player_id, "username": player.username}


@router.post("/players/{player_id}/avatar")
async def admin_set_avatar(player_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    pid = player_id
    player = await db.get(Player, pid)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")

    form = await request.form()
    file = form.get("file")
    if not file or not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    ext = Path(file.filename).suffix.lower() if file.filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {ext}")

    contents = await file.read(MAX_FILE_SIZE + 1)
    if len(contents) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="File too large (max 2MB)")
    validate_avatar_image(contents, ext)
    old_url = player.avatar_url
    avatar_url = save_avatar_file(player_id, contents, ext)
    delete_avatar_file(old_url)
    player.avatar_url = avatar_url
    await _log_audit(db, admin_user, "set_avatar", target_id=player_id, target_name=player.username)
    await db.commit()
    return {"status": "ok", "avatar_url": avatar_url}


@router.get("/seasons")
async def list_seasons(db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin)):
    result = await db.execute(
        select(Season).order_by(Season.start_date.desc())
    )
    seasons = result.scalars().all()
    out = []
    for s in seasons:
        snapshot_count = (await db.execute(
            select(func.count(SeasonSnapshot.id)).where(SeasonSnapshot.season_id == s.id)
        )).scalar() or 0
        out.append({
            "id": str(s.id),
            "name": s.name,
            "status": s.status,
            "start_date": s.start_date.isoformat(),
            "end_date": s.end_date.isoformat() if s.end_date else None,
            "player_count": snapshot_count,
        })
    return out


@router.get("/seasons/{season_id}")
async def get_season(season_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin)):
    season = await db.get(Season, season_id)
    if not season:
        raise HTTPException(status_code=404, detail="Season not found")

    snapshots = (await db.execute(
        select(SeasonSnapshot)
        .where(SeasonSnapshot.season_id == season.id)
        .order_by(SeasonSnapshot.position)
    )).scalars().all()

    return {
        "id": str(season.id),
        "name": season.name,
        "status": season.status,
        "start_date": season.start_date.isoformat(),
        "end_date": season.end_date.isoformat() if season.end_date else None,
        "standings": [{
            "player_id": str(s.player_id),
            "player_name": s.player_name,
            "elo": s.elo,
            "rank_title": s.rank_title,
            "rank_color": s.rank_color,
            "wins": s.wins,
            "losses": s.losses,
            "position": s.position,
        } for s in snapshots],
    }


@router.post("/seasons")
async def create_season(body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    try:
        days = int(body.get("length_days", settings.season_length_days))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="length_days must be a number") from None
    if not 1 <= days <= 3650:
        raise HTTPException(status_code=400, detail="length_days must be between 1 and 3650")

    active = (await db.execute(
        select(Season).where(Season.status == "active").limit(1)
    )).scalar_one_or_none()
    if active:
        raise HTTPException(status_code=409, detail=f"{active.name} is still active; close it first")

    season = Season(
        name=name[:128],
        status="active",
        end_date=datetime.now(timezone.utc) + timedelta(days=days),
    )
    db.add(season)
    await _log_audit(db, admin_user, "start_season", target_name=season.name, details=f"{days} days")
    await db.commit()
    return {
        "status": "active",
        "id": str(season.id),
        "name": season.name,
        "end_date": season.end_date.isoformat(),
    }


@router.post("/close-season")
async def close_season_endpoint(body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    from app.season_service import close_season

    name = body.get("name", "Season")
    return await close_season(db, name, admin_user["username"], admin_user["id"])


@router.delete("/players/{player_id}/avatar")
async def admin_remove_avatar(player_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    pid = player_id
    player = await db.get(Player, pid)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")
    delete_avatar_file(player.avatar_url)
    player.avatar_url = None
    await _log_audit(db, admin_user, "remove_avatar", target_id=player_id, target_name=player.username)
    await db.commit()
    return {"status": "ok"}


@router.get("/players/{player_id}")
async def admin_get_player(player_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin)):
    pid = player_id
    player = await db.get(Player, pid)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")
    return {
        "id": str(player.id),
        "username": player.username,
        "discord_id": player.discord_id,
        "avatar_url": player.avatar_url,
        "is_admin": player.is_admin,
        "is_banned": player.is_banned,
        "notes": player.notes,
        "created_at": player.created_at.isoformat(),
    }


@router.put("/players/{player_id}/notes")
async def admin_set_notes(player_id: uuid.UUID, body: NotesUpdate, db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin), __: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    pid = player_id
    player = await db.get(Player, pid)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")
    player.notes = body.notes
    await db.commit()
    return {"status": "ok", "notes": player.notes}


@router.post("/players/import")
async def admin_import_players(file: UploadFile = File(...), db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), __: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    if not file.filename or not file.filename.endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only .csv files accepted")
    contents = await file.read()
    text = contents.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))

    # Header (optional): username/name/player, elo/rating, discord_id/discord.
    # Without a header the columns are positional: username[, elo[, discord_id]].
    username_col, elo_col, discord_col = 0, None, None
    header = [c.strip().lower() for c in rows[0]] if rows else []
    aliases = {
        "username": "username", "name": "username", "player": "username",
        "elo": "elo", "rating": "elo",
        "discord_id": "discord", "discord": "discord", "discord id": "discord",
    }
    mapped = {aliases[h]: i for i, h in enumerate(header) if h in aliases}
    if "username" in mapped:
        username_col = mapped["username"]
        elo_col = mapped.get("elo")
        discord_col = mapped.get("discord")
        rows = rows[1:]
    elif rows and len(rows[0]) > 1:
        elo_col = 1
        if len(rows[0]) > 2:
            discord_col = 2

    created = 0
    skipped = 0
    errors = []
    seen = set()
    seen_discord = set()
    for row in rows:
        if not row or len(row) <= username_col:
            continue
        username = row[username_col].strip()
        if not username:
            continue
        if len(username) > 64:
            errors.append(f"{username[:40]}…: longer than 64 characters")
            continue
        if not is_valid_username(username):
            errors.append(f"{username}: invalid username (2-64 letters, digits, _ . - and spaces)")
            continue
        if username.lower() in seen:
            skipped += 1
            continue
        seen.add(username.lower())

        elo = settings.starting_elo
        if elo_col is not None and len(row) > elo_col and row[elo_col].strip():
            try:
                elo = int(float(row[elo_col].strip()))
            except ValueError:
                errors.append(f"{username}: ELO '{row[elo_col].strip()}' is not a number")
                continue
            if not 0 <= elo <= 100000:
                errors.append(f"{username}: ELO {elo} out of range")
                continue

        discord_id = None
        if discord_col is not None and len(row) > discord_col and row[discord_col].strip():
            discord_id = row[discord_col].strip()
            if len(discord_id) > 32:
                errors.append(f"{username}: Discord id is too long")
                continue
            if discord_id.lower() in seen_discord:
                skipped += 1
                continue
            clash = (await db.execute(
                select(Player.id).where(Player.discord_id == discord_id).limit(1)
            )).scalars().first()
            if clash:
                errors.append(f"{username}: Discord id {discord_id} is already linked")
                continue
            seen_discord.add(discord_id.lower())

        existing = await db.execute(select(Player).where(Player.username == username))
        if existing.scalar_one_or_none():
            skipped += 1
            continue
        # A savepoint keeps one bad row from rolling back the whole file.
        try:
            async with db.begin_nested():
                player = Player(username=username, discord_id=discord_id)
                db.add(player)
                await db.flush()
                db.add(Rating(
                    player_id=player.id, format="1v1", elo=elo,
                    rd=settings.starting_rd, volatility=settings.starting_volatility,
                    wins=0, losses=0, matches_played=0,
                ))
                await db.flush()
            created += 1
        except IntegrityError:
            errors.append(f"{username}: already exists")
    await _log_audit(db, admin_user, "import_players", details=f"{created} created, {skipped} skipped")
    await db.commit()
    return {"created": created, "skipped": skipped, "errors": errors}


@router.patch("/matches/{match_id}")
async def admin_update_match(match_id: uuid.UUID, body: MatchUpdate, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), __: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    match = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .where(Match.id == match_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    if body.score_a == body.score_b:
        raise HTTPException(status_code=400, detail="A match needs a winner")
    _validate_scores(body.score_a, body.score_b)
    implied_winner = "a" if body.score_a > body.score_b else "b"
    if body.winner != implied_winner:
        raise HTTPException(status_code=400, detail="Winner does not match the score")

    was_confirmed = match.status == "confirmed"
    if was_confirmed:
        # Withdraw the old result before scoring the corrected one, so the
        # ladder reflects the new score instead of accumulating both.
        await reverse_match_result(db, match)

    match.score_a = body.score_a
    match.score_b = body.score_b
    match.winner_team_id = match.team_a_id if body.winner == "a" else match.team_b_id

    if was_confirmed:
        team_a_players = [m.player for m in match.team_a.members if m.player]
        team_b_players = [m.player for m in match.team_b.members if m.player]
        if not team_a_players or not team_b_players:
            raise HTTPException(status_code=400, detail="This match has no recorded rosters")
        await _apply_result(db, match, team_a_players, team_b_players, body.winner)

    await _log_audit(
        db, admin_user, "edit_match", target_id=match_id,
        details=f"{match.format} corrected to {body.score_a}-{body.score_b}",
    )
    await db.commit()

    if was_confirmed and match.format == "1v1":
        await recalculate_top_positions(db)
        await db.commit()

    return {
        "status": "ok",
        "match_id": str(match.id),
        "elo_delta_a": match.elo_delta_a,
        "elo_delta_b": match.elo_delta_b,
    }
