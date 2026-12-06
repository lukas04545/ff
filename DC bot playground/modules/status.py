"""Bot status and status roles: a rotating bot status with live numbers, and a role for members whose custom
status contains a text (e.g. your server invite). Status roles need the Presence intent (switched on
automatically when status_roles is set)."""
from __future__ import annotations

import itertools

import discord
from discord.ext import commands, tasks

from core.module import Module
from core.util import render

KINDS = {"playing": discord.ActivityType.playing, "watching": discord.ActivityType.watching,
         "listening": discord.ActivityType.listening, "competing": discord.ActivityType.competing}


class Status(Module):
    NAME = "status"
    DESCRIPTION = "Rotating bot status and status roles."
    DEFAULTS = {
        # "watching: {members} members" – kinds: playing, watching, listening, competing; plain text = custom
        "statuses": ["watching: {members} members", "playing: /help"],
        "rotate_seconds": 60,
        # {"text": "discord.gg/yourserver", "role_id": 123}
        "status_roles": {},
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.cycle = None

    async def cog_load(self) -> None:
        self.rotate.change_interval(seconds=max(20, int(self.get("rotate_seconds"))))
        self.rotate.start()

    async def cog_unload(self) -> None:
        self.rotate.cancel()

    def activity(self, text: str) -> discord.BaseActivity:
        members = sum(g.member_count or 0 for g in self.bot.guilds)
        text = render(text, members=members, servers=len(self.bot.guilds))
        kind, sep, rest = text.partition(":")
        if sep and kind.strip().lower() in KINDS:
            return discord.Activity(type=KINDS[kind.strip().lower()], name=rest.strip()[:128])
        return discord.CustomActivity(name=text[:128])

    @tasks.loop(seconds=60)
    async def rotate(self):
        statuses = self.get("statuses") or []
        if not statuses:
            return
        if self.cycle is None or getattr(self, "_source", None) != statuses:
            self.cycle, self._source = itertools.cycle(statuses), list(statuses)
        await self.bot.change_presence(activity=self.activity(next(self.cycle)))

    @rotate.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_presence_update(self, before: discord.Member, after: discord.Member) -> None:
        cfg = self.get("status_roles") or {}
        if not cfg.get("text") or not cfg.get("role_id") or after.bot:
            return
        role = after.guild.get_role(int(cfg["role_id"]))
        if role is None or role >= after.guild.me.top_role:
            return
        custom = next((a for a in after.activities if isinstance(a, discord.CustomActivity)), None)
        has = bool(custom and custom.name and cfg["text"].lower() in custom.name.lower())
        try:
            if has and role not in after.roles:
                await after.add_roles(role, reason="Status role")
            elif not has and role in after.roles:
                await after.remove_roles(role, reason="Status role")
        except discord.HTTPException:
            pass


async def setup(bot):
    await bot.add_cog(Status(bot))
