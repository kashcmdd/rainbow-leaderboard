"""Rich Discord webhook notifications.

Every payload is built as plain data first so it can be unit-tested without
network access. Sending always disables mention parsing and never raises into
the request that triggered the notification.
"""

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

COLOR_SIGNAL = 0xE8197D
COLOR_WIN = 0x59D38C
COLOR_GOLD = 0xF2C94C
COLOR_LOSS = 0xE86767


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _site_url(path: str) -> str | None:
    base = (settings.public_base_url or "").rstrip("/")
    if not base:
        return None
    return f"{base}{path}"


def _truncate(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _field(name: str, value: Any, inline: bool = False) -> dict:
    text = _truncate(value, 1024).strip()
    return {
        "name": _truncate(name, 256),
        "value": text or "—",
        "inline": bool(inline),
    }


def _embed(
    *,
    title: str,
    description: str | None = None,
    color: int = COLOR_SIGNAL,
    fields: list[dict] | None = None,
    url: str | None = None,
    footer: str = "Vantage ladder",
) -> dict:
    embed: dict[str, Any] = {
        "title": _truncate(title, 256),
        "color": color,
        "footer": {"text": _truncate(footer, 2048)},
        "timestamp": _now_iso(),
    }
    if description:
        embed["description"] = _truncate(description, 4096)
    if fields:
        embed["fields"] = fields[:25]
    if url:
        embed["url"] = url
    return embed


def _payload(embed: dict) -> dict:
    return {
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }


def _score_line(team_a: str, score_a: int, score_b: int, team_b: str) -> str:
    return f"**{team_a} {score_a}–{score_b} {team_b}**"


def build_match_reported_payload(data: dict) -> dict:
    """Notification for a player-reported result waiting on confirmation."""
    team_a = data.get("team_a_name") or "Team A"
    team_b = data.get("team_b_name") or "Team B"
    fmt = data.get("format") or ""
    description = f"{_score_line(team_a, data.get('score_a', 0), data.get('score_b', 0), team_b)} · {fmt}"
    fields = [
        _field("Reported by", data.get("reported_by_name") or "Unknown", True),
        _field("Status", "Awaiting opponent confirmation", True),
    ]
    url = _site_url(f"/match/{data['match_id']}") if data.get("match_id") else None
    embed = _embed(
        title="Match reported — awaiting confirmation",
        description=description,
        color=COLOR_SIGNAL,
        fields=fields,
        url=url,
        footer="Vantage • pending result",
    )
    return _payload(embed)


def build_match_confirmed_payload(
    data: dict,
    *,
    upset: bool = False,
    title_changes: list[str] | None = None,
) -> dict:
    """Notification for a confirmed match, with optional upset/title callouts."""
    team_a = data.get("team_a_name") or "Team A"
    team_b = data.get("team_b_name") or "Team B"
    fmt = data.get("format") or ""
    winner_name = data.get("winner_name") or "Winner"
    loser_name = data.get("loser_name") or "Opponent"
    score_a = data.get("score_a", 0)
    score_b = data.get("score_b", 0)

    fields = [
        _field("Winner", winner_name, True),
        _field("Format", fmt, True),
    ]
    winner_delta = data.get("winner_delta")
    loser_delta = data.get("loser_delta")
    if winner_delta is not None:
        delta_text = f"{int(winner_delta):+d} ELO"
        if loser_delta is not None:
            delta_text += f" · {loser_name} {int(loser_delta):+d}"
        fields.append(_field("Rating swing", delta_text, True))
    if upset:
        avg_w = data.get("winner_avg_elo")
        avg_l = data.get("loser_avg_elo")
        if avg_w is not None and avg_l is not None:
            fields.append(_field("Upset", f"{winner_name} avg {avg_w} beat {loser_name} avg {avg_l}", False))
        else:
            fields.append(_field("Upset", f"{winner_name} beat the higher-rated side", False))
    if title_changes:
        fields.append(_field("Title changes", "\n".join(title_changes[:6]), False))
    if data.get("confirmed_by"):
        fields.append(_field("Confirmed by", data["confirmed_by"], True))
    if data.get("reported_by_name") and data.get("reported_by_name") != data.get("confirmed_by"):
        fields.append(_field("Reported by", data["reported_by_name"], True))

    description = f"{_score_line(team_a, score_a, score_b, team_b)} · {fmt}\n**{winner_name}** wins"
    url = _site_url(f"/match/{data['match_id']}") if data.get("match_id") else None
    title = "Upset! Match confirmed" if upset else "Match confirmed"
    embed = _embed(
        title=title,
        description=description,
        color=COLOR_GOLD if upset else COLOR_WIN,
        fields=fields,
        url=url,
        footer="Vantage • confirmed result",
    )
    return _payload(embed)


def build_season_closed_payload(summary: dict) -> dict:
    """Notification for an archived season and the freshly started next one."""
    season_name = summary.get("season_name") or "Season"
    champion = summary.get("champion")
    description = f"**{season_name}** has been archived."
    if champion:
        description += f"\n**{champion.get('name', 'Unknown')}** finishes #1 with {champion.get('elo', 0)} ELO."
    fields = []
    if champion:
        record = f"{champion.get('wins', 0)}W–{champion.get('losses', 0)}L"
        fields.append(_field("Champion", f"{champion.get('name', 'Unknown')} · {record}", False))
    top = summary.get("top") or []
    if top:
        lines = []
        for idx, row in enumerate(top[1:4], start=2):
            lines.append(f"#{idx} {row.get('name', 'Unknown')} — {row.get('elo', 0)} ELO")
        if lines:
            fields.append(_field("Podium", "\n".join(lines), False))
    if summary.get("player_count") is not None:
        fields.append(_field("Players ranked", summary["player_count"], True))
    if summary.get("new_season_name"):
        fields.append(_field("Next season", summary["new_season_name"], True))
    embed = _embed(
        title="Season closed",
        description=description,
        color=COLOR_GOLD,
        fields=fields,
        url=_site_url("/seasons"),
        footer="Vantage • season archive",
    )
    return _payload(embed)


def build_tournament_result_payload(
    data: dict,
    *,
    upset: bool = False,
    title_changes: list[str] | None = None,
) -> dict:
    """Notification for one reported tournament bracket match."""
    tournament_name = data.get("tournament_name") or "Tournament"
    round_name = data.get("round_label") or (
        f"Round {data['round']}" if data.get("round") is not None else "Match"
    )
    team_a = data.get("team_a_name") or "Team A"
    team_b = data.get("team_b_name") or "Team B"
    winner_name = data.get("winner_name") or "Winner"
    loser_name = data.get("loser_name") or "Opponent"
    fields = [
        _field("Winner", winner_name, True),
        _field("Round", round_name, True),
    ]
    winner_delta = data.get("winner_delta")
    loser_delta = data.get("loser_delta")
    if winner_delta is not None:
        delta_text = f"{int(winner_delta):+d} ELO"
        if loser_delta is not None:
            delta_text += f" · {loser_name} {int(loser_delta):+d}"
        fields.append(_field("Rating swing", delta_text, True))
    if upset:
        avg_w = data.get("winner_avg_elo")
        avg_l = data.get("loser_avg_elo")
        if avg_w is not None and avg_l is not None:
            fields.append(_field("Upset", f"{winner_name} avg {avg_w} beat {loser_name} avg {avg_l}", False))
        else:
            fields.append(_field("Upset", f"{winner_name} beat the higher-rated side", False))
    if title_changes:
        fields.append(_field("Title changes", "\n".join(title_changes[:6]), False))

    description = f"**{tournament_name}**\n{_score_line(team_a, data.get('score_a', 0), data.get('score_b', 0), team_b)}"
    url = _site_url(f"/match/{data['match_id']}") if data.get("match_id") else None
    embed = _embed(
        title=f"Tournament result — {round_name}",
        description=description,
        color=COLOR_GOLD if upset else COLOR_WIN,
        fields=fields,
        url=url,
        footer="Vantage • tournament",
    )
    return _payload(embed)


def build_tournament_completed_payload(data: dict) -> dict:
    """Notification for a tournament champion."""
    tournament_name = data.get("tournament_name") or "Tournament"
    champion_name = data.get("champion_name") or "Champion"
    description = f"**{champion_name}** wins **{tournament_name}**."
    fields = []
    if data.get("format"):
        fields.append(_field("Format", str(data["format"]).upper(), True))
    url = _site_url(f"/tournament/{data['tournament_id']}") if data.get("tournament_id") else None
    embed = _embed(
        title="Tournament champion",
        description=description,
        color=COLOR_GOLD,
        fields=fields,
        url=url,
        footer="Vantage • tournament complete",
    )
    return _payload(embed)


async def send_webhook(payload: dict) -> bool:
    """POST a payload to the configured Discord webhook. Never raises."""
    url = (settings.discord_webhook_url or "").strip()
    if not url:
        return False
    body = dict(payload)
    body["allowed_mentions"] = {"parse": []}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(url, json=body)
            if response.status_code >= 400:
                logger.warning("Discord webhook returned HTTP %s", response.status_code)
                return False
            return True
    except Exception:
        logger.warning("Discord webhook failed", exc_info=True)
        return False
