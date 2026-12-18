import json
from urllib.parse import urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_SECRETS = {
    "change-me",
    "changeme",
    "change-me-to-a-random-hex-string",
    "secret",
    "dev-secret",
    "your-secret-key",
    "replace-me",
}


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://rainbow:rainbow@localhost:5432/rainbow"
    starting_elo: int = 500
    starting_rd: float = 350.0
    starting_volatility: float = 0.06
    provisional_rd: float = 200.0
    max_score_per_side: int = 20
    rating_floor: int = 0
    site_name: str = "Vantage"
    cookie_secure: bool = False
    public_base_url: str = ""
    dev_login_discord_id: str = ""
    dev_login_username: str = "DevAdmin"
    dev_login_admin: bool = False
    discord_webhook_url: str = ""
    # Optional shared read-only token for /overlay pages and /api/overlay/*.
    # Empty keeps overlays public like the public leaderboard endpoints.
    overlay_token: str = ""
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_redirect_uri: str = ""
    # Accept either a JSON array or a comma-separated list in the environment.
    # The union keeps pydantic-settings from JSON-decoding the raw env string
    # before our validator runs.
    admin_discord_ids: list[str] | str = []
    require_match_confirmation: bool = True
    auto_close_seasons: bool = False
    season_close_hour: int = 4
    season_length_days: int = 90
    secret_key: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("admin_discord_ids", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value):
        if value is None:
            return []
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                try:
                    parsed = json.loads(raw)
                except ValueError as exc:
                    raise ValueError("ADMIN_DISCORD_IDS must be a JSON list or comma-separated ids") from exc
                if not isinstance(parsed, list):
                    raise ValueError("ADMIN_DISCORD_IDS must be a JSON list or comma-separated ids")
                items = parsed
            else:
                items = raw.split(",")
            return [str(item).strip() for item in items if str(item).strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("ADMIN_DISCORD_IDS must be a JSON list or comma-separated ids")

    def validate_runtime(self) -> None:
        """Fail fast on configuration that would be insecure in production."""
        key = (self.secret_key or "").strip()
        if not key or len(key) < 16 or key.lower() in _PLACEHOLDER_SECRETS or "change-me" in key.lower() or "changeme" in key.lower():
            raise RuntimeError(
                "SECRET_KEY is missing or still a placeholder. Generate one with "
                "`openssl rand -hex 32` and set it in the environment."
            )
        if self.public_base_url:
            parsed = urlparse(self.public_base_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise RuntimeError("PUBLIC_BASE_URL must be an absolute http(s) URL")


settings = Settings()
