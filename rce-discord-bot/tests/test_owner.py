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
