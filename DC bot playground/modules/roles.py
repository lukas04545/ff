"""Roles: Color-me (boosters get their own coloured role), role nicknames (a prefix by role), mass roles and
temporary roles. Roles the bot creates never get any permissions."""
from __future__ import annotations

import re
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.module import Module
from core.util import NO_MENTIONS, fmt_duration, parse_duration

from .reaction_roles import safe_role

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def nickname_with_prefix(name: str, prefix: str, all_prefixes: list[str]) -> str:
    for p in sorted(all_prefixes, key=len, reverse=True):
        if p and name.startswith(p):
            name = name[len(p):]
            break
    return (prefix + name)[:32]


class Roles(Module):
    NAME = "roles"
    DESCRIPTION = "Color-me roles, role nicknames, mass roles and temporary roles."
    DEFAULTS = {
        "colorme_role_ids": [],          # who may use /colorme (empty = server boosters)
        "nickname_prefixes": {},         # {"role_id": "[Team] "} – highest listed role wins
    }

    async def cog_load(self) -> None:
        self.expirer.start()

    async def cog_unload(self) -> None:
        self.expirer.cancel()

    # ------------------------------------------------------------ color me
    @app_commands.command(description="Your own coloured role (boosters)")
    @app_commands.guild_only()
    async def colorme(self, interaction: discord.Interaction, color: str, name: app_commands.Range[str, 1, 32] = ""):
        allowed = set(map(int, self.get("colorme_role_ids") or []))
        ok = any(r.id in allowed for r in interaction.user.roles) if allowed else interaction.user.premium_since
        if not ok:
            return await interaction.response.send_message("Only boosters can do that.", ephemeral=True)
        m = HEX_RE.match(color.strip())
        if not m:
            return await interaction.response.send_message("Colour like #ff8800.", ephemeral=True)
        colour = discord.Colour(int(m[1], 16))
        key = f"color:{interaction.guild.id}:{interaction.user.id}"
        role = interaction.guild.get_role(int(self.data.get(key, 0)))
        label = name or f"{interaction.user.display_name}'s colour"
        if role is None:
            role = await interaction.guild.create_role(name=label, colour=colour,
                                                       permissions=discord.Permissions.none(), reason="Color-me")
            self.data.set(key, role.id)
            try:
                await role.edit(position=max(1, interaction.guild.me.top_role.position - 1))
            except discord.HTTPException:
                pass
        else:
            await role.edit(name=label, colour=colour, permissions=discord.Permissions.none())
        if role not in interaction.user.roles:
            await interaction.user.add_roles(role, reason="Color-me")
        await interaction.response.send_message(f"🎨 Your colour is now {colour}.", ephemeral=True)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        # boost ended -> remove the colour role
        if before.premium_since and not after.premium_since and not self.get("colorme_role_ids"):
            role = after.guild.get_role(int(self.data.get(f"color:{after.guild.id}:{after.id}", 0)))
            if role is not None:
                await role.delete(reason="Boost ended")
                self.data.delete(f"color:{after.guild.id}:{after.id}")
        if before.roles != after.roles:
            await self.apply_prefix(after)

    async def apply_prefix(self, member: discord.Member) -> None:
        prefixes = {int(k): v for k, v in (self.get("nickname_prefixes") or {}).items()}
        if not prefixes or member == member.guild.owner or member.top_role >= member.guild.me.top_role:
            return
        best = max((r for r in member.roles if r.id in prefixes), default=None, key=lambda r: r.position)
        wanted = nickname_with_prefix(member.display_name, prefixes[best.id] if best else "", list(prefixes.values()))
        if wanted != member.display_name:
            try:
                await member.edit(nick=wanted if wanted != member.name else None, reason="Role nickname")
            except discord.HTTPException:
                pass

    # ------------------------------------------------------------ mass roles
    group = app_commands.Group(name="roles", description="Role tools", guild_only=True,
                               default_permissions=discord.Permissions(manage_roles=True))

    @group.command(name="mass", description="Give or remove a role for many members")
    @app_commands.choices(action=[app_commands.Choice(name="give", value="give"),
                                  app_commands.Choice(name="remove", value="remove")],
                          who=[app_commands.Choice(name=n, value=n) for n in ("everyone", "humans", "bots")])
    async def mass(self, interaction: discord.Interaction, action: str, role: discord.Role, who: str = "humans"):
        why = safe_role(role, interaction.guild.me)
        if why or role >= interaction.user.top_role and interaction.user != interaction.guild.owner:
            return await interaction.response.send_message(f"Not possible: {role.mention} "
                                                           f"{why or 'is not below your highest role'}.",
                                                           ephemeral=True, allowed_mentions=NO_MENTIONS)
        await interaction.response.send_message("Working on it…", ephemeral=True)
        done = 0
        for member in interaction.guild.members:
            if (who == "humans" and member.bot) or (who == "bots" and not member.bot):
                continue
            has = role in member.roles
            try:
                if action == "give" and not has:
                    await member.add_roles(role, reason=f"Mass role by {interaction.user}")
                    done += 1
                elif action == "remove" and has:
                    await member.remove_roles(role, reason=f"Mass role by {interaction.user}")
                    done += 1
            except discord.HTTPException:
                pass
        await interaction.followup.send(f"Done – changed {done} members.", ephemeral=True)

    @group.command(name="temp", description="Give a member a role for a while (e.g. 7d)")
    async def temp(self, interaction: discord.Interaction, member: discord.Member, role: discord.Role,
                   duration: str):
        seconds = parse_duration(duration)
        why = safe_role(role, interaction.guild.me)
        if not seconds or why:
            return await interaction.response.send_message(why and f"{role.mention} {why}." or
                                                           "Duration like 12h or 7d.", ephemeral=True,
                                                           allowed_mentions=NO_MENTIONS)
        await member.add_roles(role, reason=f"Temporary role by {interaction.user}")
        self.data.set(f"temp:{interaction.guild.id}:{member.id}:{role.id}", time.time() + seconds)
        await interaction.response.send_message(f"{member.mention} has {role.mention} for {fmt_duration(seconds)}.",
                                                allowed_mentions=NO_MENTIONS)

    @tasks.loop(minutes=1)
    async def expirer(self):
        now = time.time()
        for key, until in list(self.data.items().items()):
            if not key.startswith("temp:") or until > now:
                continue
            self.data.delete(key)
            _, gid, uid, rid = key.split(":")
            guild = self.bot.get_guild(int(gid))
            member = guild and guild.get_member(int(uid))
            role = guild and guild.get_role(int(rid))
            if member and role and role in member.roles:
                try:
                    await member.remove_roles(role, reason="Temporary role ended")
                except discord.HTTPException:
                    pass

    @expirer.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Roles(bot))
