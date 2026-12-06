"""The built-in bot owner is always admin (regardless of roles) and the management AI follows them without a click."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS

from config import BUILTIN_OWNER_IDS
from tests.test_kit_requests import env  # noqa: F401
from tests.test_manager_ai import mgr  # noqa: F401

OWNER = 488349818473676814


def run(coro):
    return asyncio.run(coro)


def test_builtin_owner_is_always_admin(env):  # noqa: F811
    from utils import is_admin, is_owner
    assert OWNER in BUILTIN_OWNER_IDS
    bot = env.bot
    # No admin roles, no admin users, the owner has no roles at all -> still admin
    bot.config = replace(bot.config, admin_role_ids=frozenset(), admin_user_ids=frozenset())
    owner = NS(id=OWNER, roles=[])
    stranger = NS(id=1, roles=[])
    assert is_admin(bot, owner) and is_owner(bot, owner)
    assert not is_admin(bot, stranger) and not is_owner(bot, stranger)
    # An extra owner can be added via OWNER_USER_IDS, and it never drops the built-in one
    bot.config = replace(bot.config, owner_user_ids=BUILTIN_OWNER_IDS | {222})
    assert is_admin(bot, NS(id=222, roles=[])) and is_admin(bot, owner)


def test_owner_ai_note_addresses_as_master(env):  # noqa: F811
    from utils import owner_ai_note
    note = owner_ai_note(env.bot, NS(id=OWNER, roles=[]))
    assert 'address them as "Master"' in note and "BOT OWNER" in note and "@everyone" in note
    assert owner_ai_note(env.bot, NS(id=1, roles=[])) == ""


def test_owner_messages_are_followed_without_a_click(mgr, monkeypatch):  # noqa: F811
    monkeypatch.setattr(type(mgr.bot), "user", property(lambda self: NS(id=999, display_name="RCE Bot")))
    mgr.script += [
        {"content": "", "tool_calls": [{"id": "1", "type": "function",
         "function": {"name": "run_console_command", "arguments": '{"command": "env.time 12"}'}}]},
        {"content": "Set the time.", "tool_calls": []},
    ]
    msg = mgr.message("set the time to noon")
    msg.author.id = OWNER                                   # the owner, even though they have the admin role here too
    run(mgr.cog.on_message(msg))
    assert mgr.sent == ["env.time 12"]                      # ran with no confirm button
    assert any("✅ (owner)" in m for m in mgr.channel_msgs)
    system = mgr.seen[0][0]["content"]
    assert "BOT OWNER" in system and 'address them as "Master"' in system


def test_owner_still_cannot_bypass_hard_blocks(mgr):  # noqa: F811
    msg = mgr.message("x")
    msg.author.id = OWNER
    r = run(mgr.cog.run_tool("run_console_command", {"command": "entity.deleteentity vendingmachine.deployed"}, msg))
    assert r["ok"] is False and mgr.sent == []              # blocked console command stays blocked for the owner too


def test_owner_confirm_is_automatic_but_safe_actions_only(mgr):  # noqa: F811
    msg = mgr.message("x")
    msg.author.id = OWNER
    assert run(mgr.cog.confirm(msg, "Give everyone the Starter kit?")) is True
    assert any("✅ (owner)" in m for m in mgr.channel_msgs)


class FakeRole:
    def __init__(self, rid, name, position, *, admin=False, managed=False):
        self.id, self.name, self.position, self.managed = rid, name, position, managed
        self.permissions = NS(administrator=admin, manage_guild=False, manage_roles=False)

    def is_default(self):
        return False

    def __ge__(self, other):
        return self.position >= other.position


def role_guild(owner_id=777):
    vip, mod, top = FakeRole(55, "VIP", 5), FakeRole(66, "Mod", 6, admin=True), FakeRole(90, "Bot", 9)
    high = FakeRole(99, "Boss", 10)
    log = []

    def member(mid, name):
        m = NS(id=mid, name=name, display_name=name, global_name=None, roles=[])

        async def add_roles(role, reason=None):
            m.roles.append(role)
            log.append(("add", mid, role.name))

        async def remove_roles(role, reason=None):
            m.roles.remove(role)
            log.append(("remove", mid, role.name))
        m.add_roles, m.remove_roles = add_roles, remove_roles
        return m
    bob = member(123456789012345678, "Bob")
    roles = [vip, mod, top, high]
    guild = NS(id=1, name="Srv", owner_id=owner_id, roles=roles, members=[bob], me=NS(top_role=top),
               get_member={bob.id: bob}.get, get_role={r.id: r for r in roles}.get)
    return guild, bob, log


def test_only_bot_owner_and_server_owner_get_role_tools(mgr):  # noqa: F811
    guild, bob, log = role_guild(owner_id=777)
    names = lambda user: {t["function"]["name"] for t in mgr.cog.tools(user)}       # noqa: E731
    assert "give_role" in names(NS(id=OWNER, guild=guild))                           # the bot owner
    assert "give_role" in names(NS(id=777, guild=guild))                             # the Discord server's owner
    assert "give_role" not in names(NS(id=5, guild=guild, roles=[NS(id=1)]))         # a normal admin
    msg = mgr.message("give bob vip")
    msg.guild = guild                                                                # author 5: admin, not owner
    r = run(mgr.cog.run_tool("give_role", {"member": "Bob", "role": "VIP"}, msg))
    assert r["ok"] is False and "Only the bot owner" in r["error"] and log == []


def test_owner_gives_and_takes_roles(mgr, monkeypatch):  # noqa: F811
    guild, bob, log = role_guild()
    msg = mgr.message("x")
    msg.author.id, msg.guild = OWNER, guild
    r = run(mgr.cog.run_tool("give_role", {"member": f"<@{bob.id}>", "role": "vip"}, msg))
    assert r["ok"] and log == [("add", bob.id, "VIP")]                               # owner: no click needed
    assert run(mgr.cog.run_tool("give_role", {"member": "Bob", "role": "VIP"}, msg))["already"]
    r = run(mgr.cog.run_tool("remove_role", {"member": "bob", "role": "55"}, msg))
    assert r["ok"] and log[-1] == ("remove", bob.id, "VIP")
    # roles above the bot, and unknown members/roles, are refused
    assert "above the bot" in run(mgr.cog.run_tool("give_role", {"member": "Bob", "role": "Boss"}, msg))["error"]
    assert "not found" in run(mgr.cog.run_tool("give_role", {"member": "Nobody", "role": "VIP"}, msg))["error"]
    assert "not found" in run(mgr.cog.run_tool("give_role", {"member": "Bob", "role": "Nope"}, msg))["error"]


def test_server_owner_confirms_and_admin_roles_are_flagged(mgr, monkeypatch):  # noqa: F811
    guild, bob, log = role_guild(owner_id=777)
    asked = []

    async def confirm(message, text):
        asked.append(text)
        return True
    monkeypatch.setattr(mgr.cog, "confirm", confirm)
    msg = mgr.message("x")
    msg.author.id, msg.guild = 777, guild
    r = run(mgr.cog.run_tool("give_role", {"member": "Bob", "role": "Mod"}, msg))
    assert r["ok"] and "admin rights" in asked[0] and log == [("add", bob.id, "Mod")]


def test_timed_role_via_ai(mgr, monkeypatch):  # noqa: F811
    guild, bob, log = role_guild()
    granted = []

    async def grant(member, role, minutes, *, reason, by):
        granted.append((member.id, role.name, minutes))
        return 12345
    monkeypatch.setattr(mgr.bot, "get_cog", lambda name: NS(grant=grant) if name == "TimedRoles" else None)
    msg = mgr.message("x")
    msg.author.id, msg.guild = OWNER, guild
    r = run(mgr.cog.run_tool("give_role", {"member": "Bob", "role": "VIP", "minutes": 1440}, msg))
    assert r["ok"] and granted == [(bob.id, "VIP", 1440)] and "<t:12345:f>" in r["did"]
