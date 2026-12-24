"""The management AI manages the admin abuse protection's exclusion list (owners only, each change after a ✅)."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from config import _player_names
from envfile import read_env
from tests.test_manager_ai import env, mgr  # noqa: F401
from tests.test_owner import run


@pytest.fixture
def ex(mgr, tmp_path, monkeypatch):  # noqa: F811
    from cogs.abuse import AbuseGuard
    monkeypatch.delenv("RCE_SAAS", raising=False)
    path = tmp_path / ".env"
    path.write_text("DISCORD_TOKEN=x\nABUSE_EXEMPT_PLAYERS=OwnerGT\n", encoding="utf-8")
    live = dict(abuse_protection=True, abuse_exempt_role_ids=frozenset(), abuse_items=("rocket",),
                abuse_loop_seconds=30, abuse_loop_times=0, abuse_loop_commands=('global.killplayer "{name}"',))
    from dataclasses import replace
    mgr.bot.config = replace(mgr.bot.config, **live, abuse_exempt_players=frozenset({"ownergt"}))

    class Web:                                             # saving applies the settings like the panel does
        env_path = path
        ai_blocked = staticmethod(lambda method, path: None)

        async def _apply_live(self, cfg):
            mgr.bot.config = replace(mgr.bot.config, abuse_exempt_players=cfg.abuse_exempt_players)

        async def ai_request(self, method, path, body=None):
            return {"ok": True, "status": 200}
    mgr.bot.web = Web()
    monkeypatch.setattr("support.abuse_list.load_config", lambda p: (
        monkeypatch.setenv("ABUSE_EXEMPT_PLAYERS", read_env(p)["ABUSE_EXEMPT_PLAYERS"]),
        NS(abuse_exempt_players=_player_names("ABUSE_EXEMPT_PLAYERS")))[1])
    guard = AbuseGuard(mgr.bot)
    monkeypatch.setattr(mgr.bot, "get_cog", lambda n: guard if n == "AbuseGuard" else None)
    asked, answer = [], [True]

    async def confirm(message, text):
        asked.append(text)
        return answer[0]
    monkeypatch.setattr(mgr.cog, "confirm", confirm)
    boss = mgr.message("x")
    boss.author.id = 777
    boss.guild = NS(id=1, name="Srv", owner_id=777, get_role=lambda i: None, get_member=lambda i: None)
    admin = mgr.message("x")
    admin.guild = boss.guild
    return NS(tool=lambda n, args, m=boss: run(mgr.cog.run_tool(n, args, m)), path=path, guard=guard, asked=asked,
              answer=answer, boss=boss, admin=admin, cog=mgr.cog, bot=mgr.bot)


def listed(ex):
    return read_env(ex.path)["ABUSE_EXEMPT_PLAYERS"]


def test_add_and_remove(ex):
    r = ex.tool("abuse_exclusions_add", {"players": ["BANGER-\\_-DRAGON", "ownergt"], "why": "co-owner"})
    assert r["ok"] and r["already"] == ["ownergt"] and "Never seen" in r["note"]
    assert "BANGER" in ex.asked[0] and "co-owner" in ex.asked[0]
    assert listed(ex) == "OwnerGT, BANGER-_-DRAGON" and "DISCORD_TOKEN=x" in ex.path.read_text()
    assert run(ex.guard.exempt("banger-_-dragon")) == "allowed in-game name"             # at once, no restart
    r = ex.tool("abuse_exclusions", {"player": "Rogue"})
    assert r["players"] == ["OwnerGT", "BANGER-_-DRAGON"] and r["checked"]["excluded"] is False and r["checked"]["why"]
    r = ex.tool("abuse_exclusions_remove", {"players": ["banger-_-dragon", "Nobody"]})
    assert r["ok"] and listed(ex) == "OwnerGT" and r["not_on_the_list"] == ["Nobody"]
    assert run(ex.guard.exempt("BANGER-_-DRAGON")) is None
    r = ex.tool("abuse_exclusions_remove", {"players": ["OwnerGT"]})                      # the last one: warned
    assert "the protection stops" in ex.asked[-1] and "warning" in r and listed(ex) == ""


def test_cancelled_or_bad_names_change_nothing(ex):
    ex.answer[0] = False
    assert "Not confirmed" in ex.tool("abuse_exclusions_add", {"players": ["Bob"]})["error"]
    ex.answer[0] = True
    r = ex.tool("abuse_exclusions_add", {"players": ["A,Rogue", "<@123>", ""]})
    assert r["ok"] is False and len(r["problems"]) == 2
    assert listed(ex) == "OwnerGT"


def test_only_owners_change_it(ex):
    from cogs.manager_ai import _Owner, _PanelUser

    def names(user):
        return {t["function"]["name"] for t in ex.cog.tools(user)}
    for user in (_Owner(), _PanelUser("bob"), NS(id=777, guild=ex.boss.guild)):
        assert "abuse_exclusions_add" in names(user)
    normal = NS(id=5, guild=ex.boss.guild, roles=[NS(id=1)])
    assert "abuse_exclusions" in names(normal) and "abuse_exclusions_add" not in names(normal)
    assert ex.tool("abuse_exclusions", {}, ex.admin)["players"] == ["OwnerGT"]
    assert "Only the bot owner" in ex.tool("abuse_exclusions_add", {"players": ["Boss"]}, ex.admin)["error"]
    # and not through the general settings either
    call = {"method": "PUT", "path": "/api/settings", "body": {"values": {"ABUSE_EXEMPT_PLAYERS": "Boss"}}}
    assert "Only an owner" in ex.tool("admin_website", call, ex.admin)["error"] and ex.asked == []
    assert ex.tool("admin_website", call)["ok"]
    call["body"] = {"values": {"SERVER_DISPLAY_NAME": "New"}}
    assert ex.tool("admin_website", call, ex.admin)["ok"]


def test_adding_stops_what_still_runs(ex):
    ex.bot.db.set_value("abuse_loops", json.dumps({"rogue": {"player": "Rogue", "runs": 2}}))
    ex.guard._await_respawn["rogue"] = 1.0
    assert ex.tool("abuse_exclusions_add", {"players": ["Rogue"]})["ok"]
    assert ex.guard.loops() == [] and ex.guard._await_respawn == {}


def test_extra_server_with_the_mains_settings(ex, monkeypatch):
    monkeypatch.setattr("web.server.locked_settings", lambda: frozenset({"ABUSE_EXEMPT_PLAYERS"}))
    assert "main server" in ex.tool("abuse_exclusions_add", {"players": ["Bob"]})["error"] and listed(ex) == "OwnerGT"
