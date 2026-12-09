"""Regression tests for the audit fixes. Each test names the bug it pins down."""
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings

sys.path.insert(0, str(Path(__file__).parent))
from conftest import _make_session_cookie

ADMIN_DISCORD_ID = "1415420243836407878"


def _client_for(discord_id, username="Probe"):
    from main import app
    ac = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    ac.cookies.set("session", _make_session_cookie(settings.secret_key, {
        "user": {"id": discord_id, "username": username, "avatar": None, "is_admin": False}
    }))
    return ac


async def _csrf(client):
    return (await client.get("/api/csrf/token")).json()["csrf_token"]


async def _report_async(client, a, b, score_a=3, score_b=1):
    return await client.post("/api/matches", json={
        "format": "1v1",
        "team_a_player_names": [a],
        "team_b_player_names": [b],
        "score_a": score_a,
        "score_b": score_b,
    }, headers={"X-CSRF-Token": await _csrf(client)})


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


async def _rating(client, name):
    players = (await client.get("/api/players")).json()
    pid = next(p["id"] for p in players if p["username"] == name)
    detail = (await client.get(f"/api/players/{pid}")).json()
    return next(r for r in detail["ratings"] if r["format"] == "1v1")


class TestMatchCorrections:
    """Editing or deleting a scored match has to move the ladder with it."""

    async def test_score_correction_rescores_the_match(self, client, admin_headers, admin_allowlist):
        await _player(client, admin_headers, "cor-a")
        await _player(client, admin_headers, "cor-b")
        rep = await _report(client, admin_headers, "cor-a", "cor-b", 3, 1)
        assert rep.status_code == 200, rep.text
        match_id = rep.json()["match_id"]

        before = await _rating(client, "cor-a")
        assert before["elo"] > settings.starting_elo

        r = await client.patch(f"/api/admin/matches/{match_id}",
                               json={"score_a": 1, "score_b": 3, "winner": "b"}, headers=admin_headers)
        assert r.status_code == 200, r.text

        a = await _rating(client, "cor-a")
        b = await _rating(client, "cor-b")
        assert a["elo"] < settings.starting_elo, a
        assert b["elo"] > settings.starting_elo, b
        assert (a["wins"], a["losses"]) == (0, 1), a
        assert (b["wins"], b["losses"]) == (1, 0), b
        assert a["matches_played"] == 1 and b["matches_played"] == 1

    async def test_correction_rejects_inconsistent_winner(self, client, admin_headers, admin_allowlist):
        await _player(client, admin_headers, "cor-c")
        await _player(client, admin_headers, "cor-d")
        rep = await _report(client, admin_headers, "cor-c", "cor-d", 3, 1)
        match_id = rep.json()["match_id"]
        r = await client.patch(f"/api/admin/matches/{match_id}",
                               json={"score_a": 3, "score_b": 1, "winner": "b"}, headers=admin_headers)
        assert r.status_code == 400, r.text

    async def test_delete_withdraws_the_points(self, client, admin_headers, admin_allowlist):
        await _player(client, admin_headers, "del-a")
        await _player(client, admin_headers, "del-b")
        rep = await _report(client, admin_headers, "del-a", "del-b", 3, 1)
        match_id = rep.json()["match_id"]

        r = await client.delete(f"/api/admin/matches/{match_id}", headers=admin_headers)
        assert r.status_code == 200, r.text

        for name in ("del-a", "del-b"):
            rating = await _rating(client, name)
            assert rating["elo"] == settings.starting_elo, rating
            assert (rating["wins"], rating["losses"], rating["matches_played"]) == (0, 0, 0), rating


class TestDisputeReopen:
    async def test_reopening_and_reconfirming_applies_once(self, client, admin_headers, admin_allowlist):
        a = await _player(client, admin_headers, "dis-a")
        await _player(client, admin_headers, "dis-b")
        await client.patch(f"/api/players/{a['id']}", json={"discord_id": "910001"}, headers=admin_headers)

        reporter = _client_for("910001")
        try:
            rep = await _report_async(reporter, "dis-a", "dis-b", 3, 1)
            assert rep.status_code == 200, rep.text
            match_id = rep.json()["match_id"]
            assert rep.json()["status"] == "pending"
        finally:
            await reporter.aclose()

        confirm = await client.post(f"/api/matches/{match_id}/confirm", headers=admin_headers)
        assert confirm.status_code == 200, confirm.text
        once = await _rating(client, "dis-a")
        assert (once["wins"], once["matches_played"]) == (1, 1), once

        dispute = await client.post(f"/api/matches/{match_id}/dispute",
                                    json={"reason": "reopened"}, headers=admin_headers)
        assert dispute.status_code == 200, dispute.text
        withdrawn = await _rating(client, "dis-a")
        assert (withdrawn["wins"], withdrawn["matches_played"]) == (0, 0), withdrawn

        again = await client.post(f"/api/matches/{match_id}/confirm", headers=admin_headers)
        assert again.status_code == 200, again.text
        twice = await _rating(client, "dis-a")
        assert (twice["wins"], twice["matches_played"]) == (1, 1), twice
        # RD does not unscramble on reversal, so the swing is not bit-identical.
        assert twice["elo"] > settings.starting_elo, twice


