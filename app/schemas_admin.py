from typing import Optional

from pydantic import BaseModel, Field, field_validator

from app.schemas import is_valid_username


class PlayerUpdate(BaseModel):
    username: Optional[str] = None
    elo: Optional[int] = Field(None, ge=0)
    wins: Optional[int] = Field(None, ge=0)
    losses: Optional[int] = Field(None, ge=0)
    discord_id: Optional[str] = None

    @field_validator("username")
    @classmethod
    def _valid_username(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not is_valid_username(value):
            raise ValueError("username must be 2-64 letters, digits, _ . - and spaces")
        return value



class NotesUpdate(BaseModel):
    notes: Optional[str] = None


class MatchUpdate(BaseModel):
    score_a: int = Field(..., ge=0)
    score_b: int = Field(..., ge=0)
    winner: str = Field(..., pattern=r"^(a|b)$")
