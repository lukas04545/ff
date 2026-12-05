"""Tip4Serv nukes: "<@id>Paid {total} {currency} {transaction_id} {product_id}" in a channel -> store credit."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from tests.test_kit_requests import env  # noqa: F401
from tests.test_webshop import shop  # noqa: F401

BUYER = 123456789012345678
DM = {"closed": False}


class Channel:
    def __init__(self, cid=555):
        self.id, self.sent = cid, []

    async def send(self, content=None, **kw):
        self.sent.append((content, kw))


def msg(text, channel, *, bot=True, webhook=None, mid=1, author_id=99):
    return NS(content=text, embeds=[], channel=channel, id=mid, webhook_id=webhook,
              author=NS(bot=bot, id=author_id), to_reference=lambda **kw: None)


@pytest.fixture
def store(shop, monkeypatch):  # noqa: F811
    from cogs.store import Store
    bot = shop.env.bot
    bot.config = replace(bot.config, tip4serv_nuke_channel_id=555, tip4serv_nuke_credits={"4567": 10.0})
    audits, dms = [], []
    monkeypatch.setattr(bot, "audit", audits.append)

    async def send(embed=None, **kw):
        if DM["closed"]:
            import discord
            raise discord.Forbidden(NS(status=403, reason="closed"), "Cannot send messages to this user")
        dms.append(embed)
    DM["closed"] = False
    monkeypatch.setattr(bot, "get_user", lambda uid: NS(id=uid, send=send))
    return NS(cog=Store(bot), bot=bot, db=shop.db, shop=shop.s, audits=audits, dms=dms)


def run(coro):
    return asyncio.run(coro)


def test_parse_and_config():
    from config import _credits
    from support.tip4serv import parse_nuke
    assert parse_nuke(f"<@{BUYER}>Paid 9.99 USD TX-1 4567") == {
        "discord_id": BUYER, "amount": 9.99, "currency": "USD", "transaction_id": "TX-1", "product_id": "4567"}
    assert parse_nuke(f"Thanks <@{BUYER}> for 9.99 USD") is None
    import os
    os.environ["T4S_TEST_CREDITS"] = "4567 = 10\\n890=7.5\\njunk"
    assert _credits("T4S_TEST_CREDITS") == {"4567": 10.0, "890": 7.5}


def test_nuke_gives_owned_store_credit_once(store):
    ch = Channel()
    assert run(store.cog.read_nuke(msg(f"<@{BUYER}>Paid 9.99 USD TX-1 4567", ch))) == "credited"
    row = store.db.tip4serv_nuke("TX-1")
    assert row["status"] == "credited" and row["credit"] == 10.0 and row["total_paid"] == 9.99
    cards = store.db.owned_gift_cards(BUYER)
    assert len(cards) == 1 and cards[0]["code"] == row["code"] and cards[0]["balance"] == 10.0
    assert "Tip4Serv nuke TX-1" in cards[0]["note"]
    text = ch.sent[0][0]
    assert f"<@{BUYER}>" in text and "sent by DM" in text and row["code"] not in text      # code never public
    assert len(store.dms) == 1 and row["code"] in store.dms[0].description and "10.00" in store.dms[0].description
    assert ch.sent[0][1]["allowed_mentions"].users is False
    # the same transaction again (repost / bot restart catch-up): nothing new
    assert run(store.cog.read_nuke(msg(f"<@{BUYER}>Paid 9.99 USD TX-1 4567", ch, mid=2))) == "credited"
    assert len(store.db.owned_gift_cards(BUYER)) == 1 and len(ch.sent) == 1 and len(store.dms) == 1
    # only the buyer sees the code
    embed = store.cog.credit_embed(BUYER)
    assert row["code"] in embed.description and "10.00" in embed.description
    assert "don't have any" in store.cog.credit_embed(42).description


def test_only_bot_messages_in_the_nuke_channel_count(store):
    ch = Channel()
    assert run(store.cog.read_nuke(msg(f"<@{BUYER}>Paid 9.99 USD TX-2 4567", ch, bot=False))) is None   # a member
    assert run(store.cog.read_nuke(msg(f"<@{BUYER}>Paid 9.99 USD TX-2 4567", Channel(777)))) is None   # other channel
    assert run(store.cog.read_nuke(msg("hello", ch))) is None
    assert run(store.cog.read_nuke(msg(f"<@{BUYER}>Paid 9.99 USD TX-2 4567", ch, bot=False, webhook=5))) == "credited"
    assert store.db.tip4serv_nuke("TX-2") is not None


def test_unknown_product_is_saved_and_credited_later(store):
    ch = Channel()
    assert run(store.cog.read_nuke(msg(f"<@{BUYER}>Paid 20 USD TX-3 9999", ch))) == "no credit set"
    assert store.db.tip4serv_nuke("TX-3")["status"] == "no credit set" and not store.db.owned_gift_cards(BUYER)
    assert any("has no store credit set" in a for a in store.audits)
    store.bot.config = replace(store.bot.config, tip4serv_nuke_credits={"9999": 25.0})
    assert run(store.cog.credit_nuke("TX-3")) == "credited"
    assert store.db.owned_gift_cards(BUYER)[0]["balance"] == 25.0
    assert run(store.cog.credit_nuke("TX-3")) == "credited" and len(store.db.owned_gift_cards(BUYER)) == 1


def test_nuke_message_is_not_a_kit_payment(store):
    ch = Channel()
    store.bot.config = replace(store.bot.config, tip4serv_channel_id=555)
    m = msg(f"<@{BUYER}>Paid 9.99 USD TX-4 4567", ch)
    m.created_at = NS(timestamp=lambda: 0)
    assert run(store.cog.read_announcement(m)) is False


def test_account_page_shows_own_credit(store):
    from web import account_pages
    store.shop.create_gift_cards(5, 1, "test", owner_id=7)
    store.shop.create_gift_cards(5, 1, "test", owner_id=8)
    seen = {}
    site = NS(page=lambda base, active, title, body: (seen.update(body=body) or "<style></style>" + body),
              item_tiles=lambda items: "")
    accounts = NS(my_kits=lambda uid: [])
    account_pages.account_page(site, store.shop, accounts, "", 7, "Gamer7")
    mine = store.db.owned_gift_cards(7)[0]["code"]
    other = store.db.owned_gift_cards(8)[0]["code"]
    assert "Your store credit" in seen["body"] and mine in seen["body"] and other not in seen["body"]


def test_closed_dms_still_credit(store):
    DM["closed"] = True
    ch = Channel()
    store.bot.config = replace(store.bot.config, tip4serv_nuke_credits={"32": 5.0})
    try:
        assert run(store.cog.read_nuke(msg(f"<@{BUYER}>Paid 1.88 EUR 6B14983175D81 32", ch))) == "credited"
    finally:
        DM["closed"] = False
    assert store.db.owned_gift_cards(BUYER)[0]["balance"] == 5.0 and not store.dms
    assert "DMs are closed" in ch.sent[-1][0]
