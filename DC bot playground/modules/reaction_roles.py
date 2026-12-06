"""Self roles: button menus (click to get / remove a role) and classic reaction roles (emoji on a message).
Only harmless roles can be handed out – never roles with moderator or admin permissions."""
from __future__ import annotations

import re

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS

DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "manage_messages", "ban_members",
             "kick_members", "moderate_members", "manage_webhooks", "mention_everyone", "manage_nicknames",
             "manage_expressions", "manage_events", "manage_threads", "view_audit_log")
ROLE_ID_RE = re.compile(r"\d{15,21}")


def safe_role(role: discord.Role, me: discord.Member) -> str | None:
    """Why the bot won't hand out this role (None = fine)."""
    if role.is_default() or role.managed:
        return "can't be given"
    if role >= me.top_role:
        return "is above my highest role"
    if any(getattr(role.permissions, p) for p in DANGEROUS):
        return "has moderator/admin permissions"
    return None


class RoleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rr:(?P<role>\d+)"):
    def __init__(self, role_id: int, label: str = "Role", emoji=None):
        super().__init__(discord.ui.Button(label=label[:80], emoji=emoji, style=discord.ButtonStyle.secondary,
                                           custom_id=f"rr:{role_id}"))
        self.role_id = role_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(int(match["role"]))

    async def callback(self, interaction: discord.Interaction):
        role = interaction.guild.get_role(self.role_id)
        if role is None or safe_role(role, interaction.guild.me):
            return await interaction.response.send_message("This role can't be given.", ephemeral=True)
        if role in interaction.user.roles:
            await interaction.user.remove_roles(role, reason="Self role")
            text = f"Removed {role.mention}."
        else:
            await interaction.user.add_roles(role, reason="Self role")
            text = f"You got {role.mention}."
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


class ReactionRoles(Module):
    NAME = "reaction_roles"
    DESCRIPTION = "Button role menus and emoji reaction roles."
    DEFAULTS = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(RoleButton)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(RoleButton)

    group = app_commands.Group(name="rolemenu", description="Self role menus", guild_only=True,
                               default_permissions=discord.Permissions(manage_roles=True))

    @group.command(name="create", description="Post a button menu (roles: mention them or paste their IDs)")
    async def create(self, interaction: discord.Interaction, title: str, roles: str, description: str = ""):
        found = [interaction.guild.get_role(int(i)) for i in dict.fromkeys(ROLE_ID_RE.findall(roles))]
        found = [r for r in found if r is not None]
        bad = [f"{r.mention} {why}" for r in found if (why := safe_role(r, interaction.guild.me))]
        if not found or bad or len(found) > 25:
            return await interaction.response.send_message(
                ("Not possible: " + "; ".join(bad)) if bad else "Give 1–25 roles.", ephemeral=True,
                allowed_mentions=NO_MENTIONS)
        view = discord.ui.View(timeout=None)
        for r in found:
            view.add_item(RoleButton(r.id, r.name))
        embed = discord.Embed(title=title, description=description or "Click a button to get or remove a role.",
                              color=0x5865F2)
        await interaction.channel.send(embed=embed, view=view)
        await interaction.response.send_message("Menu posted.", ephemeral=True)

    @group.command(name="reaction", description="Reaction role: reacting with an emoji on a message gives a role")
    async def reaction(self, interaction: discord.Interaction, message_link: str, emoji: str, role: discord.Role):
        m = re.search(r"/(\d+)/(\d+)$", message_link.strip())
        if not m:
            return await interaction.response.send_message("Paste a message link.", ephemeral=True)
        why = safe_role(role, interaction.guild.me)
        if why:
            return await interaction.response.send_message(f"{role.mention} {why}.", ephemeral=True,
                                                           allowed_mentions=NO_MENTIONS)
        channel = interaction.guild.get_channel(int(m[1]))
        try:
            message = await channel.fetch_message(int(m[2]))
            await message.add_reaction(emoji)
        except (AttributeError, discord.HTTPException):
            return await interaction.response.send_message("Message or emoji not found.", ephemeral=True)
        self.data.set(f"{message.id}:{emoji}", role.id)
        await interaction.response.send_message(f"Reacting with {emoji} now gives {role.mention}.", ephemeral=True,
                                                allowed_mentions=NO_MENTIONS)

    async def _reaction(self, payload: discord.RawReactionActionEvent, add: bool) -> None:
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return
        role_id = self.data.get(f"{payload.message_id}:{payload.emoji}")
        guild = self.bot.get_guild(payload.guild_id)
        if not role_id or guild is None:
            return
        role, member = guild.get_role(int(role_id)), guild.get_member(payload.user_id)
        if role is None or member is None or member.bot or safe_role(role, guild.me):
            return
        try:
            await (member.add_roles if add else member.remove_roles)(role, reason="Reaction role")
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        await self._reaction(payload, True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        await self._reaction(payload, False)


async def setup(bot):
    await bot.add_cog(ReactionRoles(bot))
