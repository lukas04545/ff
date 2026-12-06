"""Info commands (user, server, role, channel, avatar, bot) and message quotes: a posted message link is shown as
a quote of that message."""
from __future__ import annotations

import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, fmt_duration, truncate

LINK_RE = re.compile(r"https://(?:\w+\.)?discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)")


def ts(dt) -> str:
    return f"<t:{int(dt.timestamp())}:D> (<t:{int(dt.timestamp())}:R>)"


class Info(Module):
    NAME = "info"
    DESCRIPTION = "User/server/role/channel info and message link quotes."
    DEFAULTS = {"quotes": True}

    def __init__(self, bot):
        super().__init__(bot)
        self.started = time.time()

    info = app_commands.Group(name="info", description="Information")

    @info.command(name="user", description="About a member")
    @app_commands.guild_only()
    async def user(self, interaction: discord.Interaction, member: discord.Member | None = None):
        m = member or interaction.user
        embed = discord.Embed(title=str(m), color=m.color if m.color.value else 0x5865F2)
        embed.set_thumbnail(url=m.display_avatar.url)
        embed.add_field(name="ID", value=str(m.id))
        embed.add_field(name="Account created", value=ts(m.created_at), inline=False)
        if m.joined_at:
            embed.add_field(name="Joined", value=ts(m.joined_at), inline=False)
        roles = [r.mention for r in reversed(m.roles) if not r.is_default()]
        embed.add_field(name=f"Roles ({len(roles)})", value=truncate(" ".join(roles), 1000) or "–", inline=False)
        if m.premium_since:
            embed.add_field(name="Boosting since", value=ts(m.premium_since))
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_MENTIONS)

    @info.command(name="server", description="About this server")
    @app_commands.guild_only()
    async def server(self, interaction: discord.Interaction):
        g = interaction.guild
        embed = discord.Embed(title=g.name, description=g.description or None, color=0x5865F2)
        if g.icon:
            embed.set_thumbnail(url=g.icon.url)
        embed.add_field(name="Owner", value=f"<@{g.owner_id}>")
        embed.add_field(name="Members", value=str(g.member_count))
        embed.add_field(name="Boosts", value=f"{g.premium_subscription_count} (level {g.premium_tier})")
        embed.add_field(name="Channels", value=f"{len(g.text_channels)} text · {len(g.voice_channels)} voice")
        embed.add_field(name="Roles", value=str(len(g.roles)))
        embed.add_field(name="Emojis", value=str(len(g.emojis)))
        embed.add_field(name="Created", value=ts(g.created_at), inline=False)
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_MENTIONS)

    @info.command(name="role", description="About a role")
    @app_commands.guild_only()
    async def role(self, interaction: discord.Interaction, role: discord.Role):
        embed = discord.Embed(title=role.name, color=role.color)
        embed.add_field(name="ID", value=str(role.id))
        embed.add_field(name="Members", value=str(len(role.members)))
        embed.add_field(name="Color", value=str(role.color))
        embed.add_field(name="Shown separately", value="yes" if role.hoist else "no")
        embed.add_field(name="Mentionable", value="yes" if role.mentionable else "no")
        embed.add_field(name="Created", value=ts(role.created_at), inline=False)
        await interaction.response.send_message(embed=embed)

    @info.command(name="channel", description="About a channel")
    @app_commands.guild_only()
    async def channel_info(self, interaction: discord.Interaction, channel: discord.abc.GuildChannel | None = None):
        c = channel or interaction.channel
        embed = discord.Embed(title=f"#{c.name}", description=getattr(c, "topic", None), color=0x5865F2)
        embed.add_field(name="ID", value=str(c.id))
        embed.add_field(name="Type", value=str(c.type).replace("_", " "))
        if c.category:
            embed.add_field(name="Category", value=c.category.name)
        embed.add_field(name="Created", value=ts(c.created_at), inline=False)
        await interaction.response.send_message(embed=embed)

    @info.command(name="avatar", description="Show someone's avatar")
    async def avatar(self, interaction: discord.Interaction, user: discord.User | None = None):
        u = user or interaction.user
        embed = discord.Embed(title=f"{u.display_name}'s avatar", color=0x5865F2)
        embed.set_image(url=u.display_avatar.with_size(1024).url)
        await interaction.response.send_message(embed=embed)

    @info.command(name="bot", description="About this bot")
    async def bot_info(self, interaction: discord.Interaction):
        embed = discord.Embed(title="🧪 DC bot playground", color=0x5865F2,
                              description=f"{len(self.bot.loaded_modules)} modules running")
        embed.add_field(name="Servers", value=str(len(self.bot.guilds)))
        embed.add_field(name="Ping", value=f"{self.bot.latency * 1000:.0f} ms")
        embed.add_field(name="Uptime", value=fmt_duration(time.time() - self.started))
        bridge = self.bot.bridge
        embed.add_field(name="Bridge", value="off" if bridge is None else
                        ("connected" if bridge.last_ok and not bridge.last_error else "waiting for the other bot"))
        await interaction.response.send_message(embed=embed)

    # ------------------------------------------------------------ message quotes
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self.get("quotes") or message.author.bot or message.guild is None:
            return
        m = LINK_RE.search(message.content)
        if not m or int(m[1]) != message.guild.id:
            return
        channel = message.guild.get_channel_or_thread(int(m[2]))
        if channel is None or not channel.permissions_for(message.author).read_message_history:
            return            # never leak messages from channels the poster can't read
        try:
            quoted = await channel.fetch_message(int(m[3]))
        except discord.HTTPException:
            return
        embed = discord.Embed(description=truncate(quoted.content, 3000) or "*(no text)*", color=0x99AAB5,
                              timestamp=quoted.created_at)
        embed.set_author(name=quoted.author.display_name, icon_url=quoted.author.display_avatar.url)
        embed.set_footer(text=f"#{channel.name}")
        image = next((a.url for a in quoted.attachments if (a.content_type or "").startswith("image/")), None)
        if image:
            embed.set_image(url=image)
        await message.reply(embed=embed, allowed_mentions=NO_MENTIONS, mention_author=False)


async def setup(bot):
    await bot.add_cog(Info(bot))
