"""Level system: XP for chatting (with a cooldown), level-up messages, level roles, /rank and a leaderboard."""
from __future__ import annotations

import random
import time

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, progress_bar, render


def xp_for_level(level: int) -> int:
    """XP needed to go from ``level`` to ``level + 1``."""
    return 5 * level * level + 50 * level + 100


def level_info(total_xp: int) -> tuple[int, int, int]:
    """(level, xp into this level, xp needed for the next level)."""
    level, xp = 0, max(0, int(total_xp))
    while xp >= xp_for_level(level):
        xp -= xp_for_level(level)
        level += 1
    return level, xp, xp_for_level(level)


def total_for_level(level: int) -> int:
    return sum(xp_for_level(n) for n in range(level))


class Levels(Module):
    NAME = "levels"
    DESCRIPTION = "XP for chatting, level-up messages, level roles, /rank and leaderboard."
    DEFAULTS = {
        "xp_min": 15,
        "xp_max": 25,
        "cooldown_seconds": 60,
        "levelup_channel": 0,             # 0 = the channel the member wrote in
        "levelup_message": "🎉 {user} reached **level {level}**!",
        "level_roles": {},                # {"5": role_id, "10": role_id}
        "keep_old_level_roles": True,
        "no_xp_channel_ids": [],
        "no_xp_role_ids": [],
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.last: dict[tuple[int, int], float] = {}

    def xp(self, guild_id: int, user_id: int) -> int:
        return int(self.data.get(f"{guild_id}:{user_id}", 0))

    def add_xp(self, guild_id: int, user_id: int, amount: int) -> tuple[int, int]:
        """Adds XP; returns (old level, new level)."""
        before = self.xp(guild_id, user_id)
        after = max(0, before + amount)
        self.data.set(f"{guild_id}:{user_id}", after)
        return level_info(before)[0], level_info(after)[0]

    def ranking(self, guild_id: int) -> list[tuple[int, int]]:
        prefix = f"{guild_id}:"
        rows = [(int(k[len(prefix):]), int(v)) for k, v in self.data.items().items() if k.startswith(prefix)]
        return sorted(rows, key=lambda r: -r[1])

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
            return
        cfg = self.cfg
        if message.channel.id in set(map(int, cfg["no_xp_channel_ids"])) \
                or any(r.id in set(map(int, cfg["no_xp_role_ids"])) for r in message.author.roles):
            return
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        if now - self.last.get(key, -1e9) < float(cfg["cooldown_seconds"]):
            return
        self.last[key] = now
        old, new = self.add_xp(*key, random.randint(int(cfg["xp_min"]), max(int(cfg["xp_min"]), int(cfg["xp_max"]))))
        if new > old:
            await self.level_up(message.author, new, message.channel)

    async def level_up(self, member: discord.Member, level: int, fallback) -> None:
        roles = {int(k): int(v) for k, v in (self.get("level_roles") or {}).items()}
        earned = [member.guild.get_role(rid) for lvl, rid in roles.items() if lvl <= level]
        earned = [r for r in earned if r and r < member.guild.me.top_role]
        if earned and not self.get("keep_old_level_roles"):
            best = max(((lvl, rid) for lvl, rid in roles.items() if lvl <= level), default=None)
            old = [r for r in member.roles if r.id in roles.values() and (best is None or r.id != best[1])]
            earned = [r for r in earned if best and r.id == best[1]]
            if old:
                await member.remove_roles(*old, reason="Level role replaced")
        missing = [r for r in earned if r not in member.roles]
        if missing:
            try:
                await member.add_roles(*missing, reason=f"Level {level}")
            except discord.HTTPException:
                pass
        channel = self.channel("levelup_channel") or fallback
        if self.get("levelup_message"):
            await channel.send(render(self.get("levelup_message"), user=member.mention, name=member.display_name,
                                      level=level))
        if self.bot.bridge is not None and self.bot.bridge.peer_url:
            await self.bot.bridge.emit("level_up", {"user_id": member.id, "guild_id": member.guild.id,
                                                    "level": level})

    @app_commands.command(description="Your (or someone's) level and XP")
    @app_commands.guild_only()
    async def rank(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        total = self.xp(interaction.guild.id, member.id)
        level, xp, need = level_info(total)
        place = next((i for i, (uid, _) in enumerate(self.ranking(interaction.guild.id), 1) if uid == member.id),
                     None)
        embed = discord.Embed(title=f"{member.display_name} – level {level}", color=0x5865F2,
                              description=f"`{progress_bar(xp, need)}` {xp}/{need} XP\nTotal: {total} XP"
                                          + (f" · Rank #{place}" if place else ""))
        embed.set_thumbnail(url=member.display_avatar.url)
        await interaction.response.send_message(embed=embed)

    levels = app_commands.Group(name="levels", description="Level system", guild_only=True)

    @levels.command(name="top", description="The members with the most XP")
    async def top(self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 50] = 1):
        rows = self.ranking(interaction.guild.id)[(page - 1) * 10: page * 10]
        lines = [f"**{(page - 1) * 10 + i}.** <@{uid}> – level {level_info(xp)[0]} ({xp} XP)"
                 for i, (uid, xp) in enumerate(rows, 1)]
        await interaction.response.send_message(embed=discord.Embed(
            title="🏆 Level leaderboard", description="\n".join(lines) or "Nobody has XP yet.", color=0xF1C40F),
            allowed_mentions=NO_MENTIONS)

    @levels.command(name="set", description="Set a member's level (admins)")
    @app_commands.default_permissions(manage_guild=True)
    async def set_level(self, interaction: discord.Interaction, member: discord.Member,
                        level: app_commands.Range[int, 0, 500]):
        self.data.set(f"{interaction.guild.id}:{member.id}", total_for_level(level))
        await interaction.response.send_message(f"{member} is now level {level}.", ephemeral=True)

    @levels.command(name="reset", description="Reset a member's XP (admins)")
    @app_commands.default_permissions(manage_guild=True)
    async def reset(self, interaction: discord.Interaction, member: discord.Member):
        self.data.delete(f"{interaction.guild.id}:{member.id}")
        await interaction.response.send_message(f"{member}'s XP was reset.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Levels(bot))
