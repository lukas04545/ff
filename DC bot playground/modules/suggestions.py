"""Suggestions: /suggest posts an embed with up/down vote buttons; staff approve or deny with a reason."""
from __future__ import annotations

import re

import discord
from discord import app_commands

from core.module import Module
from core.util import NO_MENTIONS

STATUS = {"open": ("💡 Open", 0x5865F2), "approved": ("✅ Approved", 0x57F287), "denied": ("❌ Denied", 0xED4245),
          "considered": ("🤔 Considered", 0xFEE75C)}


def suggestion_embed(s: dict) -> discord.Embed:
    label, color = STATUS[s["status"]]
    up, down = len(s["up"]), len(s["down"])
    embed = discord.Embed(title=f"Suggestion #{s['number']}", description=s["text"], color=color)
    embed.add_field(name="Votes", value=f"👍 {up} · 👎 {down}")
    embed.add_field(name="Status", value=label)
    if s.get("reason"):
        embed.add_field(name="Answer from the team", value=s["reason"][:1000], inline=False)
    embed.set_footer(text=f"by {s['author_name']}")
    return embed


class VoteSuggestion(discord.ui.DynamicItem[discord.ui.Button], template=r"sg:(?P<dir>up|down)"):
    def __init__(self, direction: str):
        super().__init__(discord.ui.Button(emoji="👍" if direction == "up" else "👎",
                                           style=discord.ButtonStyle.secondary, custom_id=f"sg:{direction}"))
        self.direction = direction

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(match["dir"])

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("Suggestions")
        key = f"msg:{interaction.message.id}"
        s = cog.data.get(key) if cog else None
        if s is None or s["status"] != "open":
            return await interaction.response.send_message("Voting is closed.", ephemeral=True)
        uid = interaction.user.id
        other = "down" if self.direction == "up" else "up"
        if uid in s[other]:
            s[other].remove(uid)
        if uid in s[self.direction]:
            s[self.direction].remove(uid)
        else:
            s[self.direction].append(uid)
        cog.data.set(key, s)
        await interaction.response.edit_message(embed=suggestion_embed(s))


def vote_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(VoteSuggestion("up"))
    view.add_item(VoteSuggestion("down"))
    return view


class Suggestions(Module):
    NAME = "suggestions"
    DESCRIPTION = "Suggestions with voting and staff answers."
    DEFAULTS = {"channel": 0, "create_thread": True}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(VoteSuggestion)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(VoteSuggestion)

    @app_commands.command(description="Suggest something for the server")
    @app_commands.guild_only()
    async def suggest(self, interaction: discord.Interaction, suggestion: app_commands.Range[str, 5, 1500]):
        channel = self.channel("channel")
        if channel is None:
            return await interaction.response.send_message("Suggestions are not set up yet.", ephemeral=True)
        number = self.data.update("counter", lambda v: int(v or 0) + 1, 0)
        s = {"number": number, "text": suggestion, "author": interaction.user.id,
             "author_name": str(interaction.user), "status": "open", "up": [], "down": [], "channel": channel.id}
        msg = await channel.send(embed=suggestion_embed(s), view=vote_view())
        self.data.set(f"msg:{msg.id}", s)
        self.data.set(f"num:{number}", msg.id)
        if self.get("create_thread") and isinstance(channel, discord.TextChannel):
            try:
                await msg.create_thread(name=f"Suggestion #{number}")
            except discord.HTTPException:
                pass
        await interaction.response.send_message(f"Thanks! Your suggestion #{number} is in {channel.mention}.",
                                                ephemeral=True)

    @app_commands.command(description="Answer a suggestion (staff)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.choices(status=[app_commands.Choice(name=v[0], value=k) for k, v in STATUS.items()])
    async def suggestion(self, interaction: discord.Interaction, number: int, status: str, reason: str = ""):
        mid = self.data.get(f"num:{number}")
        s = self.data.get(f"msg:{mid}") if mid else None
        if s is None:
            return await interaction.response.send_message("Suggestion not found.", ephemeral=True)
        s.update(status=status, reason=reason[:1000])
        self.data.set(f"msg:{mid}", s)
        channel = self.bot.get_channel(s["channel"])
        try:
            msg = await channel.fetch_message(int(mid))
            await msg.edit(embed=suggestion_embed(s), view=vote_view() if status == "open" else None)
        except (AttributeError, discord.HTTPException):
            pass
        await interaction.response.send_message(f"Suggestion #{number}: {STATUS[status][0]}.",
                                                allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Suggestions(bot))
