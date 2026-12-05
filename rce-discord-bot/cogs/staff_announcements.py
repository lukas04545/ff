"""Staff announcements: the bot posts in a channel when someone joins or leaves the team, or changes rank.

STAFF_ANNOUNCE_CHANNEL_ID   where the posts go (empty = off)
STAFF_ANNOUNCE_ROLE_IDS     the roles that make someone staff (empty = SUPPORT_ROLE_IDS + ADMIN_ROLE_IDS)
STAFF_ANNOUNCE_PING         mention the new / promoted staff member with a ping (only them – never roles/@everyone)

Read from role changes (needs the Server Members intent):
  * gets a staff role and had none        -> 🎉 joined the team
  * loses every staff role                 -> 👋 left the team (also when they leave the Discord with a staff role)
  * moves between staff roles              -> ⬆️ promoted / ⬇️ demoted (by role order) or 🔄 role change
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from utils import safe_md

if TYPE_CHECKING:
    from bot import RceBot

log = logging.getLogger("rce.staff_announcements")

HIRED, LEFT, UP, DOWN, MOVED = "hired", "left", "promoted", "demoted", "moved"
LOOK = {HIRED: ("🎉 New on the team", discord.Colour.green()), LEFT: ("👋 Left the team", discord.Colour.dark_grey()),
        UP: ("⬆️ Promoted", discord.Colour.gold()), DOWN: ("⬇️ Demoted", discord.Colour.orange()),
        MOVED: ("🔄 Role change", discord.Colour.blurple())}


def classify(before: list, after: list) -> str | None:
    """The kind of change between two lists of staff roles (each with .position), or None."""
    if {r.id for r in before} == {r.id for r in after}:
        return None
    if not before:
        return HIRED
    if not after:
        return LEFT
    top_before, top_after = max(r.position for r in before), max(r.position for r in after)
    return UP if top_after > top_before else DOWN if top_after < top_before else MOVED


class StaffAnnouncements(commands.Cog):
    def __init__(self, bot: "RceBot") -> None:
        self.bot = bot

    def staff_role_ids(self) -> frozenset[int]:
        cfg = self.bot.config
        own = getattr(cfg, "staff_announce_role_ids", None) or frozenset()
        return own or (frozenset(cfg.support_role_ids) | frozenset(cfg.admin_role_ids))

    def staff_roles(self, member) -> list:
        ids = self.staff_role_ids()
        return sorted((r for r in getattr(member, "roles", []) if r.id in ids), key=lambda r: -r.position)

    def channel(self, guild):
        cid = getattr(self.bot.config, "staff_announce_channel_id", None)
        return guild.get_channel(cid) if cid and guild is not None else None

    def embed(self, kind: str, member, before: list, after: list) -> discord.Embed:
        title, colour = LOOK[kind]
        name = f"{member.mention} ({safe_md(getattr(member, 'display_name', str(member)))})"
        roles = lambda rs: ", ".join(r.mention for r in rs) or "–"          # noqa: E731
        if kind == HIRED:
            text = f"Welcome {name} to the team as {roles(after)}! 🎉"
        elif kind == LEFT:
            text = f"{name} is no longer part of the team (was {roles(before)}). Thanks for your work!"
        elif kind == UP:
            text = f"Congratulations {name} – promoted from {roles(before)} to {roles(after)}! 🎉"
        elif kind == DOWN:
            text = f"{name} moved from {roles(before)} to {roles(after)}."
        else:
            text = f"{name}: {roles(before)} → {roles(after)}"
        e = discord.Embed(title=title, description=text, colour=colour)
        avatar = getattr(getattr(member, "display_avatar", None), "url", None)
        if avatar:
            e.set_thumbnail(url=avatar)
        return e

    async def announce(self, member, before: list, after: list) -> str | None:
        kind = classify(before, after)
        channel = self.channel(getattr(member, "guild", None))
        if kind is None or channel is None:
            return None
        ping = bool(getattr(self.bot.config, "staff_announce_ping", True)) and kind in (HIRED, UP)
        try:
            await channel.send(content=member.mention if ping else None, embed=self.embed(kind, member, before, after),
                               allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                                        users=[member] if ping else False))
        except discord.HTTPException as exc:
            log.warning("Staff announcement for %s failed: %s", member, exc)
            return None
        return kind

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.bot:
            return
        await self.announce(after, self.staff_roles(before), self.staff_roles(after))

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.bot:
            return
        roles = self.staff_roles(member)
        if roles:
            await self.announce(member, roles, [])


async def setup(bot: "RceBot") -> None:
    await bot.add_cog(StaffAnnouncements(bot))
