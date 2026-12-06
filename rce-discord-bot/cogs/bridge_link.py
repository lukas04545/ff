"""Bridge to a second bot of the owner (the repository's bridge/ package, e.g. the "DC bot playground" bot).

Off unless BRIDGE_SECRET is set. The other bot can ask (read-only):

* ``status``        – server online, players, max players, queue
* ``online``        – names of the players online right now
* ``linked_player`` – the gamertag linked to a Discord ID
* ``player_stats``  – kills / deaths / playtime of a player (by name or linked Discord ID)
* ``leaderboard``   – top players by kills / deaths / kd / playtime

and this bot tells it about ``player_join``, ``player_leave`` and PvP ``kill`` events. Events the other bot sends
are dispatched as ``on_bridge_event(event, data, sender)`` so cogs and plugins can react. Nothing the other bot
sends can run console commands, change data or ping anyone.
"""
from __future__ import annotations

import importlib
import logging
import sys
from pathlib import Path

from discord.ext import commands

from storage import LEADERBOARD_COLUMNS

log = logging.getLogger("rce.bridge")
BOT_DIR = Path(__file__).resolve().parent.parent


def import_bridge():
    """The bridge package: next to the bot (ZIP installs get it from the updater) or in the repository root
    (git checkouts). None if it is missing."""
    for extra in (None, BOT_DIR.parent):
        if extra is not None and str(extra) not in sys.path:
            sys.path.append(str(extra))
        try:
            return importlib.import_module("bridge")
        except ImportError:
            continue
    return None


class BridgeLink(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.bridge = None

    async def cog_load(self) -> None:
        await self.enable()

    async def enable(self) -> bool:
        """Start the bridge with the current config (also later, e.g. when the playground bot is switched on and
        a secret was just created). True if it runs."""
        cfg = self.bot.config
        import saas_mode
        if self.bridge is not None:
            self.bridge.peer_url = (cfg.bridge_peer_url or "").rstrip("/")
            return True
        if not cfg.bridge_secret or saas_mode.enabled():      # hosted servers never open their own ports
            return False
        mod = import_bridge()
        if mod is None:
            log.warning("BRIDGE_SECRET is set but the bridge/ folder is missing – bridge off.")
            return False
        try:
            self.bridge = mod.Bridge(cfg.bridge_secret, "rce", peer_url=cfg.bridge_peer_url)
        except ValueError as e:
            log.warning("Bridge off: %s", e)
            return False
        self.register(self.bridge)
        try:
            await self.bridge.start(cfg.bridge_host, cfg.bridge_port)
        except OSError as e:
            log.warning("Bridge could not listen on port %s: %s", cfg.bridge_port, e)
        self.bot.bridge = self.bridge
        return True

    async def cog_unload(self) -> None:
        if self.bridge is not None:
            await self.bridge.close()
            self.bot.bridge = None

    # ------------------------------------------------------------ requests from the other bot

    def register(self, bridge) -> None:
        bridge.on_request("status")(self.req_status)
        bridge.on_request("online")(self.req_online)
        bridge.on_request("linked_player")(self.req_linked)
        bridge.on_request("player_stats")(self.req_stats)
        bridge.on_request("leaderboard")(self.req_leaderboard)
        bridge.on_event()(self.on_any_event)

    async def req_status(self, data: dict, sender: str) -> dict:
        info = self.bot.server_info or {}
        online = bool(self.bot.rcon.connected and info)
        return {"online": online,
                "players": int(info.get("Players") or len(self.bot.online_players)) if online else 0,
                "max_players": int(info.get("MaxPlayers") or 0) if online else 0,
                "queued": int(info.get("Queued") or 0) if online else 0,
                "hostname": str(info.get("Hostname") or "")[:100]}

    async def req_online(self, data: dict, sender: str) -> dict:
        return {"players": sorted(self.bot.online_players)[:300]}

    @staticmethod
    def _user_id(data: dict) -> int:
        try:
            return int(data["discord_id"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("discord_id missing") from None

    async def req_linked(self, data: dict, sender: str) -> dict:
        return {"player": self.bot.db.linked_player(self._user_id(data))}

    async def req_stats(self, data: dict, sender: str) -> dict:
        player = str(data.get("player") or "")[:64]
        if not player and data.get("discord_id") not in (None, ""):
            player = self.bot.db.linked_player(self._user_id(data)) or ""
        if not player:
            return {"player": None, "stats": None}
        row = self.bot.db.player(player)
        return {"player": player, "online": player in self.bot.online_players,
                "stats": {k: row[k] for k in ("kills", "deaths", "playtime_seconds", "first_seen", "last_seen")}
                if row else None}

    async def req_leaderboard(self, data: dict, sender: str) -> dict:
        stat = str(data.get("stat") or "kills")
        if stat not in LEADERBOARD_COLUMNS:
            raise ValueError(f"stat must be one of {', '.join(LEADERBOARD_COLUMNS)}")
        limit = max(1, min(int(data.get("limit") or 10), 25))
        return {"stat": stat, "rows": [{"player": r["name"], "kills": r["kills"], "deaths": r["deaths"],
                                        "playtime_seconds": r["playtime_seconds"]}
                                       for r in self.bot.db.leaderboard(stat, limit)]}

    async def on_any_event(self, event: str, data: dict, sender: str) -> None:
        self.bot.dispatch("bridge_event", event, data, sender)

    # ------------------------------------------------------------ events to the other bot

    @commands.Cog.listener()
    async def on_rce_player_join(self, name: str) -> None:
        if self.bridge is not None and self.bridge.peer_url:
            await self.bridge.emit("player_join", {"player": name})

    @commands.Cog.listener()
    async def on_rce_player_leave(self, name: str) -> None:
        if self.bridge is not None and self.bridge.peer_url:
            await self.bridge.emit("player_leave", {"player": name})

    @commands.Cog.listener()
    async def on_rce_kill(self, ev) -> None:
        if self.bridge is not None and self.bridge.peer_url and ev.is_pvp:
            await self.bridge.emit("kill", {"killer": ev.killer, "victim": ev.victim})


async def setup(bot) -> None:
    await bot.add_cog(BridgeLink(bot))
