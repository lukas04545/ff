"""Tip4Serv store: receives custom kit purchases and hands them to the kit requests (auto-approve).

Every minute (when TIP4SERV_KEY is set) the bot asks Tip4Serv for new "rcebot ..." commands – see
support/tip4serv.py for the setup. Each command is stored once (store_payments), reported back to Tip4Serv as
executed, and the open kit purchase requests are checked again.
"""
from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from support.tip4serv import (Tip4ServClient, Tip4ServError, parse_announcement, parse_command, parse_nuke,
                              parse_webhook, strip_private)
from utils import is_admin, safe_md

if TYPE_CHECKING:
    from bot import RceBot

log = logging.getLogger("rce.store")

POLL_SECONDS = 60


class Store(commands.Cog):
    tip4serv = app_commands.Group(name="tip4serv", description="Tip4Serv purchases (staff)", guild_only=True)
    nukes = app_commands.Group(name="nukes", description="Tip4Serv nukes -> store credit (staff)", parent=tip4serv)

    def __init__(self, bot: "RceBot") -> None:
        self.bot = bot
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.received = 0
        self.ignored: str | None = None       # a payment Tip4Serv sent without an "rcebot" command (setup hint)

    async def cog_load(self) -> None:
        self.poll_loop.start()

    async def cog_unload(self) -> None:
        self.poll_loop.cancel()

    def status(self) -> dict:
        """For the web interface."""
        return {"enabled": bool(self.bot.config.tip4serv_key), "channel": self.bot.config.tip4serv_channel_id,
                "last_ok": self.last_ok, "error": self.last_error,
                "received": self.received, "ignored": self.ignored,
                "stored_total": self.bot.db.count_store_payments(),
                "webhook_last": self.bot.db.last_webhook_payment()}

    def problem(self) -> str | None:
        """Why purchases may not arrive – for the request message and the AI (None = looks fine)."""
        st = self.status()
        if st["webhook_last"]:
            return None                       # live payments arrive via the webhook / the announcement channel
        if st["channel"]:
            return None                       # purchases are announced in the channel – waiting for the message
        if not st["enabled"]:
            return ("the Tip4Serv store is not connected – no webhook payment received yet (web → Shop shows the "
                    "webhook URL for Tip4Serv) and no TIP4SERV_KEY")
        if st["error"]:
            return f"the Tip4Serv connection fails: {st['error'][:200]}"
        if not st["last_ok"]:
            return "the bot hasn't reached Tip4Serv yet (checks every minute)"
        if not st["stored_total"]:
            return ("the bot hasn't received any Tip4Serv purchase yet – does the product have the command "
                    "'rcebot {discord_id} {total_paid} {currency} {PlayerName}' on the bot's server?"
                    + (f" (Tip4Serv sent other commands: {st['ignored']})" if st["ignored"] else ""))
        return None

    # ------------------------------------------------------------ Staff commands

    async def on_webhook(self, data) -> dict:
        """A "live payment" from Tip4Serv's webhook (called by the web interface)."""
        parsed = parse_webhook(data)
        if parsed is None:
            log.info("Tip4Serv webhook without payment ID ignored: %s", json.dumps(data)[:300])
            return {"ok": True, "stored": False, "reason": "no payment id"}
        pid = parsed["payment_id"]
        if parsed["kind"] == "refund":
            used = self.bot.db.void_store_payment(pid)
            self.bot.audit(f"💳 Tip4Serv payment {safe_md(pid)} refunded/refused – it can't confirm a kit any more"
                           + ("" if not used else " ⚠️ it already confirmed request "
                              + ", ".join(f"#{r['used_by']}" for r in used) + " – check that kit!"))
            return {"ok": True, "voided": True}
        if parsed["kind"] != "payment":
            return {"ok": True, "stored": False, "reason": "event ignored"}
        if self.bot.db.store_payment_known(pid):          # also came via the server key / sent twice
            return {"ok": True, "stored": False, "reason": "known"}
        if self.bot.db.similar_store_payment(parsed["discord_id"], parsed["amount"], int(time.time())):
            return {"ok": True, "stored": False, "reason": "already received via Discord / server key"}
        self.bot.db.add_store_payment(
            f"{pid}:webhook", pid, amount=parsed["amount"], currency=parsed["currency"],
            discord_id=parsed["discord_id"], player=parsed["player"], username=None, customer=None,
            command="webhook", raw=json.dumps(strip_private(data), ensure_ascii=False)[:4000])
        who = f"<@{parsed['discord_id']}>" if parsed["discord_id"] else safe_md(parsed["player"] or "?")
        amount = f"{parsed['amount']:.2f} {parsed['currency'] or ''}".strip() if parsed["amount"] is not None else "?"
        self.bot.audit(f"💳 Tip4Serv payment {safe_md(pid)} (webhook): {who} paid {amount}")
        self.received += 1
        requests = self.bot.get_cog("KitRequests")
        if requests is not None:
            await requests.on_new_payments()
        return {"ok": True, "stored": True}

    # ------------------------------------------------------------ Tip4Serv bot's purchase messages in Discord

    async def read_announcement(self, message: discord.Message) -> bool:
        """Stores a purchase from a bot message in TIP4SERV_CHANNEL_ID. True if a new payment was stored."""
        if (not message.author.bot or (self.bot.user and message.author.id == self.bot.user.id)
                or message.channel.id != self.bot.config.tip4serv_channel_id):
            return False                      # only other bots (Tip4Serv) – members can't fake purchases
        text = " ".join([message.content or ""] + [f"{e.title or ''} {e.description or ''} " + " ".join(
            f"{f.name} {f.value}" for f in e.fields) for e in message.embeds])
        if message.channel.id == self.bot.config.tip4serv_nuke_channel_id and parse_nuke(text):
            return False                      # a nuke (store credit) – never a kit payment
        parsed = parse_announcement(text)
        if parsed is None:
            return False
        at = int(message.created_at.timestamp())
        pid = parsed["order"] or f"dc-{message.id}"
        if self.bot.db.store_payment_known(pid) or self.bot.db.similar_store_payment(
                parsed["discord_id"], parsed["amount"], at):
            return False                      # already read, or the same purchase came via webhook / server key
        self.bot.db.add_store_payment(
            f"{pid}:discord", pid, amount=parsed["amount"], currency=parsed["currency"],
            discord_id=parsed["discord_id"], player=None, username=None, customer=None, command="discord",
            raw=json.dumps({"message_id": str(message.id), "text": text[:1000]}, ensure_ascii=False))
        self.bot.audit(f"💳 Tip4Serv purchase (Discord message): <@{parsed['discord_id']}> paid "
                       f"{parsed['amount']:.2f} {parsed['currency'] or ''}".rstrip())
        self.received += 1
        return True

    # ------------------------------------------------------------ Tip4Serv nukes -> store credit

    @staticmethod
    def _text(message: discord.Message) -> str:
        return " ".join([message.content or ""] + [f"{e.title or ''} {e.description or ''} " + " ".join(
            f"{f.name} {f.value}" for f in e.fields) for e in message.embeds])

    async def read_nuke(self, message: discord.Message) -> str | None:
        """A nuke purchase Tip4Serv posted in TIP4SERV_NUKE_CHANNEL_ID: saves the transaction (once) and gives the
        buyer store credit. Returns the transaction's status, or None if the message isn't one."""
        cfg = self.bot.config
        if not cfg.tip4serv_nuke_channel_id or message.channel.id != cfg.tip4serv_nuke_channel_id:
            return None
        if not (message.author.bot or message.webhook_id) or (self.bot.user and message.author.id == self.bot.user.id):
            return None                       # only Tip4Serv (a bot / webhook) – members can't fake a purchase
        parsed = parse_nuke(self._text(message))
        if parsed is None:
            return None
        tx = parsed["transaction_id"]
        if self.bot.db.add_tip4serv_nuke(tx, discord_id=parsed["discord_id"], product_id=parsed["product_id"],
                                         total_paid=parsed["amount"], currency=parsed["currency"], status="new",
                                         channel_id=message.channel.id, message_id=message.id):
            self.bot.audit(f"💣 Tip4Serv nuke `{safe_md(tx)}`: <@{parsed['discord_id']}> paid {parsed['amount']:.2f} "
                           f"{parsed['currency']} (product {safe_md(parsed['product_id'])})")
        return await self.credit_nuke(tx, message=message)

    async def credit_nuke(self, transaction_id: str, *, message: discord.Message | None = None) -> str:
        """Gives the store credit for a saved transaction – once. Returns its status."""
        db = self.bot.db
        row = db.tip4serv_nuke(transaction_id)
        if row is None:
            return "missing"
        if row["status"] in ("credited", "crediting"):
            return row["status"]
        amount = self.bot.config.tip4serv_nuke_credits.get(row["product_id"])
        if not amount:
            if row["status"] != "no credit set":
                db.set_tip4serv_nuke(transaction_id, status="no credit set")
                self.bot.audit(f"⚠️ Tip4Serv nuke `{safe_md(transaction_id)}` (<@{row['discord_id']}>): product "
                               f"`{safe_md(row['product_id'])}` has no store credit set (Settings → Store) – then "
                               "use /tip4serv nukes credit")
            return "no credit set"
        shop = self.bot.get_cog("WebShop")
        if shop is None or not db.claim_tip4serv_nuke(transaction_id):
            return "failed" if shop is None else db.tip4serv_nuke(transaction_id)["status"]
        try:
            code = shop.create_gift_cards(amount, 1, f"Tip4Serv nuke {transaction_id}",
                                          note=f"Tip4Serv nuke {transaction_id} (product {row['product_id']})",
                                          owner_id=int(row["discord_id"]))[0]
        except Exception as exc:
            db.set_tip4serv_nuke(transaction_id, status="failed")
            log.warning("Store credit for Tip4Serv nuke %s failed: %s", transaction_id, exc)
            self.bot.audit(f"⚠️ Store credit for Tip4Serv nuke `{safe_md(transaction_id)}` failed: {safe_md(str(exc))}")
            return "failed"
        db.set_tip4serv_nuke(transaction_id, status="credited", credit=amount, code=code, credited_at=int(time.time()))
        self.bot.audit(f"🎁 <@{row['discord_id']}> got {shop.fmt(amount)} store credit for Tip4Serv nuke "
                       f"`{safe_md(transaction_id)}`")
        dm = await self.dm_credit(int(row["discord_id"]), code, shop.fmt(amount), transaction_id)
        channel = message.channel if message is not None else (
            self.bot.get_channel(row["channel_id"]) if row["channel_id"] else None)
        if channel is not None:              # the code itself is never posted – only the buyer sees it
            where = "the code was sent by DM (also in `/storecredit`)" if dm else \
                "DMs are closed – see your code with `/storecredit`"
            try:
                await channel.send(f"✅ <@{row['discord_id']}> got **{shop.fmt(amount)}** store credit for this nuke "
                                   f"(transaction `{safe_md(transaction_id)}`) – {where}.",
                                   allowed_mentions=discord.AllowedMentions.none(),
                                   reference=message.to_reference(fail_if_not_exists=False) if message else None)
            except discord.HTTPException as exc:
                log.debug("Tip4Serv nuke confirmation: %s", exc)
        return "credited"

    async def dm_credit(self, user_id: int, code: str, amount: str, transaction_id: str) -> bool:
        """Sends the buyer their new store credit code by DM (only them). False = DMs closed / user not found."""
        user = self.bot.get_user(user_id)
        try:
            user = user or await self.bot.fetch_user(user_id)
            embed = discord.Embed(title="🎁 Your store credit", colour=discord.Colour(0x2ECC71), description=(
                f"Thanks for your nuke! You got **{amount}** store credit for the website.\n\n"
                f"**Code:** `{code}`\n\nEnter it as the **gift card** at checkout. Keep it private – whoever has "
                f"the code can spend it. All your codes: `/storecredit`."))
            embed.set_footer(text=f"Tip4Serv transaction {transaction_id}")
            await user.send(embed=embed)
        except (discord.HTTPException, AttributeError) as exc:
            log.info("Store credit DM to %s failed: %s", user_id, exc)
            return False
        return True

    def credit_embed(self, user_id: int) -> discord.Embed:
        shop = self.bot.get_cog("WebShop")
        cards = self.bot.db.owned_gift_cards(user_id)
        fmt = (lambda a: shop.fmt(a)) if shop is not None else (lambda a: f"{a:.2f}")      # noqa: E731
        e = discord.Embed(title="🎁 Your store credit", colour=discord.Colour(0x2ECC71))
        if not cards:
            e.description = "You don't have any store credit right now."
            return e
        e.description = (f"# {fmt(sum(c['balance'] for c in cards))}\n" + "\n".join(
            f"`{c['code']}` – **{fmt(c['balance'])}** left" + (f" (of {fmt(c['initial'])})"
                                                              if c["balance"] != c["initial"] else "")
            for c in cards[:15]) + "\n\nEnter a code as the **gift card** at checkout on the website. Keep your codes "
            "private – whoever has a code can spend it.")
        return e

    @app_commands.command(name="storecredit", description="Your store credit for the website (only you see it).")
    @app_commands.guild_only()
    async def storecredit_cmd(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=self.credit_embed(interaction.user.id), ephemeral=True)

    @nukes.command(name="list", description="The latest Tip4Serv nuke transactions and their store credit.")
    @app_commands.describe(member="Only this member's")
    async def nukes_list_cmd(self, interaction: discord.Interaction, member: discord.Member | None = None) -> None:
        if not self._allowed(interaction.user):
            await interaction.response.send_message("⛔ Staff only.", ephemeral=True)
            return
        rows = self.bot.db.tip4serv_nukes(15, discord_id=member.id if member else None)
        icon = {"credited": "✅", "no credit set": "⚠️", "failed": "❌"}
        lines = [f"{icon.get(r['status'], '⏳')} `{safe_md(r['transaction_id'])}` <@{r['discord_id']}> – paid "
                 f"{r['total_paid']:.2f} {r['currency'] or ''} – product `{safe_md(r['product_id'])}` – "
                 + (f"**{r['credit']:.2f}** credit" if r["status"] == "credited" else r["status"])
                 + f" – <t:{r['received_at']}:R>" for r in rows]
        await interaction.response.send_message("\n".join(lines)[:1900] or "No Tip4Serv nukes received yet.",
                                                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @nukes.command(name="credit", description="Gives the store credit for nukes that got none yet (after you set "
                                              "the product's amount).")
    async def nukes_credit_cmd(self, interaction: discord.Interaction) -> None:
        if not is_admin(self.bot, interaction.user):
            await interaction.response.send_message("⛔ Admins only.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        open_ = [r for r in self.bot.db.tip4serv_nukes(500) if r["status"] in ("no credit set", "failed", "new")]
        done = [r for r in open_ if await self.credit_nuke(r["transaction_id"]) == "credited"]
        missing = sorted({r["product_id"] for r in open_ if r not in done
                          and r["product_id"] not in self.bot.config.tip4serv_nuke_credits})
        await interaction.followup.send(
            f"✅ Credited {len(done)} of {len(open_)} nuke(s)."
            + (f" Still no amount set for product(s): {', '.join(f'`{safe_md(p)}`' for p in missing)}." if missing
               else ""), ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if self.bot.config.tip4serv_nuke_channel_id and message.channel.id == self.bot.config.tip4serv_nuke_channel_id:
            await self.read_nuke(message)
        if self.bot.config.tip4serv_channel_id and message.channel.id == self.bot.config.tip4serv_channel_id:
            if await self.read_announcement(message):
                requests = self.bot.get_cog("KitRequests")
                if requests is not None:
                    await requests.on_new_payments()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Catch up on purchases posted while the bot was offline (last 100 messages)."""
        nuke_id = self.bot.config.tip4serv_nuke_channel_id
        nuke_channel = self.bot.get_channel(nuke_id) if nuke_id else None
        if nuke_channel is not None:
            try:
                async for message in nuke_channel.history(limit=100, oldest_first=False):
                    await self.read_nuke(message)
            except discord.HTTPException as exc:
                log.warning("Tip4Serv nuke channel could not be read: %s", exc)
        channel_id = self.bot.config.tip4serv_channel_id
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        new = 0
        try:
            async for message in channel.history(limit=100, oldest_first=False):
                new += await self.read_announcement(message)
        except discord.HTTPException as exc:
            log.warning("Tip4Serv channel could not be read: %s", exc)
            return
        if new:
            log.info("Tip4Serv: %s purchase message(s) read from the channel", new)
            requests = self.bot.get_cog("KitRequests")
            if requests is not None:
                await requests.on_new_payments()

    def _allowed(self, user) -> bool:
        requests = self.bot.get_cog("KitRequests")
        return is_admin(self.bot, user) or (requests is not None and requests.can_decide(user))

    @tip4serv.command(name="status", description="Is the Tip4Serv connection working? Last purchases.")
    async def status_cmd(self, interaction: discord.Interaction) -> None:
        if not self._allowed(interaction.user):
            await interaction.response.send_message("⛔ Staff only.", ephemeral=True)
            return
        if self.bot.config.tip4serv_key:      # check right now instead of waiting for the next minute
            await interaction.response.defer(ephemeral=True)
            await self.poll()
            reply = interaction.followup.send
        else:
            reply = interaction.response.send_message
        st, problem = self.status(), self.problem()
        key = self.bot.config.tip4serv_key
        server = key.split(".")[0][:20] if key else None
        lines = [f"**Connection:** {'❌ ' + problem if problem else '✅ working'}",
                 "**Key:** not set" if not server else
                 "**Key:** store API key (wrong type – a server key is needed)" if server.startswith("eyJ") else
                 f"**Server number in the key:** `{safe_md(server)}`",
                 f"**Last check:** <t:{int(st['last_ok'])}:R>" if st["last_ok"] else "**Last check:** never",
                 f"**Purchases received:** {st['stored_total']}",
                 f"**Last webhook payment:** <t:{st['webhook_last']}:R>" if st["webhook_last"] else
                 "**Webhook:** no payment received yet (URL: web interface → Shop)"]
        if st["ignored"]:
            lines.append(f"**Last command that wasn't for the bot:** `{safe_md(st['ignored'])}`")
        recent = self.bot.db.store_payments(limit=8)
        if recent:
            lines.append("\n**Latest:**")
            lines += [f"• `{safe_md(p['payment_id'])}` {_money(p)} – {_who(p)} – <t:{p['received_at']}:R> – "
                      + (f"used by request #{p['used_by']}" if p["used_by"] else "unused") for p in recent]
        await reply("\n".join(lines)[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @tip4serv.command(name="find", description="Looks up a Tip4Serv order the bot received.")
    @app_commands.describe(order="Order / payment ID, e.g. 1110065")
    async def find_cmd(self, interaction: discord.Interaction, order: str) -> None:
        if not self._allowed(interaction.user):
            await interaction.response.send_message("⛔ Staff only.", ephemeral=True)
            return
        rows = self.bot.db.find_store_payments(order)
        if not rows:
            problem = self.problem()
            await interaction.response.send_message(
                f"🔎 The bot has not received order `{safe_md(order)}` from Tip4Serv."
                + (f"\n⚠️ {problem}" if problem else "\nIs the `rcebot …` command set on that product (for the bot's "
                                                       "server)? Purchases made before that never reach the bot."),
                ephemeral=True)
            return
        await interaction.response.send_message("\n".join(
            f"• `{safe_md(p['payment_id'])}` {_money(p)} – {_who(p)} – <t:{p['received_at']}:f> – "
            + (f"used by request #{p['used_by']}" if p["used_by"] else "unused") for p in rows)[:1900],
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @tip4serv.command(name="assign", description="This order belongs to this member – their open kit request is "
                                                 "checked again.")
    @app_commands.describe(order="Order / payment ID", member="Who paid")
    async def assign_cmd(self, interaction: discord.Interaction, order: str, member: discord.Member) -> None:
        if not self._allowed(interaction.user):
            await interaction.response.send_message("⛔ Staff only.", ephemeral=True)
            return
        rows = [p for p in self.bot.db.find_store_payments(order) if not p["used_by"]]
        if not rows:
            await interaction.response.send_message(
                f"No unused payment `{safe_md(order)}` – see `/tip4serv find`.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        for pid in {p["payment_id"] for p in rows}:
            self.bot.db.assign_store_payment(pid, member.id)
        self.bot.audit(f"💳 {safe_md(str(interaction.user))} assigned Tip4Serv payment {safe_md(order)} to "
                       f"{member.mention}")
        requests = self.bot.get_cog("KitRequests")
        if requests is not None:
            await requests.on_new_payments()
        pending = [r for r in self.bot.db.kit_requests(status="pending", user_id=member.id)]
        await interaction.followup.send(
            f"✅ Payment `{safe_md(order)}` now belongs to {member.mention}. "
            + ("Their open kit request was checked again – see the request message." if pending else
               "They have no open kit request – it's used as soon as they file one."), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll_loop(self) -> None:
        if self.bot.config.tip4serv_key:
            await self.poll()

    @poll_loop.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    async def poll(self, client: Tip4ServClient | None = None) -> int:
        """Fetches new purchases; returns how many new ones were stored."""
        try:
            client = client or Tip4ServClient(self.bot.config.tip4serv_key)
            payments = await client.pending()
        except Tip4ServError as exc:
            if self.last_error != str(exc):
                log.warning("Tip4Serv: %s", exc)
            self.last_error = str(exc)
            return 0
        new, done = 0, {}
        for p in payments:
            pid = str(p.get("id"))
            for cmd in p.get("cmds") or []:
                if not isinstance(cmd, dict):
                    continue
                parsed = parse_command(str(cmd.get("str") or ""))
                if parsed is None:
                    self.ignored = str(cmd.get("str") or "")[:120]
                    continue                      # not for the bot (e.g. a command for the game server)
                cmd_id = str(cmd.get("id"))
                done.setdefault(pid, (p.get("action"), []))
                if self.bot.db.store_payment_known(pid, source="webhook") or self.bot.db.similar_store_payment(
                        parsed["discord_id"], parsed["amount"], int(time.time())):
                    done[pid][1].append(cmd_id)     # already received live (webhook / Discord) – count it once
                    continue
                stored = self.bot.db.add_store_payment(
                    f"{pid}:{cmd_id}", pid, amount=parsed["amount"], currency=parsed["currency"],
                    discord_id=parsed["discord_id"], player=parsed["player"],
                    username=_text(p.get("username")), customer=_text(p.get("player")) or _text(p.get("steam_id")),
                    command=str(cmd.get("str"))[:300],
                    raw=json.dumps({k: v for k, v in p.items() if k != "cmds"}, ensure_ascii=False)[:4000])
                done.setdefault(pid, (p.get("action"), []))[1].append(cmd_id)
                if stored:
                    new += 1
                    who = f"<@{parsed['discord_id']}>" if parsed["discord_id"] else safe_md(
                        parsed["player"] or _text(p.get("username")) or "?")
                    amount = f"{parsed['amount']:.2f} {parsed['currency'] or ''}".strip() if parsed["amount"] else "?"
                    self.bot.audit(f"💳 Tip4Serv purchase {safe_md(pid)}: {who} paid {amount}")
                    log.info("Tip4Serv payment %s stored: %s", pid, json.dumps(parsed))
        try:
            await client.mark_executed(done)
        except Tip4ServError as exc:              # stored already; Tip4Serv re-sends, duplicates are ignored
            log.warning("Tip4Serv: could not mark commands as executed: %s", exc)
        self.last_ok, self.last_error = time.time(), None
        self.received += new
        requests = self.bot.get_cog("KitRequests")
        if new and requests is not None:
            await requests.on_new_payments()
        return new


def _money(p) -> str:
    return f"{p['amount']:.2f} {p['currency'] or ''}".strip() if p["amount"] is not None else "?"


def _who(p) -> str:
    parts = [f"<@{p['discord_id']}>" if p["discord_id"] else "", safe_md(p["player"] or p["username"] or p["customer"]
                                                                          or "")]
    return " · ".join(x for x in parts if x) or "?"


def _text(value) -> str | None:
    return str(value).strip()[:100] if value not in (None, "") else None


async def setup(bot: "RceBot") -> None:
    await bot.add_cog(Store(bot))
