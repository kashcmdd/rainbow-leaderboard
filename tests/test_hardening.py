"""Regression tests for the 2026-12 security and integrity hardening pass."""
import asyncio
import csv
import io
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import Settings, settings
from app.database import async_session
from app.models import Player, Rating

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


async def _player(client, headers, name):
    r = await client.post("/api/players", json={"username": name}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _link(client, headers, player, discord):
    r = await client.patch(f"/api/players/{player['id']}", json={"discord_id": discord}, headers=headers)
    assert r.status_code == 200, r.text


async def _report(client, headers, a, b, score_a=3, score_b=1, fmt="1v1"):
    return await client.post("/api/matches", json={
        "format": fmt,
        "team_a_player_names": [a],
        "team_b_player_names": [b],
        "score_a": score_a,
        "score_b": score_b,
    }, headers=headers)


async def _rating(client, name):
    players = (await client.get("/api/players")).json()
    pid = next(p["id"] for p in players if p["username"] == name)
    detail = (await client.get(f"/api/players/{pid}")).json()
    return next(r for r in detail["ratings"] if r["format"] == "1v1")


def _valid_png(color=(255, 0, 0, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (1, 1), color).save(buf, "PNG")
    return buf.getvalue()


class TestStartupConfig:
    def test_admin_ids_accepts_comma_and_json(self):
        comma = Settings(_env_file=None, admin_discord_ids="111, 222,")
        assert comma.admin_discord_ids == ["111", "222"]
        as_json = Settings(_env_file=None, admin_discord_ids='["111", "222"]')
        assert as_json.admin_discord_ids == ["111", "222"]
        empty = Settings(_env_file=None, admin_discord_ids="")
        assert empty.admin_discord_ids == []
        with pytest.raises(ValueError):
            Settings(_env_file=None, admin_discord_ids="[not json")

    def test_secret_key_and_public_url_fail_fast(self):
        Settings(_env_file=None, secret_key="a" * 32).validate_runtime()
        for bad in ("", "short", "change-me-to-a-random-hex-string-abcdef", "changeme-changeme-changeme"):
            with pytest.raises(RuntimeError):
                Settings(_env_file=None, secret_key=bad).validate_runtime()
        with pytest.raises(RuntimeError):
            Settings(_env_file=None, secret_key="b" * 32, public_base_url="not-a-url").validate_runtime()


class TestInputValidation:
    async def test_bad_usernames_and_evidence_urls_are_rejected(self, client, admin_headers):
        for name in ('bad"name', "bad<script>", "x", "a" * 65):
            r = await client.post("/api/players", json={"username": name}, headers=admin_headers)
            assert r.status_code == 422, (name, r.status_code, r.text)
        r = await client.post("/api/players", json={"username": "Good.Name-1"}, headers=admin_headers)
        assert r.status_code == 200, r.text

        await _player(client, admin_headers, "url-a")
        await _player(client, admin_headers, "url-b")
        for bad in ("javascript:alert(1)", "data:text/html,hi", "https://example.com/a b", "ftp://example.com/x"):
            r = await client.post("/api/matches", json={
                "format": "1v1", "team_a_player_names": ["url-a"], "team_b_player_names": ["url-b"],
                "score_a": 3, "score_b": 1, "evidence_url": bad,
            }, headers=admin_headers)
            assert r.status_code == 422, (bad, r.status_code, r.text)
        r = await client.post("/api/matches", json={
            "format": "1v1", "team_a_player_names": ["url-a"], "team_b_player_names": ["url-b"],
            "score_a": 3, "score_b": 1, "evidence_url": "https://example.com/clip",
        }, headers=admin_headers)
        assert r.status_code == 200, r.text

        bad_new = await client.post("/api/matches", json={
            "format": "1v1", "team_a_player_names": ['bad"new'], "team_b_player_names": ["url-b"],
            "score_a": 3, "score_b": 1,
        }, headers=admin_headers)
        assert bad_new.status_code == 400, bad_new.text


class TestReportParticipation:
    async def test_non_participant_cannot_report_or_confirm(self, client, admin_headers):
        await _player(client, admin_headers, "part-a")
        await _player(client, admin_headers, "part-b")
        outsider = await _player(client, admin_headers, "part-c")
        await _link(client, admin_headers, outsider, "610001")
        ac = _client_for("610001", "part-c")
        try:
            token = await _csrf(ac)
            r = await ac.post("/api/matches", json={
                "format": "1v1", "team_a_player_names": ["part-a"], "team_b_player_names": ["part-b"],
                "score_a": 3, "score_b": 1,
            }, headers={"X-CSRF-Token": token})
            assert r.status_code == 403, r.text
        finally:
            await ac.aclose()

        p1 = await _player(client, admin_headers, "participant-1")
        await _player(client, admin_headers, "participant-2")
        await _link(client, admin_headers, p1, "610011")
        reporter = _client_for("610011", "participant-1")
        try:
            t1 = await _csrf(reporter)
            rep = await reporter.post("/api/matches", json={
                "format": "1v1", "team_a_player_names": ["participant-1"], "team_b_player_names": ["participant-2"],
                "score_a": 3, "score_b": 1,
            }, headers={"X-CSRF-Token": t1})
            assert rep.status_code == 200 and rep.json()["status"] == "pending", rep.text
            match_id = rep.json()["match_id"]
        finally:
            await reporter.aclose()

        ac2 = _client_for("610001", "part-c")
        try:
            token2 = await _csrf(ac2)
            blocked = await ac2.post(f"/api/matches/{match_id}/confirm", headers={"X-CSRF-Token": token2})
            assert blocked.status_code == 403, blocked.text
        finally:
            await ac2.aclose()


class TestTournamentByes:
    async def _setup(self, client, headers, count, name):
        t = await client.post("/api/tournaments", json={"name": name, "format": "1v1"}, headers=headers)
        assert t.status_code == 200, t.text
        tid = t.json()["id"]
        ids = [(await _player(client, headers, f"{name}-p{i}"))["id"] for i in range(count)]
        r = await client.post(f"/api/tournaments/{tid}/add-players", json={"player_ids": ids}, headers=headers)
        assert r.status_code == 200, r.text
        r = await client.post(f"/api/tournaments/{tid}/start", headers=headers)
        assert r.status_code == 200, r.text
        return tid

    async def test_six_player_byes_land_on_both_sides(self, client, admin_headers):
        tid = await self._setup(client, admin_headers, 6, "sixcup")
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        r1 = [m for m in detail["matches"] if m["round"] == 1]
        r2 = sorted([m for m in detail["matches"] if m["round"] == 2], key=lambda m: m["position"])
        assert len(r1) == 2 and len(r2) == 2
        # Seeds 1 and 2 both have byes and meet in the first semifinal.
        assert "TBD" not in (r2[0]["team_a_name"], r2[0]["team_b_name"]), r2[0]
        assert " + " not in (r2[0]["team_a_name"], r2[0]["team_b_name"]), r2[0]
        assert r2[0]["team_a_name"] != r2[0]["team_b_name"]
        assert "TBD" in (r2[1]["team_a_name"], r2[1]["team_b_name"]), r2[1]

        for m in r1:
            assert (await client.post(f"/api/tournaments/{tid}/report-match", json={
                "match_id": m["id"], "score_a": 13, "score_b": 1,
            }, headers=admin_headers)).status_code == 200
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        r2 = sorted([m for m in detail["matches"] if m["round"] == 2], key=lambda m: m["position"])
        for m in r2:
            assert "TBD" not in (m["team_a_name"], m["team_b_name"]), m
            assert " + " not in (m["team_a_name"], m["team_b_name"]), m

    async def test_five_player_byes(self, client, admin_headers):
        tid = await self._setup(client, admin_headers, 5, "fivecup")
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        r1 = [m for m in detail["matches"] if m["round"] == 1]
        r2 = sorted([m for m in detail["matches"] if m["round"] == 2], key=lambda m: m["position"])
        assert len(r1) == 1
        assert "TBD" not in (r2[0]["team_a_name"], r2[0]["team_b_name"]), r2[0]
        assert " + " not in (r2[0]["team_a_name"], r2[0]["team_b_name"]), r2[0]
        # The third bye sits in one slot of the second semifinal.
        assert sorted(["TBD" in r2[1]["team_a_name"], "TBD" in r2[1]["team_b_name"]]) == [False, True], r2[1]

        assert (await client.post(f"/api/tournaments/{tid}/report-match", json={
            "match_id": r1[0]["id"], "score_a": 13, "score_b": 2,
        }, headers=admin_headers)).status_code == 200
        detail = (await client.get(f"/api/tournaments/{tid}")).json()
        r2 = sorted([m for m in detail["matches"] if m["round"] == 2], key=lambda m: m["position"])
        assert "TBD" not in (r2[1]["team_a_name"], r2[1]["team_b_name"]), r2[1]


class TestConcurrencyAndRatings:
    async def test_double_confirm_applies_once(self, client, admin_headers):
        a = await _player(client, admin_headers, "race-a")
        b = await _player(client, admin_headers, "race-b")
        await _link(client, admin_headers, a, "620001")
        await _link(client, admin_headers, b, "620002")
        reporter = _client_for("620001", "race-a")
        try:
            token = await _csrf(reporter)
            rep = await reporter.post("/api/matches", json={
                "format": "1v1", "team_a_player_names": ["race-a"], "team_b_player_names": ["race-b"],
                "score_a": 3, "score_b": 1,
            }, headers={"X-CSRF-Token": token})
            assert rep.status_code == 200 and rep.json()["status"] == "pending", rep.text
            match_id = rep.json()["match_id"]
        finally:
            await reporter.aclose()

        c1 = _client_for("620002", "race-b")
        c2 = _client_for("620002", "race-b")
        try:
            t1, t2 = await asyncio.gather(_csrf(c1), _csrf(c2))
            r1, r2 = await asyncio.gather(
                c1.post(f"/api/matches/{match_id}/confirm", headers={"X-CSRF-Token": t1}),
                c2.post(f"/api/matches/{match_id}/confirm", headers={"X-CSRF-Token": t2}),
            )
            assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
        finally:
            await c1.aclose()
            await c2.aclose()
        assert (await _rating(client, "race-a"))["matches_played"] == 1
        assert (await _rating(client, "race-b"))["matches_played"] == 1

    async def test_zero_delta_loss_is_reversed_correctly(self, client, admin_headers):
        a = await _player(client, admin_headers, "zero-a")
        b = await _player(client, admin_headers, "zero-b")
        assert (await client.patch(f"/api/players/{a['id']}", json={"elo": 0}, headers=admin_headers)).status_code == 200
        assert (await client.patch(f"/api/players/{b['id']}", json={"elo": 0}, headers=admin_headers)).status_code == 200
        rep = await _report(client, admin_headers, "zero-a", "zero-b", 3, 0)
        assert rep.status_code == 200, rep.text
        match_id = rep.json()["match_id"]
        loser = await _rating(client, "zero-b")
        assert loser["elo"] == 0 and loser["matches_played"] == 1 and loser["losses"] == 1, loser

        dispute = await client.post(f"/api/matches/{match_id}/dispute",
                                    json={"reason": "recalc"}, headers=admin_headers)
        assert dispute.status_code == 200, dispute.text
        for name in ("zero-a", "zero-b"):
            r = await _rating(client, name)
            assert r["matches_played"] == 0 and r["wins"] == 0 and r["losses"] == 0, (name, r)

    async def test_adjustment_writes_history_and_updates_top_positions(self, client, admin_headers):
        a = await _player(client, admin_headers, "top-a")
        b = await _player(client, admin_headers, "top-b")
        for p in (a, b):
            assert (await client.patch(f"/api/players/{p['id']}", json={"wins": 1}, headers=admin_headers)).status_code == 200
        assert (await client.post(f"/api/admin/players/{a['id']}/adjust-elo",
                                  json={"amount": 2600, "reason": "top test"}, headers=admin_headers)).status_code == 200
        assert (await client.post(f"/api/admin/players/{b['id']}/adjust-elo",
                                  json={"amount": 2700, "reason": "top test"}, headers=admin_headers)).status_code == 200

        hist = (await client.get(f"/api/players/{a['id']}/history")).json()
        assert any(row["delta"] == 2600 and row["elo_after"] == 3100 for row in hist), hist
        board = (await client.get("/api/leaderboard/1v1")).json()
        by_name = {e["name"]: e for e in board}
        assert by_name["top-b"]["rank_title"] == "Top 1", by_name["top-b"]
        assert by_name["top-a"]["rank_title"] == "Top 2", by_name["top-a"]


class TestBanRevocation:
    async def test_ban_blocks_existing_session(self, client, admin_headers):
        p = await _player(client, admin_headers, "banned-probe")
        await _link(client, admin_headers, p, "630001")
        ac = _client_for("630001", "banned-probe")
        try:
            assert (await ac.get("/api/players")).status_code == 200
            token = await _csrf(ac)
            ban = await client.post(f"/api/admin/players/{p['id']}/toggle-ban", headers=admin_headers)
            assert ban.status_code == 200, ban.text
            blocked = await ac.get("/api/players")
            assert blocked.status_code == 403, blocked.text
            # The revoked session cookie is expired on the response.
            cookie = blocked.headers.get("set-cookie", "").lower()
            assert "session=" in cookie and ("max-age=0" in cookie or "expires=" in cookie), cookie
            r = await ac.post("/api/players", json={"username": "after-ban"}, headers={"X-CSRF-Token": token})
            assert r.status_code == 403, r.text
            assert not any(p["username"] == "after-ban" for p in (await client.get("/api/players")).json())
        finally:
            await ac.aclose()


class TestClaimApproval:
    async def test_reject_leaves_the_profile_unlinked(self, client, admin_headers):
        existing = await _player(client, admin_headers, "claim-reject")
        placeholder = await _player(client, admin_headers, "claim-reject-2")
        await _link(client, admin_headers, placeholder, "640001")
        ac = _client_for("640001", "claim-reject-2")
        try:
            token = await _csrf(ac)
            r = await ac.post(f"/api/players/{existing['id']}/claim-request", headers={"X-CSRF-Token": token})
            assert r.status_code == 200, r.text
            request_id = r.json()["request_id"]
        finally:
            await ac.aclose()
        rej = await client.post(f"/api/admin/claim-requests/{request_id}/reject", headers=admin_headers)
        assert rej.status_code == 200, rej.text
        assert (await client.get("/api/admin/claim-requests")).json() == []
        players = (await client.get("/api/players")).json()
        assert {p["username"] for p in players} == {"claim-reject", "claim-reject-2"}
        assert next(p for p in players if p["username"] == "claim-reject")["discord_id"] is None


class TestTeamRosterImmutable:
    async def test_roster_locked_after_confirmed_match(self, client, admin_headers):
        cap = await _player(client, admin_headers, "imm-cap")
        mate = await _player(client, admin_headers, "imm-mate")
        await _player(client, admin_headers, "imm-o1")
        await _player(client, admin_headers, "imm-o2")
        created = await client.post("/api/teams", json={
            "format": "2v2", "name": "Locked Roster", "player_ids": [cap["id"], mate["id"]],
        }, headers=admin_headers)
        assert created.status_code == 200, created.text
        tid = created.json()["id"]
        rep = await client.post("/api/matches", json={
            "format": "2v2",
            "team_a_player_names": ["imm-cap", "imm-mate"],
            "team_b_player_names": ["imm-o1", "imm-o2"],
            "score_a": 5, "score_b": 1,
        }, headers=admin_headers)
        assert rep.status_code == 200 and rep.json()["status"] == "confirmed", rep.text
        blocked = await client.patch(f"/api/teams/{tid}",
                                     json={"player_ids": [cap["id"], (await _player(client, admin_headers, "imm-new"))["id"]]},
                                     headers=admin_headers)
        assert blocked.status_code == 409, blocked.text
        same = await client.patch(f"/api/teams/{tid}",
                                  json={"player_ids": [cap["id"], mate["id"]]}, headers=admin_headers)
        assert same.status_code == 200, same.text


class TestMergeReversibility:
    async def test_source_match_history_survives_merge(self, client, admin_headers):
        target = await _player(client, admin_headers, "mrg-target")
        source = await _player(client, admin_headers, "mrg-source")
        await _player(client, admin_headers, "mrg-opp1")
        await _player(client, admin_headers, "mrg-opp2")
        source_rep = await _report(client, admin_headers, "mrg-source", "mrg-opp1", 3, 1)
        target_rep = await _report(client, admin_headers, "mrg-target", "mrg-opp2", 4, 2)
        assert source_rep.status_code == 200 and target_rep.status_code == 200
        source_match_id = source_rep.json()["match_id"]

        r = await client.post(f"/api/admin/players/{target['id']}/merge",
                              json={"source_id": source["id"]}, headers=admin_headers)
        assert r.status_code == 200, r.text
        after_merge = await _rating(client, "mrg-target")
        assert after_merge["matches_played"] == 2 and after_merge["wins"] == 2, after_merge

        deleted = await client.delete(f"/api/admin/matches/{source_match_id}", headers=admin_headers)
        assert deleted.status_code == 200, deleted.text
        after_delete = await _rating(client, "mrg-target")
        assert after_delete["matches_played"] == 1 and after_delete["wins"] == 1, after_delete


class TestCsvExportAndStandings:
    async def test_export_escapes_formulas_and_validates_parameters(self, client, admin_headers):
        async with async_session() as db:
            player = Player(username="=cmd,evil")
            db.add(player)
            await db.flush()
            db.add(Rating(player_id=player.id, format="1v1", elo=1234, wins=1, losses=0, matches_played=1, streak=1))
            await db.commit()

        r = await client.get("/api/leaderboard/1v1/export?type=csv")
        assert r.status_code == 200, r.text
        rows = list(csv.reader(io.StringIO(r.text)))
        assert rows[0] == ["rank", "name", "elo", "rank_title", "wins", "losses", "win_rate", "streak"]
        target = next(row for row in rows[1:] if row[1].endswith("=cmd,evil"))
        assert target[1].startswith("'="), target
        assert len(target) == 8

        js = await client.get("/api/leaderboard/1v1/export?type=json")
        assert js.status_code == 200 and js.json()[0]["name"] == "=cmd,evil"
        assert (await client.get("/api/leaderboard/1v1/export?type=xml")).status_code == 400
        assert (await client.get("/api/leaderboard/9v9/export")).status_code == 400
        assert (await client.get("/api/leaderboard/3v4")).status_code == 400
        assert (await client.get("/api/matches?format=3v4")).status_code == 400
        assert (await client.post("/api/tournaments", json={"name": "Bad", "format": "9v9"}, headers=admin_headers)).status_code == 400

    async def test_unplayed_players_and_teams_are_hidden(self, client, admin_headers):
        a = await _player(client, admin_headers, "hidden-p")
        b = await _player(client, admin_headers, "hidden-q")
        board = (await client.get("/api/leaderboard/1v1")).json()
        assert all(e["name"] not in ("hidden-p", "hidden-q") for e in board)
        team = await client.post("/api/teams", json={
            "format": "2v2", "name": "Never Played", "player_ids": [a["id"], b["id"]],
        }, headers=admin_headers)
        assert team.status_code == 200, team.text
        team_board = (await client.get("/api/leaderboard/2v2/team")).json()
        assert all(e["team_id"] != team.json()["id"] for e in team_board)


class TestAvatarHygiene:
    async def test_upload_validation_cleanup_and_url_restriction(self, client, admin_headers):
        from app.avatars import AVATAR_DIR

        p = await _player(client, admin_headers, "av-hygiene")
        token = admin_headers["X-CSRF-Token"]
        bad = await client.post(
            f"/api/players/{p['id']}/avatar",
            files={"file": ("bad.png", b"definitely not a png", "image/png")},
            headers={"X-CSRF-Token": token},
        )
        assert bad.status_code == 400, bad.text

        up1 = await client.post(
            f"/api/players/{p['id']}/avatar",
            files={"file": ("a.png", _valid_png(), "image/png")},
            headers={"X-CSRF-Token": token},
        )
        assert up1.status_code == 200, up1.text
        first = AVATAR_DIR / Path(up1.json()["avatar_url"]).name
        assert first.is_file()
        up2 = await client.post(
            f"/api/players/{p['id']}/avatar",
            files={"file": ("b.png", _valid_png((0, 255, 0, 255)), "image/png")},
            headers={"X-CSRF-Token": token},
        )
        assert up2.status_code == 200, up2.text
        second = AVATAR_DIR / Path(up2.json()["avatar_url"]).name
        assert second.is_file() and not first.exists()

        rm = await client.delete(f"/api/players/{p['id']}/avatar", headers=admin_headers)
        assert rm.status_code == 200, rm.text
        assert not second.exists()

        url_set = await client.post(f"/api/players/{p['id']}/avatar",
                                    json={"url": "https://cdn.discordapp.com/avatars/1/x.png"},
                                    headers=admin_headers)
        assert url_set.status_code == 200, url_set.text
        bad_url = await client.post(f"/api/players/{p['id']}/avatar",
                                    json={"url": "https://evil.example/x.png"}, headers=admin_headers)
        assert bad_url.status_code == 400, bad_url.text


class TestWebhookSafety:
    async def test_webhook_disables_mentions(self, monkeypatch):
        from app.routers import matches as matches_module

        captured = []

        class FakeClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, json=None):
                captured.append((url, json))

        monkeypatch.setattr(matches_module.httpx, "AsyncClient", FakeClient)
        monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/webhook")
        await matches_module._notify_discord("hello @everyone")
        assert captured and captured[0][1]["allowed_mentions"] == {"parse": []}


class TestLogoutAndAuditOwner:
    async def test_logout_requires_post_with_csrf(self, client):
        ac = _client_for("650001", "logout-user")
        try:
            assert (await ac.get("/auth/logout")).status_code == 405
            assert (await ac.post("/auth/logout")).status_code == 403
            token = await _csrf(ac)
            r = await ac.post("/auth/logout", headers={"X-CSRF-Token": token})
            assert r.status_code == 302, r.text
            cookie = r.headers.get("set-cookie", "").lower()
            assert "session=" in cookie and ("max-age=0" in cookie or "expires=" in cookie), cookie
        finally:
            await ac.aclose()

    async def test_only_owner_can_clear_audit_log(self, client, admin_headers):
        p = await _player(client, admin_headers, "promoted-admin")
        await _link(client, admin_headers, p, "660001")
        assert (await client.post(f"/api/admin/players/{p['id']}/toggle-admin", headers=admin_headers)).status_code == 200
        promoted = _client_for("660001", "promoted-admin")
        try:
            token = await _csrf(promoted)
            denied = await promoted.post("/api/admin/clear-audit-log", headers={"X-CSRF-Token": token})
            assert denied.status_code == 403, denied.text
        finally:
            await promoted.aclose()
        allowed = await client.post("/api/admin/clear-audit-log", headers=admin_headers)
        assert allowed.status_code == 200, allowed.text
