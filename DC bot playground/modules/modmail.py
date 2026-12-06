"""Modmail: members DM the bot, the message appears in a private thread for the team; the team answers in the
thread and the bot forwards it to the member. Only members who wrote first get messages back."""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, truncate


class Modmail(Module):
    NAME = "modmail"
    DESCRIPTION = "DM the bot to reach the team."
    DEFAULTS = {
        "channel": 0,                         # text channel where modmail threads are created
        "greeting": "📨 Your message was sent to the team. They will answer here.",
        "anonymous_staff": False,             # answers show "Team" instead of the staff name
    }

    def thread_for(self, user_id: int) -> int | None:
        return self.data.get(f"user:{user_id}")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if message.guild is None:
            await self.from_member(message)
        elif isinstance(message.channel, discord.Thread):
            uid = self.data.get(f"thread:{message.channel.id}")
            if uid and not message.content.startswith(("!", "//")):
                await self.to_member(message, int(uid))

    async def from_member(self, message: discord.Message) -> None:
        channel = self.channel("channel")
        if not isinstance(channel, discord.TextChannel):
            return
        content = truncate(message.content, 1900) + "".join(f"\n{a.url}" for a in message.attachments[:5])
        thread = channel.guild.get_thread(self.thread_for(message.author.id) or 0)
        if thread is None or thread.archived and thread.locked:
            thread = await channel.create_thread(name=f"📨 {message.author}"[:100],
                                                 type=discord.ChannelType.private_thread, invitable=False)
            self.data.set(f"user:{message.author.id}", thread.id)
            self.data.set(f"thread:{thread.id}", message.author.id)
            await thread.send(f"New modmail from {message.author.mention} ({message.author.id}). Write here to "
                              f"answer; messages starting with `!` or `//` stay internal. `/modmail close` ends it.",
                              allowed_mentions=NO_MENTIONS)
            try:
                await message.author.send(self.get("greeting"))
            except discord.HTTPException:
                pass
        elif thread.archived:
            await thread.edit(archived=False)
        await thread.send(f"**{message.author.display_name}:** {content}", allowed_mentions=NO_MENTIONS)
        await message.add_reaction("✅")

    async def to_member(self, message: discord.Message, user_id: int) -> None:
        user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
        name = "Team" if self.get("anonymous_staff") else message.author.display_name
        text = truncate(message.content, 1900) + "".join(f"\n{a.url}" for a in message.attachments[:5])
        try:
            await user.send(f"**{name}** ({message.guild.name}): {text}")
            await message.add_reaction("📨")
        except discord.HTTPException:
            await message.reply("Could not deliver – the member's DMs are closed.", allowed_mentions=NO_MENTIONS)

    group = app_commands.Group(name="modmail", description="Modmail", guild_only=True,
                               default_permissions=discord.Permissions(manage_messages=True))

    @group.command(name="close", description="Close this modmail thread")
    async def close(self, interaction: discord.Interaction):
        uid = self.data.get(f"thread:{interaction.channel_id}")
        if not uid:
            return await interaction.response.send_message("This is not a modmail thread.", ephemeral=True)
        self.data.delete(f"thread:{interaction.channel_id}")
        self.data.delete(f"user:{uid}")
        await interaction.response.send_message("📪 Closed.")
        try:
            user = self.bot.get_user(int(uid)) or await self.bot.fetch_user(int(uid))
            await user.send(f"📪 Your conversation with the {interaction.guild.name} team was closed. Write again "
                            f"any time.")
        except discord.HTTPException:
            pass
        await interaction.channel.edit(archived=True, locked=True)


async def setup(bot):
    await bot.add_cog(Modmail(bot))
