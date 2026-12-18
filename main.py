import json
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Request
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from app import __version__
from app.config import settings
from app.csrf import csrf_input
from app.csrf import router as csrf_router
from app.database import async_session, engine
from app.deps import player_for_discord_id
from app.routers import (
    activity,
    admin,
    auth,
    leaderboard,
    matches,
    og,
    overlays,
    pages,
    players,
    stats,
    teams,
    tournaments,
)

settings.validate_runtime()

scheduler = AsyncIOScheduler()


async def run_season_autoclose():
    """Close active seasons whose end date has passed, when enabled."""
    if not settings.auto_close_seasons:
        return
    import logging
    logger = logging.getLogger(__name__)
    try:
        from datetime import datetime, timezone

        from sqlalchemy import select

        from app.database import async_session
        from app.models import Season
        from app.season_service import close_season

        now = datetime.now(timezone.utc)
        async with async_session() as db:
            due = (await db.execute(
                select(Season).where(
                    Season.status == "active",
                    Season.end_date.isnot(None),
                    Season.end_date <= now,
                )
            )).scalars().all()
            for season in due:
                await close_season(db, season.name, "Scheduler", "system", season=season)
    except Exception as e:
        logger.error("Season auto-close job failed: %s", e, exc_info=True)


async def run_rd_inflation():
    """Inactive players keep their rating but their RD grows."""
    import logging
    logger = logging.getLogger(__name__)
    try:
        from datetime import datetime, timedelta, timezone

        from sqlalchemy import select

        from app import glicko2
        from app.database import async_session
        from app.models import Rating

        now = datetime.now(timezone.utc)
        async with async_session() as db:
            result = await db.execute(
                select(Rating).where(
                    Rating.rd_updated_at.isnot(None),
                    Rating.rd_updated_at < now - timedelta(days=1),
                )
            )
            for rating in result.scalars().all():
                days = (now - rating.rd_updated_at).days
                if days <= 0:
                    continue
                inflated = glicko2.inflate_rd(rating.rd or glicko2.DEFAULT_RD, days)
                if inflated > (rating.rd or 0):
                    rating.rd = inflated
                rating.rd_updated_at = now
            await db.commit()
    except Exception as e:
        logger.error("RD inflation job failed: %s", e, exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.schema import ensure_schema
    await ensure_schema()
    scheduler.add_job(run_rd_inflation, 'interval', hours=24, id='rd_inflation', max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(
        run_season_autoclose, 'cron', hour=settings.season_close_hour, minute=0,
        id='season_autoclose', max_instances=1, misfire_grace_time=3600,
    )
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)


OPENAPI_TAGS = [
    {"name": "pages", "description": "Server-rendered HTML pages."},
    {"name": "auth", "description": "Discord OAuth sign-in, the optional dev route, and logout."},
    {"name": "players", "description": "Profiles, 1v1-5v5 ratings, avatars and head-to-head records."},
    {"name": "matches", "description": "Report, preview, confirm and dispute results, plus match history."},
    {"name": "leaderboard", "description": "Standings by format, team standings, rank filters, season archives and exports."},
    {"name": "teams", "description": "Named rosters with captains, reused across matches."},
    {"name": "tournaments", "description": "Seeded brackets, result reporting and champions."},
    {"name": "admin", "description": "Player, match, season and tournament management. Requires an admin session."},
    {"name": "activity", "description": "Recent matches and new players for the home page."},
    {"name": "stats", "description": "Headline counts for the landing page."},
    {"name": "og", "description": "Generated 1200x630 match share cards."},
    {"name": "csrf", "description": "CSRF token for mutating requests."},
    {"name": "overlay", "description": "Read-only compact JSON endpoints for OBS/browser overlays."},
]

API_DESCRIPTION = """
A self-hosted competitive ladder for Rainbow Six communities.

- **Glicko-2** ratings behind an ELO display, 1v1 through 5v5. Win/loss only;
  inactivity inflates rating deviation instead of decaying the rating.
- **Match integrity**: reported results stay off the ladder until the opposing
  team or an admin confirms them.
- **Seasons**, **tournaments** and **managed teams**.
- Session auth through Discord OAuth. Mutating calls need the `X-CSRF-Token`
  header from `GET /api/csrf/token`.
"""

app = FastAPI(
    title=settings.site_name,
    version=__version__,
    description=API_DESCRIPTION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_tags=OPENAPI_TAGS,
    license_info={
        "name": "MIT",
        "url": "https://github.com/kashcmdd/rainbow-leaderboard/blob/main/LICENSE",
    },
    servers=[{"url": settings.public_base_url}] if settings.public_base_url else None,
)

# API docs are served from the image, not a CDN: the CSP only allows 'self',
# so the default Swagger UI (jsdelivr) renders a blank page.
SWAGGER_JS = "/static/swagger/swagger-ui-bundle.js"
SWAGGER_CSS = "/static/swagger/swagger-ui.css"
REDOC_JS = "/static/swagger/redoc.standalone.js"
DOCS_FAVICON = "/static/favicon.svg"
DOCS_CSS = "/static/swagger/vantage-docs.css"
DOCS_FONTS = (
    "https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@500;600"
    "&family=IBM+Plex+Sans:wght@400;500;600"
    "&family=JetBrains+Mono:wght@400;500;600&display=swap"
)
REDOC_THEME = {
    "colors": {
        "primary": {"main": "#e8197d"},
        "success": {"main": "#59d38c"},
        "warning": {"main": "#e3b341"},
        "error": {"main": "#e86767"},
        "text": {"primary": "#e9edee", "secondary": "#a3adb1"},
        "border": {"dark": "rgba(255,255,255,.16)", "light": "rgba(255,255,255,.075)"},
        "http": {
            "get": "#59d38c",
            "post": "#e8197d",
            "put": "#e3b341",
            "delete": "#e86767",
            "patch": "#66f0ff",
        },
    },
    "typography": {
        "fontSize": "14px",
        "fontFamily": "IBM Plex Sans, system-ui, sans-serif",
        "headings": {"fontFamily": "Barlow Condensed, system-ui, sans-serif", "fontWeight": "600"},
        "code": {"fontFamily": "JetBrains Mono, monospace", "fontSize": "12px"},
    },
    "sidebar": {
        "backgroundColor": "#101315",
        "textColor": "#a3adb1",
        "activeTextColor": "#e9edee",
        "width": "260px",
    },
    "rightPanel": {"backgroundColor": "#101315", "textColor": "#a3adb1"},
}


def _theme_docs(html: str, replacements: tuple[tuple[str, str], ...] = ()) -> HTMLResponse:
    """Load the site fonts and the Vantage docs overrides into a docs page."""
    for old, new in replacements:
        html = html.replace(old, new, 1)
    head = (
        '<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
        f'<link rel="stylesheet" href="{DOCS_FONTS}">'
        f'<link rel="stylesheet" href="{DOCS_CSS}">'
    )
    return HTMLResponse(content=html.replace("</head>", head + "</head>", 1))


@app.get("/docs", include_in_schema=False)
async def swagger_ui():
    html = get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=f"{settings.site_name} API",
        swagger_js_url=SWAGGER_JS,
        swagger_css_url=SWAGGER_CSS,
        swagger_favicon_url=DOCS_FAVICON,
    )
    return _theme_docs(html.body.decode("utf-8"))


