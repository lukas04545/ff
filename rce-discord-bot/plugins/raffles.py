"""Raffles & slots: raffle tickets bought with real money, spent on daily/weekly kit raffles and a slot machine.

Tickets: buyers get 1 ticket per TICKET_AMOUNT (default 5) of real money (PayPal) spent in the web store
(cogs/webshop.py – gift card and admin key payments don't count, leftovers carry over). Admins can give/take some.

  /tickets balance [member]   tickets, one-time kit claims, the open raffles
  /tickets spin               the ticket slot machine: three alike wins a one-time kit claim
  /tickets claim <kit>        uses a one-time kit claim – the kit goes to your linked player (must be online)
  /tickets give|take          admins: give or take tickets
  /tickets draw <daily|weekly> admins: draw a raffle now (the next one starts by itself)

Raffles: a daily and a weekly raffle are posted in the raffle channel by themselves. Members press Enter
(1 or 5 entries, each costs the set tickets); at the draw time (server time zone) one entry wins – more entries,
better odds. The winner gets the kit's role for the set time (the kit for 1 day / 1 week, via timed roles); a kit
without a role is given as a one-time claim instead. Only the winner is mentioned.
"""
from __future__ import annotations

import asyncio
import io
import random
from datetime import datetime, time as dtime, timedelta

import discord
from discord import app_commands
from discord.ext import tasks

from plugin_api import Plugin, Setting
from utils import admin_only

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
KINDS = ("daily", "weekly")
LOOK = {"daily": ("🎟️ DAILY RAFFLE", discord.Colour(0x3BA55D)),
        "weekly": ("🎟️ WEEKLY RAFFLE", discord.Colour(0x9B59B6))}
SYMBOLS = ("🍒", "🍋", "🔔", "7️⃣", "💎", "⭐")
RNG = random.SystemRandom()


def duration(minutes: int) -> str:
    if minutes % 10080 == 0:
        weeks = minutes // 10080
        return f"{weeks} week{'s' if weeks != 1 else ''}"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days} day{'s' if days != 1 else ''}"
    hours = max(1, round(minutes / 60))
    return f"{hours} hour{'s' if hours != 1 else ''}"


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else many or word + 's'}".replace(",", " ")


def losing_reels() -> list[str]:
    while True:
        reels = [RNG.choice(SYMBOLS) for _ in range(3)]
        if len(set(reels)) > 1:
            return reels


def _plugin(interaction: discord.Interaction) -> "Raffles | None":
    manager = getattr(interaction.client, "plugins", None)
    return manager.running("raffles") if manager is not None else None


class RaffleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"raffle:(?P<n>\d+):(?P<id>\d+)"):
    """Enter ×1 / ×5 and My tickets (n = 0) under a raffle post – keep working after a restart."""

    def __init__(self, n: int, raffle_id: int) -> None:
        label = "My tickets" if n == 0 else "Enter" if n == 1 else f"Enter ×{n}"
        super().__init__(discord.ui.Button(
            label=label, emoji="👛" if n == 0 else "🎟️", custom_id=f"raffle:{n}:{raffle_id}",
            style=discord.ButtonStyle.secondary if n == 0 else discord.ButtonStyle.success))
        self.n, self.raffle_id = n, raffle_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["n"]), int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        plugin = _plugin(interaction)
        if plugin is None:
            await interaction.response.send_message("Raffles are switched off.", ephemeral=True)
            return
        if self.n == 0:
            await interaction.response.send_message(embed=plugin.balance_embed(interaction.user), ephemeral=True)
            return
        text, changed = plugin.enter(self.raffle_id, interaction.user.id, self.n)
        await interaction.response.send_message(text, ephemeral=True)
        if changed and interaction.message is not None:
            raffle = plugin.bot.db.raffle(self.raffle_id)
            try:
                await interaction.message.edit(embed=plugin.raffle_embed(raffle))
            except discord.HTTPException as exc:
                plugin.log.debug("Raffle post %s: %s", self.raffle_id, exc)


