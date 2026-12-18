import json
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import discord, glicko2
from app.config import settings
from app.csrf import csrf_protect
from app.database import get_db
from app.deps import player_for_discord_id, user_is_admin
from app.models import Match, Player, Rating, RatingHistory, Team, TeamMember
from app.ranks import get_rank, recalculate_top_positions
from app.ratelimit import rate_limit
from app.schemas import MatchDetail, MatchOut, MatchReport, is_valid_format, is_valid_username

router = APIRouter(prefix="/api/matches", tags=["matches"])
logger = logging.getLogger(__name__)


async def _resolve_players(db: AsyncSession, ids: list[str], names: list[str], create: bool = True) -> list[Player]:
    players = []
    for pid in ids:
        result = await db.execute(select(Player).where(Player.id == pid))
        p = result.scalar_one_or_none()
        if not p:
            raise HTTPException(status_code=404, detail=f"Player ID {pid} not found")
        players.append(p)
    for name in names:
        result = await db.execute(select(Player).where(Player.username == name))
        p = result.scalar_one_or_none()
        if not p:
            if not create:
                raise HTTPException(status_code=404, detail=f"Player '{name}' not found")
            if not is_valid_username(name):
                raise HTTPException(status_code=400, detail=f"Invalid username: {name!r}")
            # A name typed into the report form is just a roster entry. It must
            # not inherit the reporter's Discord id: several players would then
            # share one account and every discord_id lookup would be ambiguous.
            p = Player(username=name)
            db.add(p)
            await db.flush()
        players.append(p)
    return players


async def _get_or_create_team(db: AsyncSession, format: str, player_ids: list[str], player_names: list[str], name: Optional[str] = None) -> Team:
    players = await _resolve_players(db, player_ids, player_names)

    team = Team(format=format, name=name)
    db.add(team)
    await db.flush()

    for p in players:
        db.add(TeamMember(team_id=team.id, player_id=p.id))
    await db.flush()

    return team


async def _get_or_create_rating(db: AsyncSession, player_id: uuid.UUID, format: str) -> Rating:
    result = await db.execute(
        select(Rating).where(Rating.player_id == player_id, Rating.format == format)
    )
    rating = result.scalar_one_or_none()
    if not rating:
        rating = Rating(player_id=player_id, format=format, elo=settings.starting_elo,
                        rd=settings.starting_rd, volatility=settings.starting_volatility)
        db.add(rating)
        await db.flush()
    return rating


async def _rating_for(db: AsyncSession, player_id: str, format: str, create: bool) -> Rating:
    """Fetch a rating, optionally creating it; in preview mode return a transient 0."""
    if create:
        return await _get_or_create_rating(db, player_id, format)
    result = await db.execute(
        select(Rating).where(Rating.player_id == player_id, Rating.format == format)
    )
    rating = result.scalar_one_or_none()
    if rating is None:
        rating = Rating(player_id=player_id, format=format, elo=settings.starting_elo,
                    rd=settings.starting_rd, volatility=settings.starting_volatility,
                    wins=0, losses=0, matches_played=0)
    return rating


def _parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD") from None


def _day_start(value: str) -> datetime:
    return datetime.combine(_parse_day(value), time.min, tzinfo=timezone.utc)


def _day_end(value: str) -> datetime:
    return datetime.combine(_parse_day(value), time.max, tzinfo=timezone.utc)


def _validate_scores(score_a: int, score_b: int) -> None:
    limit = settings.max_score_per_side
    if score_a > limit or score_b > limit:
        raise HTTPException(
            status_code=400,
            detail=f"A score cannot exceed {limit}",
        )


def _validate_teams(format: str, team_a: list[Player], team_b: list[Player]) -> None:
    try:
        expected = int(format.split("v")[0])
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Invalid format") from None
    if len(team_a) != expected or len(team_b) != expected:
        raise HTTPException(
            status_code=400,
            detail=f"{format} requires exactly {expected} player(s) per team",
        )
    if {p.id for p in team_a} & {p.id for p in team_b}:
        raise HTTPException(status_code=400, detail="A player cannot be on both teams")


