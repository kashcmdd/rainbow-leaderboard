import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.database import Base


def utcnow():
    return datetime.now(timezone.utc)


class Player(Base):
    __tablename__ = "players"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username = Column(String(64), unique=True, nullable=False, index=True)
    discord_id = Column(String(32), nullable=True, index=True)
    avatar_url = Column(String(512), nullable=True)
    is_admin = Column(Boolean, default=False)
    is_banned = Column(Boolean, default=False)
    notes = Column(Text, nullable=True, default=None)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    ratings = relationship("Rating", back_populates="player", cascade="all, delete-orphan")


class Team(Base):
    __tablename__ = "teams"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    format = Column(String(8), nullable=False)
    name = Column(String(128), nullable=True)
    captain_id = Column(UUID(as_uuid=True), ForeignKey("players.id", ondelete="SET NULL"), nullable=True)
    created_by = Column(String(32), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime(timezone=True), default=utcnow)

    captain = relationship("Player", foreign_keys=[captain_id])
    members = relationship("TeamMember", back_populates="team", cascade="all, delete-orphan")
    ratings = relationship("Rating", back_populates="team", cascade="all, delete-orphan")


class TeamMember(Base):
    __tablename__ = "team_members"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    player_id = Column(UUID(as_uuid=True), ForeignKey("players.id", ondelete="CASCADE"), nullable=False)

    team = relationship("Team", back_populates="members")
    player = relationship("Player")


class Match(Base):
    __tablename__ = "matches"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    format = Column(String(8), nullable=False)
    tournament_id = Column(UUID(as_uuid=True), ForeignKey("tournaments.id", ondelete="SET NULL"), nullable=True)
    bracket_round = Column(Integer, nullable=True)
    bracket_position = Column(Integer, nullable=True)
    team_a_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    team_b_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    score_a = Column(Integer, nullable=False)
    score_b = Column(Integer, nullable=False)
    winner_team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=True)
    elo_delta_a = Column(Integer, nullable=True)
    elo_delta_b = Column(Integer, nullable=True)
    played_at = Column(DateTime(timezone=True), default=utcnow)
    status = Column(String(16), nullable=False, default="confirmed", server_default="confirmed")
    reported_by = Column(String(32), nullable=True)
    reported_by_name = Column(String(64), nullable=True)
    confirmed_by = Column(String(32), nullable=True)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    dispute_reason = Column(Text, nullable=True)
    evidence_url = Column(String(512), nullable=True)
    map_name = Column(String(32), nullable=True)
    side_a = Column(String(16), nullable=True)
    operator_bans = Column(Text, nullable=True)

    team_a = relationship("Team", foreign_keys=[team_a_id])
    team_b = relationship("Team", foreign_keys=[team_b_id])

    __table_args__ = (
        Index("ix_matches_played_at", "played_at"),
        Index("ix_matches_status", "status"),
    )


class Rating(Base):
    __tablename__ = "ratings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    player_id = Column(UUID(as_uuid=True), ForeignKey("players.id", ondelete="CASCADE"), nullable=True)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=True)
    format = Column(String(8), nullable=False)
    elo = Column(Integer, default=0, nullable=False)
    matches_played = Column(Integer, default=0)
    wins = Column(Integer, default=0)
    losses = Column(Integer, default=0)
    top_position = Column(Integer, nullable=True)
    streak = Column(Integer, default=0)
    rd = Column(Float, default=350.0, server_default="350", nullable=False)
    volatility = Column(Float, default=0.06, server_default="0.06", nullable=False)
    rd_updated_at = Column(DateTime(timezone=True), default=utcnow)
    last_active = Column(DateTime(timezone=True), nullable=True)
    last_updated = Column(DateTime(timezone=True), default=utcnow)

    player = relationship("Player", back_populates="ratings")
    team = relationship("Team", back_populates="ratings")

    __table_args__ = (
        UniqueConstraint("player_id", "format", name="uq_player_format"),
        UniqueConstraint("team_id", "format", name="uq_team_format"),
    )


class RatingHistory(Base):
    __tablename__ = "rating_history"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    rating_id = Column(UUID(as_uuid=True), ForeignKey("ratings.id", ondelete="CASCADE"), nullable=False)
    player_id = Column(UUID(as_uuid=True), ForeignKey("players.id"), nullable=True)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=True)
    elo_before = Column(Integer, nullable=False)
    elo_after = Column(Integer, nullable=False)
    match_id = Column(UUID(as_uuid=True), ForeignKey("matches.id"), nullable=True)
    changed_at = Column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("ix_rating_history_changed_at", "changed_at"),
    )


class AuditLog(Base):
    __tablename__ = "audit_log"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    admin_id = Column(String(32), nullable=False)
    admin_name = Column(String(64), nullable=False)
    action = Column(String(256), nullable=False)
    target_id = Column(String(64), nullable=True)
    target_name = Column(String(64), nullable=True)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("ix_audit_log_created_at", "created_at"),
    )


class Tournament(Base):
    __tablename__ = "tournaments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(128), nullable=False)
    status = Column(String(16), default="pending")  # pending, active, completed
    format = Column(String(8), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    participants = relationship("TournamentParticipant", back_populates="tournament", cascade="all, delete-orphan")


class TournamentParticipant(Base):
    __tablename__ = "tournament_participants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tournament_id = Column(UUID(as_uuid=True), ForeignKey("tournaments.id", ondelete="CASCADE"), nullable=False)
    player_id = Column(UUID(as_uuid=True), ForeignKey("players.id", ondelete="CASCADE"), nullable=False)
    seed = Column(Integer, nullable=True)
    placement = Column(Integer, nullable=True)

    tournament = relationship("Tournament", back_populates="participants")
    player = relationship("Player")


class Season(Base):
    __tablename__ = "seasons"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(128), nullable=False)
    start_date = Column(DateTime(timezone=True), default=utcnow)
    end_date = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(16), default="active")  # active, archived


class SeasonSnapshot(Base):
    __tablename__ = "season_snapshots"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    season_id = Column(UUID(as_uuid=True), ForeignKey("seasons.id", ondelete="CASCADE"), nullable=False)
    player_id = Column(UUID(as_uuid=True), ForeignKey("players.id", ondelete="CASCADE"), nullable=False)
    player_name = Column(String(64), nullable=False)
    elo = Column(Integer, nullable=False)
    rank_title = Column(String(32), nullable=False)
    rank_color = Column(String(16), nullable=False)
    wins = Column(Integer, default=0)
    losses = Column(Integer, default=0)
    position = Column(Integer, nullable=True)

    season = relationship("Season")
    player = relationship("Player")


class ClaimRequest(Base):
    __tablename__ = "claim_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    player_id = Column(UUID(as_uuid=True), ForeignKey("players.id", ondelete="CASCADE"), nullable=False)
    discord_id = Column(String(32), nullable=False)
    discord_name = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="pending", server_default="pending")
    created_at = Column(DateTime(timezone=True), default=utcnow)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolved_by = Column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_claim_requests_status", "status"),
        Index("ix_claim_requests_discord_id", "discord_id"),
    )
