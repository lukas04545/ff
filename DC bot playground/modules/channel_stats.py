"""Channel stats: channels whose names show live numbers (members, humans, bots, online, boosts, channels, roles).
Discord allows only 2 renames per channel every 10 minutes, so names are refreshed every 10 minutes."""
from __future__ import annotations

import discord
from discord.ext import tasks

from core.module import Module
from core.util import render


def guild_values(guild: discord.Guild) -> dict:
    members = guild.members
    humans = sum(1 for m in members if not m.bot)
    return {"members": guild.member_count or len(members), "humans": humans, "bots": len(members) - humans,
            "online": sum(1 for m in members if m.status is not discord.Status.offline and not m.bot),
            "boosts": guild.premium_subscription_count or 0, "boost_level": guild.premium_tier,
            "channels": len(guild.channels), "roles": len(guild.roles), "server": guild.name}


class ChannelStats(Module):
    NAME = "channel_stats"
    DESCRIPTION = "Channel names with live server numbers."
    # {"channel_id": "👥 Members: {members}"} – placeholders: members humans bots online boosts boost_level
    # channels roles server
    DEFAULTS = {"channels": {}}

    async def cog_load(self) -> None:
        self.updater.start()

    async def cog_unload(self) -> None:
        self.updater.cancel()

    @tasks.loop(minutes=10)
    async def updater(self):
        for cid, template in (self.get("channels") or {}).items():
            channel = self.bot.get_channel(int(cid))
            if channel is None:
                continue
            name = render(template, **guild_values(channel.guild))[:100]
            if channel.name != name:
                try:
                    await channel.edit(name=name, reason="Channel stats")
                except discord.HTTPException:
                    pass

    @updater.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(ChannelStats(bot))
