"""Ticket AI management chat: admins' instructions and store credit offers (checked against real purchases on every
server, once per Discord account, code posted by the bot – never by the AI)."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from tests.test_kit_requests import env  # noqa: F401  (fixture: bot, tickets cog, ticket channel, buyer)


def add_order(db, user_id, *, player=None, kind="kit", status="delivered", shop=None, total=10.0, admin_key=0,
              at=None):
    at = at or int(time.time()) - 86400
    db._db.execute("INSERT INTO store_orders (token, kind, title, total, currency, status, user_id, player, "
                   "shop_server, admin_key, created_at, paid_at) VALUES (?, ?, ?, ?, 'USD', ?, ?, ?, ?, ?, ?, ?)",
                   (f"t{time.monotonic_ns()}", kind, f"{kind} order", total, status, user_id, player, shop, admin_key,
                    at, at))
    db._db.commit()


@pytest.fixture
def orders(env, monkeypatch):
    import servers
    from cogs.ticket_orders import TicketOrders
    names = {"main": "Main 10x", "eu2": "EU 2x"}
    remote = {"eu2": [{"user_id": 7, "player": None, "server": "eu2", "what": "Raid kit", "kind": "kit",
                       "amount": 15, "currency": "USD", "at": int(time.time()) - 3600, "source": "web store"},
                      {"user_id": 8, "player": None, "server": "eu2", "what": "Coins", "kind": "coins",
                       "amount": 5, "currency": "USD", "at": int(time.time()) - 3600, "source": "web store"}]}
    asked = []

    async def ask_server(sid, action, payload=None, timeout=10):
        asked.append((sid, action, payload))
        if sid not in remote:
            return None
        uid = (payload or {}).get("user_id")
        return {"purchases": [p for p in remote[sid] if uid is None or p["user_id"] == uid]}
    monkeypatch.setattr(servers, "all_servers", lambda: [{"id": "main"}, {"id": "eu2", "enabled": True}])
    monkeypatch.setattr(servers, "server_name", lambda sid: names.get(sid, sid))
    monkeypatch.setattr(servers, "ask_server", ask_server)
    monkeypatch.setattr(servers, "server_id", lambda: "main")
    cards = []

    def create_gift_cards(amount, count, by, *, days=0, note=""):
        code = f"GIFT-{len(cards) + 1:04d}"
        env.db.add_gift_card(code, amount, "USD", by, note=note, expires_at=None)
        cards.append((code, amount, by, note))
        return [code]
    shop = SimpleNamespace(currency="USD", fmt=lambda a: f"{a:.2f} USD", create_gift_cards=create_gift_cards)
    monkeypatch.setattr(TicketOrders, "shop", property(lambda self: shop))
    cog = TicketOrders(env.bot)
    asyncio.run(env.bot.add_cog(cog))
    audits = []
    monkeypatch.setattr(env.bot, "audit", audits.append)
    env.cog, env.cards, env.audits, env.asked, env.remote = cog, cards, audits, asked, remote
    return env


def admin_msg():
    return SimpleNamespace(author=SimpleNamespace(id=1, display_name="Boss", mention="<@1>", __str__=lambda: "Boss"),
                           channel=SimpleNamespace(id=500))


def test_purchases_and_rules(orders):
    from support import purchases
    db = orders.db
    add_order(db, 9, kind="custom")                                       # a kit bought here
    add_order(db, None, player="Bob", kind="kit", shop="eu2")             # bought in this store for eu2, by player
    add_order(db, 9, kind="giftcard")                                     # not a kit
    add_order(db, 9, status="pending")                                    # unpaid: never counts
    add_order(db, 9, admin_key=1)                                         # free with the admin key: never counts
    mine = purchases.local_purchases(db, "main", user_id=9)
    assert [(p["kind"], p["server"]) for p in mine] == [("giftcard", "main"), ("kit", "main")]
    bob = purchases.local_purchases(db, "main", user_id=123, player="bob")
    assert [(p["kind"], p["server"]) for p in bob] == [("kit", "eu2")]
    rule = {"bought": "kit", "where": "other"}
    assert purchases.matching(rule, mine, "main") == [] and len(purchases.matching(rule, bob, "main")) == 1
    assert len(purchases.matching({"bought": "anything", "where": "this"}, mine, "main")) == 2
    assert purchases.matching({"bought": "kit", "where": "any", "since": int(time.time())}, mine, "main") == []
    assert purchases.describe_rule({"bought": "kit", "where": "eu2", "since": 1793491200},
                                   lambda s: "EU 2x") == "bought a kit on EU 2x since 2026-11-01"


def test_management_tools(orders, monkeypatch):
    cog, db = orders.cog, orders.db
    run = lambda name, args: asyncio.run(cog.run_tool(name, args, admin_msg()))      # noqa: E731
    r = run("add_instruction", {"text": "Tell players the wipe is on Thursday 18:00 UTC."})
    assert r["ok"] and "wipe is on Thursday" in cog.prompt_section()
    assert run("list_servers", {})["servers"][1] == {"id": "eu2", "name": "EU 2x"}
    p = run("preview_store_credit", {"bought": "kit", "where": "other"})
    assert p["discord_accounts"] == 1 and "on another server" in p["rule"]       # 7 bought a kit on eu2; 8 only coins
    with pytest.raises(ValueError):
        run("preview_store_credit", {"where": "mars"})
    with pytest.raises(ValueError):
        run("add_store_credit_offer", {"amount": 5000, "where": "other", "description": "x"})

    asked = []

    async def no(message, text):
        asked.append(text)
        return False
    monkeypatch.setattr(cog, "confirm", no)
    r = run("add_store_credit_offer", {"amount": 15, "where": "other", "description": "Thanks for playing EU 2x"})
    assert r["cancelled"] and len(db.ticket_orders()) == 1 and "**1** account(s) qualify" in asked[0]

    async def yes(message, text):
        return True
    monkeypatch.setattr(cog, "confirm", yes)
    r = run("add_store_credit_offer", {"amount": 15, "where": "other", "description": "Thanks for playing EU 2x",
                                       "max_codes": 50, "code_valid_days": 30})
    oid = r["order_id"]
    listed = run("list_orders", {})["orders"]
    assert listed[1]["amount"] == "15.00 USD" and listed[1]["who"] == "bought a kit on another server"
    assert "Offer #%d: 15.00 USD" % oid in cog.prompt_section() and cog.ticket_tools()
    assert run("pause_order", {"order_id": oid})["ok"] and cog.ticket_tools() == []
    assert run("resume_order", {"order_id": oid})["ok"] and cog.ticket_tools()
    assert any("store credit offer" in a for a in orders.audits)
    assert run("delete_order", {"order_id": listed[0]["id"]})["ok"] and "wipe" not in cog.prompt_section()
    with pytest.raises(ValueError):
        run("pause_order", {"order_id": 999})


def offer(env, **kw):
    from support import purchases  # noqa: F401
    return env.db.add_ticket_order("credit", "Thanks for playing EU 2x", "Boss",
                                   rule={"bought": "kit", "where": "other", "since": None}, amount=15.0,
                                   currency="USD", **kw)


def test_ticket_owner_gets_code_once(orders):
    cog, db = orders.cog, orders.db
    oid = offer(orders)
    checked = asyncio.run(cog.check_offers(7))["offers"][0]
    assert checked["status"].startswith("qualifies") and "Raid kit on EU 2x" in checked["because"][0]
    r = asyncio.run(cog.give(oid, orders.ticket, orders.channel))
    assert r["ok"] and "GIFT" not in json.dumps(r)                         # the AI never sees the code
    content, embed, view = orders.posted[-1]
    assert "GIFT-0001" in embed.description and "15.00 USD" in embed.description
    assert db.gift_card("GIFT-0001")["balance"] == 15 and db.ticket_order(oid)["given"] == 1
    assert "<@7>" in orders.audits[-1] and "GIFT" not in orders.audits[-1]
    again = asyncio.run(cog.give(oid, orders.ticket, orders.channel))
    assert not again["ok"] and "already" in again["error"] and len(orders.cards) == 1
    assert "already given" in asyncio.run(cog.check_offers(7))["offers"][0]["status"]


def test_ticket_owner_not_qualifying_or_limits(orders):
    cog, db = orders.cog, orders.db
    ticket8 = dict(orders.ticket) | {"user_id": 8}
    oid = offer(orders, max_codes=1)
    assert "doesn't qualify" in asyncio.run(cog.check_offers(8))["offers"][0]["status"]   # only bought coins
    assert not asyncio.run(cog.give(oid, ticket8, orders.channel))["ok"] and orders.cards == []
    assert asyncio.run(cog.give(oid, orders.ticket, orders.channel))["ok"]
    orders.remote["eu2"].append(dict(orders.remote["eu2"][0], user_id=8))
    r = asyncio.run(cog.give(oid, ticket8, orders.channel))
    assert not r["ok"] and "given out" in r["error"]                          # max_codes reached
    # another server can't be reached: no refusal, the AI calls staff
    orders.remote.pop("eu2")
    oid2 = offer(orders)
    status = asyncio.run(cog.check_offers(8))["offers"][1]["status"]
    assert status.startswith("unknown") and "EU 2x" in status
    db.set_ticket_order_enabled(oid2, False)
    assert not asyncio.run(cog.give(oid2, orders.ticket, orders.channel))["ok"]


class _NoCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def test_ticket_ai_uses_the_offer(orders, monkeypatch):
    offer(orders)
    orders.db.add_ticket_order("note", "Tell players the wipe is on Thursday.", "Boss")
    seen = []

    async def chat(messages, tools=None, json_mode=True, **kw):
        seen.append((messages[0]["content"], [t["function"]["name"] for t in tools or []]))
        done = [m for m in messages if m["role"] == "tool"]
        if not done:
            return {"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {
                "name": "check_store_credit_offers", "arguments": "{}"}}]}
        if len(done) == 1:
            return {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {
                "name": "give_store_credit", "arguments": json.dumps({"offer_id": 1})}}]}
        return {"content": '{"reply": "Done – your code is in the message above.", "escalate": false}',
                "tool_calls": []}

    async def history(channel, ticket, images=None):
        return [("user", "Bob: I bought a kit on EU 2x, can I get the store credit?")]
    orders.tickets.ai = SimpleNamespace(enabled=True, model="m", base_url="u", chat=chat)
    monkeypatch.setattr(orders.tickets, "_history", history)
    orders.channel.typing = lambda: _NoCtx()
    orders.channel.guild.get_member = {7: orders.buyer}.get
    asyncio.run(orders.tickets._ai_reply(orders.channel))
    system, tools = seen[0]
    assert "wipe is on Thursday" in system and "Offer #1: 15.00 USD" in system
    assert {"check_store_credit_offers", "give_store_credit"} <= set(tools)
    assert any(e is not None and "GIFT-0001" in (e.description or "") for _, e, _ in orders.posted)
    assert any((c or "").endswith("Done – your code is in the message above.") for c, _, _ in orders.posted)


def test_chat_only_for_admins_in_its_channel(orders, monkeypatch):
    from dataclasses import replace
    cog = orders.cog
    orders.bot.config = replace(orders.bot.config, ticket_ai_orders_channel_ids=frozenset({500}))
    handled = []

    async def handle(message, text, pictures=()):
        handled.append(text)
    monkeypatch.setattr(cog, "handle", handle)
    orders.tickets.ai = SimpleNamespace(enabled=True)
    monkeypatch.setattr("cogs.ticket_orders.is_admin", lambda bot, user: user.id == 1)

    def msg(uid, channel=500, text="add an offer"):
        return SimpleNamespace(author=SimpleNamespace(id=uid, bot=False), guild=object(), webhook_id=None,
                               channel=SimpleNamespace(id=channel), content=text, attachments=[])
    asyncio.run(cog.on_message(msg(2)))                       # not an admin
    asyncio.run(cog.on_message(msg(1, channel=501)))          # another channel
    assert handled == []
    asyncio.run(cog.on_message(msg(1)))
    assert handled == ["add an offer"]


def test_chat_runs_tools_and_sees_pictures(orders):
    from tests.test_ticket_images import attachment
    cog = orders.cog
    sent, replies = [], []

    async def chat(messages, tools=None, json_mode=True, **kw):
        sent.append(messages)
        if not any(m["role"] == "tool" for m in messages):
            return {"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {
                "name": "add_instruction", "arguments": json.dumps({"text": "The new map is the one in the picture."})}}]}
        return {"content": "Saved as instruction #1.", "tool_calls": []}
    orders.tickets.ai = SimpleNamespace(enabled=True, model="m", base_url="u", chat=chat)

    async def reply(text, **kw):
        replies.append(text)

    channel = SimpleNamespace(id=500, typing=lambda: _NoCtx())
    message = SimpleNamespace(author=SimpleNamespace(id=1, display_name="Boss", mention="<@1>", __str__=lambda: "Boss"),
                              channel=channel, reply=reply)
    asyncio.run(cog.handle(message, "save this as the new map", [attachment(5, "map.png")]))
    first = [m for m in sent[0] if m["role"] == "user"][-1]["content"]
    assert isinstance(first, list) and any(p["type"] == "image_url" for p in first)
    assert "[Image 1: map.png]" in first[0]["text"]
    assert replies == ["Saved as instruction #1."] and "new map" in cog.prompt_section()
