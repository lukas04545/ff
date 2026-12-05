"""Custom kits: kits that exist only in the bot.

They are NOT created in the server's kit system but given item by item via
"inventory.giveto". This makes them invisible in the in-game kit manager, where
they can't be viewed, claimed or edited.

Limitation: "inventory.giveto" supports neither condition nor slot (hotbar/clothing) –
the items go into the player's inventory (if it is full, they may drop on the ground).

Self-service: admins pick roles per kit (/customkit access). Members first link their Discord
account to their in-game player (/link or the "Link my player" panel button): they pick their
online player from a dropdown. Changing the link afterwards needs an admin (/customkit unlink). With
LINK_VERIFY_QUICKCHAT on, they also have to send two requested quick chat phrases in-game to prove the
player is theirs. Members with one of the roles then
claim the kit with /customkit claim; it always goes to their own linked player. The cooldown
(/customkit cooldown) is per kit and per player.

Kit roles (KIT_ROLES, on by default): every kit has its own Discord role – custom kits without a claim role and the
server's in-game kits (`kit list`) are connected to the existing role for them (names compared loosely, typos too;
checked every 10 minutes); a new role only with KIT_ROLES_CREATE. The panel (Kits → Kit roles) lets the AI match the
rest, cleans up duplicate roles the bot made (members moved to the real role) and can delete all roles it made. The role is the access: members who have it claim the kit with /customkit claim (in-game kits are given
with KIT_GIVE_TEMPLATE, cooldown per kit, default 1 day), whoever loses it can't. Buying a kit gives its role.

Auto-give (per kit, control panel → Kits → Kit roles): the bot gives the kit by itself to every member with its role
whose linked player is online and whose cooldown is over – when they join and every few minutes. Needs a cooldown
(> 0), so nobody gets it every few minutes.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import random
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.kits import ConfirmView
from rce import items as itemlist
from rce import kits as kitparse
from rce import quickchat
from rce.rcon_client import RconError, RconNotConnected
from support.kit_role_match import ai_match, name_match
from utils import (admin_only, format_minutes, parse_duration, player_choices, safe_md,
                   sanitize_player_name)

if TYPE_CHECKING:
    from bot import RceBot

log = logging.getLogger("rce.customkits")

MAX_ITEMS_PER_KIT = 60
MAX_IMPORT_BYTES = 200_000
MAX_COOLDOWN_MINUTES = 365 * 1440
KIT_ROLE_SYNC_MINUTES = 10                 # how often missing kit roles are looked for
KIT_ROLES_SINCE = datetime.datetime(2026, 10, 24, tzinfo=datetime.timezone.utc)   # kit roles were added then
AUTO_GIVE_MINUTES = 5                      # auto-give: online role members are checked this often (and on join)
AUTO_GIVE_JOIN_DELAY = 20                  # seconds after a join (the player has to load in first)
VERIFY_SECONDS = 300                       # time to send the verification quick chats in-game
VERIFY_SKIP_CATEGORIES = ("_responses_",)  # "Yes", "Hello", ... are sent too often to prove anything


@dataclass
class ClaimOutcome:
    ok: bool
    code: str            # claimed / no_access / not_linked / cooldown / offline / empty
    message: str         # Discord text for the member
    kit: str | None = None
    player: str | None = None
    ready_at: int | None = None  # Unix time when the cooldown ends


@dataclass
class PendingLink:
    user_id: int
    phrases: list[str]
    interaction: discord.Interaction
    expires: float
    step: int = 0


class LinkPlayerSelect(discord.ui.Select):
    """Dropdown of the online players – the member picks their own."""

    def __init__(self, cog: "CustomKits", names: list[str]) -> None:
        super().__init__(placeholder="Pick your in-game player…", min_values=1, max_values=1,
                         options=[discord.SelectOption(label=n[:100], value=n[:100]) for n in names])
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.start_link(interaction, self.values[0], edit=True)


class LinkNameModal(discord.ui.Modal, title="Link your in-game player"):
    """Type the in-game name – works when the player isn't online (or not in the list)."""
    name = discord.ui.TextInput(label="Your in-game name (Gamertag / PSN name)", min_length=1, max_length=64)

    def __init__(self, cog: "CustomKits") -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.start_link(interaction, str(self.name.value))


class LinkTypeButton(discord.ui.Button):
    def __init__(self, cog: "CustomKits") -> None:
        super().__init__(label="Type my name", emoji="⌨️", style=discord.ButtonStyle.secondary)
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(LinkNameModal(self.cog))


