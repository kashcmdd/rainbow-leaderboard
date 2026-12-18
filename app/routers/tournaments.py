import math
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import delete as sa_delete
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import discord
from app.config import settings
from app.csrf import csrf_protect
from app.database import get_db
from app.deps import require_admin
from app.models import (
    AuditLog,
    Match,
    Player,
    Rating,
    RatingHistory,
    Team,
    TeamMember,
    Tournament,
    TournamentParticipant,
)
from app.ranks import get_rank, recalculate_top_positions
from app.ratelimit import rate_limit
from app.routers.matches import (
    _apply_result,
    _avg_snapshot_elo,
    _is_upset,
    _rating_snapshot,
    _team_display,
    _title_changes,
    _validate_scores,
    reverse_match_result,
)
from app.schemas import is_valid_format

router = APIRouter(prefix="/api/tournaments", tags=["tournaments"])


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


async def _log_audit(db, admin_user, action, target_id=None, target_name=None, details=None):
    entry = AuditLog(
        admin_id=admin_user["id"],
        admin_name=admin_user["username"],
        action=action,
        # The column is VARCHAR; callers may pass UUID objects.
        target_id=str(target_id) if target_id is not None else None,
        target_name=target_name,
        details=details,
    )
    db.add(entry)
    await db.flush()




async def _advance_winner(db: AsyncSession, match: Match) -> bool:
    """Put a match winner into its next-round slot.

    Slots are addressed by bracket position (feeder positions 2p and 2p+1),
    so byes - which create no round-one match - cannot shift the pairing.
    The slot is replaced rather than filled, so a corrected result does not
    leave the previous winner behind.
    """
    if not match.winner_team_id or match.bracket_round is None:
        return False
    position = match.bracket_position or 0
    next_match = (await db.execute(
        select(Match).where(
            Match.tournament_id == match.tournament_id,
            Match.bracket_round == match.bracket_round + 1,
            Match.bracket_position == position // 2,
        )
    )).scalar_one_or_none()
    if not next_match:
        return False

    target_team_id = next_match.team_a_id if position % 2 == 0 else next_match.team_b_id
    members = (await db.execute(
        select(TeamMember).where(TeamMember.team_id == match.winner_team_id)
    )).scalars().all()
    if not members:
        return False

    await db.execute(sa_delete(TeamMember).where(TeamMember.team_id == target_team_id))
    for member in members:
        db.add(TeamMember(team_id=target_team_id, player_id=member.player_id))
    target_team = await db.get(Team, target_team_id)
    if target_team and (target_team.name or "").upper() == "TBD":
        target_team.name = None
    return True


async def _sync_bracket(db: AsyncSession, tournament_id) -> bool:
    """Advance every decided feeder in a bracket, oldest round first."""
    matches = (await db.execute(
        select(Match).where(
            Match.tournament_id == tournament_id,
            Match.bracket_round.isnot(None),
        )
    )).scalars().all()
    matches.sort(key=lambda m: (m.bracket_round or 0, m.bracket_position or 0))

    changed = False
    for match in matches:
        if match.winner_team_id and await _advance_winner(db, match):
            changed = True
    return changed


@router.get("")
async def list_tournaments(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Tournament).order_by(Tournament.created_at.desc())
    )
    tournaments = result.scalars().all()
    out = []
    for t in tournaments:
        participants = await db.execute(
            select(TournamentParticipant).where(TournamentParticipant.tournament_id == t.id)
        )
        p_list = participants.scalars().all()
        final = (await db.execute(
            select(Match)
            .where(Match.tournament_id == t.id, Match.bracket_round.isnot(None))
            .order_by(desc(Match.bracket_round), desc(Match.bracket_position))
            .limit(1)
        )).scalars().first()
        winner = None
        if final and final.winner_team_id:
            members = (await db.execute(
                select(Player).join(TeamMember).where(TeamMember.team_id == final.winner_team_id)
            )).scalars().all()
            winner = " + ".join(m.username for m in members) if members else None
        out.append({
            "id": str(t.id),
            "name": t.name,
            "status": t.status,
            "format": t.format,
            "player_count": len(p_list),
            "winner": winner,
            "created_at": t.created_at.isoformat(),
        })
    return out


