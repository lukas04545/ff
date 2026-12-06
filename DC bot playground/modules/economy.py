"""Economy: coins for chatting, /daily, /work, /pay, a role shop, coin drops in chat and a leaderboard."""
from __future__ import annotations

import random
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS, fmt_duration


class Wallets:
    """Balances per guild and user, stored in the module's namespace."""

    def __init__(self, ns):
        self.ns = ns

    def get(self, guild_id: int, user_id: int) -> int:
        return int(self.ns.get(f"bal:{guild_id}:{user_id}", 0))

    def add(self, guild_id: int, user_id: int, amount: int) -> int:
        return self.ns.update(f"bal:{guild_id}:{user_id}", lambda v: max(0, int(v or 0) + int(amount)), 0)

    def take(self, guild_id: int, user_id: int, amount: int) -> bool:
        if amount <= 0 or self.get(guild_id, user_id) < amount:
            return False
        self.add(guild_id, user_id, -amount)
        return True

    def transfer(self, guild_id: int, sender: int, receiver: int, amount: int) -> bool:
        if sender == receiver or not self.take(guild_id, sender, amount):
            return False
        self.add(guild_id, receiver, amount)
        return True

    def top(self, guild_id: int, limit: int = 10) -> list[tuple[int, int]]:
        prefix = f"bal:{guild_id}:"
        rows = [(int(k[len(prefix):]), int(v)) for k, v in self.ns.items().items() if k.startswith(prefix) and v]
        return sorted(rows, key=lambda r: -r[1])[:limit]


