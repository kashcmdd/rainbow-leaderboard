# Vantage

A self-hosted competitive ladder for Rainbow Six communities.

Glicko-2 ratings, seasons, tournaments, confirmed match reporting, Rainbow Six match metadata, managed teams, and a full admin panel — server-rendered with FastAPI and PostgreSQL.

![Vantage leaderboard](assets/screenshot.png)

[![CI](https://github.com/kashcmdd/rainbow-leaderboard/actions/workflows/ci.yml/badge.svg)](https://github.com/kashcmdd/rainbow-leaderboard/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

> Status: active and deployed privately on a tailnet. There is no public demo; run it locally or ask for a walkthrough.

### Screenshots

| Player profile | Match report |
|---|---|
| ![Player profile with rank, form, milestones and ELO trend](assets/player.png) | ![Confirmed match with map, side, bans and ELO swing](assets/match.png) |

![Seeded tournament bracket with reported results](assets/tournament.png)

## What it does

**Ratings**
- Glicko-2 under the hood, shown as ELO. New players start at 500 with RD 350 and a provisional badge.
- Win/loss only: score margin does not change the swing.
- Per-player updates inside team formats, 1v1 through 5v5.
- Inactivity inflates RD instead of decaying the rating, so returning players move more.
- Top positions, streaks, last-five form, weekly movement and progress to the next rank.

**Match integrity**
- Player reports are `pending` until the opponent confirms; admins can confirm directly.
- Disputes keep the result off the ladder until an admin resolves it.
- Only a player in the match (or an admin) can report, and only the opposing roster (or an admin) can confirm.
- Evidence link (http/https), duplicate guard, rate limiting and an audit log.
- Banned accounts lose their session immediately.
- Optional map, side (attack/defense) and operator bans.

**Competition**
- Seasons with archived standings snapshots and champions. Closing a season resets 1v1 only.
- Tournaments with seeded brackets, automatic winner advancement and a champion on the index.
- Managed teams with a captain and reuse of a named lineup across matches. Rosters can be edited before the first match; after that, create a new team.
- Head-to-head records on every profile and a two-player compare page.
- Standings only list accounts that have played a match; unplayed profiles stay reachable by URL.

**Experience**
- #1 spotlight, rank art for every tier, dark and light themes, responsive from 390px up.
- Generated 1200×630 match share cards at `/og/match/{id}.png`.
- CSV/JSON leaderboard export and rich Discord webhook notifications.
- OBS/browser overlay pages for standings, live results/queue and season standings, with transparent/minimal styling and auto-refresh.

**Admin**
- Player management, ELO adjustments with reasons (recorded in rating history), match editing, notes, bulk CSV import.
- Account claims: a player can request an unlinked profile from the profile page; an admin approves or rejects it from Pending. Admins can also link a Discord ID from the player edit page.
- Season and tournament control, audit log with filters. Only `ADMIN_DISCORD_IDS` owners can clear the audit log.
- Integrity checks for repeated pairings, one-sided records and reporter bursts.
- **Reset Stats is destructive:** resetting a player deletes every match they played, which also removes those matches from opponents' records and reverses the points awarded to them.

## Stack

| Layer | Choice |
|---|---|
| Backend | Python 3.12, FastAPI, SQLAlchemy 2 async |
| Database | PostgreSQL 16, Alembic migrations |
| Views | Jinja2, vanilla JS, Tailwind 3 (committed build) |
| Ratings | Glicko-2 (`app/glicko2.py`) |
| Jobs | APScheduler (RD inflation, season auto-close) |
| Runtime | Docker + Docker Compose |

## Run it

Requirements: Docker and Docker Compose.

```bash
git clone https://github.com/kashcmdd/rainbow-leaderboard.git
cd rainbow-leaderboard
cp .env.example .env
# set SECRET_KEY and POSTGRES_PASSWORD in .env
docker compose up -d --build
```

Open `http://localhost:8090`. Migrations run automatically at startup.

### Configuration

`.env.example` documents every setting. The ones that matter first:

```env
SECRET_KEY=change-me
POSTGRES_PASSWORD=change-me
SITE_NAME=Vantage
COOKIE_SECURE=false            # true behind HTTPS
PUBLIC_BASE_URL=http://localhost:8090
DISCORD_CLIENT_ID=
DISCORD_CLIENT_SECRET=
DISCORD_REDIRECT_URI=http://localhost:8090/auth/callback
DISCORD_WEBHOOK_URL=           # optional rich match/season/tournament notifications
OVERLAY_TOKEN=                 # optional shared token for OBS/browser overlays
REQUIRE_MATCH_CONFIRMATION=true
AUTO_CLOSE_SEASONS=false
```

`SECRET_KEY` must be a real random value (for example `openssl rand -hex 32`); startup refuses empty, short or placeholder keys. `ADMIN_DISCORD_IDS` accepts comma-separated IDs or a JSON array (`123,456` or `["123","456"]`). To make yourself an admin, either promote the player from the admin panel or add your Discord user ID there.

### Local sign-in without Discord

For a local or tailnet test, set `DEV_LOGIN_DISCORD_ID` and open `/auth/dev`. Set `DEV_LOGIN_ADMIN=true` for admin rights. Unset both in production — while they are set, anyone who can reach the site can use that login.

## OBS / browser overlays

Read-only overlay pages are designed for OBS browser sources (and any browser)
and need no session cookie or CSRF token:

| Page | What it shows | Default refresh |
| --- | --- | --- |
| `/overlay/leaderboard?format=1v1&limit=10` | Top-N live standings, ranks and records | 15 s |
| `/overlay/live?format=1v1&limit=5` | Latest confirmed result, recent results, ready tournament queue and a pending-confirmation count | 8 s |
| `/overlay/season?season_id=&limit=10` | Active season standings or an archived season snapshot | 30 s |

Query options:

- `format` — `1v1` through `5v5` (leaderboard/live; default `1v1`).
- `limit` — 1–25 for leaderboard/season, 1–10 for live.
- `bg` — `transparent` (default; transparent page with translucent cards) or `minimal` (compact dark frame).
- `season_id` — optional archived/active season UUID for `/overlay/season`; defaults to the active season, or the latest archived one if none is active.
- `token` — required only when `OVERLAY_TOKEN` is configured. The same token can be sent to API endpoints as `X-Overlay-Token` or `Authorization: Bearer …`.

The pages poll `/api/overlay/leaderboard`, `/api/overlay/live` and
`/api/overlay/season` (capped at 120 requests/minute per client, `no-store`,
`noindex`). Pending reports never broadcast their teams or scores: the live
overlay only exposes a count of unconfirmed results, the latest confirmed
matches, and tournament queue matches whose two slots are already known.

## Discord notifications

Setting `DISCORD_WEBHOOK_URL` enables structured embeds for:

- a pending match report waiting on opponent confirmation;
- a confirmed match, with an upset callout when the lower-rated side wins and
  rank/title changes for participating players;
- a closed season with champion and podium, plus the next season name;
- tournament match results (with round label/upset/title changes) and the
  tournament champion.

Webhook payloads always set `allowed_mentions: {"parse": []}`. Duplicate
confirmations are idempotent (row locks and early returns), unchanged corrected
tournament results do not re-notify, and season/champion notifications fire only
on transitions.

## R6 stats integration

No reliable free public Ubisoft stats API exists, and we will not scrape
Ubisoft/Tracker.gg or collect credentials without approval. The [source
research and proposed opt-in stats.cc adapter design](docs/r6-stats.md) are
documented separately; stats/operator/rank sync is deferred for a future slice.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -q            # pytest suite (needs a local postgres)
.venv/bin/ruff check .
npm install
npm run tw:build               # after template or input.css changes
```

CI runs lint, the CSS drift check, `alembic upgrade head`, `alembic check` (migration/model drift) and the test suite on every push.

### Project layout

```
app/
├── routers/          # pages, matches, players, teams, tournaments, admin, OG
├── templates/        # Jinja2 pages
├── static/           # compiled CSS, rank icons, avatars
├── glicko2.py        # rating maths
├── season_service.py # snapshot + reset
├── models.py         # SQLAlchemy models
├── schema.py         # Alembic bootstrap/adoption
└── config.py         # settings
alembic/              # migrations
tests/                # pytest suite
main.py               # FastAPI entrypoint
```

`PRODUCT.md` holds the product context, `DESIGN.md` the design system (tokens, type, components, motion), and `docs/r6-stats.md` the R6 stats source research and deferred integration plan.

## API

Interactive docs are at `/docs` (Swagger) and `/redoc`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/leaderboard/{format}` | Standings (`?season=` for archives) |
| GET | `/api/overlay/leaderboard` | Compact standings payload for browser overlays |
| GET | `/api/overlay/live` | Latest result, tournament queue and pending count for overlays |
| GET | `/api/overlay/season` | Active or archived season standings for overlays |
| GET | `/api/matches` | Confirmed match history |
| GET | `/api/matches/{id}` | Match detail, status and metadata |
| POST | `/api/matches/preview` | ELO preview without writing |
| POST | `/api/matches` | Report a result |
| POST | `/api/matches/{id}/confirm` | Confirm a pending result |
| POST | `/api/matches/{id}/dispute` | Dispute a result |
| GET | `/api/players/{id}` | Profile and ratings |
| GET | `/api/players/{id}/h2h` | Head-to-head record |
| GET | `/api/teams` | Managed teams |
| POST | `/api/teams` | Create a team |
| PATCH | `/api/teams/{id}` | Edit name, roster or captain |
| GET | `/api/admin/integrity` | Repeated pairings, one-sided records, reporter bursts |
| GET | `/og/match/{id}.png` | Share card |
| GET | `/healthz` | Liveness + database check |

## Production checklist

- [ ] `SECRET_KEY` and `POSTGRES_PASSWORD` are unique and not committed
- [ ] `COOKIE_SECURE=true` behind HTTPS, with `PUBLIC_BASE_URL` set
- [ ] Discord OAuth app created; `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` and `DISCORD_REDIRECT_URI` set
- [ ] `ADMIN_DISCORD_IDS` set (or admins promoted in the panel)
- [ ] `DEV_LOGIN_DISCORD_ID` and `DEV_LOGIN_ADMIN` unset
- [ ] Database backups scheduled and restores tested
- [ ] Uptime check pointed at `/healthz`

## License

MIT. See [LICENSE](LICENSE).
