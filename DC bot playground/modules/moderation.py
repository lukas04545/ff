"""Moderation & security: mod commands, warnings with automatic escalation, automod (bad words, invite and scam
links, mass mentions, spam), anti-raid alerts and a server log."""
from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, fmt_duration, parse_duration, truncate

INVITE_RE = re.compile(r"(?:discord(?:app)?\.com/invite|discord\.gg|dsc\.gg)/[\w-]+", re.I)
URL_RE = re.compile(r"https?://([^/\s]+)", re.I)
# Common phishing patterns (look-alike Discord / Steam / Nitro domains)
SCAM_RE = re.compile(r"(dis[ckc]or[dt]?-?(?:gift|nitro|app)s?\.(?!com\b)\w+|d[il1]sc[o0]rd[^.\s]*\.(?:gift|xyz|ru|"
                     r"click|link|shop)|steamc[o0]mmun[il1]ty\.(?!com\b)\w+|free-?nitro|nitro-?(?:gift|drop))", re.I)


def find_violation(content: str, cfg: dict, mention_count: int = 0) -> str | None:
    """Why a message breaks the automod rules (None = fine)."""
    text = content or ""
    lower = text.lower()
    if cfg.get("block_scam_links", True) and SCAM_RE.search(text):
        return "scam link"
    if cfg.get("block_invites") and INVITE_RE.search(text):
        return "invite link"
    blocked_domains = {d.lower() for d in cfg.get("blocked_domains") or []}
    if blocked_domains and any(h.lower().removeprefix("www.") in blocked_domains for h in URL_RE.findall(text)):
        return "blocked link"
    for word in cfg.get("blocked_words") or []:
        if word and re.search(rf"(?<!\w){re.escape(word.lower())}(?!\w)", lower):
            return "blocked word"
    limit = int(cfg.get("max_mentions") or 0)
    if limit and mention_count > limit:
        return "mass mention"
    return None


def escalation(count: int, actions: dict) -> str | None:
    """The action for the count-th warning, e.g. {"3": "timeout:1h", "5": "kick"}."""
    return actions.get(str(count))


