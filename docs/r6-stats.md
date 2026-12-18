# R6 stats, operator and rank data — source research (2026-12-18)

Status: **deferred**. No stats integration is enabled in Vantage yet. This note
records what is available, what is not safe to use, and the planned approach
when the community decides to approve a provider.

## Findings

### Official Ubisoft surfaces

Ubisoft exposes career stats and rank information through its authenticated
website/app surfaces (for example the official Rainbow Six Siege career stats
page). There is no documented, public, unauthenticated Ubisoft API for
third-party player stats, operators, maps or ranked history. Reverse-engineered
endpoints observed in community projects rely on Ubisoft session credentials
and change without notice, so using them would require collecting credentials
or impersonating a client; we will not do that without explicit approval.

### stats.cc API (practical commercial option)

- Docs: <https://developers.stats.cc/docs> and base URL
  `https://api.stats.cc/siege` (also served at `https://r6.stats.cc`).
- Coverage: profiles, search, seasons, ranked sessions, per-operator and
  per-map statistics, recent matches, leaderboards, rank distributions,
  bans/items, and webhook subscriptions for profiles.
- Access: an approved developer application and API key in the `x-api-key`
  header. Keys are scoped (`profiles`, `matches`, `profiles:update`,
  `leaderboards`, `bans`, `items`, `webhooks`) and belong to an application;
  secret keys are server-only, publishable keys are browser read-only with
  origin restrictions. Plans and quotas are listed in the developer portal;
  requests are rate-limited with `RateLimit-*`/`x-quota-*` headers and daily /
  monthly quotas.
- Terms: stats.cc is not affiliated with or endorsed by Ubisoft, and has its
  own developer terms and attribution policy. Any use needs review of those
  terms and an approved key. We would not commit a key or use a publishable key
  in client code without owner approval.

### Community/unofficial options

- **Tracker.gg:** has no public R6 developer API. Tracker Network feedback
  states it does not support sharing its APIs and bans scraping.
- **r6s-stats-api** (`github.com/hmes98318/r6s-stats-api`): a Node 24 client
  that drives Playwright/Chromium to fetch Ubisoft pages; it hits access
  challenges in a browser and is explicitly a browser-based scraper. Brittle,
  heavy for a FastAPI container and a ToS risk; not suitable here.
- **r6stats / R6Tab-style community APIs:** historically undocumented or
  shut down, with no stable published contract or SLA. Not suitable as a
  dependency for production notifications or overlays.

## Proposed integration (future, opt-in)

Do this only after the owner approves a provider and supplies credentials via
the deployment secret channel (not committed to the repo):

1. Add a `R6StatsProvider` interface in the app with a **stats.cc adapter**
   only; keep the rest of the app on provider-neutral DTOs (profile summary,
   ranked rank/season, operator stats, map stats, recent matches).
2. Add explicit admin-controlled player links (platform + provider id/username)
   on `Player`, plus cached snapshot tables with `fetched_at`, so pages and
   notifications never call the upstream API per request.
3. Run refreshes as a background job with conservative per-key cadence,
   exponential backoff on 429/5xx, timeouts, a kill switch and no retries for
   4xx. Respect published quotas and cache config/reference data.
4. Surface stats on profiles/overlays only with provider attribution and a
   clear "source: stats.cc / not affiliated with Ubisoft" note; keep all
   existing Vantage ratings as the source of truth for the ladder.
5. Add a mock provider and contract tests so CI never calls the live API, and
   document the required key only as an env var placeholder.

No scraping, no Ubisoft credential collection and no unapproved API keys are
part of this change.