class TestDuplicateAndConfirmation:
    async def test_reversed_sides_are_a_duplicate(self, client, admin_headers):
        await _player(client, admin_headers, "dup-a")
        await _player(client, admin_headers, "dup-b")
        first = await _report(client, admin_headers, "dup-a", "dup-b", 3, 1)
        assert first.status_code == 200, first.text
        second = await _report(client, admin_headers, "dup-b", "dup-a", 3, 1)
        assert second.status_code == 409, second.text

    async def test_only_the_opposing_side_confirms(self, client, admin_headers, admin_allowlist):
        cap = await _player(client, admin_headers, "conf-cap")
        mate = await _player(client, admin_headers, "conf-mate")
        opp1 = await _player(client, admin_headers, "conf-opp1")
        opp2 = await _player(client, admin_headers, "conf-opp2")
        for player, discord in ((cap, "920001"), (mate, "920002"), (opp1, "920003"), (opp2, "920004")):
            r = await client.patch(f"/api/players/{player['id']}", json={"discord_id": discord}, headers=admin_headers)
            assert r.status_code == 200, r.text

        reporter = _client_for("920001")
        try:
            rep = await reporter.post("/api/matches", json={
                "format": "2v2",
                "team_a_player_names": ["conf-cap", "conf-mate"],
                "team_b_player_names": ["conf-opp1", "conf-opp2"],
                "score_a": 5, "score_b": 2,
            }, headers={"X-CSRF-Token": await _csrf(reporter)})
            assert rep.status_code == 200, rep.text
            match_id = rep.json()["match_id"]
        finally:
            await reporter.aclose()

        mate = _client_for("920002")
        try:
            blocked = await mate.post(f"/api/matches/{match_id}/confirm",
                                      headers={"X-CSRF-Token": await _csrf(mate)})
            assert blocked.status_code == 403, blocked.text
        finally:
            await mate.aclose()

        opponent = _client_for("920003")
        try:
            allowed = await opponent.post(f"/api/matches/{match_id}/confirm",
                                          headers={"X-CSRF-Token": await _csrf(opponent)})
            assert allowed.status_code == 200, allowed.text
        finally:
            await opponent.aclose()


class TestPendingIsPrivate:
    async def test_activity_and_compare_ignore_pending(self, client, admin_headers):
        a = await _player(client, admin_headers, "pend-a")
        b = await _player(client, admin_headers, "pend-b")
        await client.patch(f"/api/players/{a['id']}", json={"discord_id": "930001"}, headers=admin_headers)

        reporter = _client_for("930001")
        try:
            rep = await _report_async(reporter, "pend-a", "pend-b", 4, 0)
            assert rep.json()["status"] == "pending"
            match_id = rep.json()["match_id"]
        finally:
            await reporter.aclose()

        feed = (await client.get("/api/activity")).json()
        assert all(item.get("match_id") != match_id for item in feed), feed

        cmp = (await client.get(f"/api/players/compare?player1={a['id']}&player2={b['id']}")).json()
        assert cmp["head_to_head"]["total_matches"] == 0, cmp["head_to_head"]


class TestResets:
    async def test_reset_leaderboard_restores_starting_rating(self, client, admin_headers, admin_allowlist):
        await _player(client, admin_headers, "res-a")
        await _player(client, admin_headers, "res-b")
        await _report(client, admin_headers, "res-a", "res-b", 3, 1)

        r = await client.post("/api/admin/reset-leaderboard", headers=admin_headers)
        assert r.status_code == 200, r.text
        for name in ("res-a", "res-b"):
            rating = await _rating(client, name)
            assert rating["elo"] == settings.starting_elo, rating
            assert rating["matches_played"] == 0, rating
            assert rating["rd"] == round(settings.starting_rd, 1), rating

    async def test_reset_stats_also_returns_the_opponent(self, client, admin_headers, admin_allowlist):
        a = await _player(client, admin_headers, "rs-a")
        await _player(client, admin_headers, "rs-b")
        await _report(client, admin_headers, "rs-a", "rs-b", 3, 1)

        r = await client.post(f"/api/admin/players/{a['id']}/reset-stats", headers=admin_headers)
        assert r.status_code == 200, r.text
        for name in ("rs-a", "rs-b"):
            rating = await _rating(client, name)
            assert rating["elo"] == settings.starting_elo, (name, rating)
            assert rating["matches_played"] == 0, (name, rating)
