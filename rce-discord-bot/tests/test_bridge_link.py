"""The bridge to a second bot: the RCE side answers read-only requests, forwards events, and ZIP updates ship
the repository's bridge/ folder next to the bot."""
import asyncio
import io
import socket
import zipfile
from types import SimpleNamespace

import pytest

from cogs import bridge_link
from updater import Updater

SECRET = "test-bridge-secret-123456"


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def bot():
    class DB:
        def linked_player(self, uid):
            return {7: "Bob"}.get(uid)

        def player(self, name):
            return {"kills": 5, "deaths": 2, "playtime_seconds": 60, "first_seen": "a", "last_seen": "b"} \
                if name == "Bob" else None

        def leaderboard(self, stat, limit):
            return [{"name": "Bob", "kills": 5, "deaths": 2, "playtime_seconds": 60}][:limit]

    dispatched = []
    return SimpleNamespace(
        config=SimpleNamespace(bridge_secret=SECRET, bridge_peer_url="", bridge_host="127.0.0.1",
                               bridge_port=_port()),
        server_info={"Players": 3, "MaxPlayers": 50, "Queued": 1, "Hostname": "My server"},
        rcon=SimpleNamespace(connected=True), online_players={"Bob": {}, "Al": {}}, db=DB(),
        dispatch=lambda *a: dispatched.append(a), dispatched=dispatched, bridge=None)


def test_bridge_package_found_from_the_repository():
    mod = bridge_link.import_bridge()
    assert mod is not None and hasattr(mod, "Bridge")


def test_requests_and_events_over_the_bridge(bot):
    async def run():
        cog = bridge_link.BridgeLink(bot)
        await cog.cog_load()
        assert bot.bridge is cog.bridge
        peer = bridge_link.import_bridge().Bridge(SECRET, "playground",
                                                  peer_url=f"http://127.0.0.1:{bot.config.bridge_port}")
        try:
            assert await peer.ask("status") == {"online": True, "players": 3, "max_players": 50, "queued": 1,
                                                "hostname": "My server"}
            assert await peer.ask("online") == {"players": ["Al", "Bob"]}
            assert await peer.ask("linked_player", {"discord_id": "7"}) == {"player": "Bob"}
            stats = await peer.ask("player_stats", {"discord_id": 7})
            assert stats["player"] == "Bob" and stats["online"] and stats["stats"]["kills"] == 5
            assert (await peer.ask("player_stats", {"player": "Nobody"}))["stats"] is None
            assert (await peer.ask("leaderboard", {"stat": "kills"}))["rows"][0]["player"] == "Bob"
            with pytest.raises(Exception, match="stat must be"):
                await peer.ask("leaderboard", {"stat": "DROP TABLE"})
            with pytest.raises(Exception, match="discord_id"):
                await peer.ask("linked_player", {})
            with pytest.raises(Exception, match="unknown request"):
                await peer.ask("console", {"command": "quit"})          # no way to run commands
            assert await peer.emit("level_up", {"user_id": 7, "level": 3})
            await asyncio.sleep(0.05)
            assert bot.dispatched == [("bridge_event", "level_up", {"user_id": 7, "level": 3}, "playground")]
        finally:
            await peer.close()
            await cog.cog_unload()
        assert bot.bridge is None

    asyncio.run(run())


def test_bridge_off_without_secret(bot):
    bot.config.bridge_secret = ""
    cog = bridge_link.BridgeLink(bot)
    asyncio.run(cog.cog_load())
    assert cog.bridge is None and bot.bridge is None


def test_zip_update_ships_the_bridge_folder(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ff-x/rce-discord-bot/bot.py", "x = 1\n")
        zf.writestr("ff-x/bridge/__init__.py", "y = 2\n")
        zf.writestr("ff-x/bridge/tests/test_bridge.py", "z = 3\n")
        zf.writestr("ff-x/DC bot playground/bot.py", "other bot\n")
        zf.writestr("ff-x/DC bot playground/tests/test_core.py", "t\n")
        zf.writestr("ff-x/android/app.txt", "not shipped\n")
    files = Updater.__new__(Updater)._files_from_zip(buf.getvalue())
    # the playground bot ships too: hosted servers (control_plane/playground.py) run it from the code folder
    assert files == {"bot.py": b"x = 1\n", "bridge/__init__.py": b"y = 2\n",
                     "DC bot playground/bot.py": b"other bot\n"}


def test_hosted_servers_only_with_the_control_planes_bridge(bot, monkeypatch):
    import config
    import saas_mode
    import settings_schema
    monkeypatch.setattr(saas_mode, "enabled", lambda: True)
    monkeypatch.delenv("SAAS_BRIDGE", raising=False)
    cog = bridge_link.BridgeLink(bot)
    asyncio.run(cog.cog_load())
    assert cog.bridge is None                                  # a secret alone isn't enough when hosted
    monkeypatch.setenv("SAAS_BRIDGE", "1")                     # set by the control plane (playground on)
    asyncio.run(cog.cog_load())
    assert cog.bridge is not None
    asyncio.run(cog.cog_unload())
    # the tenant can't set it: not on the settings page, locked, and pinned over its .env
    keys = {f.key for f in settings_schema.FIELDS}
    assert not keys & {"BRIDGE_SECRET", "BRIDGE_PEER_URL", "BRIDGE_PORT", "BRIDGE_HOST", "SAAS_BRIDGE"}
    assert {"BRIDGE_SECRET", "BRIDGE_PEER_URL", "BRIDGE_PORT", "BRIDGE_HOST"} <= saas_mode.LOCKED_SETTINGS
    assert {"SAAS_BRIDGE", "BRIDGE_SECRET", "BRIDGE_PEER_URL", "BRIDGE_PORT"} <= set(config.SAAS_ENV_KEYS)
