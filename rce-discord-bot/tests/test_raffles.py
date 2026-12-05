"""Raffle tickets (1 per 5 of real money), daily/weekly kit raffles, the ticket slot machine, one-time kit claims."""
import asyncio
from datetime import datetime
from types import SimpleNamespace as NS

import discord

from tests.test_plugins import pb, plug  # noqa: F401


def run(coro):
    return asyncio.run(coro)


def editable(pb):  # noqa: F811
    """The test channel's messages can be edited (raffle posts are edited after the draw)."""
    edits = []

    async def edit(**kw):
        edits.append(kw)
    pb.bot.get_channel(100).get_partial_message = lambda mid: NS(edit=edit)
    return edits


def test_tickets_only_for_real_money_once_per_order(pb):  # noqa: F811
    from cogs.webshop import WebShop
    db = pb.db
    shop = WebShop.__new__(WebShop)
    shop.bot = pb.bot
    audits = []
    pb.bot.audit = audits.append

    def order(oid, **kw):
        row = dict(id=oid, user_id=7, paypal_amount=12.0, capture_id="CAP", admin_key=0, parent_id=None)
        row.update(kw)
        return row
    assert shop._award_tickets(order(1)) == 2                          # 12 -> 2 tickets, 2 left over
    assert shop._award_tickets(order(1)) == 0                          # the same order counts once
    assert shop._award_tickets(order(2, paypal_amount=3.0)) == 1       # 2 + 3 = 5 -> 1 more
    assert shop._award_tickets(order(3, admin_key=1)) == 0             # free with the admin key
    assert shop._award_tickets(order(4, capture_id=None)) == 0         # gift card only: no real money
    assert shop._award_tickets(order(5, parent_id=1)) == 0             # a basket's kit: the basket counts
    assert shop._award_tickets(order(6, user_id=None)) == 0
    assert db.raffle_wallet(7)["tickets"] == 3 and "2 raffle tickets" in audits[0]
    import dataclasses
    pb.bot.config = dataclasses.replace(pb.bot.config, ticket_amount=0.0)
    assert shop._award_tickets(order(7, paypal_amount=50)) == 0        # switched off


def test_next_draw_times(pb):  # noqa: F811
    r = plug(pb, "raffles", draw_hour=20, weekly_day="Sunday")
    tz = r.tz
    morning = int(datetime(2026, 12, 9, 10, 0, tzinfo=tz).timestamp())     # a Wednesday
    assert datetime.fromtimestamp(r.next_draw("daily", morning), tz) == datetime(2026, 12, 9, 20, tzinfo=tz)
    late = int(datetime(2026, 12, 9, 21, 0, tzinfo=tz).timestamp())
    assert datetime.fromtimestamp(r.next_draw("daily", late), tz) == datetime(2026, 12, 10, 20, tzinfo=tz)
    assert datetime.fromtimestamp(r.next_draw("weekly", morning), tz) == datetime(2026, 12, 13, 20, tzinfo=tz)
    sunday_late = int(datetime(2026, 12, 13, 20, 30, tzinfo=tz).timestamp())
    assert datetime.fromtimestamp(r.next_draw("weekly", sunday_late), tz) == datetime(2026, 12, 20, 20, tzinfo=tz)


def test_raffle_posts_entries_and_draw(pb, monkeypatch):  # noqa: F811
    db = pb.db
    r = plug(pb, "raffles", daily_kit="VIP", weekly=False, max_entries=6)
    edits = editable(pb)
    db.add_tickets(1, 10, "test")
    db.add_tickets(2, 1, "test")
    run(r.tick())
    raffle = db.open_raffle("daily")
    assert raffle and raffle["minutes"] == 1440 and db.open_raffle("weekly") is None
    post = pb.posted[-1]
    assert "DAILY RAFFLE" in post.embed.title and "**VIP** for **1 day**" in post.embed.description
    assert [c.custom_id for c in post.kw["view"].children] == [f"raffle:{n}:{raffle['id']}" for n in (1, 5, 0)]
    assert post.kw["allowed_mentions"].everyone is False

    assert r.enter(raffle["id"], 1, 5) == ("✅ You're in with **5 entries**! Tickets left: **5**.", True)
    assert "Most entries per member: **6**" in r.enter(raffle["id"], 1, 5)[0]
    assert r.enter(raffle["id"], 2, 5)[0].startswith("🎟️ You need **5 tickets** – you have **1**")
    assert r.enter(raffle["id"], 2, 1)[1] and db.raffle_wallet(2)["tickets"] == 0
    embed = r.raffle_embed(db.raffle(raffle["id"]))
    assert {f.name: f.value for f in embed.fields} == {"🎟️ Entries": "**6**", "👥 Players": "**2**"}

    # Draw: weighted by entries; the winner gets the kit's role for a day (timed roles)
    picked = []
    monkeypatch.setattr("plugins.raffles.RNG.choices", lambda users, weights: picked.append((users, weights)) or [1])
    granted = []
    role = NS(id=55, name="VIP")
    member = NS(id=1)
    timed = NS(grant=lambda *a, **kw: granted.append((a, kw)) or _ret(999))
    pb.bot.get_cog = lambda name: {"CustomKits": NS(kit_role=lambda g, k: role), "TimedRoles": timed}.get(name)
    monkeypatch.setattr(type(r), "guild", lambda self: NS(get_member={1: member}.get))
    run(r.tick(now=raffle["ends_at"]))
    assert picked == [([1, 2], [5, 1])]
    assert granted[0][0] == (member, role, 1440) and granted[0][1]["by"] == "raffle"
    done = db.raffle(raffle["id"])
    assert done["status"] == "drawn" and done["winner_id"] == 1 and "until <t:999:f>" in done["result"]
    win = [p for p in pb.posted if p.content and "won the daily raffle" in p.content][0]
    assert win.content.startswith("🎉 <@1>") and win.kw["allowed_mentions"].everyone is False
    assert [u.id for u in win.kw["allowed_mentions"].users] == [1]
    assert db.open_raffle("daily") is not None                         # the next one started by itself
    assert "ENDED" in edits[0]["embed"].title and "Winner: <@1>" in edits[0]["embed"].description
    assert edits[0]["view"] is None


