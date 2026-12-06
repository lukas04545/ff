"""Invite tracking: who invited whom (by comparing invite uses), invite counts, leaves and an optional log."""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS


def used_invite(before: dict[str, int], after: dict[str, int]) -> str | None:
    """The invite code whose use count went up (None if unclear)."""
    grown = [code for code, uses in after.items() if uses > before.get(code, 0)]
    if len(grown) == 1:
        return grown[0]
    gone = [code for code in before if code not in after]          # single-use invites disappear when used
    return gone[0] if not grown and len(gone) == 1 else None


class Invites(Module):
    NAME = "invites"
    DESCRIPTION = "Invite tracking and invite counts."
    DEFAULTS = {"log_channel": 0}

    def __init__(self, bot):
        super().__init__(bot)
        self.cache: dict[int, dict[str, int]] = {}
        self.inviters: dict[int, dict[str, int]] = {}

    async def snapshot(self, guild: discord.Guild) -> dict[str, int]:
        try:
            invites = await guild.invites()
        except discord.HTTPException:
            return {}
        self.inviters[guild.id] = {i.code: i.inviter.id for i in invites if i.inviter}
        return {i.code: i.uses or 0 for i in invites}

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            self.cache[guild.id] = await self.snapshot(guild)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        if invite.guild:
            self.cache.setdefault(invite.guild.id, {})[invite.code] = invite.uses or 0
            if invite.inviter:
                self.inviters.setdefault(invite.guild.id, {})[invite.code] = invite.inviter.id

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        guild = member.guild
        before = self.cache.get(guild.id, {})
        old_inviters = dict(self.inviters.get(guild.id, {}))
        after = await self.snapshot(guild)
        self.cache[guild.id] = after
        code = used_invite(before, after)
        inviter = (self.inviters.get(guild.id, {}).get(code) or old_inviters.get(code)) if code else None
        self.data.set(f"by:{guild.id}:{member.id}", {"inviter": inviter, "code": code})
        if inviter and inviter != member.id:
            self.data.update(f"count:{guild.id}:{inviter}", lambda v: {**(v or {"joins": 0, "left": 0}),
                                                                         "joins": (v or {}).get("joins", 0) + 1}, None)
        channel = self.channel("log_channel")
        if channel is not None:
            text = f"📥 {member.mention} joined – invited by <@{inviter}> (`{code}`)" if inviter else \
                f"📥 {member.mention} joined – invite unknown (vanity URL or missing permission)"
            await channel.send(text, allowed_mentions=NO_MENTIONS)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        info = self.data.get(f"by:{member.guild.id}:{member.id}")
        if info and info.get("inviter"):
            self.data.update(f"count:{member.guild.id}:{info['inviter']}",
                             lambda v: {**(v or {"joins": 0, "left": 0}), "left": (v or {}).get("left", 0) + 1}, None)

    def counts(self, guild_id: int, user_id: int) -> dict:
        return self.data.get(f"count:{guild_id}:{user_id}", {"joins": 0, "left": 0})

    group = app_commands.Group(name="invites", description="Invite tracking", guild_only=True)

    @group.command(name="show", description="How many people someone invited")
    async def show(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        c = self.counts(interaction.guild.id, member.id)
        await interaction.response.send_message(
            f"📨 **{member.display_name}** invited **{c['joins'] - c['left']}** members "
            f"({c['joins']} joined, {c['left']} left).")

    @group.command(name="top", description="Who invited the most members")
    async def top(self, interaction: discord.Interaction):
        prefix = f"count:{interaction.guild.id}:"
        rows = sorted(((int(k[len(prefix):]), v["joins"] - v["left"]) for k, v in self.data.items().items()
                       if k.startswith(prefix)), key=lambda r: -r[1])[:10]
        lines = [f"**{i}.** <@{uid}> – {n}" for i, (uid, n) in enumerate(rows, 1)]
        await interaction.response.send_message(embed=discord.Embed(
            title="📨 Top inviters", description="\n".join(lines) or "No invites tracked yet.", color=0x5865F2),
            allowed_mentions=NO_MENTIONS)

    @group.command(name="who", description="Who invited a member")
    async def who(self, interaction: discord.Interaction, member: discord.Member):
        info = self.data.get(f"by:{interaction.guild.id}:{member.id}")
        text = f"{member.display_name} was invited by <@{info['inviter']}>." if info and info.get("inviter") \
            else "Unknown."
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Invites(bot))
