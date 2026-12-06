"""Reminders: /remind me in 2h to … – by DM (default) or in the channel; list and delete your reminders."""
from __future__ import annotations

import time

import discord
from discord import app_commands
from discord.ext import tasks

from core.module import Module
from core.util import fmt_duration, parse_duration, truncate

MAX_PER_USER = 25


class Reminders(Module):
    NAME = "reminders"
    DESCRIPTION = "Personal reminders by DM or in the channel."
    DEFAULTS = {}

    async def cog_load(self) -> None:
        self.sender.start()

    async def cog_unload(self) -> None:
        self.sender.cancel()

    def mine(self, user_id: int) -> list[tuple[str, dict]]:
        return sorted(((k, v) for k, v in self.data.items().items() if k != "counter" and v["user"] == user_id),
                      key=lambda kv: kv[1]["at"])

    group = app_commands.Group(name="remind", description="Reminders")

    @group.command(name="me", description="Remind me later")
    @app_commands.rename(in_="in")
    @app_commands.describe(in_="e.g. 10m, 2h30m, 3d", here="post it in this channel instead of a DM")
    async def me(self, interaction: discord.Interaction, in_: str, about: app_commands.Range[str, 1, 1000],
                 here: bool = False):
        seconds = parse_duration(in_)
        if not seconds or seconds > 366 * 86400:
            return await interaction.response.send_message("Time like 10m, 2h, 3d or 1w (max 1 year).",
                                                           ephemeral=True)
        if len(self.mine(interaction.user.id)) >= MAX_PER_USER:
            return await interaction.response.send_message(f"You have {MAX_PER_USER} reminders already.",
                                                           ephemeral=True)
        rid = self.data.update("counter", lambda v: int(v or 0) + 1, 0)
        self.data.set(str(rid), {"user": interaction.user.id, "at": time.time() + seconds, "text": about,
                                 "channel": interaction.channel_id if here and interaction.guild else 0})
        await interaction.response.send_message(f"⏰ I'll remind you in {fmt_duration(seconds)} (#{rid}).",
                                                ephemeral=True)

    @group.command(name="list", description="Your reminders")
    async def list_cmd(self, interaction: discord.Interaction):
        lines = [f"**#{k}** <t:{int(v['at'])}:R> – {truncate(v['text'], 80)}"
                 for k, v in self.mine(interaction.user.id)]
        await interaction.response.send_message("\n".join(lines) or "No reminders.", ephemeral=True)

    @group.command(name="delete", description="Delete one of your reminders")
    async def delete(self, interaction: discord.Interaction, number: int):
        r = self.data.get(str(number))
        if not r or r["user"] != interaction.user.id:
            return await interaction.response.send_message("Not found.", ephemeral=True)
        self.data.delete(str(number))
        await interaction.response.send_message("Deleted.", ephemeral=True)

    @tasks.loop(seconds=20)
    async def sender(self):
        now = time.time()
        for key, r in list(self.data.items().items()):
            if key == "counter" or r["at"] > now:
                continue
            self.data.delete(key)
            text = f"⏰ Reminder: {r['text']}"
            channel = self.bot.get_channel(r["channel"]) if r.get("channel") else None
            try:
                if channel is not None:
                    await channel.send(f"<@{r['user']}> {text}",
                                       allowed_mentions=discord.AllowedMentions(users=[discord.Object(r["user"])],
                                                                                everyone=False, roles=False))
                else:
                    user = self.bot.get_user(r["user"]) or await self.bot.fetch_user(r["user"])
                    await user.send(text)
            except discord.HTTPException:
                pass

    @sender.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Reminders(bot))