@app.get("/redoc", include_in_schema=False)
async def redoc_ui():
    html = get_redoc_html(
        openapi_url=app.openapi_url,
        title=f"{settings.site_name} API",
        redoc_js_url=REDOC_JS,
        redoc_favicon_url=DOCS_FAVICON,
        with_google_fonts=False,
    )
    theme = json.dumps(REDOC_THEME)
    return _theme_docs(
        html.body.decode("utf-8"),
        (("<redoc ", f"<redoc theme='{theme}' "),),
    )
templates = Jinja2Templates(directory=Path(__file__).parent / "app" / "templates")
templates.env.globals["site_name"] = settings.site_name
templates.env.globals["public_base_url"] = settings.public_base_url
templates.env.globals["dev_login_enabled"] = bool(settings.dev_login_discord_id)
templates.env.globals["dev_login_username"] = settings.dev_login_username
class BanMiddleware(BaseHTTPMiddleware):
    """Revoke signed-in sessions as soon as the player is banned.

    Session cookies are client-side and cannot be recalled, so every dynamic
    request from a signed-in user checks the player row. Banned users lose the
    session and receive 403 on API calls.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if (
            path.startswith("/static")
            or path in ("/healthz",)
            or path.startswith("/docs")
            or path.startswith("/redoc")
            or path.startswith("/openapi")
            or path.startswith("/og/")
            or path.startswith("/auth/")
        ):
            return await call_next(request)
        user = request.session.get("user") if "session" in request.scope else None
        if not user or not isinstance(user, dict):
            return await call_next(request)
        try:
            async with async_session() as db:
                player = await player_for_discord_id(db, user.get("id"))
        except Exception:
            return await call_next(request)
        if player is not None and player.is_banned:
            request.session.clear()
            if path.startswith("/api/"):
                return JSONResponse(status_code=403, content={"detail": "Your account has been banned"})
            return RedirectResponse(url="/auth/login?error=banned", status_code=302)
        return await call_next(request)


# NOTE: Set COOKIE_SECURE=true behind TLS (reverse proxy or Coolify SSL)
app.add_middleware(BanMiddleware)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, https_only=settings.cookie_secure)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-XSS-Protection"] = "0"
        if settings.cookie_secure:
            # The deployment is served over TLS; no reason to allow plain HTTP.
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; img-src 'self' data: https:; font-src 'self' https://fonts.gstatic.com; connect-src 'self'; worker-src 'self' blob:; frame-src 'none'; object-src 'none'"
        return response


app.add_middleware(SecurityHeadersMiddleware)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    return templates.TemplateResponse(request, "error.html", {"code": 404, "message": "Page not found"}, status_code=404)


@app.exception_handler(500)
async def server_error(request: Request, exc):
    return templates.TemplateResponse(request, "error.html", {"code": 500, "message": "Something went wrong"}, status_code=500)


@app.get("/healthz")
async def healthz():
    from fastapi.responses import JSONResponse
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        import logging
        logging.getLogger(__name__).error("Health check failed: %s", exc)
        return JSONResponse(status_code=503, content={"status": "error", "database": "unreachable"})
    return JSONResponse(content={"status": "ok", "database": "ok"}, headers={"Cache-Control": "no-store"})

static_dir = Path(__file__).parent / "app" / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

app.include_router(auth.router)
app.include_router(players.router)
app.include_router(matches.router)
app.include_router(leaderboard.router)
app.include_router(pages.router)
app.include_router(admin.router)
app.include_router(tournaments.router)
app.include_router(og.router)
app.include_router(teams.router)
app.include_router(activity.router)
app.include_router(stats.router)
app.include_router(csrf_router)
app.include_router(overlays.router)

templates.env.globals["csrf_input"] = csrf_input

