import re
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

USERNAME_RE = re.compile(r"^[\w\-. ]{2,64}$")
FORMAT_RE = re.compile(r"^([1-5])v\1$")


def is_valid_username(name: str | None) -> bool:
    return bool(name) and bool(USERNAME_RE.match(name))


def is_valid_format(value: str | None) -> bool:
    return bool(value) and bool(FORMAT_RE.match(value))


def validate_format(value: str) -> str:
    if not is_valid_format(value):
        raise ValueError("format must be 1v1 through 5v5")
    return value


class PlayerCreate(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)

    @field_validator("username")
    @classmethod
    def _valid_username(cls, value: str) -> str:
        if not is_valid_username(value):
            raise ValueError("username must be 2-64 letters, digits, _ . - and spaces")
        return value


class AvatarSet(BaseModel):
    url: str = Field(..., min_length=1, max_length=512)


class PlayerOut(BaseModel):
    id: UUID
    username: str
    discord_id: Optional[str] = None
    avatar_url: Optional[str] = None
    is_admin: bool = False
    is_banned: bool = False
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class TeamCreate(BaseModel):
    format: str = Field(..., pattern=r"^\d+v\d+$")
    name: Optional[str] = None
    player_ids: list[UUID]

    @field_validator("format")
    @classmethod
    def _valid_format(cls, value: str) -> str:
        return validate_format(value)


class MatchReport(BaseModel):
    format: str = Field(..., pattern=r"^\d+v\d+$")

    @field_validator("format")
    @classmethod
    def _valid_format(cls, value: str) -> str:
        return validate_format(value)

    team_a_player_ids: list[UUID] = Field(default_factory=list)
    team_b_player_ids: list[UUID] = Field(default_factory=list)
    team_a_player_names: list[str] = Field(default_factory=list)
    team_b_player_names: list[str] = Field(default_factory=list)
    score_a: int = Field(..., ge=0)
    score_b: int = Field(..., ge=0)
    map_name: Optional[str] = Field(None, max_length=32)
    side_a: Optional[str] = Field(None, pattern=r"^(attack|defense)$")
    operator_bans: list[str] = Field(default_factory=list)
    evidence_url: Optional[str] = Field(None, max_length=512)

    @field_validator("evidence_url")
    @classmethod
    def _http_evidence(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        value = value.strip()
        if any(ch in value for ch in '<>"\'`\\') or any(ord(ch) < 32 or ch.isspace() for ch in value):
            raise ValueError("evidence_url contains invalid characters")
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("evidence_url must be an http(s) URL")
        return value

    def infer_winner(self) -> Optional[str]:
        if self.score_a > self.score_b:
            return "a"
        elif self.score_b > self.score_a:
            return "b"
        return None


class RatingOut(BaseModel):
    format: str
    elo: int
    matches_played: int
    wins: int
    losses: int
    last_updated: datetime

    model_config = ConfigDict(from_attributes=True)


class PlayerWithRating(PlayerOut):
    ratings: list[RatingOut] = []


class LeaderboardEntry(BaseModel):
    rank: int
    player_id: Optional[UUID] = None
    team_id: Optional[UUID] = None
    name: str
    elo: int
    rank_title: str = "Unranked"
    rank_color: str = "#666666"
    matches_played: int
    wins: int
    losses: int
    win_rate: float
    streak: int = 0
    avatar_url: Optional[str] = None
    form: list[str] = []
    movement_7d: int = 0
    rd: float = 0.0
    provisional: bool = False


class MatchOut(BaseModel):
    id: UUID
    format: str
    score_a: int
    score_b: int
    played_at: datetime
    team_a_name: str
    team_b_name: str
    winner_name: Optional[str] = None
    elo_delta_a: Optional[int] = None
    elo_delta_b: Optional[int] = None
    status: str = "confirmed"


class MatchDetail(BaseModel):
    id: UUID
    format: str
    score_a: int
    score_b: int
    played_at: datetime
    team_a_name: str
    team_b_name: str
    team_a_players: list[str] = []
    team_b_players: list[str] = []
    winner_name: Optional[str] = None
    elo_delta_a: Optional[int] = None
    elo_delta_b: Optional[int] = None
    tournament_id: Optional[UUID] = None
    status: str = "confirmed"
    reported_by_name: Optional[str] = None
    confirmed_by: Optional[str] = None
    confirmed_at: Optional[datetime] = None
    dispute_reason: Optional[str] = None
    evidence_url: Optional[str] = None
    map_name: Optional[str] = None
    side_a: Optional[str] = None
    operator_bans: list[str] = []
    can_confirm: bool = False
    can_dispute: bool = False


class TeamUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=128)
    player_ids: Optional[list[UUID]] = None
    captain_id: Optional[UUID] = None
