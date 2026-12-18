"""Merge duplicate player rows.

A Discord sign-in creates a player keyed by ``discord_id``; an admin may have
pre-created the same person under a plain name. Merging moves everything the
source owns onto the target and deletes the source.
"""
from sqlalchemy import select
from sqlalchemy import update as sa_update

from app.models import (
    Player,
    Rating,
    RatingHistory,
    SeasonSnapshot,
    Team,
    TeamMember,
    TournamentParticipant,
)


async def merge_players(db, target: Player, source: Player) -> None:
    """Move records from ``source`` onto ``target`` and delete ``source``."""
    if target.id == source.id:
        return

    if not target.discord_id and source.discord_id:
        target.discord_id = source.discord_id
    if not target.avatar_url and source.avatar_url:
        target.avatar_url = source.avatar_url
    if not target.notes and source.notes:
        target.notes = source.notes

    target_ratings = {
        r.format: r
        for r in (await db.execute(select(Rating).where(Rating.player_id == target.id))).scalars().all()
    }
    source_ratings = (await db.execute(select(Rating).where(Rating.player_id == source.id))).scalars().all()
    for s in source_ratings:
        t = target_ratings.get(s.format)
        if t is None:
            s.player_id = target.id
            await db.execute(
                sa_update(RatingHistory).where(RatingHistory.rating_id == s.id).values(player_id=target.id)
            )
            target_ratings[s.format] = s
            continue
        if (t.matches_played or 0) == 0 and (s.matches_played or 0) > 0:
            # Target has never played this format: carry the source's rating
            # and its history over instead of keeping the empty row.
            await db.execute(sa_update(RatingHistory).where(RatingHistory.rating_id == s.id).values(
                rating_id=t.id, player_id=target.id))
            t.elo = s.elo
            t.rd = s.rd
            t.volatility = s.volatility
            t.streak = s.streak
            t.top_position = s.top_position
            t.last_active = s.last_active
        t.wins = (t.wins or 0) + (s.wins or 0)
        t.losses = (t.losses or 0) + (s.losses or 0)
        t.matches_played = (t.matches_played or 0) + (s.matches_played or 0)
        # Keep the source's history rows attached to the surviving rating;
        # otherwise the FK cascade would delete them and matches scored on the
        # source would no longer be reversible.
        await db.execute(
            sa_update(RatingHistory)
            .where(RatingHistory.rating_id == s.id)
            .values(rating_id=t.id, player_id=target.id)
        )
        await db.flush()
        await db.delete(s)
    await db.flush()

    have_teams = {m.team_id for m in (await db.execute(
        select(TeamMember).where(TeamMember.player_id == target.id))).scalars().all()}
    for m in (await db.execute(select(TeamMember).where(TeamMember.player_id == source.id))).scalars().all():
        if m.team_id in have_teams:
            await db.delete(m)
        else:
            m.player_id = target.id
            have_teams.add(m.team_id)
    await db.execute(sa_update(Team).where(Team.captain_id == source.id).values(captain_id=target.id))

    have_snaps = {s.season_id for s in (await db.execute(
        select(SeasonSnapshot).where(SeasonSnapshot.player_id == target.id))).scalars().all()}
    for s in (await db.execute(select(SeasonSnapshot).where(SeasonSnapshot.player_id == source.id))).scalars().all():
        if s.season_id in have_snaps:
            await db.delete(s)
        else:
            s.player_id = target.id
            have_snaps.add(s.season_id)

    have_entries = {p.tournament_id for p in (await db.execute(
        select(TournamentParticipant).where(TournamentParticipant.player_id == target.id))).scalars().all()}
    for p in (await db.execute(
            select(TournamentParticipant).where(TournamentParticipant.player_id == source.id))).scalars().all():
        if p.tournament_id in have_entries:
            await db.delete(p)
        else:
            p.player_id = target.id
            have_entries.add(p.tournament_id)

    await db.execute(
        sa_update(RatingHistory).where(RatingHistory.player_id == source.id).values(player_id=target.id)
    )
    await db.flush()
    await db.delete(source)
