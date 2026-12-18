"""Management AI: Discord kick/ban/timeout and the AIs' ignore list (owners only, each after a ✅); HQ "#all"
sends one request to every server; IP bans for every website of the platform."""
import asyncio
from types import SimpleNamespace as NS

from tests.test_control_plane import cp  # noqa: F401
from tests.test_manager_ai import env, mgr  # noqa: F401
from tests.test_owner import OWNER, FakeRole, run


def mod_guild(owner_id=777):
    top = FakeRole(90, "Bot", 9)
    log, bans = [], []

    def member(mid, name, *, admin=False, position=1):
        m = NS(id=mid, name=name, display_name=name, global_name=None, roles=[],
               guild_permissions=NS(administrator=admin, manage_guild=False), top_role=FakeRole(mid % 1000, "r", position))

        async def timeout(until, reason=None):
            log.append(("timeout", mid, until is not None))
        m.timeout = timeout
        return m
    bob = member(123456789012345678, "Bob")
    admin = member(223456789012345678, "Admin", admin=True)
    boss = member(323456789012345678, "Boss", position=20)

    async def kick(m, reason=None):
        log.append(("kick", m.id, reason))

    async def ban(u, reason=None, delete_message_seconds=0):
        log.append(("ban", u.id, delete_message_seconds))
        bans.append(NS(user=NS(id=u.id, name=getattr(u, "name", "gone"), global_name=None)))

    async def unban(u, reason=None):
        log.append(("unban", u.id))

    async def ban_list(limit=1000):
        for b in bans:
            yield b
    members = {m.id: m for m in (bob, admin, boss)}
    guild = NS(id=1, name="Srv", owner_id=owner_id, roles=[top], members=list(members.values()), me=NS(top_role=top),
               get_member=members.get, get_role=lambda i: None, kick=kick, ban=ban, unban=unban, bans=ban_list)
    return guild, bob, admin, boss, log


def test_only_owners_get_the_moderation_tools(mgr):  # noqa: F811
    from cogs.manager_ai import _Owner
    guild, *_ = mod_guild()
    names = lambda user: {t["function"]["name"] for t in mgr.cog.tools(user)}
    for tool in ("discord_kick", "discord_ban", "discord_timeout", "ai_ignore_user"):
        assert tool in names(NS(id=OWNER, guild=guild)) and tool in names(_Owner())   # bot / platform owner
        assert tool not in names(NS(id=5, guild=guild, roles=[NS(id=1)]))             # a normal admin


def test_kick_ban_timeout_after_confirm_and_never_admins(mgr, monkeypatch):  # noqa: F811
    guild, bob, _admin, _boss, log = mod_guild()
    asked = []

    async def confirm(message, text):
        asked.append(text)
        return True
    monkeypatch.setattr(mgr.cog, "confirm", confirm)
    msg = mgr.message("x")
    msg.author.id, msg.guild = 777, guild                                        # the Discord server's owner
    r = run(mgr.cog.run_tool("discord_kick", {"member": f"<@{bob.id}>", "why": "spam"}, msg))
    assert r["ok"] and log[-1][:2] == ("kick", bob.id) and "Kick **Bob**" in asked[-1] and "spam" in log[-1][2]
    r = run(mgr.cog.run_tool("discord_ban", {"member": "Bob", "delete_days": 2}, msg))
    assert r["ok"] and log[-1] == ("ban", bob.id, 2 * 86400)
    r = run(mgr.cog.run_tool("discord_ban", {"member": "999999999999999999"}, msg))   # not on the server
    assert r["ok"] and log[-1][1] == 999999999999999999
    r = run(mgr.cog.run_tool("discord_unban", {"user": "Bob"}, msg))
    assert r["ok"] and log[-1] == ("unban", bob.id)
    r = run(mgr.cog.run_tool("discord_timeout", {"member": "Bob", "minutes": 60}, msg))
    assert r["ok"] and log[-1] == ("timeout", bob.id, True)
    n = len(log)
    assert "admin" in run(mgr.cog.run_tool("discord_kick", {"member": "Admin"}, msg))["error"]
    assert "above the bot" in run(mgr.cog.run_tool("discord_ban", {"member": "Boss"}, msg))["error"]
    assert "owner" in run(mgr.cog.run_tool("discord_ban", {"member": str(OWNER)}, msg))["error"]   # the bot owner
    assert len(log) == n                                                          # nothing happened

    async def no(message, text):
        return False
    monkeypatch.setattr(mgr.cog, "confirm", no)
    assert run(mgr.cog.run_tool("discord_kick", {"member": "Bob"}, msg))["ok"] is False and len(log) == n
    # a normal admin can't, even if they ask
    msg.author.id = 5
    r = run(mgr.cog.run_tool("discord_kick", {"member": "Bob"}, msg))
    assert r["ok"] is False and "Only the bot owner" in r["error"]


