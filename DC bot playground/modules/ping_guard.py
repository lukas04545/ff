"""Anti-ghostping (shows who deleted a message that pinged someone) and ping protection (warns people who ping
protected members or roles)."""
from __future__ import annotations

from datetime import datetime, timezone

import discord
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, render, truncate


class PingGuard(Module):
    NAME = "ping_guard"
    DESCRIPTION = "Anti-ghostping and ping protection."
    DEFAULTS = {
        "ghostping": True,
        "ghostping_seconds": 120,                # only messages deleted within this time count
        "protected_user_ids": [],
        "protected_role_ids": [],                # members with these roles are protected
        "protection_message": "{user}, please don't ping {target} – open a ticket instead.",
        "protection_warn": False,                # also add a warning (moderation module)
    }

    def protected(self, message: discord.Message) -> list:
        users = set(map(int, self.get("protected_user_ids") or []))
        roles = set(map(int, self.get("protected_role_ids") or []))
        hit = []
        for m in message.mentions:
            if m.id != message.author.id and (m.id in users or any(r.id in roles for r in getattr(m, "roles", ()))):
                hit.append(m)
        hit += [r for r in message.role_mentions if r.id in roles]
        return hit

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or self.staff(message.author) or message.reference:
            return
        targets = self.protected(message)
        if not targets:
            return
        await message.reply(render(self.get("protection_message"), user=message.author.mention,
                                   target=", ".join(getattr(t, "display_name", None) or t.name for t in targets)),
                            allowed_mentions=NO_MENTIONS)
        moderation = self.bot.get_cog("Moderation")
        if self.get("protection_warn") and moderation is not None:
            await moderation.add_warning(message.guild, message.author, self.bot.user, "Pinged a protected member")

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if not self.get("ghostping") or message.author.bot or message.guild is None:
            return
        age = (datetime.now(timezone.utc) - message.created_at).total_seconds()
        pinged = [m for m in message.mentions if not m.bot and m.id != message.author.id]
        if age > float(self.get("ghostping_seconds")) or not (pinged or message.role_mentions):
            return
        names = ", ".join([m.display_name for m in pinged] + [f"@{r.name}" for r in message.role_mentions])
        embed = discord.Embed(title="👻 Ghost ping", color=0xED4245, timestamp=datetime.now(timezone.utc),
                              description=f"**{message.author}** pinged {truncate(names, 500)} and deleted the "
                                          f"message:\n{truncate(message.content, 1500)}")
        await message.channel.send(embed=embed, allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(PingGuard(bot))