async def _compute_updates(
    db: AsyncSession,
    format: str,
    team_a_players: list[Player],
    team_b_players: list[Player],
    winner: str,
    create: bool = False,
) -> tuple[dict, dict, int, int]:
    """Return (a_updates, b_updates, avg_a_delta, avg_b_delta).

    Each player is updated against the opposing team's average rating and RD.
    """
    a_ratings = {str(p.id): await _rating_for(db, str(p.id), format, create) for p in team_a_players}
    b_ratings = {str(p.id): await _rating_for(db, str(p.id), format, create) for p in team_b_players}
    a_avg = sum(r.elo for r in a_ratings.values()) / len(a_ratings)
    b_avg = sum(r.elo for r in b_ratings.values()) / len(b_ratings)
    a_rd = sum((r.rd or glicko2.DEFAULT_RD) for r in a_ratings.values()) / len(a_ratings)
    b_rd = sum((r.rd or glicko2.DEFAULT_RD) for r in b_ratings.values()) / len(b_ratings)

    def updates_for(ratings: dict, opponent_avg: float, opponent_rd: float, won: bool):
        out = {}
        for pid, rating in ratings.items():
            new_rating, new_rd, new_vol = glicko2.update_rating(
                rating.elo,
                rating.rd or glicko2.DEFAULT_RD,
                rating.volatility or glicko2.DEFAULT_VOLATILITY,
                opponent_avg,
                opponent_rd,
                1.0 if won else 0.0,
            )
            out[pid] = (
                max(new_rating, settings.rating_floor),
                new_rd,
                new_vol,
            )
        return out

    a_updates = updates_for(a_ratings, b_avg, b_rd, winner == "a")
    b_updates = updates_for(b_ratings, a_avg, a_rd, winner == "b")

    def average_delta(ratings: dict, updates: dict) -> int:
        total = sum(round(updates[pid][0]) - rating.elo for pid, rating in ratings.items())
        return round(total / len(ratings))

    return a_updates, b_updates, average_delta(a_ratings, a_updates), average_delta(b_ratings, b_updates)


