"""Starboard: messages with enough ⭐ reactions are copied to a starboard channel (and updated as stars change)."""
from __future__ import annotations

import discord
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, truncate


def star_embed(message: discord.Message) -> discord.Embed:
    embed = discord.Embed(description=truncate(message.content, 3500) or None, color=0xF1C40F,
                          timestamp=message.created_at)
    embed.set_author(name=message.author.display_name, icon_url=message.author.display_avatar.url)
    embed.add_field(name="Original", value=f"[Jump to message]({message.jump_url})")
    image = next((a.url for a in message.attachments if (a.content_type or "").startswith("image/")), None)
    if image:
        embed.set_image(url=image)
    return embed


class Starboard(Module):
    NAME = "starboard"
    DESCRIPTION = "Copies popular messages to a starboard channel."
    DEFAULTS = {"channel": 0, "emoji": "⭐", "threshold": 3, "allow_self_star": False, "ignored_channel_ids": []}

    async def _update(self, payload: discord.RawReactionActionEvent) -> None:
        board = self.channel("channel")
        if board is None or str(payload.emoji) != self.get("emoji") or payload.channel_id == board.id \
                or payload.channel_id in set(map(int, self.get("ignored_channel_ids") or [])):
            return
        channel = self.bot.get_channel(payload.channel_id)
        try:
            message = await channel.fetch_message(payload.message_id)
        except (AttributeError, discord.HTTPException):
            return
        if getattr(channel, "nsfw", False) and not getattr(board, "nsfw", False):
            return
        reaction = next((r for r in message.reactions if str(r.emoji) == self.get("emoji")), None)
        count = 0
        if reaction is not None:
            count = reaction.count
            if not self.get("allow_self_star"):
                users = [u.id async for u in reaction.users(limit=200)]
                count = len([u for u in users if u != message.author.id])
        content = f"{self.get('emoji')} **{count}** · {channel.mention}"
        existing = self.data.get(str(message.id))
        if existing:
            try:
                star_msg = await board.fetch_message(int(existing))
            except discord.HTTPException:
                star_msg = None
            if star_msg is not None:
                if count < int(self.get("threshold")):
                    await star_msg.delete()
                    self.data.delete(str(message.id))
                else:
                    await star_msg.edit(content=content, embed=star_embed(message), allowed_mentions=NO_MENTIONS)
                return
        if count >= int(self.get("threshold")):
            star_msg = await board.send(content, embed=star_embed(message), allowed_mentions=NO_MENTIONS)
            self.data.set(str(message.id), star_msg.id)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        await self._update(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        await self._update(payload)


async def setup(bot):
    await bot.add_cog(Starboard(bot))
