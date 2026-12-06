"""Birthdays: members save their birthday; the bot congratulates them in a channel and gives a birthday role for
the day. /birthday list shows the next ones."""
from __future__ import annotations

from datetime import date, datetime, timezone

import discord
from discord import app_commands
from discord.ext import tasks

from core.module import Module
from core.util import render


def next_birthday(month: int, day: int, today: date) -> date:
    for year in (today.year, today.year + 1, today.year + 2):
        try:
            d = date(year, month, day)
        except ValueError:            # 29 February in a non-leap year -> 28 February
            d = date(year, 2, 28)
        if d >= today:
            return d
    return today


class Birthdays(Module):
    NAME = "birthdays"
    DESCRIPTION = "Birthday calendar, wishes and a birthday role."
    DEFAULTS = {
        "channel": 0,
        "message": "🎂 Happy birthday {user}!{age_text}",
        "role_id": 0,
        "hour_utc": 8,             # when wishes are sent
    }

    async def cog_load(self) -> None:
        self.checker.start()

    async def cog_unload(self) -> None:
        self.checker.cancel()

    group = app_commands.Group(name="birthday", description="Birthdays", guild_only=True)

    @group.command(name="set", description="Save your birthday (year optional, only used for your age)")
    async def set_bd(self, interaction: discord.Interaction, day: app_commands.Range[int, 1, 31],
                     month: app_commands.Range[int, 1, 12], year: app_commands.Range[int, 1900, 2100] | None = None):
        try:
            date(year or 2000, month, day)
        except ValueError:
            return await interaction.response.send_message("That date does not exist.", ephemeral=True)
        self.data.set(f"{interaction.guild.id}:{interaction.user.id}", {"d": day, "m": month, "y": year})
        await interaction.response.send_message(f"🎂 Saved: {day:02d}.{month:02d}.", ephemeral=True)

    @group.command(name="remove", description="Delete your birthday")
    async def remove(self, interaction: discord.Interaction):
        self.data.delete(f"{interaction.guild.id}:{interaction.user.id}")
        await interaction.response.send_message("Deleted.", ephemeral=True)

    @group.command(name="list", description="The next birthdays")
    async def list_cmd(self, interaction: discord.Interaction):
        today = datetime.now(timezone.utc).date()
        prefix = f"{interaction.guild.id}:"
        rows = sorted(((next_birthday(v["m"], v["d"], today), int(k[len(prefix):]))
                       for k, v in self.data.items().items() if k.startswith(prefix)))[:15]
        lines = [f"<t:{int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())}:D> – <@{uid}>"
                 for d, uid in rows]
        await interaction.response.send_message(embed=discord.Embed(
            title="🎂 Upcoming birthdays", description="\n".join(lines) or "No birthdays saved.", color=0xF47FFF),
            ephemeral=True)

    @tasks.loop(minutes=10)
    async def checker(self):
        now = datetime.now(timezone.utc)
        today = now.date()
        for key, v in list(self.data.items().items()):
            if key.startswith("done:") or key.startswith("role:"):
                continue
            gid, uid = map(int, key.split(":"))
            guild = self.bot.get_guild(gid)
            member = guild and guild.get_member(uid)
            if member is None:
                continue
            is_today = next_birthday(v["m"], v["d"], today) == today
            role = self.role(guild, "role_id")
            if role is not None and role < guild.me.top_role:
                try:
                    if is_today and role not in member.roles:
                        await member.add_roles(role, reason="Birthday")
                    elif not is_today and role in member.roles:
                        await member.remove_roles(role, reason="Birthday over")
                except discord.HTTPException:
                    pass
            done_key = f"done:{gid}:{uid}"
            if is_today and now.hour >= int(self.get("hour_utc")) and self.data.get(done_key) != today.isoformat():
                self.data.set(done_key, today.isoformat())
                channel = self.channel("channel")
                if channel is not None and channel.guild == guild:
                    age = today.year - v["y"] if v.get("y") else None
                    await channel.send(render(self.get("message"), user=member.mention, name=member.display_name,
                                              age=age or "", age_text=f" You are {age} today! 🎉" if age else ""),
                                       allowed_mentions=discord.AllowedMentions(users=[member], everyone=False,
                                                                                roles=False))

    @checker.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Birthdays(bot))
