"""Welcome & boosts: welcome / goodbye messages, automatic roles for new members, thanks for server boosts."""
from __future__ import annotations

import discord
from discord.ext import commands

from core.module import Module
from core.util import render


class Welcomer(Module):
    NAME = "welcomer"
    DESCRIPTION = "Welcome and goodbye messages, auto roles, boost thanks."
    DEFAULTS = {
        "welcome_channel": 0,
        "welcome_message": "Welcome {user} to **{server}**! You are member #{count}.",
        "welcome_embed": True,
        "welcome_dm": "",                    # optional DM to the new member (empty = none)
        "goodbye_channel": 0,
        "goodbye_message": "**{name}** left the server. We are now {count} members.",
        "auto_role_ids": [],                 # roles every new member gets
        "bot_role_ids": [],                  # roles new bots get instead
        "boost_channel": 0,
        "boost_message": "💜 Thank you {user} for boosting **{server}**! We now have {boosts} boosts.",
    }

    @staticmethod
    def values(member: discord.Member) -> dict:
        g = member.guild
        return {"user": member.mention, "name": member.display_name, "tag": str(member), "id": member.id,
                "server": g.name, "count": g.member_count or len(g.members),
                "boosts": g.premium_subscription_count or 0}

    async def _send(self, channel_key: str, template: str, member: discord.Member, color: int) -> None:
        channel = self.channel(channel_key)
        if channel is None or not template:
            return
        text = render(template, **self.values(member))
        if self.get("welcome_embed"):
            embed = discord.Embed(description=text, color=color)
            embed.set_thumbnail(url=member.display_avatar.url)
            await channel.send(content=member.mention if channel_key == "welcome_channel" else None, embed=embed)
        else:
            await channel.send(text)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        ids = self.get("bot_role_ids") if member.bot else self.get("auto_role_ids")
        roles = [r for r in (member.guild.get_role(int(i)) for i in ids or []) if r and r < member.guild.me.top_role]
        if roles:
            try:
                await member.add_roles(*roles, reason="Auto role")
            except discord.HTTPException:
                pass
        if member.bot:
            return
        await self._send("welcome_channel", self.get("welcome_message"), member, 0x57F287)
        if self.get("welcome_dm"):
            try:
                await member.send(render(self.get("welcome_dm"), **self.values(member)))
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if not member.bot:
            await self._send("goodbye_channel", self.get("goodbye_message"), member, 0xED4245)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.premium_since is None and after.premium_since is not None:
            await self._send("boost_channel", self.get("boost_message"), after, 0xF47FFF)


async def setup(bot):
    await bot.add_cog(Welcomer(bot))
