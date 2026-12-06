"""Base class of every module (a discord.py cog with settings and its own storage namespace)."""
from __future__ import annotations

import discord
from discord.ext import commands


class Module(commands.Cog):
    NAME = ""                  # key in config.json -> modules
    DESCRIPTION = ""
    DEFAULTS: dict = {}        # settings and their defaults (shown by /modules show)

    def __init__(self, bot) -> None:
        self.bot = bot
        self.data = bot.store.ns(self.NAME)

    @property
    def cfg(self) -> dict:
        return self.bot.config.module(self.NAME, self.DEFAULTS)

    def get(self, key: str):
        return self.cfg.get(key, self.DEFAULTS.get(key))

    def channel(self, key: str) -> discord.abc.Messageable | None:
        """The channel whose ID is in setting ``key`` (0/empty = none)."""
        try:
            cid = int(self.get(key) or 0)
        except (TypeError, ValueError):
            return None
        return self.bot.get_channel(cid) if cid else None

    def role(self, guild: discord.Guild, key: str) -> discord.Role | None:
        try:
            rid = int(self.get(key) or 0)
        except (TypeError, ValueError):
            return None
        return guild.get_role(rid) if rid else None

    def staff(self, member) -> bool:
        from .util import is_staff
        return is_staff(member, self.bot.config.module("core", {}).get("staff_role_ids", [])) \
            or getattr(member, "id", None) in self.bot.config.owner_ids
