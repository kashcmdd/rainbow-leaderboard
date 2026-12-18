import csv
import io
import json
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import get_db
from app.models import Player, Rating, RatingHistory, Season, SeasonSnapshot, Team, TeamMember
from app.ranks import RANKS, TOP_RANK_MIN_ELO, get_rank
from app.schemas import LeaderboardEntry, is_valid_format

router = APIRouter(prefix="/api/leaderboard", tags=["leaderboard"])

async def _recent_signals(db: AsyncSession, rating_ids: list) -> dict:
    """Form (last five) and 7-day movement for a set of rating ids."""
    history_map = {}
    if not rating_ids:
        return history_map
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    rows = (await db.execute(
        select(RatingHistory.rating_id, RatingHistory.elo_before,
               RatingHistory.elo_after, RatingHistory.match_id)
        .where(
            RatingHistory.rating_id.in_(rating_ids),
            RatingHistory.changed_at >= cutoff,
        )
        .order_by(desc(RatingHistory.changed_at))
    )).all()
    for rating_id, before, after, match_id in rows:
        delta = after - before
        bucket = history_map.setdefault(rating_id, {"form": [], "movement": 0})
        if match_id is not None and delta != 0 and len(bucket["form"]) < 5:
            bucket["form"].append("W" if delta > 0 else "L")
        bucket["movement"] += delta
    return history_map



@router.get("/{format}", response_model=list[LeaderboardEntry])
async def get_leaderboard(
    format: str,
    limit: int = Query(50, ge=1, le=200),
    rank: str = Query(None, description="Filter by rank tier (Bronze, Silver, Gold, etc.)"),
    season: str = Query(None, description="Archived season id to read instead of live ratings"),
    db: AsyncSession = Depends(get_db),
):
    if not is_valid_format(format):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")

    # Historical ladder for an archived season (1v1 snapshots).
    if season:
        import uuid as _uuid
        try:
            sid = _uuid.UUID(season)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid season id") from None
        season_obj = await db.get(Season, sid)
        if season_obj and season_obj.status == "archived":
            snapshot_rows = (await db.execute(
                select(SeasonSnapshot)
                .where(SeasonSnapshot.season_id == sid)
                .order_by(SeasonSnapshot.position)
            )).scalars().all()
            if rank:
                snapshot_rows = [
                    s for s in snapshot_rows
                    if s.rank_title.lower().startswith(rank.lower())
                ]
            avatar_map = {}
            player_ids = [s.player_id for s in snapshot_rows if s.player_id]
            if player_ids:
                rows = (await db.execute(
                    select(Player.id, Player.avatar_url).where(Player.id.in_(player_ids))
                )).all()
                avatar_map = {pid: url for pid, url in rows}
            entries = []
            for i, s in enumerate(snapshot_rows, 1):
                total = (s.wins or 0) + (s.losses or 0)
                entries.append(LeaderboardEntry(
                    rank=s.position or i,
                    player_id=s.player_id,
                    name=s.player_name,
                    elo=s.elo,
                    rank_title=s.rank_title,
                    rank_color=s.rank_color,
                    matches_played=total,
                    wins=s.wins or 0,
                    losses=s.losses or 0,
                    win_rate=round((s.wins or 0) / total, 3) if total > 0 else 0.0,
                    streak=0,
                    avatar_url=avatar_map.get(s.player_id),
                    form=[],
                    movement_7d=0,
                    rd=0.0,
                    provisional=False,
                ))
            return entries

    q = select(Rating).options(selectinload(Rating.player)).where(
        Rating.format == format,
        Rating.player_id.isnot(None),
        Rating.matches_played > 0,
    )

    if rank:
        # Build tier ranges from rank thresholds. A tier ends where the next
        # tier starts: Bronze is 0-499, Silver 500-999, and so on, so the top
        # sub-rank of every tier (Bronze V at 400) is still inside its band.
        tiers = {}
        tier_order = []
        for name, threshold, _ in RANKS:
            tier = name.split()[0]
            if tier not in tiers:
                tiers[tier] = {"min": threshold, "max": None}
                tier_order.append(tier)
        for i, tier in enumerate(tier_order):
            next_min = tiers[tier_order[i + 1]]["min"] if i + 1 < len(tier_order) else None
            tiers[tier]["max"] = next_min - 1 if next_min is not None else None
        wanted = next((t for t in tier_order if t.lower() == rank.strip().lower()), None)
        if wanted:
            min_elo = tiers[wanted]["min"]
            max_elo = tiers[wanted]["max"]
            q = q.where(Rating.elo >= min_elo)
            if max_elo is not None:
                q = q.where(Rating.elo <= max_elo)

    q = q.order_by(desc(Rating.elo)).limit(limit)
    result = await db.execute(q)
    ratings = result.scalars().all()

    history_map = await _recent_signals(db, [r.id for r in ratings])

    entries = []
    for i, r in enumerate(ratings, 1):
        total = r.wins + r.losses
        win_rate = round(r.wins / total, 3) if total > 0 else 0.0
        top_pos = r.top_position if r.top_position is not None else (i if i <= 10 and r.elo >= TOP_RANK_MIN_ELO else None)
        rank_title, rank_color = get_rank(r.elo, top_pos)
        entries.append(LeaderboardEntry(
            rank=i,
            player_id=r.player_id,
            name=r.player.username if r.player else "Unknown",
            elo=r.elo,
            rank_title=rank_title,
            rank_color=rank_color,
            matches_played=r.matches_played,
            wins=r.wins,
            losses=r.losses,
            win_rate=win_rate,
            streak=r.streak or 0,
            avatar_url=r.player.avatar_url if r.player else None,
            form=history_map.get(r.id, {}).get("form", []),
            movement_7d=history_map.get(r.id, {}).get("movement", 0),
            rd=round(r.rd or 0, 1),
            provisional=(r.rd or 0) > settings.provisional_rd,
        ))
    return entries