def raffle_view(raffle_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for n in (1, 5, 0):
        view.add_item(RaffleButton(n, raffle_id))
    return view


class Raffles(Plugin):
    NAME = "Raffles & slots"
    ICON = "🎟️"
    DESCRIPTION = ("Raffle tickets for real money spent in the web store (1 per 5): daily and weekly kit raffles and a "
                   "ticket slot machine that wins one-time kit claims.")
    SETTINGS = (
        Setting("channel", "Raffle channel", "channel",
                help="Where the raffles are posted. Empty = the events channel."),
        Setting("draw_hour", "Draw at (hour, server time zone)", "int", 20, min=0, max=23),
        Setting("daily", "Daily raffle", "bool", True),
        Setting("daily_kit", "Daily prize: kit", "text", "",
                help="A custom kit or in-game kit. The winner gets the kit's role for the time below."),
        Setting("daily_hours", "Daily prize: kit for … hours", "int", 24, min=1, max=720),
        Setting("weekly", "Weekly raffle", "bool", True),
        Setting("weekly_kit", "Weekly prize: kit", "text", ""),
        Setting("weekly_days", "Weekly prize: kit for … days", "int", 7, min=1, max=60),
        Setting("weekly_day", "Weekly draw day", "choice", "Sunday", choices=WEEKDAYS),
        Setting("entry_cost", "Tickets per raffle entry", "int", 1, min=1, max=100),
        Setting("max_entries", "Most entries per member and raffle", "int", 0, min=0, max=100_000,
                help="0 = no limit."),
        Setting("slots", "Ticket slot machine (/tickets spin)", "bool", True),
        Setting("slots_cost", "Slot machine: tickets per spin", "int", 1, min=1, max=100),
        Setting("slots_chance", "Slot machine: win chance in %", "int", 10, min=1, max=100),
        Setting("slots_kits", "Slot machine: prize kits", "text", "",
                help="Comma-separated kit names – a win is a one-time claim of one of them (random)."),
    )

    tickets = app_commands.Group(name="tickets", description="Raffle tickets: balance, slot machine, kit claims",
                                 guild_only=True)

    async def on_load(self) -> None:
        self.bot.add_dynamic_items(RaffleButton)

    async def on_unload(self) -> None:
        self.bot.remove_dynamic_items(RaffleButton)

    # ------------------------------------------------------------ Helpers

    def money(self, amount: float) -> str:
        shop = self.bot.get_cog("WebShop")
        if shop is not None:
            try:
                return shop.fmt(amount)
            except Exception:
                pass
        return f"{amount:g} {self.bot.config.store_currency or 'EUR'}"

    def earn_text(self) -> str:
        per = float(getattr(self.bot.config, "ticket_amount", 5.0) or 0)
        return (f"Earn tickets: **1 per {self.money(per)}** spent in the web store (real money)." if per > 0
                else "Tickets are given by the admins.")

    def prize_kits(self) -> list[str]:
        return [k.strip() for k in str(self.setting("slots_kits") or "").split(",") if k.strip()]

    def raffle_channel(self):
        return self.channel(self.setting("channel"), self.bot.config.events_channel_id)

    def kit_of(self, kind: str) -> str:
        return str(self.setting(f"{kind}_kit") or "").strip()

    def minutes_of(self, kind: str) -> int:
        return self.setting("daily_hours") * 60 if kind == "daily" else self.setting("weekly_days") * 1440

    def next_draw(self, kind: str, now: int | None = None) -> int:
        """The next draw time (server time zone, at least a minute away)."""
        tz, now = self.tz, self.now() if now is None else now
        local = datetime.fromtimestamp(now, tz)
        day = local.date()
        hour = dtime(self.setting("draw_hour"))
        if kind == "weekly":
            day += timedelta(days=(WEEKDAYS.index(self.setting("weekly_day")) - day.weekday()) % 7)
        while True:
            at = int(datetime.combine(day, hour, tzinfo=tz).timestamp())
            if at > now + 60:
                return at
            day += timedelta(days=7 if kind == "weekly" else 1)

    def problems(self) -> list[str]:
        out = []
        if self.raffle_channel() is None:
            out.append("Choose the raffle channel (or set the events channel).")
        for kind in KINDS:
            if self.setting(kind) and not self.kit_of(kind):
                out.append(f"Choose the {kind} prize kit.")
        if self.setting("slots") and not self.prize_kits():
            out.append("Choose the slot machine's prize kits.")
        return out

    def status(self) -> dict:
        open_ = [k for k in KINDS if self.bot.db.open_raffle(k)]
        return {"Open raffles": ", ".join(open_) or "none"}

    def profile_fields(self, member) -> list[tuple[str, str]]:
        n = self.bot.db.raffle_wallet(member.id)["tickets"]
        return [("🎟️ Raffle tickets", str(n))] if n else []

    # ------------------------------------------------------------ Raffles

    def raffle_embed(self, raffle) -> discord.Embed:
        title, colour = LOOK.get(raffle["kind"], LOOK["daily"])
        entries = self.bot.db.raffle_entries(raffle["id"])
        total = sum(e["entries"] for e in entries)
        prize = f"**{self.md(raffle['kit'])}** for **{duration(raffle['minutes'])}**"
        if raffle["status"] == "open":
            cost, cap = self.setting("entry_cost"), self.setting("max_entries")
            text = (f"### 🎁 Prize: {prize}\n⏰ Draw <t:{raffle['ends_at']}:R> · <t:{raffle['ends_at']}:f>\n\n"
                    f"🎟️ {plural(cost, 'ticket')} per entry" + (f" · max {cap} per member" if cap else "") +
                    " – more entries, better odds!\n" + self.earn_text())
        else:
            colour = discord.Colour.gold()
            if raffle["winner_id"]:
                mine = next((e["entries"] for e in entries if e["user_id"] == raffle["winner_id"]), 0)
                text = (f"### 🏆 Winner: <@{raffle['winner_id']}>\n🎁 {raffle['result'] or prize}\n"
                        f"Won with {plural(mine, 'entry', 'entries')} of {total}.")
            else:
                text = f"### 🎁 Prize: {prize}\n😶 {raffle['result'] or 'No entries – no winner this time.'}"
            title += " – ENDED"
        embed = discord.Embed(title=title, description=text, colour=colour)
        embed.add_field(name="🎟️ Entries", value=f"**{total}**")
        embed.add_field(name="👥 Players", value=f"**{len(entries)}**")
        embed.set_footer(text=f"Raffle #{raffle['id']}")
        return embed

    def enter(self, raffle_id: int, user_id: int, n: int) -> tuple[str, bool]:
        cost, cap = self.setting("entry_cost"), self.setting("max_entries")
        result = self.bot.db.enter_raffle(raffle_id, user_id, n, cost, cap)
        have = self.bot.db.raffle_wallet(user_id)["tickets"]
        if result == "closed":
            return "⏰ This raffle is over.", False
        if result == "max":
            return f"✋ Most entries per member: **{cap}**.", False
        if result == "tickets":
            return (f"🎟️ You need **{plural(n * cost, 'ticket')}** – you have **{have}**.\n{self.earn_text()}",
                    False)
        return (f"✅ You're in with **{plural(result, 'entry', 'entries')}**! "
                f"Tickets left: **{have}**.", True)

    async def start(self, kind: str):
        channel, kit = self.raffle_channel(), self.kit_of(kind)
        if channel is None or not kit:
            return None
        db = self.bot.db
        raffle_id = db.add_raffle(kind, kit, self.minutes_of(kind), self.next_draw(kind), channel.id)
        try:
            msg = await channel.send(embed=self.raffle_embed(db.raffle(raffle_id)), view=raffle_view(raffle_id),
                                     allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            self.log.warning("Raffle couldn't be posted: %s", exc)
            db.set_raffle(raffle_id, status="drawn", result=f"couldn't be posted: {exc}"[:300])
            return None
        db.set_raffle(raffle_id, message_id=msg.id)
        return db.raffle(raffle_id)

    async def give_prize(self, raffle, user_id: int) -> str:
        """The kit's role for the raffle's time (timed role) – or, without a role, a one-time kit claim."""
        kit, minutes = raffle["kit"], raffle["minutes"]
        guild = self.guild()
        member = guild.get_member(user_id) if guild is not None else None
        if member is None and guild is not None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException:
                member = None
        custom, timed = self.bot.get_cog("CustomKits"), self.bot.get_cog("TimedRoles")
        role = custom.kit_role(guild, kit) if custom is not None and guild is not None else None
        if member is not None and role is not None and timed is not None:
            try:
                until = await timed.grant(member, role, minutes, reason=f"raffle #{raffle['id']}", by="raffle")
                return f"**{self.md(kit)}** for {duration(minutes)} – until <t:{until}:f>"
            except Exception as exc:
                self.log.warning("Raffle #%s prize role: %s", raffle["id"], exc)
        self.bot.db.add_voucher(user_id, kit, f"raffle #{raffle['id']}")
        return f"a one-time claim of **{self.md(kit)}** – use `/tickets claim`"

    async def draw(self, raffle) -> int | None:
        db = self.bot.db
        if db.raffle(raffle["id"])["status"] != "open":
            return None
        db.set_raffle(raffle["id"], status="drawing")
        entries = db.raffle_entries(raffle["id"])
        winner = RNG.choices([e["user_id"] for e in entries], weights=[e["entries"] for e in entries])[0] \
            if entries else None
        result = await self.give_prize(raffle, winner) if winner else "No entries – no winner this time."
        db.set_raffle(raffle["id"], status="drawn", winner_id=winner, result=result[:300])
        raffle = db.raffle(raffle["id"])
        channel = self.bot.get_channel(raffle["channel_id"]) if raffle["channel_id"] else None
        if channel is not None:
            if raffle["message_id"]:
                try:
                    await channel.get_partial_message(raffle["message_id"]).edit(embed=self.raffle_embed(raffle),
                                                                                 view=None)
                except discord.HTTPException as exc:
                    self.log.debug("Raffle post %s: %s", raffle["id"], exc)
            if winner:
                kind = "daily" if raffle["kind"] == "daily" else "weekly"
                try:                             # only the winner is mentioned
                    await channel.send(f"🎉 <@{winner}> won the {kind} raffle: {result}!",
                                       allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                                                users=[discord.Object(winner)]))
                except discord.HTTPException as exc:
                    self.log.warning("Raffle winner post: %s", exc)
        if winner:
            self.audit(f"🎟️ Raffle #{raffle['id']} ({raffle['kind']}): <@{winner}> won {result}")
        return winner

    async def tick(self, now: int | None = None) -> None:
        now = self.now() if now is None else now
        db = self.bot.db
        for kind in KINDS:
            raffle = db.open_raffle(kind)
            if raffle is not None and now >= raffle["ends_at"]:
                await self.draw(raffle)
                raffle = None
            if raffle is None and self.setting(kind) and self.kit_of(kind) \
                    and now >= int(self.data.get(f"retry_{kind}", 0)):
                if await self.start(kind) is None:
                    self.data.set(f"retry_{kind}", now + 600)     # no channel / no permission: try again later

    @tasks.loop(minutes=1)
    async def raffle_loop(self) -> None:
        await self.tick()

    @raffle_loop.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------ Balance, slots, claims

    def balance_embed(self, member) -> discord.Embed:
        db = self.bot.db
        w = db.raffle_wallet(member.id)
        claims = db.vouchers(member.id)
        e = discord.Embed(title="👛 Your raffle tickets", colour=discord.Colour(0xF1C40F),
                          description=f"# 🎟️ {w['tickets']}\n{self.earn_text()}")
        if claims:
            e.add_field(name="🎁 One-time kit claims", inline=False,
                        value="\n".join(f"• **{self.md(c['kit'])}** ({self.md(c['source'])})" for c in claims[:10])
                        + "\nUse them with `/tickets claim`.")
        open_ = [r for r in (db.open_raffle(k) for k in KINDS) if r is not None]
        if open_:
            e.add_field(name="🎉 Open raffles", inline=False, value="\n".join(
                f"• {r['kind'].title()}: **{self.md(r['kit'])}** for {duration(r['minutes'])} – draw "
                f"<t:{r['ends_at']}:R>" for r in open_))
        e.set_footer(text=f"Earned in total: {w['earned_total']}")
        return e

    def spin(self, user_id: int) -> tuple[str, list[str], str | None]:
        """One slot machine spin, settled right away: ("ok"/"off"/"prizes"/"tickets", reels, prize kit or None)."""
        if not self.setting("slots"):
            return "off", [], None
        kits = self.prize_kits()
        if not kits:
            return "prizes", [], None
        if self.bot.db.spend_tickets(user_id, self.setting("slots_cost"), "slot machine") is None:
            return "tickets", [], None
        if RNG.random() * 100 < self.setting("slots_chance"):
            kit = RNG.choice(kits)
            self.bot.db.add_voucher(user_id, kit, "slot machine")
            return "ok", [RNG.choice(SYMBOLS)] * 3, kit
        return "ok", losing_reels(), None

    def slots_embed(self, user, reels: list[str], kit: str | None, *, done: bool) -> discord.Embed:
        e = discord.Embed(title="🎰 TICKET SLOTS", colour=discord.Colour(0xE67E22))
        if not done:
            e.description = f"{user.mention} spins for {plural(self.setting('slots_cost'), 'ticket')} …"
        elif kit:
            e.colour = discord.Colour.gold()
            e.description = (f"# {' '.join(reels)}\n🎉 **JACKPOT!** {user.mention} won a one-time claim of "
                             f"**{self.md(kit)}**!\nUse it with `/tickets claim` when you're online.")
        else:
            e.description = f"# {' '.join(reels)}\nNo luck this time – spin again!"
        if done:
            e.set_footer(text=f"Tickets left: {self.bot.db.raffle_wallet(user.id)['tickets']} · "
                              f"{self.setting('slots_chance')} % win chance")
        return e

    async def claim(self, user_id: int, voucher_id: int) -> str:
        db = self.bot.db
        voucher = next((v for v in db.vouchers(user_id) if v["id"] == voucher_id), None)
        if voucher is None:
            return "❌ You don't have that kit claim (any more) – see `/tickets balance`."
        player = self.linked_player(user_id)
        if not player:
            return "🔗 Link your in-game player first with `/link`."
        online = self.online_name(player)
        if online is None:
            return f"🎮 **{self.md(player)}** is not online – join the server first, the kit is sent in-game."
        if not db.use_voucher(voucher_id, user_id, online):
            return "❌ That claim was just used."
        if not await self.give_kit(online, voucher["kit"]):
            db.unuse_voucher(voucher_id)
            return "⚠️ The kit couldn't be sent – your claim is kept, try again in a moment."
        self.audit(f"🎁 <@{user_id}> used a one-time claim of **{self.md(voucher['kit'])}** ({online})")
        return f"✅ **{self.md(voucher['kit'])}** sent to **{self.md(online)}** in-game!"

    # ------------------------------------------------------------ Commands

    @tickets.command(name="balance", description="Your raffle tickets, kit claims and the open raffles.")
    async def balance_cmd(self, interaction: discord.Interaction, member: discord.Member | None = None) -> None:
        await interaction.response.send_message(embed=self.balance_embed(member or interaction.user), ephemeral=True)

    @tickets.command(name="spin", description="Spin the ticket slot machine – three alike wins a kit claim.")
    async def spin_cmd(self, interaction: discord.Interaction) -> None:
        user = interaction.user
        state, reels, kit = self.spin(user.id)
        if state != "ok":
            cost = self.setting("slots_cost")
            await interaction.response.send_message({
                "off": "The ticket slot machine is switched off.",
                "prizes": "The slot machine has no prizes yet – ask an admin.",
                "tickets": f"🎟️ A spin costs **{plural(cost, 'ticket')}** – you have "
                           f"**{self.bot.db.raffle_wallet(user.id)['tickets']}**.\n{self.earn_text()}"}[state],
                ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            from support import casino_images as pics
            data, seconds = await asyncio.to_thread(pics.slots_gif, reels, kit is not None)
            embed = self.slots_embed(user, reels, kit, done=False)
            embed.set_image(url="attachment://slots.gif")
            msg = await interaction.followup.send(embed=embed, file=discord.File(io.BytesIO(data), "slots.gif"),
                                                  wait=True)
        except Exception as exc:                 # the spin is settled – show the result as text
            self.log.warning("Slots picture: %s", exc)
            await interaction.followup.send(embed=self.slots_embed(user, reels, kit, done=True))
            return
        await asyncio.sleep(min(seconds, 8))
        done = self.slots_embed(user, reels, kit, done=True)
        done.set_image(url="attachment://slots.gif")
        try:
            await msg.edit(embed=done)
        except discord.HTTPException:
            await interaction.followup.send(embed=self.slots_embed(user, reels, kit, done=True))

    async def _claim_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
        return [app_commands.Choice(name=f"{v['kit']} ({v['source']})"[:100], value=v["id"])
                for v in self.bot.db.vouchers(interaction.user.id) if current.lower() in v["kit"].lower()][:25]

    @tickets.command(name="claim", description="Use a one-time kit claim (won on the slot machine or in a raffle).")
    @app_commands.describe(kit="Your kit claim")
    @app_commands.autocomplete(kit=_claim_ac)
    async def claim_cmd(self, interaction: discord.Interaction, kit: int) -> None:
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await self.claim(interaction.user.id, kit), ephemeral=True)

    @tickets.command(name="give", description="Gives a member raffle tickets (admins).")
    @admin_only()
    async def give_cmd(self, interaction: discord.Interaction, member: discord.Member,
                       amount: app_commands.Range[int, 1, 100_000]) -> None:
        balance = self.bot.db.add_tickets(member.id, amount, f"given by {interaction.user}")
        self.audit(f"🎟️ {interaction.user.mention} gave {member.mention} {plural(amount, 'ticket')}")
        await interaction.response.send_message(f"✅ {member.mention} now has **{balance}** tickets.", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @tickets.command(name="take", description="Takes raffle tickets from a member (admins).")
    @admin_only()
    async def take_cmd(self, interaction: discord.Interaction, member: discord.Member,
                       amount: app_commands.Range[int, 1, 100_000]) -> None:
        balance = self.bot.db.add_tickets(member.id, -amount, f"taken by {interaction.user}")
        self.audit(f"🎟️ {interaction.user.mention} took {plural(amount, 'ticket')} from {member.mention}")
        await interaction.response.send_message(f"✅ {member.mention} now has **{balance}** tickets.", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @tickets.command(name="draw", description="Draws a raffle now (admins) – the next one starts by itself.")
    @app_commands.choices(kind=[app_commands.Choice(name="Daily", value="daily"),
                                app_commands.Choice(name="Weekly", value="weekly")])
    @admin_only()
    async def draw_cmd(self, interaction: discord.Interaction, kind: app_commands.Choice[str]) -> None:
        raffle = self.bot.db.open_raffle(kind.value)
        if raffle is None:
            await interaction.response.send_message(f"There is no open {kind.value} raffle.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        winner = await self.draw(raffle)
        await interaction.followup.send(f"✅ Drawn – winner: <@{winner}>." if winner else "✅ Drawn – nobody entered.",
                                        ephemeral=True)
