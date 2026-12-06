"""AFK: /afk sets a status; people who mention you get a note; it's removed when you write again."""
from __future__ import annotations

import time

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, fmt_duration, truncate


class Afk(Module):
    NAME = "afk"
    DESCRIPTION = "AFK status with a note for people who mention you."
    DEFAULTS = {"nickname_prefix": "[AFK] "}

    @app_commands.command(description="Mark yourself as away")
    @app_commands.guild_only()
    async def afk(self, interaction: discord.Interaction, reason: app_commands.Range[str, 0, 200] = ""):
        self.data.set(f"{interaction.guild.id}:{interaction.user.id}", {"reason": reason, "since": time.time()})
        prefix = self.get("nickname_prefix")
        if prefix and not interaction.user.display_name.startswith(prefix):
            try:
                await interaction.user.edit(nick=(prefix + interaction.user.display_name)[:32])
            except discord.HTTPException:
                pass
        await interaction.response.send_message(f"💤 You are AFK{': ' + reason if reason else ''}.", ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        gid = message.guild.id
        if self.data.delete(f"{gid}:{message.author.id}"):
            prefix = self.get("nickname_prefix")
            if prefix and message.author.display_name.startswith(prefix):
                try:
                    await message.author.edit(nick=message.author.display_name[len(prefix):] or None)
                except discord.HTTPException:
                    pass
            await message.channel.send(f"👋 Welcome back {message.author.mention}, your AFK status was removed.",
                                       delete_after=6, allowed_mentions=NO_MENTIONS)
        notes = []
        for user in message.mentions[:5]:
            afk = self.data.get(f"{gid}:{user.id}")
            if afk:
                notes.append(f"💤 **{user.display_name}** is AFK ({fmt_duration(time.time() - afk['since'])})"
                             + (f": {truncate(afk['reason'], 200)}" if afk["reason"] else ""))
        if notes:
            await message.reply("\n".join(notes), allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Afk(bot))