class RateTracker:
    """N events within S seconds per key."""

    def __init__(self) -> None:
        self.hits: dict[object, deque] = defaultdict(deque)

    def hit(self, key, limit: int, seconds: float, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        q = self.hits[key]
        q.append(now)
        while q and q[0] < now - seconds:
            q.popleft()
        return limit > 0 and len(q) >= limit


class Moderation(Module):
    NAME = "moderation"
    DESCRIPTION = "Mod commands, warnings, automod, anti-raid and server log."
    DEFAULTS = {
        "mod_log_channel": 0,          # every mod action
        "server_log_channel": 0,       # deleted/edited messages, joins/leaves, role changes
        "warn_actions": {"3": "timeout:1h", "5": "timeout:1d", "7": "kick"},
        "automod": True,
        "block_scam_links": True,
        "block_invites": False,
        "blocked_domains": [],
        "blocked_words": [],
        "max_mentions": 6,
        "spam_messages": 6,            # this many messages …
        "spam_seconds": 5,             # … within this many seconds = spam (0 = off)
        "automod_timeout": "10m",      # timeout for spam / scam links ("" = only delete)
        "automod_exempt_role_ids": [],
        "raid_joins": 10,              # this many joins …
        "raid_seconds": 30,            # … within this many seconds = raid alert (0 = off)
        "raid_min_account_days": 0,    # during a raid, kick accounts younger than this (0 = only alert)
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.spam = RateTracker()
        self.joins = RateTracker()
        self.raid_until = 0.0

    # ------------------------------------------------------------ helpers
    async def log(self, guild: discord.Guild, title: str, color: int = 0xFEE75C, **fields) -> None:
        channel = self.channel("mod_log_channel")
        if channel is None:
            return
        embed = discord.Embed(title=title, color=color, timestamp=datetime.now(timezone.utc))
        for name, value in fields.items():
            embed.add_field(name=name.replace("_", " ").title(), value=truncate(value, 1000) or "–", inline=True)
        await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)

    def warnings(self, guild_id: int, user_id: int) -> list[dict]:
        return self.data.get(f"warn:{guild_id}:{user_id}", [])

    async def add_warning(self, guild: discord.Guild, member: discord.Member, by, reason: str) -> int:
        warns = self.warnings(guild.id, member.id) + [{"by": getattr(by, "id", 0), "reason": reason[:300],
                                                         "at": int(time.time())}]
        self.data.set(f"warn:{guild.id}:{member.id}", warns)
        await self.log(guild, "⚠️ Warning", member=f"{member} ({member.id})", by=str(by), reason=reason,
                       warnings=str(len(warns)))
        action = escalation(len(warns), self.get("warn_actions") or {})
        if action:
            await self.apply(member, action, f"{len(warns)} warnings")
        return len(warns)

    async def apply(self, member: discord.Member, action: str, reason: str) -> None:
        kind, _, arg = action.partition(":")
        try:
            if kind == "timeout":
                seconds = min(parse_duration(arg) or 3600, 28 * 86400)
                await member.timeout(timedelta(seconds=seconds), reason=reason)
            elif kind == "kick":
                await member.kick(reason=reason)
            elif kind == "ban":
                await member.ban(reason=reason, delete_message_seconds=0)
            else:
                return
        except discord.HTTPException:
            return
        await self.log(member.guild, f"🔨 Automatic {kind}", member=f"{member} ({member.id})", reason=reason,
                       duration=arg or "–")

    # ------------------------------------------------------------ commands
    @app_commands.command(description="Warn a member")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def warn(self, interaction: discord.Interaction, member: discord.Member, reason: str):
        count = await self.add_warning(interaction.guild, member, interaction.user, reason)
        try:
            await member.send(f"⚠️ You were warned on **{interaction.guild.name}**: {reason}")
        except discord.HTTPException:
            pass
        await interaction.response.send_message(f"⚠️ {member.mention} warned ({count} warnings): {reason}",
                                                allowed_mentions=NO_MENTIONS)

    @app_commands.command(name="warnings", description="Show a member's warnings")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def warnings_cmd(self, interaction: discord.Interaction, member: discord.Member):
        warns = self.warnings(interaction.guild.id, member.id)
        lines = [f"**{i}.** <t:{w['at']}:d> – {w['reason']} (by <@{w['by']}>)" for i, w in enumerate(warns, 1)]
        await interaction.response.send_message("\n".join(lines)[:1900] or f"{member} has no warnings.",
                                                ephemeral=True, allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Remove one warning (number from /warnings) or all")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def unwarn(self, interaction: discord.Interaction, member: discord.Member, number: int = 0):
        warns = self.warnings(interaction.guild.id, member.id)
        if number:
            if not 1 <= number <= len(warns):
                return await interaction.response.send_message("No such warning.", ephemeral=True)
            warns.pop(number - 1)
        else:
            warns = []
        self.data.set(f"warn:{interaction.guild.id}:{member.id}", warns)
        await self.log(interaction.guild, "🧽 Warning removed", member=str(member), by=str(interaction.user),
                       which=str(number or "all"))
        await interaction.response.send_message(f"Done – {member} now has {len(warns)} warnings.", ephemeral=True)

    @app_commands.command(description="Time out a member (e.g. 10m, 2h, 1d)")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def timeout(self, interaction: discord.Interaction, member: discord.Member, duration: str,
                      reason: str = "No reason"):
        seconds = parse_duration(duration)
        if not seconds or seconds > 28 * 86400:
            return await interaction.response.send_message("Duration like 10m, 2h or 3d (max 28d).", ephemeral=True)
        await member.timeout(timedelta(seconds=seconds), reason=f"{interaction.user}: {reason}")
        await self.log(interaction.guild, "⏳ Timeout", member=str(member), by=str(interaction.user), reason=reason,
                       duration=fmt_duration(seconds))
        await interaction.response.send_message(f"⏳ {member} timed out for {fmt_duration(seconds)}.",
                                                allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Remove a member's timeout")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def untimeout(self, interaction: discord.Interaction, member: discord.Member):
        await member.timeout(None, reason=str(interaction.user))
        await self.log(interaction.guild, "✅ Timeout removed", member=str(member), by=str(interaction.user))
        await interaction.response.send_message(f"✅ {member}'s timeout removed.", allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Kick a member")
    @app_commands.default_permissions(kick_members=True)
    @app_commands.guild_only()
    async def kick(self, interaction: discord.Interaction, member: discord.Member, reason: str = "No reason"):
        if member.top_role >= interaction.user.top_role and interaction.user != interaction.guild.owner:
            return await interaction.response.send_message("Their role is not below yours.", ephemeral=True)
        await member.kick(reason=f"{interaction.user}: {reason}")
        await self.log(interaction.guild, "👢 Kick", 0xE67E22, member=str(member), by=str(interaction.user),
                       reason=reason)
        await interaction.response.send_message(f"👢 {member} was kicked.", allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Ban a member (optionally for a time, e.g. 7d)")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.guild_only()
    async def ban(self, interaction: discord.Interaction, member: discord.Member, reason: str = "No reason",
                  duration: str = "", delete_messages_days: app_commands.Range[int, 0, 7] = 0):
        if member.top_role >= interaction.user.top_role and interaction.user != interaction.guild.owner:
            return await interaction.response.send_message("Their role is not below yours.", ephemeral=True)
        seconds = parse_duration(duration) if duration else None
        if duration and not seconds:
            return await interaction.response.send_message("Duration like 12h or 7d.", ephemeral=True)
        await interaction.guild.ban(member, reason=f"{interaction.user}: {reason}",
                                    delete_message_seconds=delete_messages_days * 86400)
        if seconds:
            self.data.set(f"tempban:{interaction.guild.id}:{member.id}", int(time.time() + seconds))
        await self.log(interaction.guild, "🔨 Ban", 0xED4245, member=f"{member} ({member.id})",
                       by=str(interaction.user), reason=reason, duration=fmt_duration(seconds) if seconds else "∞")
        await interaction.response.send_message(f"🔨 {member} was banned"
                                                f"{f' for {fmt_duration(seconds)}' if seconds else ''}.",
                                                allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Unban a user by ID")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.guild_only()
    async def unban(self, interaction: discord.Interaction, user_id: str, reason: str = "No reason"):
        try:
            user = discord.Object(int(user_id))
            await interaction.guild.unban(user, reason=f"{interaction.user}: {reason}")
        except (ValueError, discord.NotFound):
            return await interaction.response.send_message("That user is not banned.", ephemeral=True)
        self.data.delete(f"tempban:{interaction.guild.id}:{user_id}")
        await self.log(interaction.guild, "🕊️ Unban", 0x57F287, user=user_id, by=str(interaction.user),
                       reason=reason)
        await interaction.response.send_message(f"🕊️ <@{user_id}> was unbanned.", allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Delete the last messages in this channel")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def purge(self, interaction: discord.Interaction, amount: app_commands.Range[int, 1, 200],
                    member: discord.Member | None = None):
        await interaction.response.defer(ephemeral=True)
        if member is None:
            deleted = await interaction.channel.purge(limit=amount, bulk=True, reason=str(interaction.user))
        else:
            deleted = await self._purge_member(interaction.channel, member, amount)
        await self.log(interaction.guild, "🧹 Purge", channel=interaction.channel.mention, by=str(interaction.user),
                       messages=str(len(deleted)))
        await interaction.followup.send(f"🧹 Deleted {len(deleted)} messages.", ephemeral=True)

    @staticmethod
    async def _purge_member(channel, member, amount: int) -> list:
        left = [amount]

        def check(m):
            if m.author.id == member.id and left[0] > 0:
                left[0] -= 1
                return True
            return False
        return await channel.purge(limit=500, check=check, bulk=True)

    @app_commands.command(description="Set slowmode for this channel (0 = off)")
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.guild_only()
    async def slowmode(self, interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
        await interaction.channel.edit(slowmode_delay=seconds)
        await interaction.response.send_message(f"🐢 Slowmode: {seconds}s." if seconds else "Slowmode off.")

    @app_commands.command(description="Lock or unlock this channel for @everyone")
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.guild_only()
    async def lock(self, interaction: discord.Interaction, locked: bool = True):
        overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = False if locked else None
        await interaction.channel.set_permissions(interaction.guild.default_role, overwrite=overwrite,
                                                  reason=str(interaction.user))
        await self.log(interaction.guild, "🔒 Lock" if locked else "🔓 Unlock", channel=interaction.channel.mention,
                       by=str(interaction.user))
        await interaction.response.send_message("🔒 Channel locked." if locked else "🔓 Channel unlocked.")

    # ------------------------------------------------------------ automod
    def exempt(self, member) -> bool:
        exempt = set(map(int, self.get("automod_exempt_role_ids") or []))
        return self.staff(member) or any(r.id in exempt for r in getattr(member, "roles", ()))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or not self.get("automod") \
                or not isinstance(message.author, discord.Member) or self.exempt(message.author):
            return
        cfg = self.cfg
        reason = find_violation(message.content, cfg, len(message.raw_mentions))
        spam = False
        if reason is None and int(cfg["spam_seconds"] or 0):
            spam = self.spam.hit((message.guild.id, message.author.id), int(cfg["spam_messages"]),
                                 float(cfg["spam_seconds"]))
            reason = "spam" if spam else None
        if reason is None:
            return
        try:
            await message.delete()
        except discord.HTTPException:
            pass
        if reason in ("scam link", "spam", "mass mention") and cfg.get("automod_timeout"):
            await self.apply(message.author, f"timeout:{cfg['automod_timeout']}", f"Automod: {reason}")
            if spam:
                self.spam.hits.pop((message.guild.id, message.author.id), None)
        else:
            await self.log(message.guild, "🛡️ Automod", member=str(message.author), reason=reason,
                           channel=message.channel.mention, message=message.content)
        try:
            await message.channel.send(f"{message.author.mention}, your message was removed ({reason}).",
                                       delete_after=8)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------ anti-raid
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        cfg = self.cfg
        seconds = float(cfg["raid_seconds"] or 0)
        if seconds and self.joins.hit(member.guild.id, int(cfg["raid_joins"]), seconds):
            if time.monotonic() > self.raid_until:
                await self.log(member.guild, "🚨 Possible raid", 0xED4245,
                               joins=f"{cfg['raid_joins']} in {int(seconds)}s",
                               action="kicking new accounts" if cfg["raid_min_account_days"] else "alert only")
            self.raid_until = time.monotonic() + seconds * 4
        days = int(cfg["raid_min_account_days"] or 0)
        if days and time.monotonic() < self.raid_until and not member.bot \
                and datetime.now(timezone.utc) - member.created_at < timedelta(days=days):
            try:
                await member.kick(reason="Anti-raid: new account during a raid")
            except discord.HTTPException:
                pass
        await self.server_log(member.guild, "📥 Member joined", f"{member.mention} ({member})\nAccount created "
                              f"<t:{int(member.created_at.timestamp())}:R>", 0x57F287)

    # ------------------------------------------------------------ server log
    async def server_log(self, guild, title: str, text: str, color: int = 0x99AAB5) -> None:
        channel = self.channel("server_log_channel")
        if channel is None or getattr(channel, "guild", None) != guild:
            return
        embed = discord.Embed(title=title, description=truncate(text, 4000), color=color,
                              timestamp=datetime.now(timezone.utc))
        await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self.server_log(member.guild, "📤 Member left", f"{member.mention} ({member})", 0xED4245)

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild and not message.author.bot and message.channel != self.channel("server_log_channel"):
            text = message.content or "*(no text)*"
            await self.server_log(message.guild, "🗑️ Message deleted",
                                  f"**{message.author}** in {message.channel.mention}:\n{text}")

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild and not after.author.bot and before.content != after.content:
            await self.server_log(after.guild, "✏️ Message edited",
                                  f"**{after.author}** in {after.channel.mention} ([jump]({after.jump_url}))\n"
                                  f"**Before:** {truncate(before.content, 1500)}\n"
                                  f"**After:** {truncate(after.content, 1500)}")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        added = [r.mention for r in after.roles if r not in before.roles]
        removed = [r.mention for r in before.roles if r not in after.roles]
        if added or removed:
            await self.server_log(after.guild, "🎭 Roles changed", f"{after.mention}\n"
                                  + (f"➕ {' '.join(added)}\n" if added else "")
                                  + (f"➖ {' '.join(removed)}" if removed else ""))

    # ------------------------------------------------------------ timed bans
    async def cog_load(self) -> None:
        from discord.ext import tasks

        @tasks.loop(minutes=1)
        async def unban_loop():
            now = time.time()
            for key, until in list(self.data.items().items()):
                if not key.startswith("tempban:") or until > now:
                    continue
                _, gid, uid = key.split(":")
                guild = self.bot.get_guild(int(gid))
                if guild is not None:
                    try:
                        await guild.unban(discord.Object(int(uid)), reason="Timed ban ended")
                    except discord.HTTPException:
                        pass
                    await self.log(guild, "🕊️ Timed ban ended", 0x57F287, user=uid)
                self.data.delete(key)

        @unban_loop.before_loop
        async def wait():
            await self.bot.wait_until_ready()

        self.unban_loop = unban_loop
        unban_loop.start()

    async def cog_unload(self) -> None:
        self.unban_loop.cancel()


async def setup(bot):
    await bot.add_cog(Moderation(bot))