@router.get("/{tournament_id}")
async def get_tournament(tournament_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    tid = tournament_id
    t = await db.get(Tournament, tid)
    if not t:
        raise HTTPException(status_code=404, detail="Tournament not found")

    participants = (await db.execute(
        select(TournamentParticipant)
        .where(TournamentParticipant.tournament_id == t.id)
        .order_by(TournamentParticipant.seed)
    )).scalars().all()

    p_list = []
    for p in participants:
        player = await db.get(Player, p.player_id)
        rating = (await db.execute(
            select(Rating).where(Rating.player_id == str(p.player_id), Rating.format == t.format)
        )).scalar_one_or_none()
        rank = get_rank(rating.elo if rating else 0)
        p_list.append({
            "id": str(p.player_id),
            "username": player.username if player else "Unknown",
            "seed": p.seed,
            "placement": p.placement,
            "elo": rating.elo if rating else 0,
            "rank_title": rank[0],
            "rank_color": rank[1],
        })

    matches = (await db.execute(
        select(Match)
        .where(Match.tournament_id == tournament_id)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .order_by(Match.bracket_round, Match.bracket_position)
    )).scalars().all()

    m_list = []
    for m in matches:
        def team_name(team):
            if team.name and team.name.upper() != "TBD":
                return team.name
            names = [mem.player.username for mem in team.members]
            return " + ".join(names) if names else "TBD"

        m_list.append({
            "id": str(m.id),
            "round": m.bracket_round,
            "position": m.bracket_position,
            "team_a_name": team_name(m.team_a),
            "team_b_name": team_name(m.team_b),
            "score_a": m.score_a,
            "score_b": m.score_b,
            "winner_name": team_name(m.team_a) if m.winner_team_id == m.team_a_id else team_name(m.team_b) if m.winner_team_id else None,
            "played": m.score_a != 0 or m.score_b != 0,
        })

    return {
        "id": str(t.id),
        "name": t.name,
        "status": t.status,
        "format": t.format,
        "created_at": t.created_at.isoformat(),
        "participants": p_list,
        "matches": m_list,
    }


@router.post("")
async def create_tournament(body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    name = body.get("name", "").strip()
    fmt = body.get("format", "1v1")
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    if not is_valid_format(fmt):
        raise HTTPException(status_code=400, detail="format must be 1v1 through 5v5")

    t = Tournament(name=name, format=fmt)
    db.add(t)
    await _log_audit(db, admin_user, "create_tournament", target_name=name)
    await db.commit()
    await db.refresh(t)
    return {"id": str(t.id), "name": t.name, "status": t.status}


@router.post("/{tournament_id}/add-players")
async def add_tournament_players(tournament_id: uuid.UUID, body: dict, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    tid = tournament_id
    t = await db.get(Tournament, tid)
    if not t:
        raise HTTPException(status_code=404, detail="Tournament not found")
    if t.status != "pending":
        raise HTTPException(status_code=400, detail="Can only add players to pending tournaments")

    player_ids = body.get("player_ids", [])
    for pid_str in player_ids:
        try:
            pid = uuid.UUID(str(pid_str))
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail=f"Invalid player id: {pid_str}") from None
        player = await db.get(Player, pid)
        if not player:
            continue
        existing = await db.execute(
            select(TournamentParticipant).where(
                TournamentParticipant.tournament_id == t.id,
                TournamentParticipant.player_id == pid,
            )
        )
        if not existing.scalar_one_or_none():
            db.add(TournamentParticipant(tournament_id=t.id, player_id=pid))

    await _log_audit(db, admin_user, "add_tournament_players", target_name=t.name, details=f"{len(player_ids)} players")
    await db.commit()
    return {"status": "ok"}


@router.post("/{tournament_id}/start")
async def start_tournament(tournament_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    tid = tournament_id
    t = await db.get(Tournament, tid)
    if not t:
        raise HTTPException(status_code=404, detail="Tournament not found")
    if t.status != "pending":
        raise HTTPException(status_code=400, detail="Tournament already started")

    participants = (await db.execute(
        select(TournamentParticipant)
        .where(TournamentParticipant.tournament_id == t.id)
    )).scalars().all()

    if len(participants) < 2:
        raise HTTPException(status_code=400, detail="Need at least 2 players")

    # Seed by ELO
    player_elo = []
    for p in participants:
        rating = (await db.execute(
            select(Rating).where(Rating.player_id == str(p.player_id), Rating.format == t.format)
        )).scalar_one_or_none()
        elo = rating.elo if rating else 0
        player_elo.append((p, elo))

    player_elo.sort(key=lambda x: -x[1])  # highest ELO first
    n = len(player_elo)
    next_pow2 = 2 ** math.ceil(math.log2(n))

    # Assign seeds
    for i, (p, _) in enumerate(player_elo):
        p.seed = i + 1

    # Generate bracket: highest seed vs lowest seed etc
    seeds = list(range(1, n + 1))
    # Pad to next power of 2 with byes
    while len(seeds) < next_pow2:
        seeds.append(None)

    # Create pairings for round 1 (standard bracket: 1 vs last, 2 vs second-last, etc)
    round1_matches = []
    for i in range(next_pow2 // 2):
        s1 = seeds[i]
        s2 = seeds[next_pow2 - 1 - i]
        round1_matches.append((s1, s2))

    # Create teams and match entries
    seed_map = {p.seed: p for p, _ in player_elo}
    num_rounds = int(math.log2(next_pow2))

    # Create a placeholder team for TBD slots
    def make_team():
        team = Team(format=t.format)
        db.add(team)
        return team

    # Round 1 matches — handle byes (auto-advance if opponent is None)
    round_matches = {}  # (round, position) -> match
    bye_advances = []   # (from_round, from_position, player, side)
    for pos, (s1, s2) in enumerate(round1_matches):
        if s1 is None and s2 is None:
            continue
        p1 = seed_map.get(s1) if s1 else None
        p2 = seed_map.get(s2) if s2 else None
        if not p1 or not p2:
            # Bye — auto-advance the player who has no opponent. Feeder slots
            # 2p and 2p+1 feed team_a and team_b of next-round match p.
            advancing_player = p1 or p2
            side = "a" if pos % 2 == 0 else "b"
            bye_advances.append((1, pos, advancing_player, side))
            continue

        team_a = make_team()
        await db.flush()
        db.add(TeamMember(team_id=team_a.id, player_id=p1.player_id))

        team_b = make_team()
        await db.flush()
        db.add(TeamMember(team_id=team_b.id, player_id=p2.player_id))

        match_entry = Match(
            format=t.format,
            tournament_id=t.id,
            bracket_round=1,
            bracket_position=pos,
            team_a_id=team_a.id,
            team_b_id=team_b.id,
            score_a=0,
            score_b=0,
            status="scheduled",
        )
        db.add(match_entry)
        await db.flush()
        round_matches[(1, pos)] = match_entry

    # Create placeholder matches for future rounds
    for rnd in range(2, num_rounds + 1):
        matches_in_round = next_pow2 // (2 ** rnd)
        for pos in range(matches_in_round):
            ta = make_team()
            tb = make_team()
            await db.flush()
            placeholder = Match(
                format=t.format,
                tournament_id=t.id,
                bracket_round=rnd,
                bracket_position=pos,
                team_a_id=ta.id,
                team_b_id=tb.id,
                score_a=0,
                score_b=0,
                status="scheduled",
            )
            db.add(placeholder)
            await db.flush()
            round_matches[(rnd, pos)] = placeholder

    t.status = "active"

    # Auto-advance bye winners to the next round
    for rnd, pos, player, side in bye_advances:
        next_match = round_matches.get((rnd + 1, pos // 2))
        if next_match:
            target_team_id = next_match.team_a_id if side == "a" else next_match.team_b_id
            db.add(TeamMember(team_id=target_team_id, player_id=player.player_id))

    await _log_audit(db, admin_user, "start_tournament", target_name=t.name)
    await db.commit()
    return {"status": "started", "num_players": n, "num_rounds": num_rounds}


@router.post("/{tournament_id}/report-match")
async def report_tournament_match(tournament_id: uuid.UUID, body: dict, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    tid = tournament_id
    t = await db.get(Tournament, tid)
    if not t:
        raise HTTPException(status_code=404, detail="Tournament not found")
    if t.status != "active":
        raise HTTPException(status_code=400, detail="Tournament is not active")

    match_id = body.get("match_id")
    score_a = body.get("score_a", 0)
    score_b = body.get("score_b", 0)
    if not match_id:
        raise HTTPException(status_code=400, detail="match_id required")
    try:
        mid = uuid.UUID(str(match_id))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid match id") from None
    if not isinstance(score_a, int) or not isinstance(score_b, int):
        raise HTTPException(status_code=400, detail="Scores must be integers")
    _validate_scores(score_a, score_b)
    if score_a == score_b:
        raise HTTPException(status_code=400, detail="Scores cannot be tied")

    match = (await db.execute(
        select(Match)
        .options(
            selectinload(Match.team_a).selectinload(Team.members).selectinload(TeamMember.player),
            selectinload(Match.team_b).selectinload(Team.members).selectinload(TeamMember.player),
        )
        .where(Match.id == mid)
    )).scalar_one_or_none()
    if not match or match.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Match not found in this tournament")

    team_a_players = [m.player for m in match.team_a.members if m.player]
    team_b_players = [m.player for m in match.team_b.members if m.player]
    if not team_a_players or not team_b_players:
        raise HTTPException(status_code=400, detail="Both slots need players before reporting a result")

    was_confirmed = match.status == "confirmed"
    old_score_a, old_score_b = match.score_a, match.score_b
    old_winner_team_id = match.winner_team_id
    # A corrected result withdraws its old points first, like an admin edit.
    if was_confirmed:
        later_decided = (await db.execute(
            select(Match.id).where(
                Match.tournament_id == tournament_id,
                Match.bracket_round > (match.bracket_round or 0),
                Match.winner_team_id.isnot(None),
            ).limit(1)
        )).scalars().first()
        if later_decided:
            raise HTTPException(
                status_code=409,
                detail="A later round already has a result; correct that round first",
            )
        await reverse_match_result(db, match)

    winner = "a" if score_a > score_b else "b"
    new_winner_team_id = match.team_a_id if winner == "a" else match.team_b_id
    result_changed = (
        not was_confirmed
        or old_score_a != score_a
        or old_score_b != score_b
        or old_winner_team_id != new_winner_team_id
    )
    before_snapshot = await _rating_snapshot(db, match.format, team_a_players + team_b_players)
    match.score_a = score_a
    match.score_b = score_b
    match.winner_team_id = new_winner_team_id
    match.status = "confirmed"
    match.confirmed_at = datetime.now(timezone.utc)
    match.confirmed_by = admin_user["username"]

    await _apply_result(db, match, team_a_players, team_b_players, winner)
    await db.flush()

    all_m = (await db.execute(
        select(Match).where(Match.tournament_id == tournament_id, Match.bracket_round.isnot(None))
    )).scalars().all()
    total_rounds = max((m.bracket_round or 0) for m in all_m) if all_m else 0

    became_completed = False
    champion_name = None
    next_round = (match.bracket_round or 1) + 1
    if next_round <= total_rounds:
        await _sync_bracket(db, tid)
    else:
        # Final match completed
        t.status = "completed"
        became_completed = True
        members = (await db.execute(
            select(Player).join(TeamMember).where(TeamMember.team_id == match.winner_team_id)
        )).scalars().all()
        champion_name = " + ".join(m.username for m in members) if members else "Unknown"
        await _log_audit(db, admin_user, "tournament_winner", target_name=champion_name, details=f"Won tournament: {t.name}")

    await _log_audit(db, admin_user, "report_tournament_match", target_name=t.name, details=f"Match {match_id}: {score_a}-{score_b}")
    await db.commit()

    if match.format == "1v1":
        await recalculate_top_positions(db)
        await db.commit()

    if settings.discord_webhook_url and result_changed:
        after_snapshot = await _rating_snapshot(db, match.format, team_a_players + team_b_players)
        winner_players = team_a_players if winner == "a" else team_b_players
        loser_players = team_b_players if winner == "a" else team_a_players
        winner_team = match.team_a if winner == "a" else match.team_b
        loser_team = match.team_b if winner == "a" else match.team_a
        winner_avg = _avg_snapshot_elo(before_snapshot, winner_players)
        loser_avg = _avg_snapshot_elo(before_snapshot, loser_players)
        payload = discord.build_tournament_result_payload({
            "match_id": str(match.id),
            "tournament_id": str(t.id),
            "tournament_name": t.name,
            "round": match.bracket_round,
            "round_label": _round_label(match.bracket_round, total_rounds),
            "team_a_name": _team_display(match.team_a, team_a_players),
            "team_b_name": _team_display(match.team_b, team_b_players),
            "winner_name": _team_display(winner_team, winner_players),
            "loser_name": _team_display(loser_team, loser_players),
            "score_a": match.score_a,
            "score_b": match.score_b,
            "winner_delta": match.elo_delta_a if winner == "a" else match.elo_delta_b,
            "loser_delta": match.elo_delta_b if winner == "a" else match.elo_delta_a,
            "winner_avg_elo": round(winner_avg),
            "loser_avg_elo": round(loser_avg),
        }, upset=_is_upset(winner_avg, loser_avg), title_changes=_title_changes(before_snapshot, after_snapshot, team_a_players + team_b_players))
        background_tasks.add_task(discord.send_webhook, payload)
        if became_completed and champion_name:
            champion_payload = discord.build_tournament_completed_payload({
                "tournament_id": str(t.id),
                "tournament_name": t.name,
                "champion_name": champion_name,
                "format": t.format,
            })
            background_tasks.add_task(discord.send_webhook, champion_payload)
    return {"status": "ok"}


@router.post("/{tournament_id}/reopen")
async def reopen_tournament(tournament_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    t = await db.get(Tournament, tournament_id)
    if not t:
        raise HTTPException(status_code=404, detail="Tournament not found")
    if t.status != "completed":
        raise HTTPException(status_code=400, detail="Only a completed tournament can be reopened")
    t.status = "active"
    await _log_audit(db, admin_user, "reopen_tournament", target_name=t.name)
    await db.commit()
    return {"status": "active"}


@router.post("/{tournament_id}/complete")
async def complete_tournament(tournament_id: uuid.UUID, body: dict, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    tid = tournament_id
    t = await db.get(Tournament, tid)
    if not t:
        raise HTTPException(status_code=404, detail="Tournament not found")
    was_completed = t.status == "completed"
    t.status = "completed"

    # Find winner from final match
    final_matches = (await db.execute(
        select(Match)
        .where(Match.tournament_id == tournament_id, Match.bracket_round.isnot(None))
        .order_by(desc(Match.bracket_round), desc(Match.bracket_position))
        .limit(1)
    )).scalars().all()

    winner_name = None
    if final_matches:
        fm = final_matches[0]
        if fm.winner_team_id:
            members = (await db.execute(
                select(Player).join(TeamMember).where(TeamMember.team_id == fm.winner_team_id)
            )).scalars().all()
            winner_name = " + ".join(m.username for m in members) if members else "Unknown"
            for m in members:
                placement = body.get("placement", {})
                if str(m.id) in placement:
                    await db.execute(
                        TournamentParticipant.__table__.update()
                        .where(TournamentParticipant.tournament_id == t.id, TournamentParticipant.player_id == m.id)
                        .values(placement=placement[str(m.id)])
                    )

    await _log_audit(db, admin_user, "complete_tournament", target_name=t.name, details=f"Winner: {winner_name}")
    if winner_name:
        await _log_audit(db, admin_user, "tournament_winner", target_name=winner_name, details=f"Won tournament: {t.name}")

    await db.commit()
    if settings.discord_webhook_url and not was_completed and winner_name:
        payload = discord.build_tournament_completed_payload({
            "tournament_id": str(t.id),
            "tournament_name": t.name,
            "champion_name": winner_name,
            "format": t.format,
        })
        background_tasks.add_task(discord.send_webhook, payload)
    return {"status": "completed", "winner": winner_name}


@router.delete("/{tournament_id}")
async def delete_tournament(tournament_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin_user: dict = Depends(require_admin), _: None = Depends(csrf_protect), _rl: None = Depends(rate_limit(120, 60))):
    tid = tournament_id
    t = await db.get(Tournament, tid)
    if not t:
        raise HTTPException(status_code=404, detail="Tournament not found")

    # Bracket matches default to ON DELETE SET NULL, which would leave phantom
    # 0-0 results on the public ladder. Remove them and their shell teams.
    matches = (await db.execute(
        select(Match)
        .options(selectinload(Match.team_a), selectinload(Match.team_b))
        .where(Match.tournament_id == tid)
    )).scalars().all()
    team_ids = set()
    for match in matches:
        await reverse_match_result(db, match)
        await db.execute(sa_delete(RatingHistory).where(RatingHistory.match_id == match.id))
        team_ids.update({match.team_a_id, match.team_b_id})
        await db.delete(match)

    for team_id in team_ids:
        if not team_id:
            continue
        await db.execute(sa_delete(TeamMember).where(TeamMember.team_id == team_id))
        await db.execute(sa_delete(Rating).where(Rating.team_id == team_id))
        await db.execute(sa_delete(Team).where(Team.id == team_id))

    await db.delete(t)
    await _log_audit(db, admin_user, "delete_tournament", target_name=t.name)
    await db.commit()
    if t.format == "1v1":
        await recalculate_top_positions(db)
        await db.commit()
    return {"status": "deleted"}