async def _find_duplicate(
    db: AsyncSession,
    format: str,
    team_a_ids: set[str],
    team_b_ids: set[str],
    score_a: int,
    score_b: int,
    window_minutes: int = 15,
) -> Optional[Match]:
    """Same teams, same score, same format inside the window = a double submit."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=window_minutes)
    recent = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members),
            selectinload(Match.team_b).selectinload(Team.members),
        )
        .where(Match.format == format, Match.played_at >= cutoff)
    )).scalars().all()
    for m in recent:
        if m.score_a != score_a or m.score_b != score_b:
            continue
        a_ids = {str(x.player_id) for x in m.team_a.members}
        b_ids = {str(x.player_id) for x in m.team_b.members}
        same_sides = a_ids == team_a_ids and b_ids == team_b_ids
        flipped = a_ids == team_b_ids and b_ids == team_a_ids
        if same_sides or flipped:
            return m
    return None


async def _find_or_create_team(db: AsyncSession, format: str, players: list[Player]) -> Team:
    """Reuse the team row for an identical roster so team ratings accumulate."""
    player_ids = {p.id for p in players}
    anchor_player = players[0]
    # Only teams containing one of the players can match this roster; that
    # keeps the lookup from loading every team in the format.
    existing = (await db.execute(
        select(Team)
        .options(selectinload(Team.members))
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(
            Team.format == format,
            Team.is_active.is_(True),
            TeamMember.player_id == anchor_player.id,
        )
        .distinct()
    )).scalars().all()
    # Prefer a named, managed team over an unnamed shell with the same roster.
    existing.sort(key=lambda t: t.name is None)
    for team in existing:
        if {m.player_id for m in team.members} == player_ids:
            return team
    team = Team(format=format)
    db.add(team)
    await db.flush()
    for p in players:
        db.add(TeamMember(team_id=team.id, player_id=p.id))
    await db.flush()
    return team


async def _update_team_ratings(
    db: AsyncSession, team_a: Team, team_b: Team, winner: str,
    format: str, match_id: uuid.UUID,
) -> None:
    async def state(team: Team) -> Rating:
        rating = (await db.execute(
            select(Rating).where(Rating.team_id == team.id, Rating.format == format)
        )).scalar_one_or_none()
        if not rating:
            rating = Rating(
                team_id=team.id, format=format, elo=settings.starting_elo,
                rd=settings.starting_rd, volatility=settings.starting_volatility,
            )
            db.add(rating)
            await db.flush()
        return rating

    a_rating = await state(team_a)
    b_rating = await state(team_b)
    now = datetime.now(timezone.utc)

    for team in (team_a, team_b):
        rating = a_rating if team.id == team_a.id else b_rating
        opponent = b_rating if team.id == team_a.id else a_rating
        won = (winner == "a") if team.id == team_a.id else (winner == "b")
        before = rating.elo
        new_rating, new_rd, new_vol = glicko2.update_rating(
            rating.elo,
            rating.rd or glicko2.DEFAULT_RD,
            rating.volatility or glicko2.DEFAULT_VOLATILITY,
            opponent.elo,
            opponent.rd or glicko2.DEFAULT_RD,
            1.0 if won else 0.0,
        )
        rating.elo = max(round(new_rating), settings.rating_floor)
        rating.rd = new_rd
        rating.volatility = new_vol
        rating.rd_updated_at = now
        rating.matches_played += 1
        if won:
            rating.wins += 1
            rating.streak = (rating.streak + 1) if rating.streak > 0 else 1
        else:
            rating.losses += 1
            rating.streak = (rating.streak - 1) if rating.streak < 0 else -1
        rating.last_updated = now

        db.add(RatingHistory(
            rating_id=rating.id,
            team_id=team.id,
            player_id=None,
            elo_before=before,
            elo_after=rating.elo,
            match_id=match_id,
        ))


async def _notify_discord(message: str) -> None:
    """Legacy plain-content webhook sender (kept for compatibility)."""
    url = settings.discord_webhook_url
    if not url:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, json={"content": message, "allowed_mentions": {"parse": []}})
    except Exception:
        logger.warning("Discord webhook failed", exc_info=True)


def _team_display(team: Team | None, players: list[Player] | None = None) -> str:
    if team is not None and team.name and team.name.upper() != "TBD":
        return team.name
    if players is not None:
        names = [p.username for p in players]
    else:
        members = getattr(team, "members", None) or []
        names = [m.player.username for m in members if getattr(m, "player", None)]
    return " + ".join(names) if names else "TBD"


async def _rating_snapshot(db: AsyncSession, format: str, players: list[Player]) -> dict[str, dict]:
    """Pre/post rating and rank-title snapshot for notification context."""
    ids = [p.id for p in players]
    existing = {}
    if ids:
        rows = (await db.execute(
            select(Rating).where(Rating.player_id.in_(ids), Rating.format == format)
        )).scalars().all()
        existing = {str(r.player_id): r for r in rows}
    snapshot = {}
    for p in players:
        pid = str(p.id)
        rating = existing.get(pid)
        if rating is None:
            elo = settings.starting_elo
            top_position = None
        else:
            elo = rating.elo
            top_position = rating.top_position
        snapshot[pid] = {
            "elo": elo,
            "top_position": top_position,
            "rank_title": get_rank(elo, top_position)[0],
        }
    return snapshot


def _avg_snapshot_elo(snapshot: dict[str, dict], players: list[Player]) -> float:
    if not players:
        return float(settings.starting_elo)
    return sum(
        snapshot.get(str(p.id), {}).get("elo", settings.starting_elo) for p in players
    ) / len(players)


def _is_upset(winner_avg: float, loser_avg: float) -> bool:
    if winner_avg >= loser_avg:
        return False
    try:
        expected = 1.0 / (1.0 + 10.0 ** ((loser_avg - winner_avg) / 400.0))
    except OverflowError:
        return True
    return expected <= 0.40


def _title_changes(before: dict[str, dict], after: dict[str, dict], players: list[Player]) -> list[str]:
    changes = []
    for p in players:
        pid = str(p.id)
        old = before.get(pid)
        new = after.get(pid)
        if old and new and old.get("rank_title") != new.get("rank_title"):
            changes.append(f"{p.username}: {old['rank_title']} → {new['rank_title']}")
    return changes


async def _confirmed_match_payload(
    db: AsyncSession,
    match: Match,
    team_a_players: list[Player],
    team_b_players: list[Player],
    before_snapshot: dict[str, dict],
    winner: str,
    *,
    confirmed_by: str | None = None,
    reported_by_name: str | None = None,
) -> dict:
    all_players = team_a_players + team_b_players
    after_snapshot = await _rating_snapshot(db, match.format, all_players)
    winner_players = team_a_players if winner == "a" else team_b_players
    loser_players = team_b_players if winner == "a" else team_a_players
    winner_team = match.team_a if winner == "a" else match.team_b
    loser_team = match.team_b if winner == "a" else match.team_a
    winner_avg = _avg_snapshot_elo(before_snapshot, winner_players)
    loser_avg = _avg_snapshot_elo(before_snapshot, loser_players)
    title_changes = _title_changes(before_snapshot, after_snapshot, all_players)
    data = {
        "match_id": str(match.id),
        "format": match.format,
        "score_a": match.score_a,
        "score_b": match.score_b,
        "team_a_name": _team_display(match.team_a, team_a_players),
        "team_b_name": _team_display(match.team_b, team_b_players),
        "winner_name": _team_display(winner_team, winner_players),
        "loser_name": _team_display(loser_team, loser_players),
        "winner_delta": match.elo_delta_a if winner == "a" else match.elo_delta_b,
        "loser_delta": match.elo_delta_b if winner == "a" else match.elo_delta_a,
        "winner_avg_elo": round(winner_avg),
        "loser_avg_elo": round(loser_avg),
        "confirmed_by": confirmed_by,
        "reported_by_name": reported_by_name or match.reported_by_name,
    }
    return discord.build_match_confirmed_payload(
        data,
        upset=_is_upset(winner_avg, loser_avg),
        title_changes=title_changes,
    )


async def _apply_player_ratings(
    db: AsyncSession,
    players: list[Player],
    updates: dict,
    is_winner: bool,
    format: str,
    match_id: uuid.UUID,
) -> None:
    now = datetime.now(timezone.utc)
    for player in players:
        pid = str(player.id)
        if pid not in updates:
            continue
        new_rating, new_rd, new_vol = updates[pid]
        rating = await _get_or_create_rating(db, pid, format)
        old_elo = rating.elo
        rating.elo = max(round(new_rating), settings.rating_floor)
        rating.rd = new_rd
        rating.volatility = new_vol
        rating.rd_updated_at = now
        rating.matches_played += 1
        if is_winner:
            rating.wins += 1
            rating.streak = (rating.streak + 1) if rating.streak > 0 else 1
        else:
            rating.losses += 1
            rating.streak = (rating.streak - 1) if rating.streak < 0 else -1
        rating.last_active = now
        rating.last_updated = now

        db.add(RatingHistory(
            rating_id=rating.id,
            player_id=pid,
            elo_before=old_elo,
            elo_after=rating.elo,
            match_id=match_id,
        ))
    await db.flush()


async def _apply_result(
    db: AsyncSession,
    match: Match,
    team_a_players: list[Player],
    team_b_players: list[Player],
    winner: str,
) -> None:
    a_updates, b_updates, match.elo_delta_a, match.elo_delta_b = await _compute_updates(
        db, match.format, team_a_players, team_b_players, winner, create=True,
    )
    await _apply_player_ratings(
        db, team_a_players, a_updates, winner == "a", match.format, match.id
    )
    await _apply_player_ratings(
        db, team_b_players, b_updates, winner == "b", match.format, match.id
    )
    await _update_team_ratings(db, match.team_a, match.team_b, winner, match.format, match.id)


@router.post("")
async def report_match(
    body: MatchReport,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _csrf: None = Depends(csrf_protect),
    _rl: None = Depends(rate_limit(10, 60)),
):
    session_user = request.session.get("user")
    if not session_user:
        raise HTTPException(status_code=401, detail="Not logged in")

    # Check if reporter is banned
    reporter_player = await player_for_discord_id(db, session_user["id"])
    if reporter_player and reporter_player.is_banned:
        raise HTTPException(status_code=403, detail="You are banned from reporting matches")

    winner = body.infer_winner()
    if winner is None:
        raise HTTPException(status_code=400, detail="Match cannot be a draw")

    reporter_did = session_user["id"]
    # Players pick from the existing roster; only admins may add new names.
    trusted = await user_is_admin(db, session_user)
    allow_create = trusted
    team_a_players = await _resolve_players(
        db, [str(p) for p in body.team_a_player_ids], body.team_a_player_names, create=allow_create,
    )
    team_b_players = await _resolve_players(
        db, [str(p) for p in body.team_b_player_ids], body.team_b_player_names, create=allow_create,
    )
    _validate_scores(body.score_a, body.score_b)
    _validate_teams(body.format, team_a_players, team_b_players)
    if not trusted:
        participant_ids = {p.id for p in team_a_players + team_b_players}
        if reporter_player is None or reporter_player.id not in participant_ids:
            raise HTTPException(
                status_code=403,
                detail="Only a player in this match or an admin can report it",
            )

    duplicate = await _find_duplicate(
        db, body.format,
        {str(p.id) for p in team_a_players}, {str(p.id) for p in team_b_players},
        body.score_a, body.score_b,
    )
    if duplicate:
        raise HTTPException(
            status_code=409,
            detail=f"This match was already reported a moment ago (match {duplicate.id})",
        )

    team_a = await _find_or_create_team(db, body.format, team_a_players)
    team_b = await _find_or_create_team(db, body.format, team_b_players)

    # Admin reports are trusted; player reports wait for the opponent.
    pending = settings.require_match_confirmation and not trusted
    now = datetime.now(timezone.utc)
    match = Match(
        format=body.format,
        team_a_id=team_a.id,
        team_b_id=team_b.id,
        score_a=body.score_a,
        score_b=body.score_b,
        winner_team_id=team_a.id if winner == "a" else team_b.id,
        status="pending" if pending else "confirmed",
        reported_by=reporter_did,
        reported_by_name=session_user.get("username"),
        confirmed_by=None if pending else session_user.get("username"),
        confirmed_at=None if pending else now,
        map_name=body.map_name,
        side_a=body.side_a,
        operator_bans=json.dumps(body.operator_bans) if body.operator_bans else None,
        evidence_url=body.evidence_url,
    )
    db.add(match)
    await db.flush()

    winner_players = team_a_players if winner == "a" else team_b_players

    before_snapshot = None
    if not pending:
        before_snapshot = await _rating_snapshot(db, body.format, team_a_players + team_b_players)
        await _apply_result(db, match, team_a_players, team_b_players, winner)

    await db.commit()

    # Exclusive top 10 positions are tracked for 1v1 only.
    if not pending and body.format == "1v1":
        await recalculate_top_positions(db)
        await db.commit()

    if settings.discord_webhook_url:
        if pending:
            payload = discord.build_match_reported_payload({
                "match_id": str(match.id),
                "format": match.format,
                "score_a": match.score_a,
                "score_b": match.score_b,
                "team_a_name": _team_display(team_a, team_a_players),
                "team_b_name": _team_display(team_b, team_b_players),
                "reported_by_name": session_user.get("username"),
            })
        else:
            payload = await _confirmed_match_payload(
                db, match, team_a_players, team_b_players, before_snapshot, winner,
                confirmed_by=session_user.get("username"),
                reported_by_name=session_user.get("username"),
            )
        background_tasks.add_task(discord.send_webhook, payload)

    first_winner_id = str(winner_players[0].id) if winner_players else None

    return {
        "match_id": str(match.id),
        "status": match.status,
        "winner": "team_a" if winner == "a" else "team_b",
        "score": f"{body.score_a}-{body.score_b}",
        "winner_player_id": first_winner_id,
        "elo_deltas": {
            "winner_delta": match.elo_delta_a if winner == "a" else match.elo_delta_b,
            "loser_delta": match.elo_delta_b if winner == "a" else match.elo_delta_a,
        },
    }




async def _viewer(db: AsyncSession, request: Request):
    session_user = request.session.get("user")
    if not session_user:
        return None, False
    player = await player_for_discord_id(db, session_user["id"])
    is_admin = await user_is_admin(db, session_user)
    return player, is_admin


def _members(team: Team) -> set[str]:
    return {str(m.player_id) for m in team.members}


def _ensure_not_banned(player: Player | None, is_admin: bool) -> None:
    if player is not None and player.is_banned and not is_admin:
        raise HTTPException(status_code=403, detail="Your account is banned")


def _side_of(match: Match, player_id: str) -> Optional[str]:
    if player_id in _members(match.team_a):
        return "a"
    if player_id in _members(match.team_b):
        return "b"
    return None


async def _recompute_streak(db: AsyncSession, rating_id) -> None:
    """Derive a rating's streak from the history rows that remain."""
    rating = await db.get(Rating, rating_id)
    if rating is None:
        return
    rows = (await db.execute(
        select(RatingHistory)
        .where(RatingHistory.rating_id == rating_id)
        .order_by(RatingHistory.changed_at.desc())
    )).scalars().all()
    sign = 0
    count = 0
    for row in rows:
        if row.match_id is None:
            continue
        delta = (row.elo_after or 0) - (row.elo_before or 0)
        if delta == 0:
            continue
        direction = 1 if delta > 0 else -1
        if sign == 0:
            sign, count = direction, 1
        elif direction == sign:
            count += 1
        else:
            break
    rating.streak = sign * count


