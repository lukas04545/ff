"""Admin tools: move channels, copy emojis from other servers, clone a channel and role bans (a member can't get a
role back, e.g. after a punishment)."""
from __future__ import annotations

import re

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS

EMOJI_RE = re.compile(r"<(a?):(\w{2,32}):(\d{15,21})>")


class AdminTools(Module):
    NAME = "admin_tools"
    DESCRIPTION = "Move channels, copy emojis, clone channels, role bans."
    DEFAULTS = {}

    group = app_commands.Group(name="tools", description="Admin tools", guild_only=True,
                               default_permissions=discord.Permissions(manage_guild=True))

    @group.command(name="movechannel", description="Move a channel to another category / position")
    async def movechannel(self, interaction: discord.Interaction, channel: discord.abc.GuildChannel,
                          category: discord.CategoryChannel | None = None, position: int | None = None):
        kwargs = {}
        if category is not None:
            kwargs["category"] = category
        if position is not None:
            kwargs["position"] = max(0, position)
        if not kwargs:
            return await interaction.response.send_message("Give a category and/or a position.", ephemeral=True)
        await channel.edit(**kwargs, reason=str(interaction.user))
        await interaction.response.send_message(f"Moved {channel.mention}.", ephemeral=True)

    @group.command(name="clonechannel", description="Copy a channel with its permissions")
    async def clonechannel(self, interaction: discord.Interaction, channel: discord.abc.GuildChannel,
                           name: str = ""):
        new = await channel.clone(name=name or None, reason=str(interaction.user))
        await interaction.response.send_message(f"Created {new.mention}.", ephemeral=True)

    @group.command(name="copyemoji", description="Add emojis from other servers (paste them)")
    async def copyemoji(self, interaction: discord.Interaction, emojis: str):
        found = EMOJI_RE.findall(emojis)[:10]
        if not found:
            return await interaction.response.send_message("Paste one or more custom emojis.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        added = []
        async with aiohttp.ClientSession() as session:
            for animated, name, eid in found:
                url = f"https://cdn.discordapp.com/emojis/{eid}.{'gif' if animated else 'png'}"
                try:
                    async with session.get(url) as resp:
                        image = await resp.read()
                    emoji = await interaction.guild.create_custom_emoji(name=name, image=image,
                                                                        reason=str(interaction.user))
                    added.append(str(emoji))
                except (aiohttp.ClientError, discord.HTTPException):
                    continue
        await interaction.followup.send(f"Added: {' '.join(added)}" if added else "Could not add them (emoji slots "
                                        "full?).", ephemeral=True)

    @group.command(name="roleban", description="Take a role and stop the member from getting it back")
    async def roleban(self, interaction: discord.Interaction, member: discord.Member, role: discord.Role,
                      banned: bool = True):
        key = f"{interaction.guild.id}:{member.id}"
        bans = set(self.data.get(key, []))
        if banned:
            bans.add(role.id)
            if role in member.roles and role < interaction.guild.me.top_role:
                await member.remove_roles(role, reason=f"Role ban by {interaction.user}")
        else:
            bans.discard(role.id)
        self.data.set(key, sorted(bans))
        text = f"{member.mention} can no longer get {role.mention}." if banned else \
            f"{member.mention} can get {role.mention} again."
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_MENTIONS)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        bans = set(self.data.get(f"{after.guild.id}:{after.id}", []))
        bad = [r for r in after.roles if r.id in bans and r not in before.roles and r < after.guild.me.top_role]
        if bad:
            try:
                await after.remove_roles(*bad, reason="Role ban")
            except discord.HTTPException:
                pass



async def setup(bot):
    await bot.add_cog(AdminTools(bot))