async def _ret(value):
    return value


def test_raffle_without_kit_role_gives_one_time_claim_and_no_entries(pb, monkeypatch):  # noqa: F811
    db = pb.db
    r = plug(pb, "raffles", daily=False, weekly_kit="Elite")
    editable(pb)
    run(r.tick())
    raffle = db.open_raffle("weekly")
    assert raffle["minutes"] == 7 * 1440
    pb.bot.get_cog = lambda name: None
    monkeypatch.setattr(type(r), "guild", lambda self: None)
    assert run(r.give_prize(raffle, 4)).startswith("a one-time claim of **Elite**")
    assert [v["kit"] for v in db.vouchers(4)] == ["Elite"]
    assert run(r.draw(raffle)) is None
    assert db.raffle(raffle["id"])["result"].startswith("No entries")


def test_slot_machine_spends_tickets_and_wins_kit_claims(pb, monkeypatch):  # noqa: F811
    db = pb.db
    r = plug(pb, "raffles", slots_kits="Starter, AK kit", slots_chance=50, slots_cost=2)
    assert r.spin(1)[0] == "tickets"
    db.add_tickets(1, 4, "test")
    monkeypatch.setattr("plugins.raffles.RNG.random", lambda: 0.2)         # 20 % < 50 %: win
    state, reels, kit = r.spin(1)
    assert state == "ok" and len(set(reels)) == 1 and kit in ("Starter", "AK kit")
    assert [v["kit"] for v in db.vouchers(1)] == [kit] and db.raffle_wallet(1)["tickets"] == 2
    monkeypatch.setattr("plugins.raffles.RNG.random", lambda: 0.9)
    state, reels, kit = r.spin(1)
    assert state == "ok" and kit is None and len(set(reels)) > 1 and len(db.vouchers(1)) == 1
    assert r.spin(1)[0] == "tickets"
    assert plug(pb, "raffles").spin(1)[0] == "prizes"
    assert plug(pb, "raffles", slots=False, slots_kits="X").spin(1)[0] == "off"
    embed = r.slots_embed(NS(id=1, mention="<@1>"), ["💎"] * 3, "Starter", done=True)
    assert "JACKPOT" in embed.description and "Starter" in embed.description


def test_one_time_claim_goes_to_online_linked_player_once(pb):  # noqa: F811
    db = pb.db
    r = plug(pb, "raffles")
    vid = db.add_voucher(3, "Starter", "slot machine")
    assert "Link your in-game player" in run(r.claim(3, vid))
    db.link_player(3, "Gamer")
    assert "not online" in run(r.claim(3, vid))
    pb.bot.online_players = {"Gamer": {}}
    db.create_custom_kit("Starter", None, "admin")
    db.add_custom_kit_item("Starter", "rifle.ak", 1)
    from cogs.custom_kits import CustomKits
    kits = CustomKits.__new__(CustomKits)
    kits.bot = pb.bot
    pb.bot.get_cog = lambda name: kits if name == "CustomKits" else None
    assert run(r.claim(3, vid)).startswith("✅ **Starter** sent to **Gamer**")
    assert any("rifle.ak" in s for s in pb.said)
    assert "don't have that kit claim" in run(r.claim(3, vid))           # used up
    assert "don't have" in run(r.claim(4, db.add_voucher(3, "Starter", "x")))   # someone else's


def test_balance_embed_and_admin_tools(pb):  # noqa: F811
    db = pb.db
    r = plug(pb, "raffles")
    assert db.add_tickets(5, 3, "admin") == 3 and db.add_tickets(5, -10, "admin") == 0
    db.add_tickets(5, 2, "admin")
    db.add_voucher(5, "Starter", "slot machine")
    e = r.balance_embed(NS(id=5))
    assert "🎟️ 2" in e.description and "1 per" in e.description
    assert "**Starter** (slot machine)" in e.fields[0].value
    assert r.profile_fields(NS(id=5)) == [("🎟️ Raffle tickets", "2")]
    assert "Choose the daily prize kit." in r.problems() and "Choose the slot machine's prize kits." in r.problems()
    assert isinstance(r.raffle_embed(db.raffle(db.add_raffle("daily", "VIP", 60, 0, None))), discord.Embed)
