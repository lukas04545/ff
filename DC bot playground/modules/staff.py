"""Staff: an always up-to-date team list in a channel, and duty tracking (clock in / out, hours per member)."""
from __future__ import annotations

import time

import discord
from discord import app_commands
from discord.ext import tasks

from core.module import Module
from core.util import NO_MENTIONS, fmt_duration


class Staff(Module):
    NAME = "staff"
    DESCRIPTION = "Team list and staff duty tracking."
    DEFAULTS = {
        "team_list_channel": 0,
        "team_role_ids": [],          # in this order (highest first)
        "duty_role_id": 0,            # role while on duty (0 = none)
        "duty_log_channel": 0,
    }

    async def cog_load(self) -> None:
        self.updater.start()

    async def cog_unload(self) -> None:
        self.updater.cancel()

    def team_embed(self, guild: discord.Guild) -> discord.Embed:
        embed = discord.Embed(title=f"👥 The {guild.name} team", color=0x5865F2)
        seen: set[int] = set()
        for rid in self.get("team_role_ids") or []:
            role = guild.get_role(int(rid))
            if role is None:
                continue
            members = [m for m in role.members if m.id not in seen and not m.bot]
            seen.update(m.id for m in members)
            on = self.data.items()
            value = "\n".join(f"{'🟢' if f'on:{guild.id}:{m.id}' in on else '⚪'} {m.mention}"
                              for m in sorted(members, key=lambda m: m.display_name.lower())) or "–"
            embed.add_field(name=f"{role.name} ({len(members)})", value=value[:1024], inline=False)
        embed.set_footer(text="🟢 on duty · updated every 5 minutes")
        return embed

    @tasks.loop(minutes=5)
    async def updater(self):
        channel = self.channel("team_list_channel")
        if channel is None or not self.get("team_role_ids"):
            return
        embed = self.team_embed(channel.guild)
        mid = self.data.get(f"list:{channel.id}")
        try:
            if mid:
                await channel.get_partial_message(int(mid)).edit(embed=embed, allowed_mentions=NO_MENTIONS)
                return
        except discord.HTTPException:
            pass
        msg = await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
        self.data.set(f"list:{channel.id}", msg.id)

    @updater.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    group = app_commands.Group(name="duty", description="Staff duty", guild_only=True)

    def is_team(self, member) -> bool:
        ids = set(map(int, self.get("team_role_ids") or []))
        return self.staff(member) or any(r.id in ids for r in member.roles)

    @group.command(name="on", description="Clock in")
    async def on(self, interaction: discord.Interaction):
        if not self.is_team(interaction.user):
            return await interaction.response.send_message("Only the team can do that.", ephemeral=True)
        key = f"on:{interaction.guild.id}:{interaction.user.id}"
        if self.data.get(key):
            return await interaction.response.send_message("You are already on duty.", ephemeral=True)
        self.data.set(key, time.time())
        await self._duty_role(interaction.user, True)
        await self._log(f"🟢 {interaction.user.mention} is on duty.")
        await interaction.response.send_message("🟢 You are on duty.", ephemeral=True)

    @group.command(name="off", description="Clock out")
    async def off(self, interaction: discord.Interaction):
        key = f"on:{interaction.guild.id}:{interaction.user.id}"
        since = self.data.get(key)
        if not since:
            return await interaction.response.send_message("You are not on duty.", ephemeral=True)
        self.data.delete(key)
        spent = time.time() - since
        self.data.update(f"total:{interaction.guild.id}:{interaction.user.id}", lambda v: float(v or 0) + spent, 0)
        await self._duty_role(interaction.user, False)
        await self._log(f"⚪ {interaction.user.mention} is off duty after {fmt_duration(spent)}.")
        await interaction.response.send_message(f"⚪ Off duty – {fmt_duration(spent)} this time.", ephemeral=True)

    @group.command(name="stats", description="Duty time of the team")
    async def stats(self, interaction: discord.Interaction):
        prefix = f"total:{interaction.guild.id}:"
        rows = sorted(((int(k[len(prefix):]), v) for k, v in self.data.items().items() if k.startswith(prefix)),
                      key=lambda r: -r[1])
        lines = [f"<@{uid}> – {fmt_duration(sec)}" for uid, sec in rows[:25]]
        await interaction.response.send_message(embed=discord.Embed(
            title="⏱️ Duty time", description="\n".join(lines) or "No duty time yet.", color=0x5865F2),
            ephemeral=True)

    async def _duty_role(self, member: discord.Member, on: bool) -> None:
        role = self.role(member.guild, "duty_role_id")
        if role is not None and role < member.guild.me.top_role:
            try:
                await (member.add_roles if on else member.remove_roles)(role, reason="Duty")
            except discord.HTTPException:
                pass

    async def _log(self, text: str) -> None:
        channel = self.channel("duty_log_channel")
        if channel is not None:
            await channel.send(text, allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Staff(bot))
