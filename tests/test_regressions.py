"""Regression tests for the audit fixes. Each test names the bug it pins down."""
import pytest

from app.config import settings

ADMIN_DISCORD_ID = "1415420243836407878"


@pytest.fixture
def admin_allowlist(monkeypatch):
    monkeypatch.setattr(settings, "admin_discord_ids", [ADMIN_DISCORD_ID])


async def _player(client, headers, name):
    r = await client.post("/api/players", json={"username": name}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _report(client, headers, a, b, score_a=3, score_b=1, fmt="1v1"):
    return await client.post("/api/matches", json={
        "format": fmt,
        "team_a_player_names": [a],
        "team_b_player_names": [b],
        "score_a": score_a,
        "score_b": score_b,
    }, headers=headers)


class TestAdminAuditWrites:
    """The audit target column is VARCHAR; UUID path params used to 500."""

    async def test_elo_adjustment(self, client, admin_headers, admin_allowlist):
        p = await _player(client, admin_headers, "audit-a")
        r = await client.post(f"/api/admin/players/{p['id']}/adjust-elo",
                              json={"amount": 50, "reason": "test"}, headers=admin_headers)
        assert r.status_code == 200, r.text
        assert r.json()["new_elo"] == settings.starting_elo + 50

        log = await client.get("/api/admin/audit-log")
        entries = [e for e in log.json() if e["action"] == "elo_adjustment"]
        assert entries and entries[0]["target_id"] == p["id"]

    async def test_ban_and_admin_toggles(self, client, admin_headers, admin_allowlist):
        p = await _player(client, admin_headers, "audit-b")
        ban = await client.post(f"/api/admin/players/{p['id']}/toggle-ban", headers=admin_headers)
        assert ban.status_code == 200, ban.text
        assert ban.json()["is_banned"] is True

        promote = await client.post(f"/api/admin/players/{p['id']}/toggle-admin", headers=admin_headers)
        assert promote.status_code == 200, promote.text
        assert promote.json()["is_admin"] is True

        reset = await client.post(f"/api/admin/players/{p['id']}/reset-stats", headers=admin_headers)
        assert reset.status_code == 200, reset.text


class TestReportedPlayerIdentity:
    """Typing a new name used to attach the reporter's Discord id to it."""

    async def test_new_names_do_not_claim_the_reporter_account(self, client, admin_headers):
        first = await _report(client, admin_headers, "ghost-one", "ghost-two")
        assert first.status_code == 200, first.text

        players = (await client.get("/api/players")).json()
        ghosts = [p for p in players if p["username"].startswith("ghost-")]
        assert len(ghosts) == 2
        assert all(p["discord_id"] is None for p in ghosts), ghosts

        # The reporter is still able to report again (no ambiguous discord_id).
        second = await _report(client, admin_headers, "ghost-one", "ghost-two", 2, 0)
        assert second.status_code == 200, second.text


class TestAvatarUrl:
    async def test_valid_url_is_stored(self, client, admin_headers):
        p = await _player(client, admin_headers, "avatar-ok")
        r = await client.post(f"/api/players/{p['id']}/avatar",
                              json={"url": "https://cdn.example.com/a.png"}, headers=admin_headers)
        assert r.status_code == 200, r.text
        assert r.json()["avatar_url"] == "https://cdn.example.com/a.png"

    async def test_attribute_breaking_url_is_rejected(self, client, admin_headers):
        p = await _player(client, admin_headers, "avatar-bad")
        for url in ('https://x/a.png" onerror="alert(1)', "https://x/a b.png", "javascript:alert(1)"):
            r = await client.post(f"/api/players/{p['id']}/avatar", json={"url": url}, headers=admin_headers)
            assert r.status_code == 400, (url, r.status_code, r.text)


class TestRankFilter:
    async def test_band_edges_and_case(self, client, admin_headers, admin_allowlist):
        for name, target in (("bronze-v", 450), ("silver-v", 950), ("gold-v", 1450)):
            p = await _player(client, admin_headers, name)
            delta = target - settings.starting_elo
            r = await client.post(f"/api/admin/players/{p['id']}/adjust-elo",
                                  json={"amount": delta, "reason": "band test"}, headers=admin_headers)
            assert r.status_code == 200, r.text
            assert r.json()["new_elo"] == target

        bronze = (await client.get("/api/leaderboard/1v1?rank=Bronze")).json()
        assert [e["elo"] for e in bronze] == [450]

        silver = (await client.get("/api/leaderboard/1v1?rank=Silver")).json()
        assert [e["elo"] for e in silver] == [950]

        lower = (await client.get("/api/leaderboard/1v1?rank=bronze")).json()
        assert [e["elo"] for e in lower] == [450]
