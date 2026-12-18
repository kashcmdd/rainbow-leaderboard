"""Regression tests for the audit fixes. Each test names the bug it pins down."""
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings

sys.path.insert(0, str(Path(__file__).parent))
from conftest import _make_session_cookie

ADMIN_DISCORD_ID = "1415420243836407878"


def _client_for(discord_id, username="Probe", is_admin=False):
    from main import app
    ac = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    ac.cookies.set("session", _make_session_cookie(settings.secret_key, {
        "user": {"id": discord_id, "username": username, "avatar": None, "is_admin": is_admin}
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
        url = "https://cdn.discordapp.com/avatars/1/abc.png"
        r = await client.post(f"/api/players/{p['id']}/avatar",
                              json={"url": url}, headers=admin_headers)
        assert r.status_code == 200, r.text
        assert r.json()["avatar_url"] == url

    async def test_external_host_is_rejected(self, client, admin_headers):
        p = await _player(client, admin_headers, "avatar-host")
        for url in ("https://cdn.example.com/a.png", "https://example.test/a.png", "http://cdn.discordapp.com/a.png"):
            r = await client.post(f"/api/players/{p['id']}/avatar", json={"url": url}, headers=admin_headers)
            assert r.status_code == 400, (url, r.status_code, r.text)

    async def test_attribute_breaking_url_is_rejected(self, client, admin_headers):
        p = await _player(client, admin_headers, "avatar-bad")
        for url in ('https://x/a.png" onerror="alert(1)', "https://x/a b.png", "javascript:alert(1)"):
            r = await client.post(f"/api/players/{p['id']}/avatar", json={"url": url}, headers=admin_headers)
            assert r.status_code == 400, (url, r.status_code, r.text)


class TestRankFilter:
    async def test_band_edges_and_case(self, client, admin_headers, admin_allowlist):
        for name, target in (("bronze-v", 450), ("silver-v", 950), ("gold-v", 1450)):
            p = await _player(client, admin_headers, name)
            # Unplayed accounts are hidden from the standings.
            assert (await client.patch(f"/api/players/{p['id']}", json={"wins": 1}, headers=admin_headers)).status_code == 200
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


async def _start_tournament(client, admin_headers, name, player_names):
    t = await client.post("/api/tournaments", json={"name": name, "format": "1v1"}, headers=admin_headers)
    assert t.status_code == 200, t.text
    tid = t.json()["id"]
    ids = [(await _player(client, admin_headers, n))["id"] for n in player_names]
    r = await client.post(f"/api/tournaments/{tid}/add-players", json={"player_ids": ids}, headers=admin_headers)
    assert r.status_code == 200, r.text
    r = await client.post(f"/api/tournaments/{tid}/start", headers=admin_headers)
    assert r.status_code == 200, r.text
    return tid


class TestTournaments:
    async def test_unplayed_bracket_is_not_a_public_match(self, client, admin_headers, admin_allowlist):
        await _start_tournament(client, admin_headers, "Silent Cup", [f"sil{i}" for i in range(4)])
        assert (await client.get("/api/matches")).json() == []

    async def test_bye_bracket_advances_the_only_real_match(self, client, admin_headers, admin_allowlist):
        tid = await _start_tournament(client, admin_headers, "Bye Cup", [f"bye{i}" for i in range(5)])
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        round1 = [m for m in detail["matches"] if m["round"] == 1]
        assert len(round1) == 1, round1

        r = await client.post(f"/api/tournaments/{tid}/report-match",
                              json={"match_id": round1[0]["id"], "score_a": 13, "score_b": 7},
                              headers=admin_headers)
        assert r.status_code == 200, r.text

        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        played = next(m for m in detail["matches"] if m["round"] == 1)
        assert played["winner_name"]
        second_round = [m for m in detail["matches"] if m["round"] == 2]
        slots = {second_round[0]["team_a_name"], second_round[0]["team_b_name"],
                 second_round[1]["team_a_name"], second_round[1]["team_b_name"]}
        assert played["winner_name"] in slots, (played, second_round)
        assert "TBD" not in (second_round[1]["team_a_name"], second_round[1]["team_b_name"])

        public = (await client.get("/api/matches")).json()
        assert len(public) == 1 and public[0]["status"] == "confirmed", public

    async def test_tournament_result_moves_the_rating(self, client, admin_headers, admin_allowlist):
        tid = await _start_tournament(client, admin_headers, "Rated Cup", [f"rate{i}" for i in range(4)])
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        match = next(m for m in detail["matches"] if m["round"] == 1)
        r = await client.post(f"/api/tournaments/{tid}/report-match",
                              json={"match_id": match["id"], "score_a": 13, "score_b": 2},
                              headers=admin_headers)
        assert r.status_code == 200, r.text
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        winner = next(m for m in detail["matches"] if m["round"] == 1)["winner_name"]
        rating = await _rating(client, winner)
        assert rating["matches_played"] == 1, rating
        assert rating["elo"] > settings.starting_elo, rating

    async def test_correcting_a_result_moves_the_advanced_team(self, client, admin_headers, admin_allowlist):
        tid = await _start_tournament(client, admin_headers, "Correction Cup", [f"cor{i}" for i in range(4)])
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        match = next(m for m in detail["matches"] if m["round"] == 1 and m["position"] == 0)

        assert (await client.post(f"/api/tournaments/{tid}/report-match",
                                  json={"match_id": match["id"], "score_a": 13, "score_b": 5},
                                  headers=admin_headers)).status_code == 200
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        first_winner = next(m for m in detail["matches"] if m["id"] == match["id"])["winner_name"]
        final = next(m for m in detail["matches"] if m["round"] == 2)
        assert final["team_a_name"] == first_winner, final

        assert (await client.post(f"/api/tournaments/{tid}/report-match",
                                  json={"match_id": match["id"], "score_a": 5, "score_b": 13},
                                  headers=admin_headers)).status_code == 200
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        new_winner = next(m for m in detail["matches"] if m["id"] == match["id"])["winner_name"]
        assert new_winner != first_winner
        final = next(m for m in detail["matches"] if m["round"] == 2)
        assert final["team_a_name"] == new_winner, final

    async def test_deleting_a_tournament_clears_its_matches_and_points(self, client, admin_headers, admin_allowlist):
        tid = await _start_tournament(client, admin_headers, "Doomed Cup", [f"doom{i}" for i in range(4)])
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        match = next(m for m in detail["matches"] if m["round"] == 1)
        await client.post(f"/api/tournaments/{tid}/report-match",
                          json={"match_id": match["id"], "score_a": 13, "score_b": 0}, headers=admin_headers)
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        winner = next(m for m in detail["matches"] if m["id"] == match["id"])["winner_name"]
        assert (await _rating(client, winner))["matches_played"] == 1

        r = await client.delete(f"/api/tournaments/{tid}", headers=admin_headers)
        assert r.status_code == 200, r.text
        assert (await client.get("/api/matches")).json() == []
        assert (await _rating(client, winner))["matches_played"] == 0


class TestTeamRosterGuard:
    async def test_roster_cannot_change_while_a_match_is_pending(self, client, admin_headers, admin_allowlist):
        cap = await _player(client, admin_headers, "rg-cap")
        mate = await _player(client, admin_headers, "rg-mate")
        opp1 = await _player(client, admin_headers, "rg-opp1")
        opp2 = await _player(client, admin_headers, "rg-opp2")
        for player, discord in ((cap, "940001"), (mate, "940002"), (opp1, "940003"), (opp2, "940004")):
            await client.patch(f"/api/players/{player['id']}", json={"discord_id": discord}, headers=admin_headers)

        team = await client.post("/api/teams", json={
            "format": "2v2",
            "name": "Roster Guard",
            "player_ids": [cap["id"], mate["id"]],
        }, headers=admin_headers)
        assert team.status_code == 200, team.text
        team_id = team.json()["id"]

        reporter = _client_for("940001", "rg-cap")
        try:
            rep = await reporter.post("/api/matches", json={
                "format": "2v2",
                "team_a_player_names": ["rg-cap", "rg-mate"],
                "team_b_player_names": ["rg-opp1", "rg-opp2"],
                "score_a": 5, "score_b": 2,
            }, headers={"X-CSRF-Token": await _csrf(reporter)})
            assert rep.status_code == 200, rep.text
            assert rep.json()["status"] == "pending"
        finally:
            await reporter.aclose()

        blocked = await client.patch(f"/api/teams/{team_id}",
                                     json={"player_ids": [cap["id"], opp1["id"]]}, headers=admin_headers)
        assert blocked.status_code == 409, blocked.text

        # A no-op roster update is still allowed.
        same = await client.patch(f"/api/teams/{team_id}",
                                  json={"player_ids": [cap["id"], mate["id"]]}, headers=admin_headers)
        assert same.status_code == 200, same.text


class TestImport:
    async def test_bad_rows_do_not_abort_the_file(self, client, admin_headers, admin_allowlist):
        csv = "username\nimport-a\n" + ("x" * 70) + "\nimport-a\n"
        r = await client.post(
            "/api/admin/players/import",
            files={"file": ("players.csv", csv, "text/csv")},
            headers={"X-CSRF-Token": admin_headers["X-CSRF-Token"]},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["created"] == 1, body
        assert body["skipped"] == 1, body
        assert body["errors"], body


class TestTournamentCorrectionGuard:
    async def test_cannot_change_a_semifinal_after_the_final(self, client, admin_headers, admin_allowlist):
        tid = await _start_tournament(client, admin_headers, "Late Cup", [f"late{i}" for i in range(4)])
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        semis = [m for m in detail["matches"] if m["round"] == 1]
        final = next(m for m in detail["matches"] if m["round"] == 2)

        for semi in semis:
            r = await client.post(f"/api/tournaments/{tid}/report-match",
                                  json={"match_id": semi["id"], "score_a": 13, "score_b": 4},
                                  headers=admin_headers)
            assert r.status_code == 200, r.text

        r = await client.post(f"/api/tournaments/{tid}/report-match",
                              json={"match_id": final["id"], "score_a": 13, "score_b": 9},
                              headers=admin_headers)
        assert r.status_code == 200, r.text
        assert r.status_code == 200
        # The tournament is complete now; reopening an earlier round is refused.
        blocked = await client.post(f"/api/tournaments/{tid}/report-match",
                                    json={"match_id": semis[0]["id"], "score_a": 4, "score_b": 13},
                                    headers=admin_headers)
        assert blocked.status_code in (400, 409), blocked.text


class TestApiDocs:
    async def test_swagger_ui_is_self_hosted(self, anon_client):
        r = await anon_client.get("/docs")
        assert r.status_code == 200, r.text
        body = r.text
        assert "/static/swagger/swagger-ui-bundle.js" in body
        assert "/static/swagger/swagger-ui.css" in body
        assert "/static/favicon.svg" in body
        assert "cdn.jsdelivr.net" not in body
        assert "fastapi.tiangolo.com" not in body

    async def test_redoc_is_self_hosted(self, anon_client):
        r = await anon_client.get("/redoc")
        assert r.status_code == 200, r.text
        assert "/static/swagger/redoc.standalone.js" in r.text
        assert "cdn.jsdelivr.net" not in r.text

    async def test_docs_use_the_site_theme(self, anon_client):
        for path in ("/docs", "/redoc"):
            r = await anon_client.get(path)
            assert r.status_code == 200, path
            assert "/static/swagger/vantage-docs.css" in r.text, path
            assert "fonts.googleapis.com/css2" in r.text, path
        assert (await anon_client.get("/static/swagger/vantage-docs.css")).status_code == 200
        assert "theme=" in (await anon_client.get("/redoc")).text

    async def test_docs_assets_are_served(self, anon_client):
        js = await anon_client.get("/static/swagger/swagger-ui-bundle.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        assert (await anon_client.get("/static/favicon.svg")).status_code == 200


class TestDocsCsp:
    async def test_csp_allows_the_redoc_search_worker(self, anon_client):
        r = await anon_client.get("/docs")
        csp = r.headers["content-security-policy"]
        assert "worker-src 'self' blob:" in csp, csp
        assert "script-src 'self'" in csp


PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c63f8cfc0f01f00050001ff89993d1d0000000049454e44ae426082"
)


class TestDeploymentDetails:
    async def test_avatar_upload_url_is_host_agnostic(self, client, admin_headers):
        p = await _player(client, admin_headers, "avatar-origin")
        r = await client.post(
            f"/api/players/{p['id']}/avatar",
            files={"file": ("a.png", PNG, "image/png")},
            headers={"X-CSRF-Token": admin_headers["X-CSRF-Token"]},
        )
        assert r.status_code == 200, r.text
        url = r.json()["avatar_url"]
        assert url.startswith("/static/avatars/") and url.endswith(".png"), url

    async def test_rate_limit_keys_on_the_forwarded_client(self, anon_client):
        first = {"X-Forwarded-For": "203.0.113.9"}
        for _ in range(20):
            assert (await anon_client.get("/auth/discord", headers=first)).status_code == 302
        assert (await anon_client.get("/auth/discord", headers=first)).status_code == 429
        other = {"X-Forwarded-For": "203.0.113.10"}
        assert (await anon_client.get("/auth/discord", headers=other)).status_code == 302

    async def test_login_page_reports_missing_oauth(self, anon_client, monkeypatch):
        monkeypatch.setattr(settings, "discord_client_id", "")
        monkeypatch.setattr(settings, "discord_client_secret", "")
        page = await anon_client.get("/auth/login")
        assert "Sign-in is not configured" in page.text
        assert "/auth/discord" not in page.text
        redirect = await anon_client.get("/auth/discord")
        assert redirect.status_code == 302
        assert "error=not_configured" in redirect.headers["location"]

        monkeypatch.setattr(settings, "discord_client_id", "1234")
        monkeypatch.setattr(settings, "discord_client_secret", "secret")
        page = await anon_client.get("/auth/login")
        assert "Sign in with Discord" in page.text
        redirect = await anon_client.get("/auth/discord")
        assert redirect.status_code == 302
        assert redirect.headers["location"].startswith("https://discord.com/oauth2/authorize?")

    async def test_season_standings_skip_players_who_never_played(self, client, admin_headers, admin_allowlist):
        await _player(client, admin_headers, "sea-a")
        await _player(client, admin_headers, "sea-b")
        await _player(client, admin_headers, "sea-c")
        assert (await _report(client, admin_headers, "sea-a", "sea-b", 3, 1)).status_code == 200

        r = await client.post("/api/admin/close-season", json={"name": "Probe Season"}, headers=admin_headers)
        assert r.status_code == 200, r.text

        seasons = (await client.get("/api/leaderboard/seasons/list")).json()
        archived = next(s for s in seasons if s["name"] == "Probe Season")
        assert archived["status"] == "archived"
        detail = (await client.get(f"/api/leaderboard/seasons/{archived['id']}")).json()
        assert {s["player_name"] for s in detail["standings"]} == {"sea-a", "sea-b"}

        for name in ("sea-a", "sea-b", "sea-c"):
            rating = await _rating(client, name)
            assert rating["elo"] == settings.starting_elo, (name, rating)
            assert rating["matches_played"] == 0


class TestQueryValidation:
    async def test_bad_match_filters_answer_4xx(self, anon_client):
        assert (await anon_client.get("/api/matches?limit=-1")).status_code == 422
        assert (await anon_client.get("/api/matches?limit=0")).status_code == 422
        assert (await anon_client.get("/api/matches?date_from=nope")).status_code == 400
        assert (await anon_client.get("/api/matches?date_to=2026-13-45")).status_code == 400
        assert (await anon_client.get("/api/matches?limit=1")).status_code == 200

    async def test_date_filter_includes_today(self, client, admin_headers):
        from datetime import datetime, timezone

        await _player(client, admin_headers, "date-a")
        await _player(client, admin_headers, "date-b")
        assert (await _report(client, admin_headers, "date-a", "date-b", 3, 1)).status_code == 200
        today = datetime.now(timezone.utc).date().isoformat()
        rows = (await client.get(f"/api/matches?date_from={today}&date_to={today}")).json()
        assert len(rows) == 1, rows


class TestAdminTrust:
    async def test_stale_flag_does_not_grant_admin(self, client, admin_headers, admin_allowlist):
        p = await _player(client, admin_headers, "stale-admin")
        stale = _client_for("950001", "StaleAdmin", is_admin=True)
        try:
            token = await _csrf(stale)
            r = await stale.post(f"/api/admin/players/{p['id']}/adjust-elo",
                                 json={"amount": 5, "reason": "stale"},
                                 headers={"X-CSRF-Token": token})
            assert r.status_code == 403, r.text
            r = await stale.post(f"/api/players/{p['id']}/avatar",
                                 json={"url": "https://example.test/a.png"},
                                 headers={"X-CSRF-Token": token})
            assert r.status_code == 403, r.text
        finally:
            await stale.aclose()

    async def test_database_promotion_works_without_the_flag(self, client, admin_headers, admin_allowlist):
        p = await _player(client, admin_headers, "promoted")
        r = await client.patch(f"/api/players/{p['id']}", json={"discord_id": "950002"}, headers=admin_headers)
        assert r.status_code == 200, r.text
        r = await client.post(f"/api/admin/players/{p['id']}/toggle-admin", headers=admin_headers)
        assert r.status_code == 200 and r.json()["is_admin"] is True, r.text

        promoted = _client_for("950002", "promoted")  # cookie still says is_admin False
        try:
            r = await promoted.post(f"/api/admin/players/{p['id']}/adjust-elo",
                                    json={"amount": 5, "reason": "db admin"},
                                    headers={"X-CSRF-Token": await _csrf(promoted)})
            assert r.status_code == 200, r.text
        finally:
            await promoted.aclose()


class TestDiscordIdPrivacy:
    async def test_public_endpoints_hide_the_discord_id(self, client, admin_headers, admin_allowlist, anon_client):
        p = await _player(client, admin_headers, "id-probe")
        r = await client.patch(f"/api/players/{p['id']}", json={"discord_id": "960001"}, headers=admin_headers)
        assert r.status_code == 200

        public = (await anon_client.get("/api/players")).json()
        assert all(row["discord_id"] is None for row in public), public

        detail = (await anon_client.get(f"/api/players/{p['id']}")).json()
        assert "discord_id" not in detail
        assert detail["discord_linked"] is True

        cmp = (await anon_client.get(f"/api/players/compare?player1={p['id']}&player2={p['id']}")).json()
        assert "discord_id" not in cmp["player1"]

        admin_list = (await client.get("/api/players")).json()
        assert next(row for row in admin_list if row["id"] == p["id"])["discord_id"] == "960001"


class TestApiMetadata:
    async def test_openapi_carries_version_description_and_tags(self, anon_client):
        spec = (await anon_client.get("/openapi.json")).json()
        assert spec["info"]["version"] == "1.0.0"
        assert "Glicko-2" in spec["info"]["description"]
        assert spec["info"]["license"]["name"] == "MIT"
        tags = {tag["name"] for tag in spec.get("tags", [])}
        assert {"players", "matches", "leaderboard", "admin"} <= tags

    async def test_hsts_only_when_cookies_are_secure(self, anon_client, monkeypatch):
        assert "strict-transport-security" not in (await anon_client.get("/healthz")).headers
        monkeypatch.setattr(settings, "cookie_secure", True)
        r = await anon_client.get("/healthz")
        assert "max-age=31536000" in r.headers["strict-transport-security"]


class TestTournamentReopen:
    async def test_completed_tournament_can_be_reopened_and_corrected(self, client, admin_headers, admin_allowlist):
        tid = await _start_tournament(client, admin_headers, "Reopen Cup", [f"reo{i}" for i in range(4)])
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        for semi in [m for m in detail["matches"] if m["round"] == 1]:
            r = await client.post(f"/api/tournaments/{tid}/report-match",
                                  json={"match_id": semi["id"], "score_a": 13, "score_b": 4},
                                  headers=admin_headers)
            assert r.status_code == 200, r.text

        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        final = next(m for m in detail["matches"] if m["round"] == 2)
        r = await client.post(f"/api/tournaments/{tid}/report-match",
                              json={"match_id": final["id"], "score_a": 13, "score_b": 5},
                              headers=admin_headers)
        assert r.status_code == 200, r.text
        assert (await client.get(f"/api/tournaments/{tid}")).json()["status"] == "completed"

        reopen = await client.post(f"/api/tournaments/{tid}/reopen", headers=admin_headers)
        assert reopen.status_code == 200, reopen.text
        assert (await client.get(f"/api/tournaments/{tid}")).json()["status"] == "active"

        fix = await client.post(f"/api/tournaments/{tid}/report-match",
                                json={"match_id": final["id"], "score_a": 5, "score_b": 13},
                                headers=admin_headers)
        assert fix.status_code == 200, fix.text
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        assert detail["status"] == "completed"
        assert next(m for m in detail["matches"] if m["id"] == final["id"])["winner_name"] == final["team_b_name"]


class TestSeasonStart:
    async def test_start_a_season_once(self, client, admin_headers, admin_allowlist):
        r = await client.post("/api/admin/seasons",
                              json={"name": "Season 1", "length_days": 60}, headers=admin_headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "active" and body["name"] == "Season 1"

        seasons = (await client.get("/api/admin/seasons")).json()
        active = [s for s in seasons if s["status"] == "active"]
        assert [s["name"] for s in active] == ["Season 1"]

        again = await client.post("/api/admin/seasons",
                                  json={"name": "Season 2", "length_days": 60}, headers=admin_headers)
        assert again.status_code == 409, again.text

    async def test_season_length_is_validated(self, client, admin_headers, admin_allowlist):
        for days in (0, -5, 99999):
            r = await client.post("/api/admin/seasons",
                                  json={"name": "Bad", "length_days": days}, headers=admin_headers)
            assert r.status_code == 400, (days, r.text)


class TestRankIcons:
    async def test_every_rank_has_its_icon(self, anon_client):
        from app.ranks import RANKS, TOP_RANKS

        icons = Path(__file__).resolve().parent.parent / "app" / "static" / "rank-icons"
        names = [n for n, _, _ in RANKS] + [n for n, _ in TOP_RANKS]
        missing = [n for n in names if not (icons / (n.lower().replace(" ", "_") + ".png")).is_file()]
        assert missing == [], missing
        assert (await anon_client.get("/static/rank-icons/top_1.png")).status_code == 200

    async def test_ratings_page_icons_exist(self, anon_client):
        import re

        page = await anon_client.get("/ratings")
        assert page.status_code == 200
        icons = Path(__file__).resolve().parent.parent / "app" / "static" / "rank-icons"
        refs = set(re.findall(r"rank-icons/([a-z0-9_]+\.png)", page.text))
        assert refs, "ratings page references no rank icons"
        missing = sorted(r for r in refs if not (icons / r).is_file())
        assert missing == [], missing


async def _link(client, headers, player, discord):
    r = await client.patch(f"/api/players/{player['id']}", json={"discord_id": discord}, headers=headers)
    assert r.status_code == 200, r.text


class TestAdminMatchFilters:
    async def test_admin_match_status_filters(self, client, admin_headers, admin_allowlist):
        a = await _player(client, admin_headers, "flt-a")
        await _player(client, admin_headers, "flt-b")
        await _link(client, admin_headers, a, "970001")
        confirmed = await _report(client, admin_headers, "flt-a", "flt-b", 3, 1)
        assert confirmed.status_code == 200
        reporter = _client_for("970001", "flt-a")
        try:
            pending = await _report_async(reporter, "flt-a", "flt-b", 2, 0)
            assert pending.status_code == 200 and pending.json()["status"] == "pending"
        finally:
            await reporter.aclose()

        open_rows = (await client.get("/api/admin/matches?status=open")).json()
        assert len(open_rows) == 1 and open_rows[0]["status"] == "pending", open_rows
        assert open_rows[0]["reported_by_name"] == "flt-a"
        conf_rows = (await client.get("/api/admin/matches?status=confirmed")).json()
        assert len(conf_rows) == 1 and conf_rows[0]["status"] == "confirmed", conf_rows
        by_player = (await client.get(f"/api/admin/matches?player_id={a['id']}")).json()
        assert len(by_player) == 2
        assert (await client.get("/api/admin/matches?status=bogus")).status_code == 400
        assert (await client.get("/api/admin/matches?date_from=nope")).status_code == 400


class TestPendingForMe:
    async def test_opponent_sees_pending_and_confirms(self, client, admin_headers, admin_allowlist):
        a = await _player(client, admin_headers, "pnd-a")
        b = await _player(client, admin_headers, "pnd-b")
        await _link(client, admin_headers, a, "971001")
        await _link(client, admin_headers, b, "971002")
        reporter = _client_for("971001", "pnd-a")
        try:
            rep = await _report_async(reporter, "pnd-a", "pnd-b", 3, 0)
            assert rep.status_code == 200 and rep.json()["status"] == "pending", rep.text
            match_id = rep.json()["match_id"]
            assert (await reporter.get("/api/matches/pending")).json()["matches"] == []
        finally:
            await reporter.aclose()

        opponent = _client_for("971002", "pnd-b")
        try:
            listed = (await opponent.get("/api/matches/pending")).json()["matches"]
            assert [m["id"] for m in listed] == [match_id], listed
            token = await _csrf(opponent)
            conf = await opponent.post(f"/api/matches/{match_id}/confirm", headers={"X-CSRF-Token": token})
            assert conf.status_code == 200, conf.text
            assert (await opponent.get("/api/matches/pending")).json()["matches"] == []
        finally:
            await opponent.aclose()


class TestPlayerMerge:
    async def test_admin_merge_moves_records_and_discord_link(self, client, admin_headers, admin_allowlist):
        target = await _player(client, admin_headers, "merge-keep")
        source = await _player(client, admin_headers, "merge-dup")
        await _player(client, admin_headers, "merge-opp")
        r = await client.patch(f"/api/players/{source['id']}",
                               json={"discord_id": "972001", "wins": 3, "losses": 1, "elo": 700},
                               headers=admin_headers)
        assert r.status_code == 200
        rep = await _report(client, admin_headers, "merge-dup", "merge-opp", 3, 1)
        assert rep.status_code == 200, rep.text

        r = await client.post(f"/api/admin/players/{target['id']}/merge",
                              json={"source_id": source["id"]}, headers=admin_headers)
        assert r.status_code == 200, r.text
        players = (await client.get("/api/players")).json()
        assert {p["username"] for p in players} == {"merge-keep", "merge-opp"}, players
        kept = next(p for p in players if p["id"] == target["id"])
        assert kept["discord_id"] == "972001"
        detail = (await client.get(f"/api/players/{target['id']}")).json()
        r1 = next(x for x in detail["ratings"] if x["format"] == "1v1")
        assert r1["wins"] >= 1 and r1["matches_played"] >= 1, r1

        d = await client.delete(f"/api/players/{target['id']}", headers=admin_headers)
        assert d.status_code == 200, d.text


class TestClaimExistingPlayer:
    async def test_claim_requires_admin_approval_and_keeps_history(self, client, admin_headers, admin_allowlist):
        existing = await _player(client, admin_headers, "claim-keep")
        r = await client.post(f"/api/admin/players/{existing['id']}/adjust-elo",
                              json={"amount": 50, "reason": "seed"}, headers=admin_headers)
        assert r.status_code == 200, r.text
        placeholder = await _player(client, admin_headers, "claim-keep-2")
        await _link(client, admin_headers, placeholder, "973001")

        from main import app
        ac = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        ac.cookies.set("session", _make_session_cookie(settings.secret_key, {
            "user": {"id": "973001", "username": "claim-keep-2", "avatar": None, "is_admin": False},
        }))
        try:
            token = await _csrf(ac)
            r = await ac.post(f"/api/players/{existing['id']}/claim-request",
                              headers={"X-CSRF-Token": token})
            assert r.status_code == 200, r.text
            assert r.json()["status"] == "pending"
            request_id = r.json()["request_id"]

            # Nothing changes until an admin approves: no automatic takeover.
            players = (await client.get("/api/players")).json()
            assert {p["username"] for p in players} == {"claim-keep", "claim-keep-2"}, players

            # Non-admins cannot approve their own claim.
            assert (await ac.post(f"/api/admin/claim-requests/{request_id}/approve",
                                  headers={"X-CSRF-Token": token})).status_code == 403

            pending = (await client.get("/api/admin/claim-requests")).json()
            assert [c["id"] for c in pending] == [request_id]

            approve = await client.post(f"/api/admin/claim-requests/{request_id}/approve", headers=admin_headers)
            assert approve.status_code == 200, approve.text

            players = (await client.get("/api/players")).json()
            assert {p["username"] for p in players} == {"claim-keep"}, players
            assert players[0]["discord_id"] == "973001"
            detail = (await client.get(f"/api/players/{existing['id']}")).json()
            rating = next(x for x in detail["ratings"] if x["format"] == "1v1")
            assert rating["elo"] == 550, rating

            prof = await ac.get("/profile")
            assert prof.status_code == 302 and prof.headers["location"].endswith(f"/player/{existing['id']}")
        finally:
            await ac.aclose()


class TestReportRoster:
    async def test_non_admin_cannot_create_players_by_typing_names(self, client, admin_headers, admin_allowlist):
        a = await _player(client, admin_headers, "ros-a")
        await _player(client, admin_headers, "ros-b")
        await _link(client, admin_headers, a, "975001")
        reporter = _client_for("975001", "ros-a")
        try:
            token = await _csrf(reporter)
            r = await reporter.post("/api/matches", json={
                "format": "1v1", "team_a_player_names": ["ros-a"], "team_b_player_names": ["made-up-name"],
                "score_a": 3, "score_b": 0,
            }, headers={"X-CSRF-Token": token})
            assert r.status_code == 404, r.text
        finally:
            await reporter.aclose()
        names = {p["username"] for p in (await client.get("/api/players")).json()}
        assert "made-up-name" not in names

        r = await _report(client, admin_headers, "ros-a", "brand-new", 3, 0)
        assert r.status_code == 200, r.text
        names = {p["username"] for p in (await client.get("/api/players")).json()}
        assert "brand-new" in names


class TestOwnershipFlag:
    async def test_profile_reports_owner_only_to_the_owner(self, client, admin_headers, admin_allowlist, anon_client):
        p = await _player(client, admin_headers, "own-a")
        await _link(client, admin_headers, p, "976001")
        owner = _client_for("976001", "own-a")
        try:
            mine = (await owner.get(f"/api/players/{p['id']}")).json()
            assert mine["is_owner"] is True
        finally:
            await owner.aclose()
        assert (await anon_client.get(f"/api/players/{p['id']}")).json()["is_owner"] is False
        other = _client_for("976002", "someone")
        try:
            assert (await other.get(f"/api/players/{p['id']}")).json()["is_owner"] is False
        finally:
            await other.aclose()


class TestImportColumns:
    async def test_import_elo_and_discord_columns(self, client, admin_headers, admin_allowlist):
        csv_text = "username,elo,discord_id\nimp-a,1234,974001\nimp-b,notanumber,\nimp-c\n"
        r = await client.post(
            "/api/admin/players/import",
            files={"file": ("players.csv", csv_text, "text/csv")},
            headers={"X-CSRF-Token": admin_headers["X-CSRF-Token"]},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["created"] == 2 and body["skipped"] == 0 and len(body["errors"]) == 1, body
        players = {p["username"]: p for p in (await client.get("/api/players")).json()}
        assert players["imp-a"]["discord_id"] == "974001"
        assert players["imp-c"]["discord_id"] is None
        a = (await client.get(f"/api/players/{players['imp-a']['id']}")).json()
        assert next(x for x in a["ratings"] if x["format"] == "1v1")["elo"] == 1234
        c = (await client.get(f"/api/players/{players['imp-c']['id']}")).json()
        assert next(x for x in c["ratings"] if x["format"] == "1v1")["elo"] == settings.starting_elo


class TestOAuthOrigins:
    async def _authorize(self, anon_client, monkeypatch, host, proto="https"):
        from urllib.parse import parse_qs, urlparse

        monkeypatch.setattr(settings, "discord_client_id", "1234")
        monkeypatch.setattr(settings, "discord_client_secret", "secret")
        monkeypatch.setattr(settings, "discord_redirect_uri", "https://nitro.example:8457/auth/callback")
        monkeypatch.setattr(settings, "public_base_url", "https://vantage.nitrocmd.app")
        r = await anon_client.get("/auth/discord", headers={"Host": host, "X-Forwarded-Proto": proto})
        assert r.status_code == 302, r.text
        query = parse_qs(urlparse(r.headers["location"]).query)
        return query, r

    async def test_authorize_picks_callback_for_the_request_origin(self, anon_client, monkeypatch):
        query, _ = await self._authorize(anon_client, monkeypatch, "vantage.nitrocmd.app")
        assert query["redirect_uri"] == ["https://vantage.nitrocmd.app/auth/callback"]

        query, _ = await self._authorize(anon_client, monkeypatch, "nitro.example:8457")
        assert query["redirect_uri"] == ["https://nitro.example:8457/auth/callback"]

        # An unexpected Host header falls back to the configured redirect URI.
        query, _ = await self._authorize(anon_client, monkeypatch, "evil.example")
        assert query["redirect_uri"] == ["https://nitro.example:8457/auth/callback"]

    async def test_callback_exchanges_with_the_same_redirect_uri(self, anon_client, monkeypatch):

        seen = {}

        class FakeResponse:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, data=None, headers=None):
                seen["token"] = dict(data or {})
                return FakeResponse({"access_token": "tok"})

            async def get(self, url, headers=None):
                return FakeResponse({
                    "id": "99112233", "username": "origin-newbie",
                    "global_name": "origin-newbie", "avatar": None,
                })

        monkeypatch.setattr("app.routers.auth.httpx.AsyncClient", FakeAsyncClient)
        query, _ = await self._authorize(anon_client, monkeypatch, "vantage.nitrocmd.app")
        state = query["state"][0]
        r = await anon_client.get(
            f"/auth/callback?code=abc&state={state}",
            headers={"Host": "vantage.nitrocmd.app"},
        )
        assert r.status_code == 302 and r.headers["location"] == "/", r.text
        assert seen["token"]["redirect_uri"] == "https://vantage.nitrocmd.app/auth/callback"