def test_ignore_list_silences_the_ais(mgr, monkeypatch):  # noqa: F811
    from support import ai_ignore
    guild, bob, *_ = mod_guild()

    async def confirm(message, text):
        return True
    monkeypatch.setattr(mgr.cog, "confirm", confirm)
    msg = mgr.message("x")
    msg.author.id, msg.guild = OWNER, guild
    r = run(mgr.cog.run_tool("ai_ignore_user", {"member": "Bob", "why": "trolling"}, msg))
    assert r["ok"] and ai_ignore.is_ignored(mgr.bot, bob.id)
    listed = run(mgr.cog.run_tool("ai_ignored_users", {}, msg))
    assert listed["count"] == 1 and listed["users"][0]["why"] == "trolling"
    assert run(mgr.cog.run_tool("ai_unignore_user", {"member": "Bob"}, msg))["ok"]
    assert not ai_ignore.is_ignored(mgr.bot, bob.id)
    msg.author.id = 777                                                          # the server owner asks …
    assert "owner" in run(mgr.cog.run_tool("ai_ignore_user", {"member": str(OWNER)}, msg))["error"]   # … not the bot owner


def test_hq_all_servers_pattern():
    from control_plane.hq import ALL_SERVERS
    assert ALL_SERVERS.search("again bann Jones_ewans on all servers")
    assert ALL_SERVERS.sub(" ", "#all ban Bob").strip() == "ban Bob"
    assert ALL_SERVERS.sub(" ", "ban bob on every server").strip() == "ban bob"
    assert not ALL_SERVERS.search("#12 give all kits") and not ALL_SERVERS.search("give all servers a kit")


def test_ip_bans_block_every_website(tmp_path):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from control_plane import hostproxy, ipbans
    from control_plane.db import DB
    db = DB(tmp_path / "cp.db")
    import pytest
    with pytest.raises(ValueError):
        ipbans.normalize("127.0.0.1")
    with pytest.raises(ValueError):
        ipbans.normalize("10.0.0.0/8")                                          # too wide
    with pytest.raises(ValueError):
        ipbans.normalize("hello")
    assert ipbans.add(db, "203.0.113.7", why="abuse", by="boss") == "203.0.113.7"
    assert ipbans.add(db, "198.51.100.0/24") == "198.51.100.0/24"
    assert ipbans.banned(db, "203.0.113.7")["why"] == "abuse"
    assert ipbans.banned(db, "198.51.100.200") and not ipbans.banned(db, "198.51.101.1")
    assert not ipbans.banned(db, "127.0.0.1")
    settings = NS(base_domain="example.com", portal_url="https://portal.example.com")

    async def scenario():
        app = web.Application(middlewares=[hostproxy.middleware(db, settings)])
        app.router.add_get("/", lambda r: web.Response(text="shop"))
        c = TestClient(TestServer(app))
        await c.start_server()
        try:
            ok = await c.get("/", headers={"Host": "portal.example.com", "CF-Connecting-IP": "192.0.2.1"})
            assert ok.status == 200
            r = await c.get("/", headers={"Host": "portal.example.com", "CF-Connecting-IP": "198.51.100.9"})
            assert r.status == 403 and "Access blocked" in await r.text()
            r = await c.get("/", headers={"Host": "srv.example.com", "CF-Connecting-IP": "203.0.113.7"})
            assert r.status == 403                                              # before any server lookup
            assert ipbans.remove(db, "203.0.113.7")
            ipbans._cache.clear()
            r = await c.get("/", headers={"Host": "portal.example.com", "CF-Connecting-IP": "203.0.113.7"})
            assert r.status == 200
        finally:
            await c.close()
    asyncio.run(scenario())
    ipbans.add(db, "192.0.2.50", minutes=1)
    data = ipbans.all_bans(db)
    assert data["192.0.2.50"]["until"] > 0


def test_owner_panel_ip_bans_page(cp):  # noqa: F811
    from aiohttp.test_utils import TestClient, TestServer

    from control_plane import ipbans, websettings
    from control_plane.web import build_owner
    from tests.test_control_plane import csrf_of

    async def changed():
        pass

    async def scenario():
        c = TestClient(TestServer(build_owner(cp.db, cp.box, cp.settings, changed)))
        await c.start_server()
        try:
            await c.post(f"/once/{websettings.new_login_link(cp.db)}",
                         data={"username": "boss", "password": "owner-password-123"})
            page = await (await c.get("/ipbans")).text()
            assert "IP bans" in page and "Nobody." in page
            t = csrf_of(page)
            assert "too wide" in await (await c.post("/ipbans", data={"csrf": t, "target": "10.0.0.0/8"})).text()
            page = await (await c.post("/ipbans", data={"csrf": t, "target": "203.0.113.9", "why": "spam",
                                                        "minutes": "1440"})).text()
            assert "is banned from every website" in page and "203.0.113.9" in page
            assert ipbans.banned(cp.db, "203.0.113.9")["by"] == "boss"
            page = await (await c.post("/ipbans/remove?target=203.0.113.9", data={"csrf": t})).text()
            assert "can open the websites again" in page and not ipbans.all_bans(cp.db)
        finally:
            await c.close()
    asyncio.run(scenario())
