"""Every module loads, registers valid slash commands, and the bridge works between the two bots."""
import asyncio
import socket
from types import SimpleNamespace

import pytest
from discord import app_commands

from bot import MODULES, PlaygroundBot, import_bridge
from core.config import Config
from core.storage import Store

SECRET = "playground-bridge-secret-1"


def make_bot(tmp_path, **env) -> PlaygroundBot:
    cfg = Config(tmp_path / "config.json", env={"DISCORD_TOKEN": "x", **env})
    return PlaygroundBot(cfg, Store())


def test_all_modules_load_and_commands_are_valid(tmp_path):
    async def run():
        bot = make_bot(tmp_path)
        for name in MODULES:
            assert await bot.load_module(name), name
        assert bot.loaded_modules == list(MODULES)
        top = bot.tree.get_commands()
        names = [c.name for c in top]
        assert len(names) == len(set(names)), "duplicate command names"
        assert len(top) <= 100                                   # Discord's limit of top-level commands
        for cmd in top:
            if isinstance(cmd, app_commands.Group):
                assert len(cmd.commands) <= 25, cmd.name
        assert {"modules", "help", "warn", "rank", "poll", "giveaway", "tickets", "play", "uno", "rce"} <= set(names)
        # unloading every module also removes its commands and background tasks
        for name in list(bot.loaded_modules):
            await bot.unload_module(name)
        assert bot.tree.get_commands() == [] and bot.loaded_modules == []
        await bot.close()

    asyncio.run(run())


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_rce_bot_can_ask_for_levels_and_coins(tmp_path):
    async def run():
        port = _port()
        bot = make_bot(tmp_path, BRIDGE_SECRET=SECRET, BRIDGE_PORT=str(port))
        await bot.start_bridge()
        assert bot.bridge is not None
        for name in ("levels", "economy", "rce_link"):
            await bot.load_module(name)
        guild = SimpleNamespace(id=5, name="Lab", member_count=3, get_member=lambda uid: object() if uid == 7 else None)
        bot._connection._guilds = {5: guild}                     # pretend the bot is in one server
        bot.get_cog("Levels").data.set("5:7", 260)
        bot.get_cog("Economy").wallets.add(5, 7, 42)
        rce = import_bridge().Bridge(SECRET, "rce", peer_url=f"http://127.0.0.1:{port}")
        try:
            answer = await rce.ask("member", {"discord_id": "7"})
            assert answer == {"discord_id": 7, "servers": [{"guild_id": 5, "guild": "Lab", "xp": 260, "level": 2,
                                                            "balance": 42, "currency": "coins"}]}
            assert (await rce.ask("guilds"))["guilds"] == [{"id": 5, "name": "Lab", "members": 3}]
            with pytest.raises(import_bridge().BridgeError):
                await rce.ask("member", {})
            await bot.unload_module("rce_link")                   # handlers go away with the module
            with pytest.raises(Exception, match="unknown request"):
                await rce.ask("member", {"discord_id": 7})
        finally:
            await rce.close()
            bot._connection._guilds = {}
            await bot.close()

    asyncio.run(run())


def test_website_lists_switches_and_sets_modules_over_the_bridge(tmp_path):
    async def run():
        port = _port()
        bot = make_bot(tmp_path, BRIDGE_SECRET=SECRET, BRIDGE_PORT=str(port))
        bot.sync_commands = lambda: asyncio.sleep(0)             # no Discord here
        await bot.start_bridge()
        await bot.load_module("core_admin")
        rce = import_bridge().Bridge(SECRET, "rce", peer_url=f"http://127.0.0.1:{port}")
        err = import_bridge().BridgeError
        try:
            listed = {m["name"]: m for m in (await rce.ask("modules"))["modules"]}
            assert set(listed) == set(MODULES) and listed["core_admin"]["always_on"]
            assert listed["levels"]["settings"]["level_roles"] == {}
            r = await rce.ask("module_toggle", {"name": "levels", "enabled": True})
            assert r["loaded"] and "levels" in bot.loaded_modules and bot.config.enabled("levels")
            with pytest.raises(err, match="can't be switched off"):
                await rce.ask("module_toggle", {"name": "core_admin", "enabled": False})
            # IDs come as text from the browser and are stored as numbers
            await rce.ask("module_set", {"name": "levels", "key": "no_xp_role_ids",
                                         "value": ["123456789012345678"]})
            await rce.ask("module_set", {"name": "levels", "key": "level_roles",
                                         "value": {"5": "123456789012345679"}})
            await rce.ask("module_set", {"name": "levels", "key": "levelup_channel", "value": "223456789012345678"})
            saved = bot.config.module("levels", {})
            assert saved["no_xp_role_ids"] == [123456789012345678] and saved["level_roles"] == {"5": 123456789012345679}
            assert saved["levelup_channel"] == 223456789012345678
            for bad, msg in ((("levels", "nope", 1), "Unknown setting"), (("levels", "no_xp_role_ids", ["x"]), "IDs"),
                             (("nope", "a", 1), "Unknown module"), (("levels", "level_roles", [1]), "JSON object")):
                with pytest.raises(err, match=msg):
                    await rce.ask("module_set", {"name": bad[0], "key": bad[1], "value": bad[2]})
            await rce.ask("module_toggle", {"name": "levels", "enabled": False})
            assert "levels" not in bot.loaded_modules and not bot.config.enabled("levels")
        finally:
            await rce.close()
            await bot.close()

    asyncio.run(run())