async def reverse_match_result(db: AsyncSession, match: Match) -> bool:
    """Undo a confirmed match by subtracting the deltas it wrote.

    Every applied match has one RatingHistory row per rating, so the exact
    swing is recoverable. Ratings that moved after this match are adjusted by
    the same delta, which keeps totals consistent even though Glicko-2 itself
    is not invertible. Win/loss counters follow the match's winner rather than
    the delta sign, because a floor clamp can legitimately produce a 0 delta.
    """
    if match.status != "confirmed":
        return False
    rows = (await db.execute(
        select(RatingHistory).where(RatingHistory.match_id == match.id)
    )).scalars().all()
    if not rows:
        return False
    winner_team_id = match.winner_team_id
    winning_player_ids = set()
    if winner_team_id:
        winning_player_ids = {
            str(pid) for pid in (await db.execute(
                select(TeamMember.player_id).where(TeamMember.team_id == winner_team_id)
            )).scalars().all()
        }
    now = datetime.now(timezone.utc)
    touched = []
    for row in rows:
        rating = await db.get(Rating, row.rating_id)
        if rating is None:
            continue
        delta = (row.elo_after or 0) - (row.elo_before or 0)
        rating.elo = max((rating.elo or 0) - delta, settings.rating_floor)
        rating.matches_played = max((rating.matches_played or 0) - 1, 0)
        if rating.team_id is not None:
            won = rating.team_id == winner_team_id
        elif rating.player_id is not None:
            won = str(rating.player_id) in winning_player_ids
        else:
            won = delta > 0
        if won:
            rating.wins = max((rating.wins or 0) - 1, 0)
        else:
            rating.losses = max((rating.losses or 0) - 1, 0)
        rating.last_updated = now
        touched.append(rating.id)
        await db.delete(row)
    for rating_id in touched:
        await _recompute_streak(db, rating_id)
    match.elo_delta_a = None
    match.elo_delta_b = None
    return True


