"""Voice: join-to-create temporary voice channels (owner can rename / lock / set a limit), a note in a text channel
when someone joins a watched voice channel (optionally pinging up to 5 chosen staff members), and roles while in
voice."""
from __future__ import annotations

import time

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, render, user_pings


class Voice(Module):
    NAME = "voice"
    DESCRIPTION = "Temporary voice channels, voice join notes and voice roles."
    DEFAULTS = {
        "create_channel_ids": [],          # joining one of these creates your own channel
        "temp_category_id": 0,             # 0 = the category of the join channel
        "temp_name": "🔊 {name}'s channel",
        "notify_channel_ids": [],          # voice channels to watch (e.g. a support waiting room)
        "notify_text_channel": 0,
        "notify_user_ids": [],             # up to 5 specific people who get pinged (never roles)
        "notify_message": "🔔 {user} joined {channel}.",
        "notify_cooldown_seconds": 300,
        "voice_role_id": 0,                # role while in any voice channel (0 = off)
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.notified: dict[int, float] = {}

    def temp_owner(self, channel_id: int) -> int | None:
        return self.data.get(f"temp:{channel_id}")

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
        if member.bot:
            return
        cfg = self.cfg
        # role while in voice
        role = self.role(member.guild, "voice_role_id")
        if role is not None and role < member.guild.me.top_role:
            try:
                if after.channel and role not in member.roles:
                    await member.add_roles(role, reason="In voice")
                elif after.channel is None and role in member.roles:
                    await member.remove_roles(role, reason="Left voice")
            except discord.HTTPException:
                pass
        # join-to-create
        if after.channel and after.channel.id in set(map(int, cfg["create_channel_ids"])):
            category = member.guild.get_channel(int(cfg["temp_category_id"] or 0)) or after.channel.category
            channel = await member.guild.create_voice_channel(
                render(cfg["temp_name"], name=member.display_name)[:100], category=category,
                overwrites={**(category.overwrites if category else {}),
                            member: discord.PermissionOverwrite(manage_channels=True, move_members=True,
                                                                connect=True)},
                reason="Temporary voice channel")
            self.data.set(f"temp:{channel.id}", member.id)
            try:
                await member.move_to(channel)
            except discord.HTTPException:
                await channel.delete()
                self.data.delete(f"temp:{channel.id}")
        # delete empty temp channels
        if before.channel and before.channel != after.channel and self.temp_owner(before.channel.id) \
                and not before.channel.members:
            try:
                await before.channel.delete(reason="Temporary channel empty")
            except discord.HTTPException:
                pass
            self.data.delete(f"temp:{before.channel.id}")
        # join note
        if after.channel and after.channel != before.channel \
                and after.channel.id in set(map(int, cfg["notify_channel_ids"])):
            text_channel = self.channel("notify_text_channel")
            last = self.notified.get(after.channel.id, 0)
            if text_channel is not None and time.monotonic() - last >= float(cfg["notify_cooldown_seconds"]):
                self.notified[after.channel.id] = time.monotonic()
                pings = user_pings(cfg["notify_user_ids"])
                ids = [int(u) for u in cfg["notify_user_ids"]][:5]
                await text_channel.send(
                    (pings + " " if pings else "") + render(cfg["notify_message"], user=member.mention,
                                                            name=member.display_name,
                                                            channel=after.channel.mention),
                    allowed_mentions=discord.AllowedMentions(users=[discord.Object(i) for i in ids],
                                                             everyone=False, roles=False)
                    if ids else NO_MENTIONS)

    group = app_commands.Group(name="voice", description="Your temporary voice channel", guild_only=True)

    async def _own(self, interaction: discord.Interaction) -> discord.VoiceChannel | None:
        channel = getattr(interaction.user.voice, "channel", None)
        if channel is None or self.temp_owner(channel.id) != interaction.user.id:
            await interaction.response.send_message("Join your own temporary channel first.", ephemeral=True)
            return None
        return channel

    @group.command(name="rename", description="Rename your temporary channel")
    async def rename(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 90]):
        if channel := await self._own(interaction):
            await channel.edit(name=name)
            await interaction.response.send_message("Renamed.", ephemeral=True)

    @group.command(name="limit", description="Set a user limit (0 = none)")
    async def limit(self, interaction: discord.Interaction, users: app_commands.Range[int, 0, 99]):
        if channel := await self._own(interaction):
            await channel.edit(user_limit=users)
            await interaction.response.send_message("Limit set.", ephemeral=True)

    @group.command(name="lock", description="Lock or unlock your channel")
    async def lock(self, interaction: discord.Interaction, locked: bool = True):
        if channel := await self._own(interaction):
            await channel.set_permissions(interaction.guild.default_role, connect=False if locked else None)
            await interaction.response.send_message("Locked." if locked else "Unlocked.", ephemeral=True)

    @group.command(name="transfer", description="Give your channel to someone in it")
    async def transfer(self, interaction: discord.Interaction, member: discord.Member):
        if channel := await self._own(interaction):
            if member not in channel.members:
                return await interaction.response.send_message("They are not in your channel.", ephemeral=True)
            self.data.set(f"temp:{channel.id}", member.id)
            await channel.set_permissions(member, manage_channels=True, move_members=True, connect=True)
            await interaction.response.send_message(f"{member.mention} owns the channel now.",
                                                    allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Voice(bot))