class ClaimDrop(discord.ui.DynamicItem[discord.ui.Button], template=r"eco:drop:(?P<amount>\d+)"):
    def __init__(self, amount: int):
        super().__init__(discord.ui.Button(label=f"Claim {amount}", emoji="💰", style=discord.ButtonStyle.success,
                                           custom_id=f"eco:drop:{amount}"))
        self.amount = amount

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(int(match["amount"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("Economy")
        if cog is None or interaction.message is None:
            return await interaction.response.send_message("Economy is off.", ephemeral=True)
        if not cog.data.get(f"drop:{interaction.message.id}"):
            return await interaction.response.send_message("Too late – already claimed.", ephemeral=True)
        cog.data.delete(f"drop:{interaction.message.id}")
        cog.wallets.add(interaction.guild_id, interaction.user.id, self.amount)
        await interaction.response.edit_message(
            content=f"💰 {interaction.user.mention} grabbed **{self.amount} {cog.get('currency')}**!", view=None,
            allowed_mentions=NO_MENTIONS)


class Economy(Module):
    NAME = "economy"
    DESCRIPTION = "Coins, /daily, /work, /pay, role shop and coin drops."
    DEFAULTS = {
        "currency": "coins",
        "message_reward": [1, 3],       # coins per message (min, max), with a cooldown
        "message_cooldown": 60,
        "daily": 100,
        "work": [20, 80],
        "work_cooldown_minutes": 60,
        "drop_chance": 0.0,             # chance per message for a coin drop (e.g. 0.01 = 1 %), 0 = off
        "drop_amount": [50, 150],
        "drop_channel_ids": [],         # empty = any channel
        "shop": [],                     # [{"name": "VIP", "price": 1000, "role_id": 123, "description": "…"}]
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.wallets = Wallets(self.data)
        self.last_msg: dict[tuple[int, int], float] = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(ClaimDrop)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(ClaimDrop)

    def money(self, amount: int) -> str:
        return f"**{amount:,}** {self.get('currency')}"

    def cooldown_left(self, key: str, seconds: float) -> float:
        last = float(self.data.get(key, 0))
        return max(0.0, last + seconds - time.time())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        key = (message.guild.id, message.author.id)
        lo, hi = (list(self.get("message_reward")) + [0, 0])[:2]
        if hi and time.monotonic() - self.last_msg.get(key, -1e9) >= float(self.get("message_cooldown")):
            self.last_msg[key] = time.monotonic()
            self.wallets.add(*key, random.randint(int(lo), max(int(lo), int(hi))))
        chance = float(self.get("drop_chance") or 0)
        channels = set(map(int, self.get("drop_channel_ids") or []))
        if chance > 0 and (not channels or message.channel.id in channels) and random.random() < chance:
            lo, hi = self.get("drop_amount")
            amount = random.randint(int(lo), max(int(lo), int(hi)))
            view = discord.ui.View(timeout=None)
            view.add_item(ClaimDrop(amount))
            msg = await message.channel.send(f"💰 Some {self.get('currency')} fell on the floor – first to claim gets "
                                             f"them!", view=view)
            self.data.set(f"drop:{msg.id}", amount)

    @app_commands.command(description="Your (or someone's) balance")
    @app_commands.guild_only()
    async def balance(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        await interaction.response.send_message(
            f"{member.display_name} has {self.money(self.wallets.get(interaction.guild.id, member.id))}.")

    @app_commands.command(description="Claim your daily reward")
    @app_commands.guild_only()
    async def daily(self, interaction: discord.Interaction):
        key = f"daily:{interaction.guild.id}:{interaction.user.id}"
        left = self.cooldown_left(key, 86400)
        if left:
            return await interaction.response.send_message(f"Come back in {fmt_duration(left)}.", ephemeral=True)
        self.data.set(key, time.time())
        amount = int(self.get("daily"))
        self.wallets.add(interaction.guild.id, interaction.user.id, amount)
        await interaction.response.send_message(f"📅 You got {self.money(amount)}!")

    @app_commands.command(description="Work for some coins")
    @app_commands.guild_only()
    async def work(self, interaction: discord.Interaction):
        key = f"work:{interaction.guild.id}:{interaction.user.id}"
        left = self.cooldown_left(key, float(self.get("work_cooldown_minutes")) * 60)
        if left:
            return await interaction.response.send_message(f"You are tired – rest {fmt_duration(left)}.",
                                                           ephemeral=True)
        self.data.set(key, time.time())
        lo, hi = self.get("work")
        amount = random.randint(int(lo), max(int(lo), int(hi)))
        self.wallets.add(interaction.guild.id, interaction.user.id, amount)
        job = random.choice(["fixed some bugs", "delivered pizza", "mined some stone", "walked dogs",
                             "streamed for an hour", "helped a neighbour"])
        await interaction.response.send_message(f"💼 You {job} and earned {self.money(amount)}.")

    @app_commands.command(description="Give coins to another member")
    @app_commands.guild_only()
    async def pay(self, interaction: discord.Interaction, member: discord.Member,
                  amount: app_commands.Range[int, 1, 10_000_000]):
        if member.bot or not self.wallets.transfer(interaction.guild.id, interaction.user.id, member.id, amount):
            return await interaction.response.send_message("Not possible (not enough coins?).", ephemeral=True)
        await interaction.response.send_message(f"💸 {interaction.user.mention} gave {member.mention} "
                                                f"{self.money(amount)}.", allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="See what you can buy")
    @app_commands.guild_only()
    async def shop(self, interaction: discord.Interaction):
        items = self.get("shop") or []
        lines = [f"**{it['name']}** – {self.money(int(it['price']))}"
                 + (f" · <@&{it['role_id']}>" if it.get("role_id") else "")
                 + (f"\n{it['description']}" if it.get("description") else "") for it in items]
        await interaction.response.send_message(embed=discord.Embed(
            title="🛒 Shop", description="\n".join(lines) or "The shop is empty.", color=0x2ECC71),
            allowed_mentions=NO_MENTIONS)

    async def _items(self, interaction, current: str):
        return [app_commands.Choice(name=it["name"][:100], value=it["name"][:100])
                for it in self.get("shop") or [] if current.lower() in it["name"].lower()][:25]

    @app_commands.command(description="Buy an item from the shop")
    @app_commands.guild_only()
    @app_commands.autocomplete(item=_items)
    async def buy(self, interaction: discord.Interaction, item: str):
        it = next((i for i in self.get("shop") or [] if i["name"].lower() == item.lower()), None)
        if it is None:
            return await interaction.response.send_message("No such item.", ephemeral=True)
        role = interaction.guild.get_role(int(it["role_id"])) if it.get("role_id") else None
        if role is not None and role in interaction.user.roles:
            return await interaction.response.send_message("You already have that.", ephemeral=True)
        if not self.wallets.take(interaction.guild.id, interaction.user.id, int(it["price"])):
            return await interaction.response.send_message("Not enough coins.", ephemeral=True)
        if role is not None:
            try:
                await interaction.user.add_roles(role, reason="Bought in the shop")
            except discord.HTTPException:
                self.wallets.add(interaction.guild.id, interaction.user.id, int(it["price"]))
                return await interaction.response.send_message("I can't give that role – refunded.", ephemeral=True)
        await interaction.response.send_message(f"🛍️ You bought **{it['name']}** for {self.money(int(it['price']))}.")

    eco = app_commands.Group(name="eco", description="Economy", guild_only=True)

    @eco.command(name="top", description="The richest members")
    async def top(self, interaction: discord.Interaction):
        lines = [f"**{i}.** <@{uid}> – {self.money(bal)}"
                 for i, (uid, bal) in enumerate(self.wallets.top(interaction.guild.id), 1)]
        await interaction.response.send_message(embed=discord.Embed(
            title="💰 Richest members", description="\n".join(lines) or "Nobody has coins yet.", color=0xF1C40F),
            allowed_mentions=NO_MENTIONS)

    @eco.command(name="give", description="Give or take coins (admins; negative = take)")
    @app_commands.default_permissions(manage_guild=True)
    async def give(self, interaction: discord.Interaction, member: discord.Member, amount: int):
        new = self.wallets.add(interaction.guild.id, member.id, amount)
        await interaction.response.send_message(f"{member} now has {self.money(new)}.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Economy(bot))
