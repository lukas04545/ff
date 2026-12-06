"""Polls with buttons: up to 10 options, optional end time, anonymous mode (results hidden until the end)."""
from __future__ import annotations

import re
import time

import discord
from discord import app_commands
from discord.ext import tasks

from core.module import Module
from core.util import fmt_duration, parse_duration, progress_bar

NUMBERS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]


def tally(poll: dict) -> list[int]:
    counts = [0] * len(poll["options"])
    for choice in poll["votes"].values():
        if 0 <= choice < len(counts):
            counts[choice] += 1
    return counts


def poll_embed(poll: dict, *, final: bool = False) -> discord.Embed:
    counts = tally(poll)
    total = sum(counts)
    show = final or not poll.get("anonymous")
    lines = []
    for i, (opt, n) in enumerate(zip(poll["options"], counts, strict=True)):
        line = f"{NUMBERS[i]} **{opt}**"
        if show:
            line += f"\n`{progress_bar(n, total or 1)}` {n} ({(100 * n / total) if total else 0:.0f}%)"
        lines.append(line)
    embed = discord.Embed(title=("📊 " if not final else "🏁 ") + poll["question"], description="\n".join(lines),
                          color=0x5865F2 if not final else 0x99AAB5)
    footer = f"{total} votes"
    if poll.get("anonymous") and not final:
        footer += " · results are shown when the poll ends"
    if poll.get("end") and not final:
        footer += f" · ends in {fmt_duration(poll['end'] - time.time())}"
    embed.set_footer(text=footer + (" · ended" if final else ""))
    return embed


class VoteButton(discord.ui.DynamicItem[discord.ui.Button], template=r"poll:(?P<i>\d)"):
    def __init__(self, index: int):
        super().__init__(discord.ui.Button(emoji=NUMBERS[index], style=discord.ButtonStyle.secondary,
                                           custom_id=f"poll:{index}"))
        self.index = index

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(int(match["i"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("Polls")
        poll = cog.data.get(str(interaction.message.id)) if cog else None
        if poll is None or poll.get("closed"):
            return await interaction.response.send_message("This poll is over.", ephemeral=True)
        uid = str(interaction.user.id)
        if poll["votes"].get(uid) == self.index:
            del poll["votes"][uid]
            text = "Vote removed."
        else:
            poll["votes"][uid] = self.index
            text = f"You voted for **{poll['options'][self.index]}**."
        cog.data.set(str(interaction.message.id), poll)
        await interaction.response.edit_message(embed=poll_embed(poll))
        await interaction.followup.send(text, ephemeral=True)


class Polls(Module):
    NAME = "polls"
    DESCRIPTION = "Button polls with end time and anonymous mode."
    DEFAULTS = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(VoteButton)
        self.closer.start()

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(VoteButton)
        self.closer.cancel()

    @app_commands.command(description="Start a poll – separate the options with |")
    @app_commands.guild_only()
    @app_commands.describe(options="e.g. Pizza | Burger | Salad", duration="e.g. 1h, 2d (empty = no end)")
    async def poll(self, interaction: discord.Interaction, question: str, options: str, duration: str = "",
                   anonymous: bool = False):
        opts = [o.strip()[:80] for o in options.split("|") if o.strip()]
        if not 2 <= len(opts) <= 10:
            return await interaction.response.send_message("Give 2–10 options separated by |.", ephemeral=True)
        seconds = parse_duration(duration) if duration else None
        if duration and not seconds:
            return await interaction.response.send_message("Duration like 30m, 2h or 3d.", ephemeral=True)
        poll = {"question": question[:200], "options": opts, "votes": {}, "anonymous": anonymous,
                "end": time.time() + seconds if seconds else 0, "channel": interaction.channel_id,
                "author": interaction.user.id}
        view = discord.ui.View(timeout=None)
        for i in range(len(opts)):
            view.add_item(VoteButton(i))
        await interaction.response.send_message(embed=poll_embed(poll), view=view)
        msg = await interaction.original_response()
        self.data.set(str(msg.id), poll)

    @app_commands.command(description="End a poll now (message link or ID)")
    @app_commands.guild_only()
    async def endpoll(self, interaction: discord.Interaction, message: str):
        mid = re.findall(r"\d{15,21}", message)
        poll = self.data.get(mid[-1]) if mid else None
        if poll is None:
            return await interaction.response.send_message("Poll not found.", ephemeral=True)
        if poll["author"] != interaction.user.id and not self.staff(interaction.user):
            return await interaction.response.send_message("Only its author or staff can end it.", ephemeral=True)
        await self.close(mid[-1], poll)
        await interaction.response.send_message("Poll ended.", ephemeral=True)

    async def close(self, mid: str, poll: dict) -> None:
        poll["closed"] = True
        self.data.delete(mid)
        channel = self.bot.get_channel(poll["channel"])
        try:
            msg = await channel.fetch_message(int(mid))
            await msg.edit(embed=poll_embed(poll, final=True), view=None)
        except (AttributeError, discord.HTTPException):
            pass

    @tasks.loop(seconds=30)
    async def closer(self):
        now = time.time()
        for mid, poll in list(self.data.items().items()):
            if poll.get("end") and poll["end"] <= now:
                await self.close(mid, poll)

    @closer.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Polls(bot))
