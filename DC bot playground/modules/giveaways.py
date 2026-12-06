"""Giveaways: enter with a button, optional required role, automatic draw, reroll."""
from __future__ import annotations

import random
import re
import time

import discord
from discord import app_commands
from discord.ext import tasks

from core.module import Module
from core.util import MAX_USER_PINGS, NO_MENTIONS, fmt_duration, parse_duration


def pick_winners(entrants: list[int], count: int, rng: random.Random | None = None,
                 exclude: set[int] = frozenset()) -> list[int]:
    pool = [e for e in dict.fromkeys(entrants) if e not in exclude]
    return (rng or random.SystemRandom()).sample(pool, min(count, len(pool)))


def giveaway_embed(gw: dict, *, winners: list[int] | None = None) -> discord.Embed:
    if winners is None:
        desc = (f"Click 🎉 to enter!\nEnds <t:{int(gw['end'])}:R> · **{gw['winners']}** winner(s)\n"
                f"Hosted by <@{gw['host']}> · {len(gw['entrants'])} entries")
        if gw.get("role"):
            desc += f"\nRequired role: <@&{gw['role']}>"
        return discord.Embed(title=f"🎁 {gw['prize']}", description=desc, color=0xF47FFF)
    desc = ("Winner(s): " + ", ".join(f"<@{w}>" for w in winners)) if winners else "No valid entries – no winner."
    return discord.Embed(title=f"🎁 {gw['prize']} (ended)", description=desc + f"\n{len(gw['entrants'])} entries",
                         color=0x99AAB5)


class EnterButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gw:enter"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Enter", emoji="🎉", style=discord.ButtonStyle.success,
                                           custom_id="gw:enter"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("Giveaways")
        gw = cog.data.get(str(interaction.message.id)) if cog else None
        if gw is None or gw.get("ended"):
            return await interaction.response.send_message("This giveaway is over.", ephemeral=True)
        if gw.get("role") and not any(r.id == gw["role"] for r in interaction.user.roles):
            return await interaction.response.send_message(f"You need <@&{gw['role']}> to enter.", ephemeral=True,
                                                           allowed_mentions=NO_MENTIONS)
        if interaction.user.id in gw["entrants"]:
            gw["entrants"].remove(interaction.user.id)
            text = "You left the giveaway."
        else:
            gw["entrants"].append(interaction.user.id)
            text = "🎉 You are in! Good luck."
        cog.data.set(str(interaction.message.id), gw)
        await interaction.response.edit_message(embed=giveaway_embed(gw), allowed_mentions=NO_MENTIONS)
        await interaction.followup.send(text, ephemeral=True)


class Giveaways(Module):
    NAME = "giveaways"
    DESCRIPTION = "Button giveaways with automatic draw and reroll."
    DEFAULTS = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(EnterButton)
        self.drawer.start()

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(EnterButton)
        self.drawer.cancel()

    group = app_commands.Group(name="giveaway", description="Giveaways", guild_only=True,
                               default_permissions=discord.Permissions(manage_guild=True))

    @group.command(name="start", description="Start a giveaway in this channel")
    async def start(self, interaction: discord.Interaction, prize: str, duration: str,
                    winners: app_commands.Range[int, 1, 20] = 1, required_role: discord.Role | None = None):
        seconds = parse_duration(duration)
        if not seconds:
            return await interaction.response.send_message("Duration like 1h, 2d or 1w.", ephemeral=True)
        gw = {"prize": prize[:200], "end": time.time() + seconds, "winners": winners, "host": interaction.user.id,
              "entrants": [], "channel": interaction.channel_id, "role": required_role.id if required_role else 0}
        view = discord.ui.View(timeout=None)
        view.add_item(EnterButton())
        await interaction.response.send_message(embed=giveaway_embed(gw), view=view, allowed_mentions=NO_MENTIONS)
        msg = await interaction.original_response()
        self.data.set(str(msg.id), gw)
        await interaction.followup.send(f"Giveaway started – ends in {fmt_duration(seconds)}.", ephemeral=True)

    def _find(self, message: str):
        ids = re.findall(r"\d{15,21}", message)
        return (ids[-1], self.data.get(ids[-1])) if ids else (None, None)

    @group.command(name="end", description="End a giveaway now (message link or ID)")
    async def end(self, interaction: discord.Interaction, message: str):
        mid, gw = self._find(message)
        if gw is None or gw.get("ended"):
            return await interaction.response.send_message("Running giveaway not found.", ephemeral=True)
        await interaction.response.send_message("Drawing…", ephemeral=True)
        await self.draw(mid, gw)

    @group.command(name="reroll", description="Draw new winner(s) for an ended giveaway")
    async def reroll(self, interaction: discord.Interaction, message: str,
                     winners: app_commands.Range[int, 1, 20] = 1):
        mid, gw = self._find(message)
        if gw is None or not gw.get("ended"):
            return await interaction.response.send_message("Ended giveaway not found.", ephemeral=True)
        new = pick_winners(gw["entrants"], winners, exclude=set(gw.get("won", [])))
        gw["won"] = gw.get("won", []) + new
        self.data.set(mid, gw)
        text = ("🎉 New winner(s) for **" + gw["prize"] + "**: " + ", ".join(f"<@{w}>" for w in new)) if new \
            else "Nobody left to draw."
        await interaction.response.send_message(text, allowed_mentions=discord.AllowedMentions(
            users=[discord.Object(w) for w in new[:MAX_USER_PINGS]], everyone=False, roles=False))

    async def draw(self, mid: str, gw: dict) -> None:
        winners = pick_winners(gw["entrants"], gw["winners"])
        gw.update(ended=True, won=winners)
        self.data.set(mid, gw)
        channel = self.bot.get_channel(gw["channel"])
        if channel is None:
            return
        try:
            msg = await channel.fetch_message(int(mid))
            await msg.edit(embed=giveaway_embed(gw, winners=winners), view=None, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            msg = None
        text = ("🎉 Congratulations " + ", ".join(f"<@{w}>" for w in winners) + f" – you won **{gw['prize']}**!") \
            if winners else f"No one entered the giveaway for **{gw['prize']}**."
        await channel.send(text, reference=msg, allowed_mentions=discord.AllowedMentions(
            users=[discord.Object(w) for w in winners[:MAX_USER_PINGS]], everyone=False, roles=False,
            replied_user=False))

    @tasks.loop(seconds=20)
    async def drawer(self):
        now = time.time()
        for mid, gw in list(self.data.items().items()):
            if not gw.get("ended") and gw["end"] <= now:
                await self.draw(mid, gw)
            elif gw.get("ended") and gw["end"] < now - 30 * 86400:
                self.data.delete(mid)        # forget giveaways a month after they ended

    @drawer.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Giveaways(bot))
