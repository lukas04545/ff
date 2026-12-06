"""Link to the Rust Console Edition bot through ../bridge: server status, online players, stats and leaderboards
from the Rust server, and a live feed of joins / leaves / kills. The RCE bot can ask this bot for levels and coins
of a Discord member. Needs BRIDGE_SECRET (same as in the RCE bot) and BRIDGE_PEER_URL in .env."""
from __future__ import annotations

import discord
from discord import app_commands

from core.module import Module
from core.util import NO_MENTIONS, fmt_duration, truncate

STATS = ["kills", "deaths", "kd", "playtime"]


class RceLink(Module):
    NAME = "rce_link"
    DESCRIPTION = "Data from the Rust Console Edition bot (via the bridge)."
    DEFAULTS = {
        "feed_channel": 0,                         # live feed from the Rust server (0 = off)
        "feed_events": ["player_join", "player_leave", "kill"],
    }

    async def cog_load(self) -> None:
        bridge = self.bot.bridge
        if bridge is None:
            return
        bridge.on_request("member")(self.req_member)
        bridge.on_request("guilds")(self.req_guilds)
        for event in ("player_join", "player_leave", "kill"):
            bridge.on_event(event)(getattr(self, f"ev_{event}"))

    async def cog_unload(self) -> None:
        if self.bot.bridge is not None:
            self.bot.bridge.remove_handlers(self)

    # ------------------------------------------------------------ requests from the RCE bot
    async def req_member(self, data: dict, sender: str) -> dict:
        """Level and coins of a Discord member in every server this bot shares with them."""
        uid = int(data["discord_id"])
        levels, eco = self.bot.get_cog("Levels"), self.bot.get_cog("Economy")
        out = []
        for guild in self.bot.guilds:
            if guild.get_member(uid) is None:
                continue
            entry = {"guild_id": guild.id, "guild": guild.name}
            if levels is not None:
                from modules.levels import level_info
                xp = levels.xp(guild.id, uid)
                entry.update(xp=xp, level=level_info(xp)[0])
            if eco is not None:
                entry.update(balance=eco.wallets.get(guild.id, uid), currency=eco.get("currency"))
            out.append(entry)
        return {"discord_id": uid, "servers": out}

    async def req_guilds(self, data: dict, sender: str) -> dict:
        return {"guilds": [{"id": g.id, "name": g.name, "members": g.member_count} for g in self.bot.guilds]}

    # ------------------------------------------------------------ live feed
    async def _feed(self, event: str, text: str) -> None:
        channel = self.channel("feed_channel")
        if channel is not None and event in (self.get("feed_events") or []):
            await channel.send(text, allowed_mentions=NO_MENTIONS)

    async def ev_player_join(self, data: dict, sender: str) -> None:
        await self._feed("player_join", f"📥 **{discord.utils.escape_markdown(str(data.get('player')))}** joined "
                                        f"the Rust server")

    async def ev_player_leave(self, data: dict, sender: str) -> None:
        await self._feed("player_leave", f"📤 **{discord.utils.escape_markdown(str(data.get('player')))}** left "
                                         f"the Rust server")

    async def ev_kill(self, data: dict, sender: str) -> None:
        k, v = (discord.utils.escape_markdown(str(data.get(x))) for x in ("killer", "victim"))
        await self._feed("kill", f"💀 **{k}** killed **{v}**")

    # ------------------------------------------------------------ commands
    group = app_commands.Group(name="rce", description="Rust Console Edition server (via the RCE bot)")

    async def ask(self, interaction: discord.Interaction, action: str, data: dict | None = None):
        bridge = self.bot.bridge
        if bridge is None:
            await interaction.response.send_message("The bridge to the RCE bot is not set up (BRIDGE_SECRET).",
                                                    ephemeral=True)
            return None
        await interaction.response.defer()
        try:
            return await bridge.ask(action, data)
        except Exception as e:                      # BridgeError / bad answer
            await interaction.followup.send(f"⚠️ The RCE bot did not answer: {truncate(str(e), 200)}")
            return None

    @group.command(name="status", description="Is the Rust server online?")
    async def status(self, interaction: discord.Interaction):
        info = await self.ask(interaction, "status")
        if info is None:
            return
        embed = discord.Embed(title=info.get("hostname") or "Rust server",
                              color=0x57F287 if info["online"] else 0xED4245,
                              description="🟢 Online" if info["online"] else "🔴 Offline")
        if info["online"]:
            embed.add_field(name="Players", value=f"{info['players']}/{info['max_players']}")
            embed.add_field(name="Queue", value=str(info["queued"]))
        await interaction.followup.send(embed=embed)

    @group.command(name="online", description="Who is playing right now")
    async def online(self, interaction: discord.Interaction):
        info = await self.ask(interaction, "online")
        if info is None:
            return
        players = info.get("players") or []
        text = ", ".join(discord.utils.escape_markdown(p) for p in players) or "Nobody is online."
        await interaction.followup.send(embed=discord.Embed(title=f"🎮 Online ({len(players)})",
                                                            description=truncate(text, 4000), color=0x5865F2))

    @group.command(name="stats", description="Rust stats of a member (linked account) or a player name")
    async def stats(self, interaction: discord.Interaction, member: discord.Member | None = None, player: str = ""):
        data = {"player": player} if player else {"discord_id": (member or interaction.user).id}
        info = await self.ask(interaction, "player_stats", data)
        if info is None:
            return
        if not info.get("player"):
            return await interaction.followup.send("No linked Rust account – link it with the RCE bot first.")
        s = info.get("stats")
        if not s:
            return await interaction.followup.send(f"No stats for **{info['player']}** yet.")
        kd = s["kills"] / max(1, s["deaths"])
        embed = discord.Embed(title=f"📊 {info['player']}", color=0xE67E22,
                              description="🟢 online now" if info.get("online") else None)
        embed.add_field(name="Kills", value=str(s["kills"]))
        embed.add_field(name="Deaths", value=str(s["deaths"]))
        embed.add_field(name="K/D", value=f"{kd:.2f}")
        embed.add_field(name="Playtime", value=fmt_duration(s["playtime_seconds"] or 0))
        await interaction.followup.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @group.command(name="top", description="Rust leaderboard")
    @app_commands.choices(stat=[app_commands.Choice(name=s, value=s) for s in STATS])
    async def top(self, interaction: discord.Interaction, stat: str = "kills"):
        info = await self.ask(interaction, "leaderboard", {"stat": stat, "limit": 10})
        if info is None:
            return
        lines = [f"**{i}.** {discord.utils.escape_markdown(r['player'])} – {r['kills']} kills · {r['deaths']} deaths"
                 + (f" · {fmt_duration(r['playtime_seconds'])}" if stat == "playtime" else "")
                 for i, r in enumerate(info.get("rows") or [], 1)]
        await interaction.followup.send(embed=discord.Embed(title=f"🏆 Top {stat}",
                                                            description="\n".join(lines) or "No data yet.",
                                                            color=0xF1C40F))

    @group.command(name="bridge", description="Bridge connection status")
    @app_commands.default_permissions(manage_guild=True)
    async def bridge_status(self, interaction: discord.Interaction):
        info = await self.ask(interaction, "ping")
        if info is None:
            return
        await interaction.followup.send(f"🌉 Connected to **{info.get('name')}** (protocol {info.get('version')}). "
                                        f"It answers: {', '.join(info.get('actions') or [])}", ephemeral=True)


async def setup(bot):
    await bot.add_cog(RceLink(bot))