@router.get("/seasons/list")
async def list_seasons_public(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Season).order_by(Season.start_date.desc())
    )
    seasons = result.scalars().all()
    out = []
    for s in seasons:
        champion = (await db.execute(
            select(SeasonSnapshot)
            .where(SeasonSnapshot.season_id == s.id)
            .order_by(SeasonSnapshot.position)
            .limit(1)
        )).scalars().first()
        out.append({
            "id": str(s.id),
            "name": s.name,
            "status": s.status,
            "start_date": s.start_date.isoformat(),
            "end_date": s.end_date.isoformat() if s.end_date else None,
            "champion": champion.player_name if champion else None,
            "champion_id": str(champion.player_id) if champion else None,
            "champion_elo": champion.elo if champion else None,
        })
    return out


@router.get("/seasons/{season_id}")
async def get_season_public(season_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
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


@router.get("/{format}/team", response_model=list[LeaderboardEntry])
async def get_team_leaderboard(
    format: str,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    if not is_valid_format(format):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")
    rating_q = (
        select(Rating)
        .options(selectinload(Rating.team).selectinload(Team.members).selectinload(TeamMember.player))
        .where(
            Rating.format == format,
            Rating.team_id.isnot(None),
            Rating.matches_played > 0,
        )
        .order_by(desc(Rating.elo))
        .limit(limit)
    )
    result = await db.execute(rating_q)
    ratings = result.scalars().all()
    history_map = await _recent_signals(db, [r.id for r in ratings])

    entries = []
    for i, r in enumerate(ratings, 1):
        team = r.team
        if team and team.name and team.name.upper() != "TBD":
            name = team.name
        elif team:
            name = " + ".join(m.player.username for m in team.members) if team.members else "Unknown Team"
        else:
            name = "Unknown Team"

        total = r.wins + r.losses
        win_rate = round(r.wins / total, 3) if total > 0 else 0.0

        rank_title, rank_color = get_rank(r.elo)
        entries.append(LeaderboardEntry(
            rank=i,
            team_id=r.team_id,
            name=name,
            elo=r.elo,
            rank_title=rank_title,
            rank_color=rank_color,
            matches_played=r.matches_played,
            wins=r.wins,
            losses=r.losses,
            win_rate=win_rate,
            avatar_url=None,
            form=history_map.get(r.id, {}).get("form", []),
            movement_7d=history_map.get(r.id, {}).get("movement", 0),
            rd=round(r.rd or 0, 1),
            provisional=(r.rd or 0) > settings.provisional_rd,
        ))
    return entries


def _csv_safe(value):
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@router.get("/{format}/export")
async def export_leaderboard(
    format: str,
    type: str = Query("csv"),
    db: AsyncSession = Depends(get_db),
):
    if not is_valid_format(format):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")
    export_type = (type or "").strip().lower()
    if export_type not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="type must be csv or json")
    q = select(Rating).options(selectinload(Rating.player)).where(
        Rating.format == format,
        Rating.player_id.isnot(None),
        Rating.matches_played > 0,
    ).order_by(desc(Rating.elo))

    result = await db.execute(q)
    ratings = result.scalars().all()

    export_data = []
    for i, r in enumerate(ratings, 1):
        total = r.wins + r.losses
        win_rate = round(r.wins / total, 3) if total > 0 else 0.0
        top_pos = r.top_position if r.top_position is not None else (i if i <= 10 and r.elo >= TOP_RANK_MIN_ELO else None)
        rank_title, _ = get_rank(r.elo, top_pos)
        export_data.append({
            "rank": i,
            "name": r.player.username if r.player else "Unknown",
            "elo": r.elo,
            "rank_title": rank_title,
            "wins": r.wins,
            "losses": r.losses,
            "win_rate": win_rate,
            "streak": r.streak or 0,
        })

    if export_type == "json":
        return Response(
            content=json.dumps(export_data),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="leaderboard_{format}.json"'},
        )

    fieldnames = ["rank", "name", "elo", "rank_title", "wins", "losses", "win_rate", "streak"]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(fieldnames)
    for row in export_data:
        writer.writerow([_csv_safe(row[k]) for k in fieldnames])

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="leaderboard_{format}.csv"'},
    )