class LinkConfirmView(discord.ui.View):
    """A name the server has never seen: link only after "yes, that's me" (a typo would need an admin to undo)."""

    def __init__(self, cog: "CustomKits", user_id: int, name: str) -> None:
        super().__init__(timeout=300)
        self.cog, self.user_id, self.name = cog, user_id, name

    @discord.ui.button(label="Yes, link this name", emoji="✅", style=discord.ButtonStyle.success)
    async def yes(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("That isn't your link.", ephemeral=True)
            return
        await self.cog.finish_link(interaction, self.name, edit=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Cancelled – nothing was linked.", view=None)


class LinkPanelView(discord.ui.View):
    """Persistent "Link my player" button (posted with /customkit link-panel)."""

    def __init__(self, cog: "CustomKits") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Link my in-game player", emoji="🔗", style=discord.ButtonStyle.primary,
                       custom_id="rce:link:start")
    async def start(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.link_dropdown(interaction)


def _category(raw: str) -> str:
    """'d11_quick_chat_orders_slot_6' -> 'Orders' (menu where players find the phrase)."""
    return raw.removeprefix("d11_quick_chat_").rsplit("_slot_", 1)[0].replace("_", " ").title()


def import_kit_commands(db, text: str, *, kit_name: str | None, replace: bool, created_by: str) -> dict:
    """Creates/fills custom kits from kit builder output ('kit add "Kit" "item" amount ...').

    kit_name: put all items into this kit instead of the names in the commands.
    replace:  existing items of the kit are removed first (the builder output is the whole kit).
    Returns a summary: {"kits": [{name, created, replaced, added, skipped}], "errors": [...]}.
    """
    lines, errors = kitparse.parse_kit_add_commands(text)
    override = kitparse.clean_arg(kit_name or "", limit=40)
    by_kit: dict[str, list] = {}
    for line in lines:
        name = override or line.kit
        key = next((k for k in by_kit if k.lower() == name.lower()), name)  # kit names are case-insensitive
        by_kit.setdefault(key, []).append(line)

    kits = []
    for name, items in by_kit.items():
        created = db.create_custom_kit(name, None, created_by)
        name = db.custom_kit(name)["name"]
        replaced = db.clear_custom_kit_items(name) if replace and not created else 0
        room = MAX_ITEMS_PER_KIT - len(db.custom_kit_items(name))
        for line in items[:max(room, 0)]:
            db.add_custom_kit_item(name, line.item, line.amount)
        added = min(len(items), max(room, 0))
        unknown = sorted({i.item for i in items[:added] if i.item not in itemlist.COMMON_ITEMS})
        kits.append({"name": name, "created": created, "replaced": replaced, "added": added,
                     "skipped": len(items) - added, "unknown": unknown})
    return {"kits": kits, "errors": errors}


def import_summary(result: dict) -> str:
    """Discord text for the result of import_kit_commands()."""
    if not result["kits"]:
        return ("⚠️ No `kit add` commands found. Expected lines like\n"
                '`kit add "Custom kit 1" "ammo.grenadelauncher.buckshot" 1 1 main`')
    lines = []
    for k in result["kits"]:
        status = "new kit" if k["created"] else (f"replaced {k['replaced']} old items" if k["replaced"]
                                                 else "added to the existing kit")
        lines.append(f"📥 **{safe_md(k['name'])}**: {k['added']} items ({status})")
        if k["skipped"]:
            lines.append(f"   ⚠️ {k['skipped']} items skipped – max. {MAX_ITEMS_PER_KIT} items per kit")
        if k["unknown"]:
            lines.append("   ℹ️ Unknown shortnames (check by testing): "
                         + ", ".join(f"`{u}`" for u in k["unknown"][:15]))
    if result["errors"]:
        lines.append(f"⚠️ {len(result['errors'])} commands could not be read, e.g. `{result['errors'][0][:100]}`")
    lines.append("Container and condition from the builder are ignored – custom kit items go into the inventory.")
    return "\n".join(lines)[:1990]


class ImportModal(discord.ui.Modal, title="Import from kit builder"):
    commands_text = discord.ui.TextInput(
        label="Kit builder commands", style=discord.TextStyle.paragraph, max_length=4000,
        placeholder='kit add "Custom kit 1" "ammo.grenadelauncher.buckshot" 1 1 main\n'
                    'kit add "Custom kit 1" "rifle.ak" 1 100 belt')

    def __init__(self, cog: "CustomKits", kit_name: str | None, replace: bool) -> None:
        super().__init__()
        self.cog, self.kit_name, self.replace = cog, kit_name, replace

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.run_import(interaction, str(self.commands_text.value), self.kit_name, self.replace)


class CustomKits(commands.Cog):
    customkit = app_commands.Group(
        name="customkit",
        description="Bot-only kits (invisible in the in-game kit manager)",
        guild_only=True,
    )

    def __init__(self, bot: "RceBot") -> None:
        self.bot = bot
        self._claim_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._pending: dict[str, PendingLink] = {}  # player (lowercase) -> open ownership check

    async def cog_load(self) -> None:
        self.bot.add_view(LinkPanelView(self))
        self.linked_role_loop.start()

    async def cog_unload(self) -> None:
        self.kit_role_loop.cancel()
        self.auto_give_loop.cancel()
        self.linked_role_loop.cancel()

    # ------------------------------------------------------------ The "linked" role (LINKED_ROLE_ID)

    def _linked_role(self, guild):
        rid = getattr(self.bot.config, "linked_role_id", None)
        return guild.get_role(rid) if guild is not None and rid else None

    async def update_linked_role(self, user_id: int, guild: discord.Guild | None = None) -> None:
        """Gives the linked role to a member who is linked, takes it from one who isn't (any more)."""
        guild = guild or self._guild()
        role = self._linked_role(guild)
        if role is None:
            return
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException:
                return
        linked = self.bot.db.linked_player(user_id) is not None
        try:
            if linked and role not in member.roles:
                await member.add_roles(role, reason="Linked to an in-game player (/link)")
            elif not linked and role in member.roles:
                await member.remove_roles(role, reason="No longer linked to an in-game player")
        except discord.HTTPException as exc:
            log.warning("Linked role for %s: %s", user_id, exc)

    async def sync_linked_roles(self) -> int:
        """Everyone linked has the role, nobody else. Returns how many members were changed."""
        guild = self._guild()
        role = self._linked_role(guild)
        if role is None:
            return 0
        linked = {int(r["user_id"]) for r in self.bot.db.linked_players()}
        changed = 0
        for member in list(role.members):
            if member.id not in linked:
                await self.update_linked_role(member.id, guild)
                changed += 1
        have = {m.id for m in role.members}
        for uid in linked - have:
            if guild.get_member(uid) is not None:
                await self.update_linked_role(uid, guild)
                changed += 1
        return changed

    @tasks.loop(minutes=5)
    async def linked_role_loop(self) -> None:
        try:
            await self.sync_linked_roles()
        except discord.HTTPException as exc:
            log.warning("Linked role sync: %s", exc)

    @linked_role_loop.before_loop
    async def _linked_wait(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------ Kit roles (every kit has a Discord role)

    def _guild(self) -> discord.Guild | None:
        cfg = self.bot.config
        return self.bot.get_guild(cfg.guild_id) if cfg.guild_id else (self.bot.guilds[0] if self.bot.guilds else None)

    # ------------------------------------------------------------ Nickname = in-game name

    async def set_member_nickname(self, user_id: int, player: str, *, guild: discord.Guild | None = None,
                                  respect_setting: bool = True) -> str:
        """Sets a member's Discord nickname to their in-game name. Returns a short status:
        off / no-guild / not-in-server / already / changed / no-permission / error."""
        if respect_setting and not self.bot.config.link_set_nickname:
            return "off"
        guild = guild or self._guild()
        if guild is None:
            return "no-guild"
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException:
                return "not-in-server"
        wanted = sanitize_player_name(player)[:32]              # Discord nicknames are at most 32 characters
        if not wanted or (member.nick or "") == wanted:
            return "already"
        try:
            await member.edit(nick=wanted, reason="Linked to in-game player")
            return "changed"
        except discord.Forbidden:
            return "no-permission"                             # owner, higher role, or missing Manage Nicknames
        except discord.HTTPException:
            return "error"

    async def sync_all_nicknames(self) -> dict:
        """The button for the past: set every linked member's nickname to their in-game name. Returns counts."""
        guild = self._guild()
        if guild is None:
            return {"error": "The bot can't see the Discord server right now."}
        counts = {"total": 0, "changed": 0, "already": 0, "not-in-server": 0, "no-permission": 0, "error": 0}
        for row in self.bot.db.linked_players():
            counts["total"] += 1
            status = await self.set_member_nickname(row["user_id"], row["player"], guild=guild, respect_setting=False)
            counts[status] = counts.get(status, 0) + 1
        return counts

    def _assignable(self, guild: discord.Guild) -> list[discord.Role]:
        """Roles a kit may use: not @everyone, not a bot/booster role, below the bot's own role."""
        top = guild.me.top_role if getattr(guild, "me", None) else None
        return [r for r in guild.roles if not r.is_default() and not getattr(r, "managed", False)
                and (top is None or r.position < top.position)]

    async def created_roles(self, guild: discord.Guild) -> set[int]:
        """Roles the bot created for kits: the ones it remembers, plus – for roles made before it remembered them –
        role creations by the bot in the Discord audit log (needs "View Audit Log"), else roles named exactly like
        their kit that were made since kit roles exist."""
        ids = set(self.bot.db.created_role_ids())
        me = getattr(guild, "me", None)
        try:
            async for entry in guild.audit_logs(action=discord.AuditLogAction.role_create, limit=200):
                if me is not None and entry.user and entry.user.id == me.id and entry.target is not None:
                    ids.add(entry.target.id)
        except (discord.HTTPException, AttributeError, TypeError):
            for kind, kit, role_ids in self._kit_links():
                for rid in role_ids:
                    role = guild.get_role(rid)
                    created = getattr(role, "created_at", None)
                    if role is not None and role.name == kit[:100] and created is not None \
                            and created >= KIT_ROLES_SINCE:
                        ids.add(rid)
        return {i for i in ids if guild.get_role(i) is not None}

    def _kit_links(self) -> list[tuple[str, str, list[int]]]:
        """(kind, kit, role ids) of every kit the bot knows."""
        db = self.bot.db
        return ([("custom", r["name"], db.claim_roles(r)) for r in db.custom_kits()]
                + [("ingame", r["kit"], [r["role_id"]]) for r in db.ingame_kit_roles()])

    async def _new_role(self, guild: discord.Guild, kit: str) -> discord.Role:
        role = await guild.create_role(name=kit[:100], reason="Kit role – members with it may claim the kit")
        self.bot.db.record_created_role(role.id, kit)
        log.info("Created role %s for kit %s", role.name, kit)
        return role

    async def _role_for(self, guild: discord.Guild, kit: str, candidates: list[tuple[int, str]]):
        """An existing role for the kit (names compared loosely); a new one only with KIT_ROLES_CREATE."""
        rid = name_match(kit, candidates)
        if rid is not None:
            return guild.get_role(rid)
        if self.bot.config.kit_roles_create:
            return await self._new_role(guild, kit)
        return None

    async def sync_kit_roles(self) -> dict:
        """Connects every kit without a role to its existing Discord role. -> {"custom": n, "ingame": n,
        "unmatched": [kit names without a matching role]}."""
        done = {"custom": 0, "ingame": 0, "unmatched": []}
        guild = self._guild()
        if not self.bot.config.kit_roles or guild is None:
            return done
        db = self.bot.db
        created = await self.created_roles(guild)
        candidates = [(r.id, r.name) for r in self._assignable(guild) if r.id not in created]
        for row in db.custom_kits():
            if any(guild.get_role(r) for r in db.claim_roles(row)):
                continue
            role = await self._role_for(guild, row["name"], candidates)
            if role is None:
                done["unmatched"].append(row["name"])
                continue
            db.set_custom_kit_roles(row["name"], [*db.claim_roles(row), role.id])
            done["custom"] += 1
        kits = self.bot.get_cog("Kits")
        names = await kits.kit_names.get(max_wait=10, force=True) if kits and self.bot.rcon.connected else []
        for name in names:
            row = db.ingame_kit_role(name)
            if row is not None and guild.get_role(row["role_id"]):
                continue
            role = await self._role_for(guild, name, candidates)
            if role is None:
                done["unmatched"].append(name)
                continue
            db.set_ingame_kit_role(name, role.id)
            done["ingame"] += 1
        if done["custom"] or done["ingame"]:
            feed = self.bot.feed(self.bot.config.admin_log_channel_id)
            if feed:
                feed.add_line(f"🎭 Kit roles: connected {done['custom']} custom kit(s) and {done['ingame']} in-game "
                              "kit(s) to their Discord role")
        return done

    # ------------------------------------------------------------ Match with existing roles (AI) / undo

    async def propose_matches(self, *, use_ai: bool = True) -> dict:
        """For every kit: which existing role should it use? Loose name match first, the AI for the rest. Roles the
        bot created never count as "existing". Nothing is changed – the owner applies it (apply_matches)."""
        guild = self._guild()
        if guild is None:
            raise ValueError("The bot isn't on a Discord server.")
        created = await self.created_roles(guild)
        candidates = [(r.id, r.name) for r in self._assignable(guild) if r.id not in created]
        links = self._kit_links()
        kits_cog = self.bot.get_cog("Kits")
        live = await kits_cog.kit_names.get(max_wait=10) if kits_cog and self.bot.rcon.connected else []
        known = {(k, n.lower()) for k, n, _ in links}
        links += [("ingame", n, []) for n in live if ("ingame", n.lower()) not in known]
        proposals, ask = [], []
        for kind, kit, role_ids in links:
            existing = [rid for rid in role_ids if guild.get_role(rid) and rid not in created]
            match = existing[0] if existing else name_match(kit, candidates)
            source = "linked" if existing else ("name" if match else None)
            proposals.append({"kind": kind, "kit": kit, "role_id": match, "source": source,
                              "current": [{"id": str(r), "name": guild.get_role(r).name, "created": r in created}
                                          for r in role_ids if guild.get_role(r)]})
            if match is None:
                ask.append(kit)
        ai = getattr(self.bot.get_cog("Tickets"), "ai", None)
        ai_used = False
        if use_ai and ask and ai is not None and getattr(ai, "enabled", False):
            try:
                answers = await ai_match(ai, sorted(set(ask)), candidates)
                ai_used = True
            except Exception as exc:                      # the AI is a helper – never block the cleanup
                log.warning("Kit role AI match: %s", exc)
                answers = {}
            for p in proposals:
                if p["role_id"] is None and answers.get(p["kit"]):
                    p["role_id"], p["source"] = answers[p["kit"]], "ai"
        for p in proposals:
            role = guild.get_role(p["role_id"]) if p["role_id"] else None
            p["role_id"] = str(role.id) if role else None
            p["role_name"] = role.name if role else None
        return {"proposals": proposals, "ai": ai_used,
                "roles": [{"id": str(rid), "name": name} for rid, name in candidates],
                "created": [{"id": str(r), "name": guild.get_role(r).name,
                             "members": len(getattr(guild.get_role(r), "members", []) or [])} for r in sorted(created)]}

    async def apply_matches(self, choices: list[dict]) -> dict:
        """Connects kits to the chosen existing roles; members of the bot's duplicate role get the real role
        instead; bot-made roles no kit uses any more are deleted. choices: [{"kind", "kit", "role_id" or None}] –
        None = leave that kit as it is."""
        guild = self._guild()
        if guild is None:
            raise ValueError("The bot isn't on a Discord server.")
        db = self.bot.db
        created = await self.created_roles(guild)
        allowed = {r.id: r for r in self._assignable(guild) if r.id not in created}
        out = {"linked": 0, "moved": 0, "deleted": []}
        for c in choices:
            kind, kit = c.get("kind"), str(c.get("kit") or "")
            rid = int(c["role_id"]) if str(c.get("role_id") or "").isdigit() else None
            role = allowed.get(rid) if rid else None
            if rid and role is None:
                raise ValueError(f"The role for {kit} can't be used (gone, made by the bot, or above the bot's role).")
            if role is None:
                continue                                  # no existing role picked: the kit stays as it is
            if kind == "custom":
                row = self._resolve(kit)
                if row is None:
                    continue
                old = db.claim_roles(row)
                keep = [r for r in old if r not in created]
                new = keep if role.id in keep else [role.id, *keep]
                if new != old:
                    db.set_custom_kit_roles(row["name"], new)
                    out["linked"] += 1
            elif kind == "ingame":
                row = db.ingame_kit_role(kit)
                old = [row["role_id"]] if row is not None else []
                if old != [role.id]:
                    db.set_ingame_kit_role(kit, role.id)
                    out["linked"] += 1
            else:
                continue
            for dup in (r for r in old if r in created):  # members of the bot's role get the real one
                dup_role = guild.get_role(dup)
                for member in list(getattr(dup_role, "members", []) or []):
                    try:
                        if role not in member.roles:
                            await member.add_roles(role, reason=f"Kit role cleanup: {kit}")
                        out["moved"] += 1
                    except discord.HTTPException as exc:
                        log.warning("Kit role cleanup %s: %s", member, exc)
        out["deleted"] = await self._delete_unused_created(guild, created)
        self._log_cleanup(f"🎭 Kit roles cleaned up: {out['linked']} kit(s) connected to existing roles, "
                          f"{out['moved']} member(s) moved, {len(out['deleted'])} duplicate role(s) deleted")
        return out

    async def undo_created(self) -> dict:
        """Deletes every role the bot created for kits and disconnects them from their kits."""
        guild = self._guild()
        if guild is None:
            raise ValueError("The bot isn't on a Discord server.")
        db = self.bot.db
        created = await self.created_roles(guild)
        for kind, kit, role_ids in self._kit_links():
            if not any(r in created for r in role_ids):
                continue
            if kind == "custom":
                db.set_custom_kit_roles(kit, [r for r in role_ids if r not in created])
            else:
                db.delete_ingame_kit_role(kit)
        deleted = await self._delete_unused_created(guild, created)
        self._log_cleanup(f"↩️ Kit roles: deleted {len(deleted)} role(s) the bot had created")
        return {"deleted": deleted}

    async def _delete_unused_created(self, guild: discord.Guild, created: set[int]) -> list[str]:
        used = {r for _, _, ids in self._kit_links() for r in ids}
        deleted = []
        for rid in sorted(created - used):
            role = guild.get_role(rid)
            if role is None:
                continue
            try:
                await role.delete(reason="Kit role cleanup: made by the bot, not needed")
            except discord.HTTPException as exc:
                log.warning("Couldn't delete role %s: %s", role.name, exc)
                continue
            self.bot.db.forget_created_role(rid)
            deleted.append(role.name)
        return deleted

    def _log_cleanup(self, text: str) -> None:
        feed = self.bot.feed(self.bot.config.admin_log_channel_id)
        if feed:
            feed.add_line(text)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.kit_role_loop.is_running():          # started once the bot is logged in to Discord
            self.kit_role_loop.start()
        if not self.auto_give_loop.is_running():
            self.auto_give_loop.start()

    @tasks.loop(minutes=KIT_ROLE_SYNC_MINUTES)
    async def kit_role_loop(self) -> None:
        try:
            await self.sync_kit_roles()
        except discord.HTTPException as exc:          # e.g. no "Manage Roles" – try again next time
            log.warning("Kit roles: %s", exc)

    # ------------------------------------------------------------ Auto-give + the panel's "Kit roles" table

    def _cooldown_of(self, kind: str, kit: str) -> int | None:
        row = self._resolve(kit) if kind == "custom" else self.bot.db.ingame_kit_role(kit)
        return None if row is None else int(row["cooldown_minutes"])

    def _ready_at(self, kind: str, kit: str, player: str, cooldown: int) -> int | None:
        """Unix time the player may claim again (None = now)."""
        since = (self.bot.db.minutes_since_custom_claim(kit, player) if kind == "custom"
                 else self.bot.db.minutes_since_ingame_claim(kit, player))
        if cooldown and since is not None and since < cooldown:
            return int(time.time() + (cooldown - since) * 60)
        return None

    async def _member(self, guild: discord.Guild, user_id: int):
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException:
                return None
        return member

    async def auto_give(self, *, player: str | None = None, kits: list[tuple[str, str]] | None = None) -> dict:
        """Gives kits to online members who have the kit's role and whose cooldown is over. `kits` = these
        (kind, kit) right now (the panel's "Give now"), else the auto-give kits; `player` = only this player.
        -> {"given": [...], "waiting": n} – waiting = has the role but the cooldown still runs."""
        guild = self._guild()
        out = {"given": [], "waiting": 0}
        wanted = kits if kits is not None else sorted(self.bot.db.auto_give_kits())
        if guild is None or not wanted or not self.bot.rcon.connected:
            return out
        owners = {r["player"].lower(): int(r["user_id"]) for r in self.bot.db.linked_players()}
        online = [n for n in self.bot.online_players if player is None or n.lower() == player.lower()]
        for name in online:
            uid = owners.get(name.lower())
            member = await self._member(guild, uid) if uid else None
            if member is None:
                continue
            for kind, kit in wanted:
                if kind == "custom":
                    row = self._resolve(kit)
                    if row is None or not self.can_claim(member, row):
                        continue
                    cooldown, kit = int(row["cooldown_minutes"]), row["name"]
                else:
                    row = next((r for r in self.ingame_access(member) if r["kit"].lower() == kit.lower()), None)
                    if row is None:
                        continue
                    cooldown, kit = int(row["cooldown_minutes"]), row["kit"]
                if kits is None and not cooldown:      # automatic only with a cooldown – not every few minutes
                    continue
                if self._ready_at(kind, kit, name, cooldown):
                    out["waiting"] += 1
                    continue
                result = await self.claim_for(member, kit, via="auto-give" if kits is None else "control panel")
                if result.ok:
                    out["given"].append({"kit": kit, "player": result.player})
        return out

    @commands.Cog.listener()
    async def on_rce_player_join(self, name: str) -> None:
        if self.bot.db.auto_give_kits():
            await asyncio.sleep(AUTO_GIVE_JOIN_DELAY)
            await self.auto_give(player=name)

    @tasks.loop(minutes=AUTO_GIVE_MINUTES)
    async def auto_give_loop(self) -> None:
        try:
            await self.auto_give()
        except (discord.HTTPException, RconError) as exc:
            log.warning("Auto-give: %s", exc)

    def kit_role_table(self) -> dict:
        """Every kit next to its role(s) and the members who have them – for the control panel."""
        guild = self._guild()
        db = self.bot.db
        owners = {int(r["user_id"]): r["player"] for r in db.linked_players()}
        online = {n.lower() for n in self.bot.online_players}
        auto = db.auto_give_kits()
        rows = [("custom", r["name"], db.claim_roles(r), int(r["cooldown_minutes"])) for r in db.custom_kits()]
        rows += [("ingame", r["kit"], [r["role_id"]], int(r["cooldown_minutes"])) for r in db.ingame_kit_roles()]
        kits = []
        for kind, kit, role_ids, cooldown in rows:
            roles = [guild.get_role(r) for r in role_ids] if guild is not None else []
            members = {}
            for role in roles:
                for m in getattr(role, "members", []) or []:
                    members[m.id] = m
            people = []
            for m in sorted(members.values(), key=lambda m: str(getattr(m, "display_name", m.id)).lower())[:300]:
                player = owners.get(m.id)
                ready = self._ready_at(kind, kit, player, cooldown) if player else None
                people.append({"id": str(m.id), "name": str(getattr(m, "display_name", m.id)), "player": player,
                               "online": bool(player) and player.lower() in online,
                               "ready_at": ready})
            kits.append({"kind": kind, "kit": kit, "cooldown_minutes": cooldown,
                         "auto_give": (kind, kit.lower()) in auto,
                         "roles": [{"id": str(rid), "name": r.name if r else None}
                                   for rid, r in zip(role_ids, roles or [None] * len(role_ids))],
                         "members": people, "member_count": len(members)})
        return {"enabled": self.bot.config.kit_roles, "members_intent": bool(self.bot.intents.members),
                "kits": kits}

    def ingame_access(self, member: discord.abc.User) -> list:
        """In-game kits this member may claim (has the kit's role)."""
        mine = {r.id for r in getattr(member, "roles", [])}
        return [r for r in self.bot.db.ingame_kit_roles() if r["role_id"] in mine] if self.bot.config.kit_roles else []

    def kit_role(self, guild: discord.Guild | None, kit: str) -> discord.Role | None:
        """The Discord role of a kit (custom kit claim role or in-game kit role)."""
        if guild is None:
            return None
        row = self._resolve(kit)
        ids = self.bot.db.claim_roles(row) if row is not None else []
        ingame = self.bot.db.ingame_kit_role(kit)
        ids += [ingame["role_id"]] if ingame is not None else []
        return next((guild.get_role(i) for i in ids if guild.get_role(i)), None)

    # ------------------------------------------------------------ Delivery (also used by autokits)

    async def deliver(self, kit: str, player: str) -> tuple[int, int]:
        """Gives all items of a custom kit to a player. Returns: (sent, total).

        Raises RconNotConnected if nothing at all could be sent.
        """
        items = self.bot.db.custom_kit_items(kit)
        if not items:
            return 0, 0
        template = self.bot.config.item_give_template
        # Send all commands at once: the server processes them in order, but the bot
        # doesn't have to wait for a (possibly missing) response for each item.
        results = await asyncio.gather(
            *(self.bot.rcon.command(template.format(name=player, item=i["shortname"], amount=i["amount"]),
                                    expect_response=False) for i in items),
            return_exceptions=True,
        )
        sent = sum(1 for r in results if not isinstance(r, BaseException))
        if sent == 0:
            first = next((r for r in results if isinstance(r, RconError)), None)
            raise first or RconNotConnected("No items sent.")
        return sent, len(items)

    # ------------------------------------------------------------ Helpers

    def _audit(self, interaction: discord.Interaction, text: str) -> None:
        feed = self.bot.feed(self.bot.config.admin_log_channel_id)
        if feed:
            feed.add_line(f"🔒 {interaction.user.mention} ({safe_md(str(interaction.user))}): {text}")

    def _resolve(self, kit: str):
        return self.bot.db.custom_kit(kitparse.clean_arg(kit))

    async def _missing(self, interaction: discord.Interaction, kit: str) -> None:
        await interaction.response.send_message(
            f"Custom kit **{safe_md(kit)}** does not exist. Overview: `/customkit list`", ephemeral=True)

    def other_servers_only(self, kit: str) -> list[str] | None:
        """Several servers: a kit sold in the web store for other servers only (not this one) – their names."""
        import json

        import servers
        try:
            only = json.loads(self.bot.db.get_value("kit_only_on") or "{}")   # built in another server's shop
        except ValueError:
            only = {}
        if only.get(kit.lower()) and only[kit.lower()] != servers.server_id():
            return [servers.server_name(only[kit.lower()])]
        for r in self.bot.db.store_kits():
            if r["source"] == "custom" and r["kit"].lower() == kit.lower() and (r["servers"] or "").strip():
                ids = [s for s in r["servers"].split(",") if s]
                if servers.server_id() not in ids:
                    return [servers.server_name(s) for s in ids]
        return None

    @staticmethod
    def is_disabled(row) -> bool:
        """Switched off in the control panel: the kit is kept but can't be claimed."""
        return bool(row["disabled"]) if "disabled" in row.keys() else False

    def has_claim_role(self, member: discord.abc.User, row) -> bool:
        """Has one of the kit's claim roles (whether or not the kit is switched on)."""
        allowed = set(self.bot.db.claim_roles(row))
        return bool(allowed) and any(r.id in allowed for r in getattr(member, "roles", []))

    def can_claim(self, member: discord.abc.User, row) -> bool:
        """May this member claim the kit themselves? (has one of the kit's claim roles, and the kit is on)"""
        return not self.is_disabled(row) and self.has_claim_role(member, row)

    def _access_text(self, guild: discord.Guild | None, row) -> str:
        roles = self.bot.db.claim_roles(row)
        if not roles:
            return "admins only"
        role_obj = guild.get_role if guild else (lambda _id: None)
        return ", ".join(role_obj(r).mention if role_obj(r) else f"<@&{r}>" for r in roles)

    @staticmethod
    def _delivery_text(sent: int, total: int) -> str:
        if sent == total:
            return f"{total} items sent"
        return f"⚠️ only {sent} of {total} items sent"

    # ------------------------------------------------------------ Autocomplete

    async def _kit_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        names = [r["name"] for r in self.bot.db.custom_kits()]
        return [app_commands.Choice(name=n[:100], value=n[:100])
                for n in names if current.lower() in n.lower()][:25]

    async def _claimable_ac(self, interaction: discord.Interaction,
                            current: str) -> list[app_commands.Choice[str]]:
        names = [r["name"] for r in self.bot.db.custom_kits() if self.can_claim(interaction.user, r)]
        names += [r["kit"] for r in self.ingame_access(interaction.user) if r["kit"] not in names]
        return [app_commands.Choice(name=n[:100], value=n[:100])
                for n in names if current.lower() in n.lower()][:25]

    async def _any_kit_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        names = [r["name"] for r in self.bot.db.custom_kits()]
        names += [r["kit"] for r in self.bot.db.ingame_kit_roles() if r["kit"] not in names]
        return [app_commands.Choice(name=n[:100], value=n[:100])
                for n in names if current.lower() in n.lower()][:25]

    async def _item_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=f"{label} ({short})"[:100], value=short)
                for short, label in itemlist.suggestions(current)]

    async def _kit_item_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
        kit = getattr(interaction.namespace, "kit", None)
        if not kit:
            return []
        choices = []
        for row in self.bot.db.custom_kit_items(kitparse.clean_arg(kit)):
            label = f"#{row['id']} {row['shortname']} × {row['amount']}"
            if current.lower() in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=int(row["id"])))
        return choices[:25]

    async def _player_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return player_choices(self.bot, current)

    # ------------------------------------------------------------ Manage

    @customkit.command(name="create", description="Creates a new custom kit.")
    @app_commands.describe(name="Kit name", description="Optional note (only visible in Discord)")
    @admin_only()
    async def create(self, interaction: discord.Interaction, name: str, description: str | None = None) -> None:
        kit = kitparse.clean_arg(name, limit=40)
        if not kit:
            await interaction.response.send_message("Please enter a valid name.", ephemeral=True)
            return
        if not self.bot.db.create_custom_kit(kit, description, str(interaction.user)):
            await interaction.response.send_message(f"Custom kit **{safe_md(kit)}** already exists.", ephemeral=True)
            return
        note = ""
        kits_cog = self.bot.get_cog("Kits")
        if kits_cog and kit.lower() in (k.lower() for k in kits_cog.kit_names.items):
            note = "\nℹ️ An in-game kit has the same name – the two stay separate."
        self._audit(interaction, f"Custom kit **{safe_md(kit)}** created")
        await interaction.response.send_message(
            f"✅ Custom kit **{safe_md(kit)}** created. Add items with `/customkit add-item`.{note}",
            ephemeral=True)

    @customkit.command(name="add-item", description="Adds an item to a custom kit.")
    @app_commands.describe(kit="Custom kit", item="Item shortname, e.g. rifle.ak", amount="Amount")
    @app_commands.autocomplete(kit=_kit_ac, item=_item_ac)
    @admin_only()
    async def add_item(self, interaction: discord.Interaction, kit: str, item: str,
                       amount: app_commands.Range[int, 1, 100000] = 1) -> None:
        row = self._resolve(kit)
        if row is None:
            await self._missing(interaction, kit)
            return
        short = itemlist.normalize_shortname(kitparse.clean_arg(item))
        if not short:
            await interaction.response.send_message("Please enter an item shortname.", ephemeral=True)
            return
        if len(self.bot.db.custom_kit_items(row["name"])) >= MAX_ITEMS_PER_KIT:
            await interaction.response.send_message(
                f"A custom kit can hold at most {MAX_ITEMS_PER_KIT} items.", ephemeral=True)
            return
        self.bot.db.add_custom_kit_item(row["name"], short, amount)
        hint = "" if short in itemlist.COMMON_ITEMS else \
            "\nℹ️ Unknown shortname – test it once with `/customkit give` on yourself."
        self._audit(interaction, f"Custom kit **{safe_md(row['name'])}** + `{short}` × {amount}")
        await interaction.response.send_message(
            f"➕ Added `{short}` × {amount} to **{safe_md(row['name'])}**.{hint}", ephemeral=True)

    @customkit.command(name="import", description="Paste kit builder commands (kit add ...) to create/fill custom kits.")
    @app_commands.describe(kit="Optional: put everything into this kit instead of the names in the commands",
                           replace="Replace the existing items of the kit (default: yes)")
    @admin_only()
    async def import_cmd(self, interaction: discord.Interaction, kit: str | None = None,
                         replace: bool = True) -> None:
        # Opens a text box – Discord slash options can't hold multi-line text
        await interaction.response.send_modal(ImportModal(self, kit, replace))

    @customkit.command(name="import-file", description="Upload a .txt file with kit builder commands (for big kits).")
    @app_commands.describe(file=".txt file with the kit add commands",
                           kit="Optional: put everything into this kit instead of the names in the commands",
                           replace="Replace the existing items of the kit (default: yes)")
    @admin_only()
    async def import_file(self, interaction: discord.Interaction, file: discord.Attachment,
                          kit: str | None = None, replace: bool = True) -> None:
        if file.size > MAX_IMPORT_BYTES:
            await interaction.response.send_message("The file is too big (max. 200 KB).", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            text = (await file.read()).decode("utf-8-sig")
        except UnicodeDecodeError:
            await interaction.followup.send("Please upload a plain text file (.txt).", ephemeral=True)
            return
        await self.run_import(interaction, text, kit, replace)

    async def run_import(self, interaction: discord.Interaction, text: str, kit: str | None, replace: bool) -> None:
        result = import_kit_commands(self.bot.db, text, kit_name=kit, replace=replace,
                                     created_by=str(interaction.user))
        for k in result["kits"]:
            self._audit(interaction, f"Custom kit **{safe_md(k['name'])}** imported from kit builder "
                                     f"({k['added']} items{', replaced' if k['replaced'] else ''})")
        text = import_summary(result)
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    @customkit.command(name="remove-item", description="Removes an item from a custom kit.")
    @app_commands.describe(kit="Custom kit", item="Item in the kit")
    @app_commands.autocomplete(kit=_kit_ac, item=_kit_item_ac)
    @admin_only()
    async def remove_item(self, interaction: discord.Interaction, kit: str, item: int) -> None:
        row = self._resolve(kit)
        if row is None:
            await self._missing(interaction, kit)
            return
        if not self.bot.db.remove_custom_kit_item(row["name"], item):
            await interaction.response.send_message(f"Item #{item} is not in this kit.", ephemeral=True)
            return
        self._audit(interaction, f"Custom kit **{safe_md(row['name'])}** – removed item #{item}")
        await interaction.response.send_message(f"➖ Removed item #{item}.", ephemeral=True)

    @customkit.command(name="delete", description="Deletes a custom kit along with its autokit rules.")
    @app_commands.describe(kit="Custom kit")
    @app_commands.autocomplete(kit=_kit_ac)
    @admin_only()
    async def delete(self, interaction: discord.Interaction, kit: str) -> None:
        row = self._resolve(kit)
        if row is None:
            await self._missing(interaction, kit)
            return
        view = ConfirmView(interaction.user.id)
        view.confirm.label = "Yes, delete"
        await interaction.response.send_message(
            f"Really delete custom kit **{safe_md(row['name'])}**? Its autokits will be deleted too.",
            view=view, ephemeral=True)
        await view.wait()
        if not view.confirmed:
            if view.confirmed is None:
                await interaction.edit_original_response(content="Timed out – cancelled.", view=None)
            return
        rules = self.bot.db.delete_custom_kit(row["name"])
        self._audit(interaction, f"Custom kit **{safe_md(row['name'])}** deleted ({rules} autokit rules)")
        await interaction.edit_original_response(
            content=f"🗑️ Custom kit **{safe_md(row['name'])}** deleted ({rules} autokit rules removed).")

    # ------------------------------------------------------------ Display

    @customkit.command(name="list", description="Shows all custom kits.")
    @admin_only()
    async def list_kits(self, interaction: discord.Interaction) -> None:
        rows = self.bot.db.custom_kits()
        if not rows:
            await interaction.response.send_message("No custom kits yet. Create one with `/customkit create`.",
                                                    ephemeral=True)
            return
        auto = {r["kit"].lower() for r in self.bot.db.kit_rules(enabled_only=True) if r["kit_type"] == "custom"}
        lines = [f"• **{safe_md(r['name'])}** – {r['item_count']} items"
                 + (" · 🤖 Autokit" if r["name"].lower() in auto else "")
                 + (f" · 🙋 claim: {self._access_text(interaction.guild, r)}, "
                    f"every {format_minutes(r['cooldown_minutes'])}" if self.bot.db.claim_roles(r) else "")
                 + (f"\n  _{safe_md(r['description'])}_" if r["description"] else "")
                 for r in rows]
        embed = discord.Embed(title=f"🔒 Custom kits ({len(rows)})", description="\n".join(lines)[:4000],
                              colour=discord.Colour.dark_purple())
        embed.set_footer(text="Stored only in the bot – invisible in the in-game kit manager")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @customkit.command(name="info", description="Shows the contents of a custom kit.")
    @app_commands.describe(kit="Custom kit")
    @app_commands.autocomplete(kit=_kit_ac)
    @admin_only()
    async def info(self, interaction: discord.Interaction, kit: str) -> None:
        row = self._resolve(kit)
        if row is None:
            await self._missing(interaction, kit)
            return
        items = self.bot.db.custom_kit_items(row["name"])
        lines = [f"`#{i['id']}` `{i['shortname']}` × {i['amount']}"
                 + (f" – {itemlist.COMMON_ITEMS[i['shortname']]}" if i["shortname"] in itemlist.COMMON_ITEMS else "")
                 for i in items]
        embed = discord.Embed(title=f"🔒 Custom kit: {row['name']}",
                              description="\n".join(lines)[:4000] or "_Still empty._",
                              colour=discord.Colour.dark_purple())
        if row["description"]:
            embed.add_field(name="Note", value=row["description"][:1024], inline=False)
        embed.add_field(name="🙋 Who can claim", value=self._access_text(interaction.guild, row)[:1024])
        embed.add_field(name="⏱️ Claim cooldown", value=format_minutes(row["cooldown_minutes"]))
        rules = [r for r in self.bot.db.kit_rules()
                 if r["kit_type"] == "custom" and r["kit"].lower() == row["name"].lower()]
        if rules:
            embed.add_field(name="🤖 Autokit rules", value=", ".join(f"#{r['id']}" for r in rules), inline=False)
        embed.set_footer(text=f"Created by {row['created_by']} · {row['created_at']} UTC")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ------------------------------------------------------------ Give

    @customkit.command(name="give", description="Gives a custom kit to a player.")
    @app_commands.describe(kit="Custom kit", player="In-game name")
    @app_commands.autocomplete(kit=_kit_ac, player=_player_ac)
    @admin_only()
    async def give(self, interaction: discord.Interaction, kit: str, player: str) -> None:
        row = self._resolve(kit)
        if row is None:
            await self._missing(interaction, kit)
            return
        player = sanitize_player_name(player)
        await interaction.response.defer(ephemeral=True)
        sent, total = await self.deliver(row["name"], player)
        if total == 0:
            await interaction.followup.send("The kit is empty.", ephemeral=True)
            return
        self.bot.db.record_kit_claim(None, row["name"], player, f"discord:{interaction.user} (custom)")
        self._audit(interaction, f"Custom kit **{safe_md(row['name'])}** to **{safe_md(player)}** "
                                 f"({self._delivery_text(sent, total)})")
        hint = "" if player in self.bot.online_players else "\n⚠️ Player is not online according to the player list."
        await interaction.followup.send(
            f"🔒 Custom kit **{safe_md(row['name'])}** to **{safe_md(player)}**: "
            f"{self._delivery_text(sent, total)}.{hint}", ephemeral=True)

    @customkit.command(name="all", description="Gives a custom kit to all online players.")
    @app_commands.describe(kit="Custom kit")
    @app_commands.autocomplete(kit=_kit_ac)
    @admin_only()
    async def give_all(self, interaction: discord.Interaction, kit: str) -> None:
        row = self._resolve(kit)
        if row is None:
            await self._missing(interaction, kit)
            return
        players = sorted(self.bot.online_players)
        if not players:
            await interaction.response.send_message("Nobody online.", ephemeral=True)
            return
        view = ConfirmView(interaction.user.id)
        await interaction.response.send_message(
            f"Really give custom kit **{safe_md(row['name'])}** to **{len(players)} online players**?",
            view=view, ephemeral=True)
        await view.wait()
        if not view.confirmed:
            if view.confirmed is None:
                await interaction.edit_original_response(content="Timed out – cancelled.", view=None)
            return
        ok = 0
        for player in players:
            try:
                sent, total = await self.deliver(row["name"], player)
            except RconError:
                continue
            if sent:
                ok += 1
                self.bot.db.record_kit_claim(None, row["name"], player, f"discord:{interaction.user} (custom, all)")
        self._audit(interaction, f"Custom kit **{safe_md(row['name'])}** to everyone ({ok}/{len(players)} players)")
        await interaction.edit_original_response(
            content=f"🔒 Custom kit **{safe_md(row['name'])}** sent to {ok} of {len(players)} players.")

    # ------------------------------------------------------------ Link Discord account <-> player

    def _verification_phrases(self) -> list[str]:
        """Two random quick chat phrases for the ownership check (not used as autokit triggers)."""
        triggers = {r["phrase"] for r in self.bot.db.kit_rules(trigger="quickchat")}
        pool = [raw for raw in quickchat.all_phrases()
                if "_slot_" in raw and raw not in triggers and not any(c in raw for c in VERIFY_SKIP_CATEGORIES)]
        return random.sample(pool, 2)

    @commands.Cog.listener()
    async def on_rce_chat(self, ev) -> None:
        """Ownership check: the player sends the requested quick chats in order in-game."""
        pending = self._pending.get(ev.player.lower())
        if pending is None or ev.channel == "SERVER":
            return
        if time.monotonic() > pending.expires:
            self._pending.pop(ev.player.lower(), None)
            return
        if ev.raw == pending.phrases[pending.step]:
            pending.step += 1
        elif ev.raw == pending.phrases[0]:
            pending.step = 1  # started over
        if pending.step < len(pending.phrases):
            return
        self._pending.pop(ev.player.lower(), None)
        user = pending.interaction.user
        if not self.bot.db.link_player(pending.user_id, ev.player, by="self", via="/link + quick chat check",
                                       user_name=str(user)):
            text = f"⛔ **{safe_md(ev.player)}** was linked to another Discord account in the meantime."
        else:
            text = (f"✅ Verified! Your Discord account is now linked to **{safe_md(ev.player)}**. "
                    "You can claim kits with `/customkit claim`.")
            await self.set_member_nickname(pending.user_id, ev.player, guild=pending.interaction.guild)
            await self.update_linked_role(pending.user_id, pending.interaction.guild)
            feed = self.bot.feed(self.bot.config.admin_log_channel_id)
            if feed:
                feed.add_line(f"🔗 <@{pending.user_id}> linked to in-game player **{safe_md(ev.player)}**")
        try:
            await pending.interaction.edit_original_response(content=text)
        except discord.HTTPException:
            pass

    def _linkable(self, user_id: int) -> list[str]:
        """Online players for the dropdown: not linked to someone else, sorted by name."""
        return sorted((n for n in self.bot.online_players
                       if self.bot.db.player_owner(n) in (None, user_id)), key=str.lower)

    async def link_dropdown(self, interaction: discord.Interaction) -> None:
        current = self.bot.db.linked_player(interaction.user.id)
        if current and not self.bot.config.link_verify_quickchat:
            await interaction.response.send_message(
                f"✅ You are linked to **{safe_md(current)}**. Wrong player? Ask an admin to unlink you "
                "(`/customkit unlink`).", ephemeral=True)
            return
        names = self._linkable(interaction.user.id)
        view = discord.ui.View(timeout=300)
        if names:
            view.add_item(LinkPlayerSelect(self, names[:25]))
        if not self.bot.config.link_verify_quickchat:            # offline linking: type the name
            view.add_item(LinkTypeButton(self))
        elif not names:
            await interaction.response.send_message(
                "🎮 Nobody who can be linked is online right now. Join the game first (linking is checked with "
                "quick chats in-game), then try again.", ephemeral=True)
            return
        if names:
            text = ("🔗 Pick **your** in-game player from the players online"
                    + (" – or press **Type my name** if you're not in the game right now" if
                       not self.bot.config.link_verify_quickchat else "") + ".")
        else:
            text = "🔗 Press **Type my name** and enter your in-game name – you don't have to be online."
        await interaction.response.send_message(
            text + " Choose carefully – changing it later needs an admin.", view=view, ephemeral=True)

    async def start_link(self, interaction: discord.Interaction, player: str, *, edit: bool = False) -> None:
        """Links the member to a player – online or not (a name never seen asks first). With LINK_VERIFY_QUICKCHAT
        the player has to be online: the quick chat check happens in-game."""
        async def reply(text: str) -> None:
            if edit:
                await interaction.response.edit_message(content=text, view=None)
            else:
                await interaction.response.send_message(text, ephemeral=True)

        name = sanitize_player_name(player)
        if not name:
            await reply("Enter your in-game name.")
            return
        verify = self.bot.config.link_verify_quickchat
        online = next((n for n in self.bot.online_players if n.lower() == name.lower()), None)
        if online is None and verify:
            await reply(f"🎮 **{safe_md(name)}** is not online right now. Join the game first, then link – this "
                        "server checks the link with quick chats in-game.")
            return
        if online is None:                                       # offline: the spelling the server knows
            known = next((n for n in self.bot.db.search_names(name, 25) if n.lower() == name.lower()), None)
            online = known or name
            if known is None and self.bot.db.player_owner(online) is None \
                    and not self.bot.db.linked_player(interaction.user.id):
                view = LinkConfirmView(self, interaction.user.id, online)
                text = (f"❓ **{safe_md(online)}** hasn't played on this server yet (or it's spelled differently). "
                        "Check the spelling – it has to match your Gamertag / PSN name exactly. Link it anyway?")
                if edit:
                    await interaction.response.edit_message(content=text, view=view)
                else:
                    await interaction.response.send_message(text, view=view, ephemeral=True)
                return
        owner = self.bot.db.player_owner(online)
        if owner == interaction.user.id:
            await reply(f"✅ You are already linked to **{safe_md(online)}**.")
            return
        if owner is not None:
            await reply(f"⛔ **{safe_md(online)}** is already linked to another Discord account. If that's wrong, "
                        "ask an admin (`/customkit unlink`).")
            return
        if not verify:
            await self.finish_link(interaction, online, edit=edit)
            return
        phrases = self._verification_phrases()
        for key, other in list(self._pending.items()):  # one open verification per Discord account
            if other.user_id == interaction.user.id:
                self._pending.pop(key)
        self._pending[online.lower()] = PendingLink(interaction.user.id, phrases, interaction,
                                                    time.monotonic() + VERIFY_SECONDS)
        steps = "\n".join(f"{i}. **{quickchat.translate(raw)}**  _(quick chat → {_category(raw)})_"
                          for i, raw in enumerate(phrases, 1))
        await reply(f"🔗 To prove that **{safe_md(online)}** is your account, send these **quick chat** messages "
                    f"in-game, in this order, within {VERIFY_SECONDS // 60} minutes:\n{steps}\n"
                    "This message updates as soon as it worked.")

    async def finish_link(self, interaction: discord.Interaction, name: str, *, edit: bool = False) -> None:
        """Links the member to the player now (no in-game check) – online or not."""
        async def reply(text: str) -> None:
            if edit:
                await interaction.response.edit_message(content=text, view=None)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        current = self.bot.db.linked_player(interaction.user.id)
        if current and current.lower() == name.lower():
            await reply(f"✅ You are already linked to **{safe_md(current)}**.")
            return
        if current:                  # no hopping between players (the kit cooldown counts per player)
            await reply(f"⛔ You are already linked to **{safe_md(current)}**. Ask an admin to unlink you first "
                        "(`/customkit unlink`).")
            return
        online = any(n.lower() == name.lower() for n in self.bot.online_players)
        if not self.bot.db.link_player(interaction.user.id, name, by="self",
                                       via="/link" + ("" if online else " (offline)"), user_name=str(interaction.user)):
            await reply(f"⛔ **{safe_md(name)}** is already linked to another Discord account. If that's wrong, "
                        "ask an admin (`/customkit unlink`).")
            return
        await self.set_member_nickname(interaction.user.id, name, guild=interaction.guild)
        await self.update_linked_role(interaction.user.id, interaction.guild)
        feed = self.bot.feed(self.bot.config.admin_log_channel_id)
        if feed:
            feed.add_line(f"🔗 <@{interaction.user.id}> linked to in-game player **{safe_md(name)}**"
                          + ("" if online else " (while offline)"))
        await reply(f"✅ Your Discord account is now linked to **{safe_md(name)}**. "
                    "You can claim kits with `/customkit claim`"
                    + ("." if online else " – be in the game when you claim, the items are given to you there."))

    @app_commands.command(name="link",
                          description="Link your Discord account to your in-game player (kits, store, points …).")
    @app_commands.guild_only()
    @app_commands.describe(player="Your in-game name (you don't have to be online) – empty = pick from the players online")
    @app_commands.autocomplete(player=_player_ac)
    async def link(self, interaction: discord.Interaction, player: str | None = None) -> None:
        if player:
            await self.start_link(interaction, player)
        else:
            await self.link_dropdown(interaction)

    @customkit.command(name="link-panel", description="Posts a 'Link my in-game player' button in this channel.")
    @admin_only()
    async def link_panel(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(title="🔗 Link your in-game player", colour=discord.Colour.blurple(),
                              description="Press the button and pick your in-game name from the players online – "
                                          "or type it if you're not in the game right now. Linked players can claim "
                                          "their kits with `/customkit claim`.")
        try:
            await interaction.channel.send(embed=embed, view=LinkPanelView(self))
        except discord.HTTPException as exc:
            await interaction.response.send_message(f"⚠️ Could not post here: {exc}", ephemeral=True)
            return
        await interaction.response.send_message("✅ Link panel posted.", ephemeral=True)

    def admin_link(self, user_id: int, player: str, *, force: bool = False, by: str = "admin",
                   via: str = "", user_name: str = "") -> tuple[str, int | None]:
        """Admin: links a Discord account to an in-game player – the player doesn't have to be online.
        Returns (exact player name, previous owner moved away or None); raises ValueError with a readable message."""
        name = sanitize_player_name(player)
        if not name:
            raise ValueError("Enter an in-game name.")
        known = next((n for n in self.bot.online_players if n.lower() == name.lower()), None) or \
            next((n for n in self.bot.db.search_names(name, 5) if n.lower() == name.lower()), None)
        name = known or name                      # use the exact spelling the server knows, if seen before
        owner = self.bot.db.player_owner(name)
        if owner == user_id:
            return name, None
        if owner is not None and not force:
            raise ValueError(f"{name} is already linked to another Discord account (<@{owner}>) – tick "
                             "\"move it\" to link it to this member instead.")
        if owner is not None:
            self.bot.db.unlink_player(owner, by=by, via=f"moved to Discord user {user_id}")
        if not self.bot.db.link_player(user_id, name, by=by, via=via, user_name=user_name,
                                       action="moved" if owner is not None else "linked"):
            raise ValueError(f"{name} is linked to another Discord account.")
        return name, owner

    @customkit.command(name="link-player",
                       description="Admin: link a member to an in-game player – also when the player is offline.")
    @app_commands.describe(member="Discord member", player="In-game name (online or not)",
                           move="Also if the player is linked to someone else (moves the link)")
    @app_commands.autocomplete(player=_player_ac)
    @admin_only()
    async def link_player_cmd(self, interaction: discord.Interaction, member: discord.Member, player: str,
                              move: bool = False) -> None:
        try:
            name, previous = self.admin_link(member.id, player, force=move, by=str(interaction.user),
                                             via="/customkit link-player", user_name=str(member))
        except ValueError as exc:
            await interaction.response.send_message(f"⛔ {exc}", ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())
            return
        await self.set_member_nickname(member.id, name, guild=interaction.guild)
        await self.update_linked_role(member.id, interaction.guild)
        if previous:
            await self.update_linked_role(previous, interaction.guild)
        seen = bool(self.bot.db.player(name))
        moved = f" (moved from <@{previous}>)" if previous else ""
        self._audit(interaction, f"linked {member.mention} to **{safe_md(name)}**{moved}")
        await interaction.response.send_message(
            f"🔗 {member.mention} is now linked to **{safe_md(name)}**{moved}."
            + ("" if seen else "\n⚠️ This name hasn't been seen on the server yet – check the spelling."),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="linklog",
                          description="Admins: which Discord account is linked to which in-game player, and the log.")
    @app_commands.describe(member="Show this member's link and its history",
                           player="Show who this in-game player is linked to, and its history")
    @app_commands.autocomplete(player=_player_ac)
    @app_commands.guild_only()
    @admin_only()
    async def linklog(self, interaction: discord.Interaction, member: discord.Member | None = None,
                      player: str | None = None) -> None:
        db = self.bot.db
        icon = {"linked": "🔗", "unlinked": "🔓", "moved": "↪️"}

        def line(e) -> str:
            by = "themselves" if e["by"] == "self" else (safe_md(e["by"]) if e["by"] else "?")
            return (f"<t:{e['at']}:d> {icon.get(e['action'], '•')} <@{e['user_id']}> ↔ **{safe_md(e['player'])}** "
                    f"– {e['action']} by {by}" + (f" ({safe_md(e['via'])})" if e["via"] else ""))
        if member is not None:
            current = db.linked_player(member.id)
            head = (f"{member.mention} is linked to **{safe_md(current)}**." if current else
                    f"{member.mention} isn't linked.")
            events = db.link_log(limit=15, user_id=member.id)
        elif player:
            name = sanitize_player_name(player)
            owner = db.player_owner(name)
            head = (f"**{safe_md(name)}** is linked to <@{owner}> (`{owner}`)." if owner else
                    f"**{safe_md(name)}** isn't linked to anyone.")
            events = db.link_log(limit=15, player=name)
        else:
            head = f"**{len(db.linked_players())}** Discord accounts are linked. Latest changes:"
            events = db.link_log(limit=15)
        text = head + "\n" + ("\n".join(line(e) for e in events) if events else "_Nothing in the log yet._")
        if member is None and not player:
            text += "\nThe full list (searchable): control panel → Kits → 🔗 Linked players."
        await interaction.response.send_message(text[:1990], ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @customkit.command(name="unlink", description="Removes the link between a member and their in-game player.")
    @app_commands.describe(member="Discord member")
    @admin_only()
    async def unlink(self, interaction: discord.Interaction, member: discord.Member) -> None:
        player = self.bot.db.unlink_player(member.id, by=str(interaction.user), via="/customkit unlink",
                                           user_name=str(member))
        if player is None:
            await interaction.response.send_message(f"{member.mention} is not linked.", ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())
            return
        self._audit(interaction, f"unlinked {member.mention} from **{safe_md(player)}**")
        await self.update_linked_role(member.id, interaction.guild)
        await interaction.response.send_message(
            f"🔓 {member.mention} is no longer linked to **{safe_md(player)}**. They can link again with "
            "`/link`.", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------ Self-service claim

    @customkit.command(name="claim", description="Claim a custom kit your role gives you access to.")
    @app_commands.describe(kit="Custom kit")
    @app_commands.autocomplete(kit=_claimable_ac)
    async def claim(self, interaction: discord.Interaction, kit: str) -> None:
        await interaction.response.defer(ephemeral=True)
        outcome = await self.claim_for(interaction.user, kit, via="/customkit claim")
        await interaction.followup.send(outcome.message, ephemeral=True)

    # ------------------------------------------------------------ Shared by /customkit claim and the ticket AI

    def kit_overview(self, member: discord.abc.User) -> dict:
        """What this member may claim, when they last claimed it and when they can claim again."""
        player = self.bot.db.linked_player(member.id)
        online = player is not None and any(n.lower() == player.lower() for n in self.bot.online_players)
        kits = []
        for row in self.bot.db.custom_kits():
            if not self.can_claim(member, row) or self.other_servers_only(row["name"]):
                continue
            cooldown = int(row["cooldown_minutes"])
            since = self.bot.db.minutes_since_custom_claim(row["name"], player) if player else None
            ready_at = int(time.time() + (cooldown - since) * 60) if cooldown and since is not None \
                and since < cooldown else None
            kits.append({
                "kit": row["name"],
                "items": [f"{i['shortname']} x{i['amount']}" for i in self.bot.db.custom_kit_items(row["name"])],
                "cooldown": format_minutes(cooldown),
                "last_claimed": (f"{format_minutes(max(1, int(since)))} ago" if since is not None else "never"),
                "can_claim_now": ready_at is None,
                "can_claim_again_discord": f"<t:{ready_at}:R>" if ready_at else None,
                "ready_at": ready_at,
            })
        for row in self.ingame_access(member):
            if any(k["kit"].lower() == row["kit"].lower() for k in kits):
                continue
            cooldown = int(row["cooldown_minutes"])
            since = self.bot.db.minutes_since_ingame_claim(row["kit"], player) if player else None
            ready_at = int(time.time() + (cooldown - since) * 60) if cooldown and since is not None \
                and since < cooldown else None
            kits.append({"kit": row["kit"], "type": "the server's in-game kit (role gives access)",
                         "cooldown": format_minutes(cooldown),
                         "last_claimed": (f"{format_minutes(max(1, int(since)))} ago" if since is not None else "never"),
                         "can_claim_now": ready_at is None,
                         "can_claim_again_discord": f"<t:{ready_at}:R>" if ready_at else None,
                         "ready_at": ready_at})
        return {"linked_player": player, "player_online": online, "claimable_kits": kits}

    async def claim_for(self, member: discord.abc.User, kit: str, *, via: str) -> ClaimOutcome:
        """Claims a custom kit for this member – same rules for everyone (role, linked player, online, cooldown).
        The kit only ever goes to the player linked to this Discord account."""
        row = self._resolve(kit)
        if row is not None and self.is_disabled(row) and self.has_claim_role(member, row):
            return ClaimOutcome(False, "disabled", f"⏸️ **{safe_md(row['name'])}** is switched off right now – it "
                                                   "can't be claimed until an admin turns it back on.", row["name"])
        if row is None or not self.can_claim(member, row):
            ingame = next((r for r in self.ingame_access(member)
                           if r["kit"].lower() == kitparse.clean_arg(kit).lower()), None)
            if ingame is not None:
                return await self._claim_ingame(member, ingame, via=via)
            claimable = [r["name"] for r in self.bot.db.custom_kits() if self.can_claim(member, r)]
            claimable += [r["kit"] for r in self.ingame_access(member) if r["kit"] not in claimable]
            hint = (f"Kits you can claim: {', '.join(f'**{safe_md(n)}**' for n in claimable)}" if claimable
                    else "Your roles don't give you access to any custom kit.")
            return ClaimOutcome(False, "no_access", f"⛔ You can't claim **{safe_md(kit)}**.\n{hint}")
        elsewhere = self.other_servers_only(row["name"])
        if elsewhere:
            return ClaimOutcome(False, "other_server", f"🖥️ **{safe_md(row['name'])}** is for "
                                                       f"{', '.join(f'**{safe_md(n)}**' for n in elsewhere)} – claim "
                                                       "it there (pick that server in the command).", row["name"])
        player = self.bot.db.linked_player(member.id)
        if player is None:
            return ClaimOutcome(False, "not_linked", "🔗 First link your in-game player with `/link` – "
                                                     "the kit can only be sent to your own account.", row["name"])

        async with self._claim_locks[player.lower()]:  # no double claims by clicking twice
            cooldown = int(row["cooldown_minutes"])
            since = self.bot.db.minutes_since_custom_claim(row["name"], player)
            if cooldown and since is not None and since < cooldown:
                ready_at = int(time.time() + (cooldown - since) * 60)
                return ClaimOutcome(
                    False, "cooldown",
                    f"⏱️ **{safe_md(player)}** already claimed **{safe_md(row['name'])}**. You can claim it again "
                    f"<t:{ready_at}:R> (cooldown: {format_minutes(cooldown)}).", row["name"], player, ready_at)
            # Must be online: items given to an offline player are lost
            online = next((n for n in self.bot.online_players if n.lower() == player.lower()), None)
            if online is None:
                return ClaimOutcome(
                    False, "offline", f"🎮 **{safe_md(player)}** is not online on the server right now. Join the "
                    "game first, then claim the kit (the player list updates every minute).", row["name"], player)
            if not self.bot.db.custom_kit_items(row["name"]):
                return ClaimOutcome(False, "empty", "This kit is empty – please tell an admin.", row["name"], player)
            sent, total = await self.deliver(row["name"], online)
            self.bot.db.record_custom_claim(row["name"], player, member.id, str(member))

        feed = self.bot.feed(self.bot.config.admin_log_channel_id)
        if feed:
            feed.add_line(f"🔒 {member.mention} ({safe_md(str(member))}) claimed custom kit **{safe_md(row['name'])}** "
                          f"as **{safe_md(online)}** via {via} ({self._delivery_text(sent, total)})")
        next_claim = f" Next claim in {format_minutes(cooldown)}." if cooldown else ""
        return ClaimOutcome(True, "claimed", f"🎁 **{safe_md(row['name'])}** sent to **{safe_md(online)}** in-game "
                                             f"({self._delivery_text(sent, total)}).{next_claim}", row["name"], online)

    async def _claim_ingame(self, member: discord.abc.User, row, *, via: str) -> ClaimOutcome:
        """One of the server's in-game kits, claimed with its Discord role: given in-game (KIT_GIVE_TEMPLATE)."""
        kit = row["kit"]
        player = self.bot.db.linked_player(member.id)
        if player is None:
            return ClaimOutcome(False, "not_linked", "🔗 First link your in-game player with `/link` – "
                                                     "the kit can only be sent to your own account.", kit)
        async with self._claim_locks[player.lower()]:
            cooldown = int(row["cooldown_minutes"])
            since = self.bot.db.minutes_since_ingame_claim(kit, player)
            if cooldown and since is not None and since < cooldown:
                ready_at = int(time.time() + (cooldown - since) * 60)
                return ClaimOutcome(False, "cooldown",
                                    f"⏱️ **{safe_md(player)}** already claimed **{safe_md(kit)}**. You can claim it "
                                    f"again <t:{ready_at}:R> (cooldown: {format_minutes(cooldown)}).", kit, player,
                                    ready_at)
            online = next((n for n in self.bot.online_players if n.lower() == player.lower()), None)
            if online is None:
                return ClaimOutcome(False, "offline", f"🎮 **{safe_md(player)}** is not online on the server right "
                                                      "now. Join the game first, then claim the kit.", kit, player)
            await self.bot.rcon.command(self.bot.config.kit_give_template.format(
                kit=kitparse.clean_arg(kit), name=sanitize_player_name(online)), expect_response=False)
            self.bot.db.record_ingame_claim(kit, player, member.id, str(member))
        feed = self.bot.feed(self.bot.config.admin_log_channel_id)
        if feed:
            feed.add_line(f"🔒 {member.mention} ({safe_md(str(member))}) claimed in-game kit **{safe_md(kit)}** as "
                          f"**{safe_md(online)}** via {via}")
        next_claim = f" Next claim in {format_minutes(cooldown)}." if cooldown else ""
        return ClaimOutcome(True, "claimed", f"🎁 **{safe_md(kit)}** sent to **{safe_md(online)}** in-game."
                                             f"{next_claim}", kit, online)

    @customkit.command(name="access", description="Allows or removes a role that may claim a custom kit.")
    @app_commands.describe(kit="Custom kit", role="Role whose members may claim the kit",
                           allow="True = role may claim, False = remove the role")
    @app_commands.autocomplete(kit=_kit_ac)
    @admin_only()
    async def access(self, interaction: discord.Interaction, kit: str, role: discord.Role, allow: bool = True) -> None:
        row = self._resolve(kit)
        if row is None:
            await self._missing(interaction, kit)
            return
        roles = self.bot.db.claim_roles(row)
        roles = roles + [role.id] if allow else [r for r in roles if r != role.id]
        self.bot.db.set_custom_kit_roles(row["name"], roles)
        row = self._resolve(row["name"])
        self._audit(interaction, f"Custom kit **{safe_md(row['name'])}** – {role.mention} "
                                 f"{'may claim' if allow else 'removed'}")
        await interaction.response.send_message(
            f"✅ **{safe_md(row['name'])}** can be claimed by: {self._access_text(interaction.guild, row)} "
            f"(cooldown {format_minutes(row['cooldown_minutes'])}).", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())

    @customkit.command(name="cooldown", description="Sets how often a kit can be claimed (custom or in-game kit).")
    @app_commands.describe(kit="Kit", duration="e.g. 30m, 12h, 1d, 1d 12h – or 0 for no cooldown")
    @app_commands.autocomplete(kit=_any_kit_ac)
    @admin_only()
    async def cooldown(self, interaction: discord.Interaction, kit: str, duration: str) -> None:
        row = self._resolve(kit)
        ingame = self.bot.db.ingame_kit_role(kitparse.clean_arg(kit)) if row is None else None
        if row is None and ingame is None:
            await self._missing(interaction, kit)
            return
        minutes = parse_duration(duration)
        if minutes is None or minutes > MAX_COOLDOWN_MINUTES:
            await interaction.response.send_message(
                "Invalid duration. Examples: `30m`, `12h`, `1d`, `1d 12h`, `0` (no cooldown). Max. 365 days.",
                ephemeral=True)
            return
        if row is None:
            self.bot.db.set_ingame_kit_cooldown(ingame["kit"], minutes)
            row = {"name": ingame["kit"]}
        else:
            self.bot.db.set_custom_kit_cooldown(row["name"], minutes)
        self._audit(interaction, f"Kit **{safe_md(row['name'])}** – cooldown {format_minutes(minutes)}")
        await interaction.response.send_message(
            f"⏱️ Cooldown for **{safe_md(row['name'])}**: {format_minutes(minutes)}. "
            "Applies immediately, also to earlier claims.", ephemeral=True)

    @customkit.command(name="reset-cooldown", description="Lets players claim a custom kit again right away.")
    @app_commands.describe(kit="Custom kit", player="Only this in-game player (empty = everyone)")
    @app_commands.autocomplete(kit=_any_kit_ac, player=_player_ac)
    @admin_only()
    async def reset_cooldown(self, interaction: discord.Interaction, kit: str, player: str | None = None) -> None:
        row = self._resolve(kit)
        ingame = self.bot.db.ingame_kit_role(kitparse.clean_arg(kit)) if row is None else None
        if row is None and ingame is None:
            await self._missing(interaction, kit)
            return
        player = sanitize_player_name(player) if player else None
        if row is None:
            row = {"name": ingame["kit"]}
            count = self.bot.db.reset_ingame_claims(row["name"], player)
        else:
            count = self.bot.db.reset_custom_claims(row["name"], player)
        who = f"**{safe_md(player)}**" if player else "everyone"
        self._audit(interaction, f"Custom kit **{safe_md(row['name'])}** – cooldown reset for {who}")
        await interaction.response.send_message(
            f"🔄 Cooldown of **{safe_md(row['name'])}** reset for {who} ({count} claims).", ephemeral=True)

async def setup(bot: "RceBot") -> None:
    await bot.add_cog(CustomKits(bot))
