"""Automation: timed messages, auto-publish in announcement channels, a thread for every message, auto-delete
after a while, and sticky messages that stay at the bottom of a channel."""
from __future__ import annotations

import asyncio
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.module import Module
from core.util import NO_MENTIONS, parse_duration, render, truncate


class Automation(Module):
    NAME = "automation"
    DESCRIPTION = "Timed messages, auto-publish, auto-threads, auto-delete and sticky messages."
    DEFAULTS = {
        # [{"channel": id, "every": "6h", "message": "Don't forget to vote!"}]
        "timed_messages": [],
        "auto_publish_channel_ids": [],
        "auto_thread_channel_ids": [],
        "auto_thread_name": "Discussion: {title}",
        # {"channel_id": "1h"} – delete every message after this time (pinned messages stay)
        "auto_delete": {},
        "sticky_cooldown_seconds": 15,
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.sticky_busy: set[int] = set()
        self.sticky_last: dict[int, float] = {}

    async def cog_load(self) -> None:
        self.ticker.start()

    async def cog_unload(self) -> None:
        self.ticker.cancel()

    # ------------------------------------------------------------ timed messages + auto-delete sweeper
    @tasks.loop(minutes=1)
    async def ticker(self):
        now = time.time()
        for i, tm in enumerate(self.get("timed_messages") or []):
            every = parse_duration(str(tm.get("every", "")))
            channel = self.bot.get_channel(int(tm.get("channel") or 0))
            if not every or every < 300 or channel is None or not tm.get("message"):
                continue          # at least every 5 minutes – no spam
            key = f"timed:{i}:{channel.id}"
            if now - float(self.data.get(key, 0)) >= every:
                self.data.set(key, now)
                try:
                    await channel.send(render(tm["message"], server=getattr(channel.guild, "name", "")),
                                       allowed_mentions=NO_MENTIONS)
                except discord.HTTPException:
                    pass

    @ticker.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------ per message
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.id == self.bot.user.id:
            return
        cfg = self.cfg
        cid = message.channel.id
        if cid in set(map(int, cfg["auto_publish_channel_ids"])) and message.channel.is_news():
            try:
                await message.publish()
            except discord.HTTPException:
                pass
        if cid in set(map(int, cfg["auto_thread_channel_ids"])) and not message.author.bot \
                and isinstance(message.channel, discord.TextChannel):
            title = truncate(message.content.split("\n")[0] or message.author.display_name, 60)
            try:
                await message.create_thread(name=render(cfg["auto_thread_name"], title=title,
                                                        name=message.author.display_name)[:100])
            except discord.HTTPException:
                pass
        delay = parse_duration(str((cfg["auto_delete"] or {}).get(str(cid), "")))
        if delay:
            asyncio.create_task(self._delete_later(message, delay))
        if not message.author.bot and self.data.get(f"sticky:{cid}"):
            await self.repost_sticky(message.channel)

    async def _delete_later(self, message: discord.Message, delay: int) -> None:
        await asyncio.sleep(min(delay, 14 * 86400))
        try:
            if not message.pinned:
                await message.delete()
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------ sticky messages
    async def repost_sticky(self, channel) -> None:
        if channel.id in self.sticky_busy \
                or time.monotonic() - self.sticky_last.get(channel.id, 0) < float(self.get("sticky_cooldown_seconds")):
            return
        self.sticky_busy.add(channel.id)
        try:
            sticky = self.data.get(f"sticky:{channel.id}")
            if not sticky:
                return
            if sticky.get("last"):
                try:
                    await channel.get_partial_message(int(sticky["last"])).delete()
                except discord.HTTPException:
                    pass
            msg = await channel.send(embed=discord.Embed(description=sticky["text"], color=0xFEE75C)
                                     .set_footer(text="📌 Sticky message"), allowed_mentions=NO_MENTIONS)
            sticky["last"] = msg.id
            self.data.set(f"sticky:{channel.id}", sticky)
            self.sticky_last[channel.id] = time.monotonic()
        finally:
            self.sticky_busy.discard(channel.id)

    group = app_commands.Group(name="sticky", description="Sticky messages", guild_only=True,
                               default_permissions=discord.Permissions(manage_messages=True))

    @group.command(name="set", description="Keep a message at the bottom of this channel")
    async def set_sticky(self, interaction: discord.Interaction, text: app_commands.Range[str, 1, 2000]):
        old = self.data.get(f"sticky:{interaction.channel_id}") or {}
        self.data.set(f"sticky:{interaction.channel_id}", {"text": text, "last": old.get("last")})
        self.sticky_last.pop(interaction.channel_id, None)
        await interaction.response.send_message("Sticky message set.", ephemeral=True)
        await self.repost_sticky(interaction.channel)

    @group.command(name="remove", description="Remove the sticky message of this channel")
    async def remove_sticky(self, interaction: discord.Interaction):
        sticky = self.data.get(f"sticky:{interaction.channel_id}")
        self.data.delete(f"sticky:{interaction.channel_id}")
        if sticky and sticky.get("last"):
            try:
                await interaction.channel.get_partial_message(int(sticky["last"])).delete()
            except discord.HTTPException:
                pass
        await interaction.response.send_message("Sticky message removed." if sticky else "There was none.",
                                                ephemeral=True)


async def setup(bot):
    await bot.add_cog(Automation(bot))
