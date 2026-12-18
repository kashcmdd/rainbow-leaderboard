"""Read-only JSON endpoints for OBS/browser overlays."""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models import Match, Rating, Season, SeasonSnapshot, Team, TeamMember, Tournament
from app.overlays import require_overlay_access
from app.ranks import TOP_RANK_MIN_ELO, get_rank
from app.ratelimit import rate_limit
from app.schemas import is_valid_format

router = APIRouter(tags=["overlay"])

_OVERLAY_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}
_OVERLAY_RL = rate_limit(120, 60)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _json(payload: dict) -> JSONResponse:
    return JSONResponse(content=payload, headers=_OVERLAY_HEADERS)


def _season_dict(season: Season | None) -> dict | None:
    if season is None:
        return None
    return {
        "id": str(season.id),
        "name": season.name,
        "status": season.status,
        "start_date": _iso(season.start_date),
        "end_date": _iso(season.end_date),
    }


def _team_name(team: Team | None) -> str:
    if team is None:
        return "TBD"
    if team.name and team.name.upper() != "TBD":
        return team.name
    members = getattr(team, "members", None) or []
    names = [m.player.username for m in members if getattr(m, "player", None)]
    return " + ".join(names) if names else "TBD"


def _match_summary(match: Match) -> dict:
    a_name = _team_name(match.team_a)
    b_name = _team_name(match.team_b)
    winner_name = None
    if match.winner_team_id:
        winner_name = a_name if match.winner_team_id == match.team_a_id else b_name
    return {
        "id": str(match.id),
        "format": match.format,
        "score_a": match.score_a,
        "score_b": match.score_b,
        "team_a_name": a_name,
        "team_b_name": b_name,
        "winner_name": winner_name,
        "elo_delta_a": match.elo_delta_a,
        "elo_delta_b": match.elo_delta_b,
        "played_at": _iso(match.played_at),
    }


def _round_label(round_no: int | None, total_rounds: int) -> str:
    if round_no is None:
        return "Match"
    remaining = total_rounds - round_no
    if remaining == 0:
        return "Final"
    if remaining == 1:
        return "Semifinal"
    if remaining == 2:
        return "Quarterfinal"
    return f"Round {round_no}"


async def _leaderboard_entries(db: AsyncSession, format: str, limit: int) -> list[dict]:
    rows = (await db.execute(
        select(Rating)
        .options(selectinload(Rating.player))
        .where(
            Rating.format == format,
            Rating.player_id.isnot(None),
            Rating.matches_played > 0,
        )
        .order_by(desc(Rating.elo))
        .limit(limit)
    )).scalars().all()
    entries = []
    for i, r in enumerate(rows, 1):
        wins = r.wins or 0
        losses = r.losses or 0
        total = wins + losses
        top_pos = r.top_position if r.top_position is not None else (i if i <= 10 and r.elo >= TOP_RANK_MIN_ELO else None)
        rank_title, rank_color = get_rank(r.elo, top_pos)
        entries.append({
            "rank": i,
            "player_id": str(r.player_id),
            "name": r.player.username if r.player else "Unknown",
            "elo": r.elo,
            "rank_title": rank_title,
            "rank_color": rank_color,
            "matches_played": r.matches_played,
            "wins": wins,
            "losses": losses,
            "win_rate": round(wins / total, 3) if total > 0 else 0.0,
            "streak": r.streak or 0,
        })
    return entries


async def _current_season(db: AsyncSession) -> Season | None:
    return (await db.execute(
        select(Season).where(Season.status == "active").order_by(desc(Season.start_date)).limit(1)
    )).scalars().first()


@router.get("/api/overlay/leaderboard", summary="Compact top-N standings for browser overlays")
async def overlay_leaderboard(
    format: str = Query("1v1"),
    limit: int = Query(10, ge=1, le=25),
    db: AsyncSession = Depends(get_db),
    _auth: None = Depends(require_overlay_access),
    _rl: None = Depends(_OVERLAY_RL),
):
    if not is_valid_format(format):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")
    entries = await _leaderboard_entries(db, format, limit)
    return _json({
        "format": format,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "entries": entries,
    })


