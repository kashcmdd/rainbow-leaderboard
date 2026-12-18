"""Tests for OBS/browser overlay endpoints and rich Discord notifications."""
import json
import sys
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from app import discord
from app.config import settings

sys.path.insert(0, str(Path(__file__).parent))
from conftest import _make_session_cookie


def _anon():
    from main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _client_for(discord_id, username="Probe", is_admin=False):
    from main import app
    ac = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    ac.cookies.set("session", _make_session_cookie(settings.secret_key, {
        "user": {"id": discord_id, "username": username, "avatar": None, "is_admin": is_admin}
    }))
    return ac


async def _csrf(client):
    return (await client.get("/api/csrf/token")).json()["csrf_token"]


async def _player(client, headers, name):
    r = await client.post("/api/players", json={"username": name}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _link(client, headers, player, discord_id):
    r = await client.patch(f"/api/players/{player['id']}", json={"discord_id": discord_id}, headers=headers)
    assert r.status_code == 200, r.text


async def _report(client, headers, a, b, score_a=3, score_b=1, fmt="1v1"):
    return await client.post("/api/matches", json={
        "format": fmt,
        "team_a_player_names": [a],
        "team_b_player_names": [b],
        "score_a": score_a,
        "score_b": score_b,
    }, headers=headers)


class TestOverlayLeaderboard:
    async def test_leaderboard_json_and_page(self, client, admin_headers):
        await _player(client, admin_headers, "ov-alpha")
        await _player(client, admin_headers, "ov-beta")
        await _player(client, admin_headers, "ov-unplayed")
        assert (await _report(client, admin_headers, "ov-alpha", "ov-beta", 3, 1)).status_code == 200

        r = await client.get("/api/overlay/leaderboard?format=1v1&limit=5")
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-robots-tag"] == "noindex"
        data = r.json()
        assert data["format"] == "1v1" and data["generated_at"]
        assert data["entries"][0]["name"] == "ov-alpha"
        assert data["entries"][0]["rank"] == 1
        assert "ov-unplayed" not in [e["name"] for e in data["entries"]]
        assert {"rank", "player_id", "name", "elo", "rank_title", "rank_color", "wins", "losses",
                "matches_played", "win_rate"} <= set(data["entries"][0])

        assert (await client.get("/api/overlay/leaderboard?format=9v9")).status_code == 400
        assert (await client.get("/api/overlay/leaderboard?limit=0")).status_code == 422

        page = await client.get("/overlay/leaderboard?format=1v1&limit=5&bg=minimal")
        assert page.status_code == 200, page.text
        assert "/static/css/overlay.css" in page.text
        assert "/static/js/overlay.js" in page.text
        assert "ov-bg-minimal" in page.text
        assert 'data-kind="leaderboard"' in page.text
        assert 'data-refresh="15"' in page.text
        assert (await client.get("/static/css/overlay.css")).status_code == 200
        assert (await client.get("/static/js/overlay.js")).status_code == 200


class TestOverlayAuth:
    async def test_optional_token_protects_pages_and_api(self, client, monkeypatch):
        monkeypatch.setattr(settings, "overlay_token", "ov-secret-token")
        assert (await client.get("/api/overlay/leaderboard")).status_code == 401
        assert (await client.get("/overlay/leaderboard")).status_code == 401
        assert (await client.get("/api/overlay/leaderboard?token=wrong")).status_code == 401

        by_query = await client.get("/api/overlay/leaderboard?token=ov-secret-token")
        assert by_query.status_code == 200, by_query.text
        by_header = await client.get("/api/overlay/leaderboard", headers={"X-Overlay-Token": "ov-secret-token"})
        assert by_header.status_code == 200, by_header.text
        by_bearer = await client.get("/api/overlay/leaderboard", headers={"Authorization": "Bearer ov-secret-token"})
        assert by_bearer.status_code == 200, by_bearer.text
        page = await client.get("/overlay/leaderboard?token=ov-secret-token")
        assert page.status_code == 200, page.text


class TestOverlayLive:
    async def test_pending_counts_without_leaking_and_confirmed_latest(self, client, admin_headers):
        a = await _player(client, admin_headers, "live-a")
        await _player(client, admin_headers, "live-b")
        await _player(client, admin_headers, "live-c")
        await _link(client, admin_headers, a, "710001")
        reporter = _client_for("710001", "live-a")
        try:
            token = await _csrf(reporter)
            rep = await reporter.post("/api/matches", json={
                "format": "1v1", "team_a_player_names": ["live-a"], "team_b_player_names": ["live-b"],
                "score_a": 3, "score_b": 1,
            }, headers={"X-CSRF-Token": token})
            assert rep.status_code == 200 and rep.json()["status"] == "pending", rep.text
            match_id = rep.json()["match_id"]
        finally:
            await reporter.aclose()

        pending = (await client.get("/api/overlay/live?format=1v1")).json()
        assert pending["pending_count"] == 1
        assert pending["latest_match"] is None
        assert pending["recent"] == []
        # Unconfirmed reports are not broadcast in the overlay data.
        assert "live-b" not in json.dumps(pending)
        assert "live-a" not in json.dumps(pending)

        confirm = await client.post(f"/api/matches/{match_id}/confirm", headers=admin_headers)
        assert confirm.status_code == 200, confirm.text
        live = (await client.get("/api/overlay/live?format=1v1")).json()
        assert live["pending_count"] == 0
        assert live["latest_match"]["id"] == match_id
        assert live["latest_match"]["winner_name"] == "live-a"
        assert live["recent"][0]["id"] == match_id

        page = await client.get("/overlay/live?format=1v1&bg=transparent")
        assert page.status_code == 200
        assert 'data-kind="live"' in page.text and 'data-refresh="8"' in page.text

    async def test_queue_shows_ready_tournament_matches(self, client, admin_headers):
        names = ["q-a", "q-b"]
        ids = [(await _player(client, admin_headers, n))["id"] for n in names]
        t = await client.post("/api/tournaments", json={"name": "Queue Cup", "format": "1v1"}, headers=admin_headers)
        tid = t.json()["id"]
        assert (await client.post(f"/api/tournaments/{tid}/add-players", json={"player_ids": ids}, headers=admin_headers)).status_code == 200
        assert (await client.post(f"/api/tournaments/{tid}/start", headers=admin_headers)).status_code == 200
        live = (await client.get("/api/overlay/live?format=1v1")).json()
        assert len(live["queue"]) == 1, live
        item = live["queue"][0]
        assert item["tournament_name"] == "Queue Cup"
        assert item["round_label"] == "Final"
        assert {item["team_a_name"], item["team_b_name"]} == {"q-a", "q-b"}


class TestOverlaySeason:
    async def test_active_and_archived_season_standings(self, client, admin_headers):
        await _player(client, admin_headers, "season-a")
        await _player(client, admin_headers, "season-b")
        assert (await _report(client, admin_headers, "season-a", "season-b", 3, 1)).status_code == 200
        season = await client.post("/api/admin/seasons", json={"name": "Overlay Cup", "length_days": 30}, headers=admin_headers)
        assert season.status_code == 200, season.text

        active = (await client.get("/api/overlay/season")).json()
        assert active["season"]["name"] == "Overlay Cup" and active["season"]["status"] == "active"
        assert active["entries"][0]["name"] == "season-a"
        assert (await client.get("/api/overlay/season?format=2v2")).status_code == 400
        assert (await client.get("/api/overlay/season?season_id=nope")).status_code == 400
        assert (await client.get("/api/overlay/season?season_id=00000000-0000-0000-0000-000000000000")).status_code == 404

        close = await client.post("/api/admin/close-season", json={"name": "Overlay Cup"}, headers=admin_headers)
        assert close.status_code == 200, close.text
        archived_id = close.json()["archived_season"]
        archived = (await client.get(f"/api/overlay/season?season_id={archived_id}")).json()
        assert archived["season"]["id"] == archived_id and archived["season"]["status"] == "archived"
        assert archived["entries"][0]["name"] == "season-a"

        page = await client.get(f"/overlay/season?season_id={archived_id}")
        assert page.status_code == 200
        assert 'data-kind="season"' in page.text and 'data-refresh="30"' in page.text


class TestDiscordPayloadBuilders:
    def test_reported_payload_shape(self):
        payload = discord.build_match_reported_payload({
            "match_id": "11111111-1111-1111-1111-111111111111",
            "format": "1v1", "score_a": 3, "score_b": 1,
            "team_a_name": "Alpha", "team_b_name": "Beta", "reported_by_name": "Alpha",
        })
        assert payload["allowed_mentions"] == {"parse": []}
        embed = payload["embeds"][0]
        assert "Match reported" in embed["title"]
        assert "Alpha 3–1 Beta" in embed["description"]
        assert any(f["name"] == "Reported by" and f["value"] == "Alpha" for f in embed["fields"])

    def test_confirmed_payload_marks_upsets_and_title_changes(self):
        payload = discord.build_match_confirmed_payload({
            "match_id": "22222222-2222-2222-2222-222222222222",
            "format": "1v1", "score_a": 3, "score_b": 2,
            "team_a_name": "Underdog", "team_b_name": "Favorite",
            "winner_name": "Underdog", "loser_name": "Favorite",
            "winner_delta": 42, "loser_delta": -31,
            "winner_avg_elo": 500, "loser_avg_elo": 1000,
            "confirmed_by": "Favorite", "reported_by_name": "Underdog",
        }, upset=True, title_changes=["Underdog: Silver I → Gold I"])
        embed = payload["embeds"][0]
        assert "Upset" in embed["title"]
        assert any(f["name"] == "Upset" and "500" in f["value"] for f in embed["fields"])
        assert any(f["name"] == "Title changes" and "Gold I" in f["value"] for f in embed["fields"])
        assert payload["allowed_mentions"] == {"parse": []}

    def test_season_and_tournament_payloads(self):
        season_payload = discord.build_season_closed_payload({
            "season_name": "Season 1", "new_season_name": "Season 2", "player_count": 4,
            "champion": {"name": "Alpha", "elo": 900, "wins": 3, "losses": 0},
            "top": [{"name": "Alpha", "elo": 900}, {"name": "Beta", "elo": 510}],
        })
        embed = season_payload["embeds"][0]
        assert embed["title"] == "Season closed"
        assert "Alpha" in embed["description"]
        assert any(f["name"] == "Next season" and f["value"] == "Season 2" for f in embed["fields"])

        result_payload = discord.build_tournament_result_payload({
            "match_id": "33333333-3333-3333-3333-333333333333",
            "tournament_name": "Cup", "round_label": "Semifinal",
            "team_a_name": "Alpha", "team_b_name": "Beta",
            "winner_name": "Alpha", "loser_name": "Beta", "score_a": 13, "score_b": 7,
            "winner_delta": 20, "loser_delta": -18,
        })
        embed = result_payload["embeds"][0]
        assert embed["title"] == "Tournament result — Semifinal"
        assert "Cup" in embed["description"] and "Alpha 13–7 Beta" in embed["description"]

        champion_payload = discord.build_tournament_completed_payload({
            "tournament_id": "44444444-4444-4444-4444-444444444444",
            "tournament_name": "Cup", "champion_name": "Alpha", "format": "1v1",
        })
        assert "Alpha" in champion_payload["embeds"][0]["description"]
        assert champion_payload["allowed_mentions"] == {"parse": []}


class TestDiscordSendAndLifecycle:
    async def test_send_webhook_disables_mentions(self, monkeypatch):
        captured = []

        class FakeResponse:
            status_code = 204

        class FakeClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, json=None):
                captured.append((url, json))
                return FakeResponse()

        monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/hook")
        monkeypatch.setattr(discord.httpx, "AsyncClient", FakeClient)
        assert await discord.send_webhook({"embeds": [{"title": "x"}]}) is True
        assert captured[0][0] == "https://discord.test/hook"
        assert captured[0][1]["allowed_mentions"] == {"parse": []}

    async def test_pending_report_and_confirm_notify_once(self, client, admin_headers, monkeypatch):
        a = await _player(client, admin_headers, "dc-a")
        await _player(client, admin_headers, "dc-b")
        await _link(client, admin_headers, a, "720001")
        sent = []

        async def fake_send(payload):
            sent.append(payload)
            return True

        monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/hook")
        monkeypatch.setattr(discord, "send_webhook", fake_send)
        monkeypatch.setattr("app.routers.matches.discord.send_webhook", fake_send)
        monkeypatch.setattr("app.routers.tournaments.discord.send_webhook", fake_send)

        reporter = _client_for("720001", "dc-a")
        try:
            token = await _csrf(reporter)
            rep = await reporter.post("/api/matches", json={
                "format": "1v1", "team_a_player_names": ["dc-a"], "team_b_player_names": ["dc-b"],
                "score_a": 3, "score_b": 1,
            }, headers={"X-CSRF-Token": token})
            assert rep.status_code == 200 and rep.json()["status"] == "pending", rep.text
            match_id = rep.json()["match_id"]
        finally:
            await reporter.aclose()
        assert [p["embeds"][0]["title"] for p in sent] == ["Match reported — awaiting confirmation"]

        first = await client.post(f"/api/matches/{match_id}/confirm", headers=admin_headers)
        assert first.status_code == 200, first.text
        assert "Match confirmed" in sent[-1]["embeds"][0]["title"]
        assert sent[-1]["allowed_mentions"] == {"parse": []}
        count = len(sent)
        again = await client.post(f"/api/matches/{match_id}/confirm", headers=admin_headers)
        assert again.status_code == 200
        assert len(sent) == count, "idempotent confirm must not notify twice"

    async def test_underdog_confirmed_report_marks_upset(self, client, admin_headers, monkeypatch):
        a = await _player(client, admin_headers, "upset-a")
        b = await _player(client, admin_headers, "upset-b")
        assert (await client.patch(f"/api/players/{a['id']}", json={"elo": 400}, headers=admin_headers)).status_code == 200
        assert (await client.patch(f"/api/players/{b['id']}", json={"elo": 1200}, headers=admin_headers)).status_code == 200
        sent = []

        async def fake_send(payload):
            sent.append(payload)
            return True

        monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/hook")
        monkeypatch.setattr("app.routers.matches.discord.send_webhook", fake_send)
        rep = await _report(client, admin_headers, "upset-a", "upset-b", 3, 1)
        assert rep.status_code == 200, rep.text
        assert sent and "Upset! Match confirmed" in sent[-1]["embeds"][0]["title"]
        assert any(f["name"] == "Upset" for f in sent[-1]["embeds"][0]["fields"])

    async def test_tournament_report_notifies_result_and_champion_once(self, client, admin_headers, monkeypatch):
        sent = []

        async def fake_send(payload):
            sent.append(payload)
            return True

        monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/hook")
        monkeypatch.setattr("app.routers.tournaments.discord.send_webhook", fake_send)
        ids = [(await _player(client, admin_headers, n))["id"] for n in ("tcup-a", "tcup-b")]
        t = await client.post("/api/tournaments", json={"name": "Hook Cup", "format": "1v1"}, headers=admin_headers)
        tid = t.json()["id"]
        assert (await client.post(f"/api/tournaments/{tid}/add-players", json={"player_ids": ids}, headers=admin_headers)).status_code == 200
        assert (await client.post(f"/api/tournaments/{tid}/start", headers=admin_headers)).status_code == 200
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        match_id = next(m["id"] for m in detail["matches"] if m["round"] == 1)

        report = await client.post(f"/api/tournaments/{tid}/report-match",
                                   json={"match_id": match_id, "score_a": 13, "score_b": 7}, headers=admin_headers)
        assert report.status_code == 200, report.text
        assert [p["embeds"][0]["title"] for p in sent] == ["Tournament result — Final", "Tournament champion"]

        reopen = await client.post(f"/api/tournaments/{tid}/reopen", headers=admin_headers)
        assert reopen.status_code == 200
        same = await client.post(f"/api/tournaments/{tid}/report-match",
                                 json={"match_id": match_id, "score_a": 13, "score_b": 7}, headers=admin_headers)
        assert same.status_code == 200, same.text
        assert len(sent) == 2, "re-reporting an unchanged result must not notify twice"

    async def test_season_close_notifies_champion(self, client, admin_headers, monkeypatch):
        sent = []

        async def fake_send(payload):
            sent.append(payload)
            return True

        await _player(client, admin_headers, "dc-season-a")
        await _player(client, admin_headers, "dc-season-b")
        assert (await _report(client, admin_headers, "dc-season-a", "dc-season-b", 3, 1)).status_code == 200
        monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/hook")
        monkeypatch.setattr("app.season_service.discord.send_webhook", fake_send)
        monkeypatch.setattr(discord, "send_webhook", fake_send)
        close = await client.post("/api/admin/close-season", json={"name": "Hook Season"}, headers=admin_headers)
        assert close.status_code == 200, close.text
        assert len(sent) == 1
        embed = sent[0]["embeds"][0]
        assert embed["title"] == "Season closed"
        assert "dc-season-a" in embed["description"]