@router.post("/{match_id}/confirm")
async def confirm_match(
    match_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _csrf: None = Depends(csrf_protect),
    _rl: None = Depends(rate_limit(60, 60)),
):
    session_user = request.session.get("user")
    if not session_user:
        raise HTTPException(status_code=401, detail="Not logged in")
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
    if match.status == "confirmed":
        winner_existing = "a" if match.winner_team_id == match.team_a_id else "b"
        return {"status": "confirmed", "elo_deltas": {
            "winner_delta": match.elo_delta_a if winner_existing == "a" else match.elo_delta_b,
            "loser_delta": match.elo_delta_b if winner_existing == "a" else match.elo_delta_a,
        }}
    if match.status not in ("pending", "disputed"):
        raise HTTPException(status_code=400, detail="This match cannot be confirmed")

    player, is_admin = await _viewer(db, request)
    _ensure_not_banned(player, is_admin)
    is_participant = bool(player) and str(player.id) in (_members(match.team_a) | _members(match.team_b))
    if not (is_admin or is_participant):
        raise HTTPException(status_code=403, detail="Only the players or an admin can confirm")
    if match.status == "disputed" and not is_admin:
        raise HTTPException(status_code=403, detail="A disputed match needs an admin")
    if not is_admin:
        if match.reported_by == session_user["id"]:
            raise HTTPException(status_code=400, detail="Wait for your opponent to confirm")
        # Only the opposing roster can confirm a result. The reporter must be
        # on one of the two teams; without a known reporter side there is no
        # one to confirm against, so require an admin.
        reporter_player = (
            await player_for_discord_id(db, match.reported_by) if match.reported_by else None
        )
        reporter_side = _side_of(match, str(reporter_player.id)) if reporter_player else None
        my_side = _side_of(match, str(player.id)) if player else None
        if reporter_side is None or my_side is None or reporter_side == my_side:
            raise HTTPException(status_code=403, detail="Only the opposing team can confirm this result")

    team_a_players = [m.player for m in match.team_a.members if m.player]
    team_b_players = [m.player for m in match.team_b.members if m.player]
    winner = "a" if match.winner_team_id == match.team_a_id else "b"
    before_snapshot = await _rating_snapshot(db, match.format, team_a_players + team_b_players)
    await _apply_result(db, match, team_a_players, team_b_players, winner)
    match.status = "confirmed"
    match.confirmed_by = session_user.get("username")
    match.confirmed_at = datetime.now(timezone.utc)
    match.dispute_reason = None
    await db.commit()

    if match.format == "1v1":
        await recalculate_top_positions(db)
        await db.commit()

    if settings.discord_webhook_url:
        payload = await _confirmed_match_payload(
            db, match, team_a_players, team_b_players, before_snapshot, winner,
            confirmed_by=session_user.get("username"),
            reported_by_name=match.reported_by_name,
        )
        background_tasks.add_task(discord.send_webhook, payload)

    return {
        "status": "confirmed",
        "elo_deltas": {
            "winner_delta": match.elo_delta_a if winner == "a" else match.elo_delta_b,
            "loser_delta": match.elo_delta_b if winner == "a" else match.elo_delta_a,
        },
    }