@router.get("/api/overlay/live", summary="Latest result, upcoming tournament queue and pending count")
async def overlay_live(
    format: str = Query("1v1"),
    limit: int = Query(5, ge=1, le=10),
    db: AsyncSession = Depends(get_db),
    _auth: None = Depends(require_overlay_access),
    _rl: None = Depends(_OVERLAY_RL),
):
    if not is_valid_format(format):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")

    recent_rows = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .where(Match.status == "confirmed", Match.format == format)
        .order_by(desc(Match.played_at))
        .limit(limit)
    )).scalars().all()
    recent = [_match_summary(m) for m in recent_rows]

    active_tournaments = (await db.execute(
        select(Tournament).where(Tournament.status == "active").order_by(desc(Tournament.created_at))
    )).scalars().all()
    queue = []
    for tournament in active_tournaments:
        if len(queue) >= limit:
            break
        rows = (await db.execute(
            select(Match)
            .options(
                selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
                selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
            )
            .where(
                Match.tournament_id == tournament.id,
                Match.format == format,
                Match.status == "scheduled",
                Match.bracket_round.isnot(None),
            )
            .order_by(Match.bracket_round.asc(), Match.bracket_position.asc())
        )).scalars().all()
        total_rounds = max((m.bracket_round or 0 for m in rows), default=0)
        for m in rows:
            a_name = _team_name(m.team_a)
            b_name = _team_name(m.team_b)
            if a_name == "TBD" or b_name == "TBD":
                continue
            queue.append({
                "id": str(m.id),
                "tournament_id": str(tournament.id),
                "tournament_name": tournament.name,
                "round": m.bracket_round,
                "round_label": _round_label(m.bracket_round, total_rounds),
                "position": m.bracket_position,
                "team_a_name": a_name,
                "team_b_name": b_name,
            })
            if len(queue) >= limit:
                break

    pending_count = (await db.execute(
        select(func.count(Match.id)).where(
            Match.status.in_(("pending", "disputed")),
            Match.format == format,
        )
    )).scalar() or 0

    return _json({
        "format": format,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "latest_match": recent[0] if recent else None,
        "recent": recent,
        "queue": queue,
        "pending_count": int(pending_count),
    })


@router.get("/api/overlay/season", summary="Active or archived season standings")
async def overlay_season(
    season_id: str | None = Query(None, description="Optional season id; defaults to the active season"),
    format: str = Query("1v1"),
    limit: int = Query(10, ge=1, le=25),
    db: AsyncSession = Depends(get_db),
    _auth: None = Depends(require_overlay_access),
    _rl: None = Depends(_OVERLAY_RL),
):
    if not is_valid_format(format):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")
    if format != "1v1":
        raise HTTPException(status_code=400, detail="Season standings are 1v1 only")

    season: Season | None = None
    if season_id:
        try:
            sid = uuid.UUID(season_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid season id") from None
        season = await db.get(Season, sid)
        if season is None:
            raise HTTPException(status_code=404, detail="Season not found")
    else:
        season = await _current_season(db)
        if season is None:
            season = (await db.execute(
                select(Season).where(Season.status == "archived").order_by(desc(Season.end_date)).limit(1)
            )).scalars().first()

    entries: list[dict] = []
    if season is not None:
        if season.status == "archived":
            rows = (await db.execute(
                select(SeasonSnapshot)
                .where(SeasonSnapshot.season_id == season.id)
                .order_by(SeasonSnapshot.position.asc(), SeasonSnapshot.elo.desc())
                .limit(limit)
            )).scalars().all()
            for i, snap in enumerate(rows, 1):
                wins = snap.wins or 0
                losses = snap.losses or 0
                total = wins + losses
                entries.append({
                    "rank": snap.position or i,
                    "player_id": str(snap.player_id),
                    "name": snap.player_name,
                    "elo": snap.elo,
                    "rank_title": snap.rank_title,
                    "rank_color": snap.rank_color,
                    "matches_played": total,
                    "wins": wins,
                    "losses": losses,
                    "win_rate": round(wins / total, 3) if total > 0 else 0.0,
                    "streak": 0,
                })
        else:
            entries = await _leaderboard_entries(db, "1v1", limit)

    return _json({
        "season": _season_dict(season),
        "format": "1v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "entries": entries,
    })
