"""Tickets: a panel with an "Open ticket" button, private ticket channels for the member and staff, claim and
close buttons and a transcript in the log channel."""
from __future__ import annotations

import io
import re
from datetime import datetime, timezone

import discord
from discord import app_commands

from core.module import Module
from core.util import NO_MENTIONS, render


class OpenTicket(discord.ui.DynamicItem[discord.ui.Button], template=r"tk:open"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Open ticket", emoji="🎫", style=discord.ButtonStyle.primary,
                                           custom_id="tk:open"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("Tickets")
        if cog is not None:
            await cog.open_ticket(interaction)


class TicketAction(discord.ui.DynamicItem[discord.ui.Button], template=r"tk:(?P<action>close|claim)"):
    def __init__(self, action: str):
        style = discord.ButtonStyle.danger if action == "close" else discord.ButtonStyle.secondary
        super().__init__(discord.ui.Button(label=action.title(), emoji="🔒" if action == "close" else "🙋",
                                           style=style, custom_id=f"tk:{action}"))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("Tickets")
        if cog is not None:
            await (cog.close_ticket(interaction) if self.action == "close" else cog.claim(interaction))


def ticket_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(TicketAction("claim"))
    view.add_item(TicketAction("close"))
    return view


class Tickets(Module):
    NAME = "tickets"
    DESCRIPTION = "Ticket panel, private ticket channels, claim/close and transcripts."
    DEFAULTS = {
        "category_id": 0,               # category for ticket channels (0 = no category)
        "staff_role_ids": [],           # can see every ticket
        "log_channel": 0,               # transcripts
        "panel_title": "🎫 Support",
        "panel_text": "Need help? Click the button below to open a private ticket.",
        "welcome": "Hi {user}! Describe your problem – the team will be with you soon.",
        "max_open_per_user": 1,
    }

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(OpenTicket, TicketAction)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(OpenTicket, TicketAction)

    def is_ticket_staff(self, member) -> bool:
        ids = set(map(int, self.get("staff_role_ids") or []))
        return self.staff(member) or any(r.id in ids for r in getattr(member, "roles", ()))

    group = app_commands.Group(name="tickets", description="Tickets", guild_only=True,
                               default_permissions=discord.Permissions(manage_guild=True))

    @group.command(name="panel", description="Post the ticket panel in this channel")
    async def panel(self, interaction: discord.Interaction):
        view = discord.ui.View(timeout=None)
        view.add_item(OpenTicket())
        await interaction.channel.send(embed=discord.Embed(title=self.get("panel_title"),
                                                           description=self.get("panel_text"), color=0x5865F2),
                                       view=view)
        await interaction.response.send_message("Panel posted.", ephemeral=True)

    @group.command(name="add", description="Add a member to this ticket")
    async def add(self, interaction: discord.Interaction, member: discord.Member):
        if not self.data.get(f"ch:{interaction.channel.id}"):
            return await interaction.response.send_message("This is not a ticket.", ephemeral=True)
        await interaction.channel.set_permissions(member, view_channel=True, send_messages=True)
        await interaction.response.send_message(f"{member.mention} was added.", allowed_mentions=NO_MENTIONS)

    async def open_ticket(self, interaction: discord.Interaction) -> None:
        guild, user = interaction.guild, interaction.user
        mine = [k for k, v in self.data.items().items() if k.startswith("ch:") and v.get("user") == user.id
                and guild.get_channel(int(k[3:]))]
        if len(mine) >= int(self.get("max_open_per_user") or 1):
            return await interaction.response.send_message(f"You already have a ticket: <#{mine[0][3:]}>",
                                                           ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        number = self.data.update("counter", lambda v: int(v or 0) + 1, 0)
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                            manage_channels=True, read_message_history=True),
                      user: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                        attach_files=True, read_message_history=True)}
        for rid in self.get("staff_role_ids") or []:
            role = guild.get_role(int(rid))
            if role:
                overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                               read_message_history=True)
        category = guild.get_channel(int(self.get("category_id") or 0))
        channel = await guild.create_text_channel(
            f"ticket-{number:04d}", overwrites=overwrites,
            category=category if isinstance(category, discord.CategoryChannel) else None,
            topic=f"Ticket of {user} ({user.id})", reason="Ticket opened")
        self.data.set(f"ch:{channel.id}", {"user": user.id, "number": number, "opened": int(
            datetime.now(timezone.utc).timestamp()), "claimed": 0})
        await channel.send(content=user.mention, embed=discord.Embed(
            title=f"Ticket #{number:04d}", description=render(self.get("welcome"), user=user.mention,
                                                              server=guild.name), color=0x57F287),
            view=ticket_view())
        await interaction.followup.send(f"Your ticket: {channel.mention}", ephemeral=True)

    async def claim(self, interaction: discord.Interaction) -> None:
        info = self.data.get(f"ch:{interaction.channel.id}")
        if not info or not self.is_ticket_staff(interaction.user):
            return await interaction.response.send_message("Only the team can claim tickets.", ephemeral=True)
        info["claimed"] = interaction.user.id
        self.data.set(f"ch:{interaction.channel.id}", info)
        await interaction.response.send_message(f"🙋 {interaction.user.mention} is handling this ticket.",
                                                allowed_mentions=NO_MENTIONS)

    async def close_ticket(self, interaction: discord.Interaction) -> None:
        channel = interaction.channel
        info = self.data.get(f"ch:{channel.id}")
        if not info:
            return await interaction.response.send_message("This is not a ticket.", ephemeral=True)
        if interaction.user.id != info["user"] and not self.is_ticket_staff(interaction.user):
            return await interaction.response.send_message("You can't close this ticket.", ephemeral=True)
        await interaction.response.send_message("🔒 Closing the ticket…")
        lines = []
        async for m in channel.history(limit=2000, oldest_first=True):
            stamp = m.created_at.strftime("%Y-%m-%d %H:%M")
            text = m.content + "".join(f" [{a.url}]" for a in m.attachments)
            lines.append(f"[{stamp}] {m.author}: {text}")
        log = self.channel("log_channel")
        if log is not None:
            file = discord.File(io.BytesIO("\n".join(lines).encode()), filename=f"{channel.name}.txt")
            await log.send(f"📄 {channel.name} of <@{info['user']}> closed by {interaction.user.mention} "
                           f"({len(lines)} messages)", file=file, allowed_mentions=NO_MENTIONS)
        self.data.delete(f"ch:{channel.id}")
        await channel.delete(reason=f"Ticket closed by {interaction.user}")


async def setup(bot):
    await bot.add_cog(Tickets(bot))