@router.post("/{match_id}/dispute")
async def dispute_match(
    match_id: uuid.UUID,
    request: Request,
    body: dict | None = None,
    db: AsyncSession = Depends(get_db),
    _csrf: None = Depends(csrf_protect),
    _rl: None = Depends(rate_limit(60, 60)),
):
    session_user = request.session.get("user")
    if not session_user:
        raise HTTPException(status_code=401, detail="Not logged in")
    match = (await db.execute(
        select(Match)
        .options(selectinload(Match.team_a).selectinload(Team.members), selectinload(Match.team_b).selectinload(Team.members))
        .where(Match.id == match_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    player, is_admin = await _viewer(db, request)
    _ensure_not_banned(player, is_admin)
    is_participant = bool(player) and str(player.id) in (_members(match.team_a) | _members(match.team_b))
    if not (is_admin or is_participant):
        raise HTTPException(status_code=403, detail="Only the players or an admin can dispute")
    if match.status == "confirmed" and not is_admin:
        raise HTTPException(status_code=403, detail="An admin must reopen a confirmed match")

    reason = (body or {}).get("reason") if isinstance(body, dict) else None
    if not isinstance(reason, str):
        reason = None
    was_confirmed = match.status == "confirmed"
    if was_confirmed:
        # Reopening a scored match must take its result back off the ladder,
        # otherwise re-confirming applies the same match a second time.
        await reverse_match_result(db, match)
    match.status = "disputed"
    match.dispute_reason = (reason or "").strip()[:500] or None
    await db.commit()
    if was_confirmed and match.format == "1v1":
        await recalculate_top_positions(db)
        await db.commit()
    return {"status": "disputed"}

@router.post("/preview")
async def preview_match(
    body: MatchReport,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _csrf: None = Depends(csrf_protect),
    _rl: None = Depends(rate_limit(30, 60)),
):
    """Compute the ELO swing for a proposed result without writing anything."""
    session_user = request.session.get("user")
    if not session_user:
        raise HTTPException(status_code=401, detail="Not logged in")
    preview_player = await player_for_discord_id(db, session_user["id"])
    _ensure_not_banned(preview_player, await user_is_admin(db, session_user))

    winner = body.infer_winner()
    if winner is None:
        raise HTTPException(status_code=400, detail="Match cannot be a draw")

    team_a_players = await _resolve_players(
        db, [str(p) for p in body.team_a_player_ids], body.team_a_player_names, create=False
    )
    team_b_players = await _resolve_players(
        db, [str(p) for p in body.team_b_player_ids], body.team_b_player_names, create=False
    )
    _validate_scores(body.score_a, body.score_b)
    _validate_teams(body.format, team_a_players, team_b_players)

    duplicate = await _find_duplicate(
        db, body.format,
        {str(p.id) for p in team_a_players}, {str(p.id) for p in team_b_players},
        body.score_a, body.score_b,
    )

    _a_updates, _b_updates, avg_a, avg_b = await _compute_updates(
        db, body.format, team_a_players, team_b_players, winner, create=False,
    )

    return {
        "team_a": " + ".join(p.username for p in team_a_players),
        "team_b": " + ".join(p.username for p in team_b_players),
        "winner": "team_a" if winner == "a" else "team_b",
        "duplicate": duplicate is not None,
        "duplicate_match_id": str(duplicate.id) if duplicate else None,
        "elo_deltas": {
            "winner_delta": avg_a if winner == "a" else avg_b,
            "loser_delta": avg_b if winner == "a" else avg_a,
        },
    }


@router.get("", response_model=list[MatchOut])
async def list_matches(
    format: Optional[str] = None,
    player_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    opponent_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    if format and not is_valid_format(format):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")
    q = select(Match).options(
        selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
        selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
    ).order_by(Match.played_at.desc()).limit(limit)

    q = q.where(Match.status == "confirmed")

    if format:
        q = q.where(Match.format == format)

    if date_from:
        q = q.where(Match.played_at >= _day_start(date_from))
    if date_to:
        q = q.where(Match.played_at <= _day_end(date_to))

    if opponent_id:
        opponent_team_ids = select(TeamMember.team_id).where(TeamMember.player_id == opponent_id)
        if player_id:
            player_team_ids = select(TeamMember.team_id).where(TeamMember.player_id == player_id)
            q = q.where(
                ((Match.team_a_id.in_(player_team_ids)) & (Match.team_b_id.in_(opponent_team_ids))) |
                ((Match.team_a_id.in_(opponent_team_ids)) & (Match.team_b_id.in_(player_team_ids)))
            )
        else:
            q = q.where(
                Match.team_a_id.in_(opponent_team_ids) |
                Match.team_b_id.in_(opponent_team_ids)
            )

    if player_id:
        q = q.where(
            Match.team_a_id.in_(
                select(TeamMember.team_id).where(TeamMember.player_id == player_id)
            ) |
            Match.team_b_id.in_(
                select(TeamMember.team_id).where(TeamMember.player_id == player_id)
            )
        )

    result = await db.execute(q)
    matches = result.scalars().all()

    out = []
    for m in matches:
        def team_name(team):
            if team.name and team.name.upper() != "TBD":
                return team.name
            return " + ".join(mem.player.username for mem in team.members) or "TBD"

        a_name = team_name(m.team_a)
        b_name = team_name(m.team_b)
        w_name = a_name if m.winner_team_id == m.team_a_id else b_name if m.winner_team_id else None

        out.append(MatchOut(
            id=m.id,
            format=m.format,
            score_a=m.score_a,
            score_b=m.score_b,
            played_at=m.played_at,
            team_a_name=a_name,
            team_b_name=b_name,
            winner_name=w_name,
            elo_delta_a=m.elo_delta_a,
            elo_delta_b=m.elo_delta_b,
            status=m.status,
        ))
    return out



@router.get("/pending")
async def pending_for_me(request: Request, db: AsyncSession = Depends(get_db)):
    """Pending results the signed-in player is the one to confirm."""
    session_user = request.session.get("user")
    if not session_user:
        return {"matches": []}
    me = await player_for_discord_id(db, session_user["id"])
    if not me:
        return {"matches": []}
    my_teams = (await db.execute(
        select(TeamMember.team_id).where(TeamMember.player_id == me.id)
    )).scalars().all()
    if not my_teams:
        return {"matches": []}

    rows = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .where(
            Match.status == "pending",
            or_(Match.team_a_id.in_(my_teams), Match.team_b_id.in_(my_teams)),
        )
        .order_by(Match.played_at.desc())
    )).scalars().all()

    def team_name(team):
        if team.name and team.name.upper() != "TBD":
            return team.name
        return " + ".join(m.player.username for m in team.members if m.player) or "TBD"

    out = []
    for m in rows:
        if m.reported_by == session_user["id"]:
            continue
        my_side = _side_of(m, str(me.id))
        if my_side is None:
            continue
        reporter = await player_for_discord_id(db, m.reported_by) if m.reported_by else None
        if reporter is not None:
            reporter_side = _side_of(m, str(reporter.id))
            if reporter_side is not None and reporter_side == my_side:
                continue
        a, b = team_name(m.team_a), team_name(m.team_b)
        out.append({
            "id": str(m.id),
            "format": m.format,
            "team_a_name": a,
            "team_b_name": b,
            "score_a": m.score_a,
            "score_b": m.score_b,
            "winner_name": a if m.winner_team_id == m.team_a_id else b,
            "reported_by_name": m.reported_by_name,
            "played_at": m.played_at.isoformat(),
        })
    return {"matches": out}


@router.get("/{match_id}", response_model=MatchDetail)
async def get_match(match_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db)):
    match = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .where(Match.id == match_id)
    )).scalar_one_or_none()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    def team_name(team):
        if team.name and team.name.upper() != "TBD":
            return team.name
        return " + ".join(mem.player.username for mem in team.members) or "TBD"

    a_name = team_name(match.team_a)
    b_name = team_name(match.team_b)
    winner_name = a_name if match.winner_team_id == match.team_a_id else b_name if match.winner_team_id else None

    session_user = request.session.get("user")
    player = None
    if session_user:
        player = await player_for_discord_id(db, session_user["id"])
    is_admin = await user_is_admin(db, session_user)
    banned = bool(player and player.is_banned and not is_admin)
    is_participant = bool(player) and str(player.id) in (_members(match.team_a) | _members(match.team_b))
    can_confirm = (
        not banned
        and match.status in ("pending", "disputed")
        and (is_admin or (is_participant and match.reported_by != (session_user or {}).get("id")))
    )
    if match.status == "disputed" and not is_admin:
        can_confirm = False
    if can_confirm and not is_admin and player:
        reporter_player = (
            await player_for_discord_id(db, match.reported_by) if match.reported_by else None
        )
        reporter_side = _side_of(match, str(reporter_player.id)) if reporter_player else None
        my_side = _side_of(match, str(player.id))
        if reporter_side is None or my_side is None or reporter_side == my_side:
            can_confirm = False
    can_dispute = not banned and match.status in ("pending", "confirmed") and (is_admin or is_participant)

    try:
        bans = json.loads(match.operator_bans) if match.operator_bans else []
    except (ValueError, TypeError):
        bans = []

    return MatchDetail(
        id=match.id,
        format=match.format,
        score_a=match.score_a,
        score_b=match.score_b,
        played_at=match.played_at,
        team_a_name=a_name,
        team_b_name=b_name,
        team_a_players=[m.player.username for m in match.team_a.members if m.player],
        team_b_players=[m.player.username for m in match.team_b.members if m.player],
        winner_name=winner_name,
        elo_delta_a=match.elo_delta_a,
        elo_delta_b=match.elo_delta_b,
        tournament_id=match.tournament_id,
        status=match.status,
        reported_by_name=match.reported_by_name,
        confirmed_by=match.confirmed_by,
        confirmed_at=match.confirmed_at,
        dispute_reason=match.dispute_reason,
        evidence_url=match.evidence_url,
        map_name=match.map_name,
        side_a=match.side_a,
        operator_bans=bans,
        can_confirm=can_confirm,
        can_dispute=can_dispute,
    )
