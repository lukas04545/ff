"""The HQ AI in #hq-control: owner panel tools, customers' panels, Discord tools – and who may do what."""
import asyncio
import json
import time
from types import SimpleNamespace as NS

import pytest

from control_plane import billing, hq as hqmod, hq_ai, ipbans, manage_ai, plans, slots
from tests.test_control_plane import cp  # noqa: F401
from tests.test_hq import ADMIN, Member, Msg, _channel, interaction, world  # noqa: F401

BOSS2 = 77                                       # has the HQ Admin role, but isn't the platform owner


class AI:
    """Plays the model: the given tool calls one by one, then a closing text."""

    def __init__(self, *calls):
        self.calls, self.results, self.offered = list(calls), [], []

    async def chat(self, msgs, tools=None, json_mode=True, max_tokens=0):
        self.offered = [t["function"]["name"] for t in tools]
        if msgs[-1]["role"] == "tool":
            self.results.append(json.loads(msgs[-1]["content"]))
        if self.calls:
            name, args = self.calls.pop(0)
            return {"content": "", "tool_calls": [{"id": "c", "type": "function", "function": {
                "name": name, "arguments": json.dumps(args)}}]}
        return {"content": "All done.", "tool_calls": []}


@pytest.fixture
def ask(world, monkeypatch):  # noqa: F811
    w = world
    w.sup.procs = {}
    asyncio.run(w.hq.sync())
    for uid, name in ((ADMIN, "Boss"), (BOSS2, "Helper"), (50010, "Ryvex")):
        w.guild.members[uid] = Member(w.guild, uid, name)
    asyncio.run(w.hq.set_staff(w.guild, [BOSS2], "admin", actor="t"))
    ch = _channel(w, hqmod.CONTROL_CHANNEL)

    def run(*calls, user=ADMIN, click="yes", clicker=None):
        """Sends a message; clicks ✅/✖️ on every card. Returns (tool results, cards, what only the clicker saw)."""
        ai, cards, private = AI(*calls), [], []
        monkeypatch.setattr(w.hq, "_ticket_ai", lambda: ai)

        async def go():
            msg = Msg(ch, "please")
            msg.author, msg.guild = w.guild.members[user], w.guild
            seen = len(ch.sent)
            task = asyncio.create_task(w.hq.on_message(msg))
            while not task.done():
                await asyncio.sleep(0)
                for m in ch.sent[seen:]:
                    if m.embed is not None and m.view is not None and m not in cards:
                        cards.append(m)
                        cid = m.view.children[0 if click == "yes" else 1].custom_id
                        i = interaction(w.guild, cid, user_id=clicker or user, channel=ch)
                        i.user = w.guild.members[clicker or user]
                        await w.hq.on_interaction(i)
                        private.append(i.log)
            await task
        asyncio.run(go())
        return ai.results, cards, [x for log in private for x in log], ai
    return NS(run=run, w=w, ch=ch)


def test_every_tool_has_a_method_and_valid_schema():
    names = [t["function"]["name"] for t in hq_ai.TOOLS]
    assert len(names) == len(set(names)) and hq_ai.OWNER_ONLY <= set(names)
    for t in hq_ai.TOOLS:
        f = t["function"]
        assert callable(getattr(hq_ai.Tools, f["name"])) and set(f["parameters"]["required"]) <= set(
            f["parameters"]["properties"])
    json.dumps(hq_ai.TOOLS)


def test_reading_tools(ask):
    w = ask.w
    res, cards, _, _ = ask.run(("platform_overview", {}), ("list_customers", {}), ("customer_info", {"customer_id": w.cid}),
                               ("list_servers", {"problems_only": True}), ("list_packages", {}), ("list_domains", {}),
                               ("audit_log", {"query": "server"}), ("list_suggestions", {}), ("list_ip_bans", {}),
                               ("list_settings", {}), ("discord_overview", {}), ("find_member", {"member": "ryvex"}),
                               ("customer_info", {"customer_id": 999}))
    assert cards == [] and [r["ok"] for r in res] == [True] * 12 + [False]
    assert res[2]["servers"][0]["id"] == w.sid and res[3]["total"] == 1
    assert res[11]["id"] == "50010" and "hq-control" in json.dumps(res[10])
    assert ask.ch.sent[-1].content == "All done."


def test_changes_wait_for_the_click_of_the_person_who_asked(ask):
    w, status = ask.w, lambda: ask.w.cp.db.one("SELECT status FROM servers WHERE id = ?", (ask.w.sid,))["status"]
    suspend = ("server_action", {"server_id": w.sid, "action": "suspend"})
    res, cards, _, _ = ask.run(suspend, click="no")
    assert "Not confirmed" in res[0]["error"] and status() == "active" and cards[0].embed.title.startswith("✖️")
    res, cards, _, _ = ask.run(suspend)
    assert res[0]["ok"] and status() == "suspended" and f"#{w.sid}" in cards[0].embed.description
    assert "suspended" in ask.ch.sent[-1].content
    assert w.cp.db.one("SELECT actor FROM audit_log WHERE action LIKE 'server.%' ORDER BY id DESC")["actor"] == \
        f"discord:{ADMIN}"


def test_someone_else_cant_click_and_it_times_out(ask, monkeypatch):
    monkeypatch.setattr(hq_ai, "CONFIRM_SECONDS", 0.1)
    res, cards, private, _ = ask.run(("customer_status", {"customer_id": ask.w.cid, "action": "remove"}), clicker=BOSS2)
    assert "Not confirmed" in res[0]["error"] and "Only the person who asked" in private[0]
    assert cards[0].embed.title.startswith("⌛") and cards[0].view is None
    assert ask.w.cp.db.one("SELECT status FROM customers WHERE id = ?", (ask.w.cid,))["status"] == "active"


def test_owner_only_tools_need_more_than_the_hq_admin_role(ask):
    res, cards, _, ai = ask.run(("delete_server", {"server_id": ask.w.sid, "action": "remove"}),
                                ("sign_in_link", {"kind": "server_panel", "server_id": ask.w.sid}), user=BOSS2)
    assert cards == [] and all("Only the platform owner" in r["error"] for r in res)
    assert not hq_ai.OWNER_ONLY & set(ai.offered) and "create_channel" in ai.offered
    # support and strangers don't get an answer at all
    n = len(ask.ch.sent)
    sue = ask.w.guild.members[88] = Member(ask.w.guild, 88, "Sue")
    asyncio.run(ask.w.hq.set_staff(ask.w.guild, [88], "support", actor="t"))
    msg = Msg(ask.ch, "hi")
    msg.author, msg.guild = sue, ask.w.guild
    asyncio.run(ask.w.hq.on_message(msg))
    assert len(ask.ch.sent) == n


def test_customers_subscription_slots_and_packages(ask):
    w, db = ask.w, ask.w.cp.db
    res, cards, private, _ = ask.run(("save_package", {"name": "Mega", "price": 19.5, "slots": 4}),
                                     ("create_customer", {"login": "newguy", "access": "trial", "days": 5}))
    assert [r["ok"] for r in res] == [True, True]
    pid, cid = res[0]["package_id"], res[1]["customer_id"]
    assert plans.get(db, pid)["price_cents"] == 1950 and plans.get(db, pid)["active"] == 1
    assert billing.summary(db, cid)["running"] and "Password: ||`" in private[0]
    assert "assword: " not in json.dumps(res) and all("||" not in (m.content or "") for m in ask.ch.sent)
    res, *_ = ask.run(("customer_subscription", {"customer_id": cid, "change": "package", "package_id": pid}),
                      ("customer_subscription", {"customer_id": cid, "change": "add_days", "days": 30}),
                      ("customer_slots", {"customer_id": cid, "add": 2}),
                      ("customer_addon", {"customer_id": cid, "addon": "ai", "on": True}),
                      ("save_package", {"package_id": pid, "price": 21}),
                      ("customer_subscription", {"customer_id": cid, "change": "comp_off"}))
    assert [r["ok"] for r in res] == [True] * 5 + [False]
    assert slots.slot_limit(db, cid) == 6 and plans.get(db, pid)["price_cents"] == 2100
    assert plans.get(db, pid)["slots"] == 4 and plans.get(db, pid)["name"] == "Mega"          # the rest stays


def test_links_bans_and_settings(ask, monkeypatch):
    monkeypatch.setenv("CP_SHOP_NAME", "Old")
    w = ask.w
    res, cards, private, _ = ask.run(("sign_in_link", {"kind": "password_link", "server_id": w.sid}),
                                     ("ip_ban", {"target": "9.9.9.9", "why": "spam"}),
                                     ("change_setting", {"key": "CP_SHOP_NAME", "value": "New shop"}),
                                     ("change_setting", {"key": "CP_DEEPSEEK_API_KEY", "value": "x"}),
                                     ("change_setting", {"key": "CP_UPDATE_REPO", "value": "evil/repo"}))
    assert [r["ok"] for r in res] == [True, True, True, False, False] and len(cards) == 3
    assert "/saas/password?t=" in private[0] and "saas/password" not in json.dumps(res)
    assert ipbans.banned(w.cp.db, "9.9.9.9") and w.cp.settings.shop_name == "New shop"


def test_asks_the_servers_own_ai_and_confirms_risky_actions(ask, monkeypatch):
    calls = []

    async def fake(db, box, sid, text, history, *, allow_risky):
        calls.append((sid, text, allow_risky))
        return {"ok": True, "answer": "ok", "done": ["time 12"] if allow_risky else ["kit made"],
                "asked": [] if allow_risky else ["✖️ env.time 12"]}
    monkeypatch.setattr(manage_ai, "ask", fake)
    sid = ask.w.sid
    req = ("ask_server", {"request": "make a kit and set noon", "server_ids": [sid]})
    res, cards, _, _ = ask.run(req, click="no")
    assert len(calls) == 1 and "declined" in res[0]["not_done"] and "env.time 12" in cards[0].embed.description
    calls.clear()
    res, cards, _, _ = ask.run(req)
    assert [c[2] for c in calls] == [False, True] and "don't repeat it: kit made" in calls[1][1]
    calls.clear()
    res, cards, _, _ = ask.run(("ask_server", {"request": "x", "all_servers": True}), click="no")
    assert calls == [] and "all 1 active" in cards[0].embed.description


def test_discord_tools(ask):
    w, g = ask.w, ask.w.guild
    res, cards, _, _ = ask.run(("create_role", {"name": "Testers", "colour": "#ff8800"}),
                               ("create_category", {"name": "Beta", "access": "roles", "roles": ["Testers"]}),
                               ("create_channel", {"name": "beta-chat", "category": "Beta", "topic": "hi"}))
    assert [r["ok"] for r in res] == [True] * 3 and cards == []                       # creating needs no click
    role = next(r for r in g.roles if r.name == "Testers")
    cat = next(c for c in g.categories if c.name == "Beta")
    assert cat.overwrites[g.default_role].view_channel is False and cat.overwrites[role].view_channel is True
    res, cards, _, _ = ask.run(("give_role", {"role": "Testers", "members": ["<@50010>"]}),
                               ("give_role", {"role": "HQ Admin", "members": ["<@50010>"]}),
                               ("edit_channel", {"channel": "hq-audit", "delete": True}),
                               ("edit_channel", {"channel": "👥 Customers", "delete": True}),
                               ("moderate_member", {"action": "kick", "member": "Helper"}),
                               ("post_message", {"channel": "beta-chat", "text": "Hello @everyone"}),
                               ("edit_channel", {"channel": "beta-chat", "delete": True}))
    assert [r["ok"] for r in res] == [True, False, False, False, False, True, True] and len(cards) == 3
    assert role in g.members[50010].roles and cat.text_channels == []
    role.permissions = NS(ban_members=True)
    res, cards, _, _ = ask.run(("give_role", {"role": "Testers", "members": ["<@50010>"]}))
    assert "staff permissions" in res[0]["error"] and cards == []


def test_update_restarts_only_after_the_answer(ask, monkeypatch):
    called = []
    ask.w.hq.restart = lambda: called.append(1)
    seen = []
    monkeypatch.setattr(asyncio.BaseEventLoop, "call_later",
                        lambda self, delay, fn, *a, **k: seen.append(ask.ch.sent[-1].content) if fn is ask.w.hq.restart
                        else asyncio.BaseEventLoop.call_at(self, self.time() + delay, fn, *a, **k))
    res, *_ = ask.run(("platform_update", {"action": "restart"}))
    assert res[0]["ok"] and seen and seen[0].startswith("All done.")


def test_conversation_is_remembered_and_busy_channel_waits(ask):
    ask.run(("list_packages", {}))
    row = ask.w.cp.db.one("SELECT value FROM settings_kv WHERE key = ?", (f"hq_control_hist:{ask.ch.id}",))
    assert json.loads(row["value"])[0]["content"] == "Boss: please"
    ask.w.hq._busy.add(ask.ch.id)
    ask.run()
    assert "still on the last request" in ask.ch.sent[-1].content


def test_daily_report_once_a_day(ask, monkeypatch):
    w = ask.w
    w.cp.db.run("DELETE FROM settings_kv WHERE key = 'hq_report_day'")
    ch = _channel(w, hqmod.REPORTS_CHANNEL)
    ch.sent.clear()
    noon = time.struct_time((2026, 5, 4, 12, 0, 0, 0, 124, 0))
    early = time.struct_time((2026, 5, 4, 5, 0, 0, 0, 124, 0))
    real = time.gmtime
    monkeypatch.setattr(time, "gmtime", lambda *a: real(*a) if a else early)
    asyncio.run(w.hq._daily_report(ch))
    assert ch.sent == []
    monkeypatch.setattr(time, "gmtime", lambda *a: real(*a) if a else noon)
    asyncio.run(w.hq._daily_report(ch))
    asyncio.run(w.hq._daily_report(ch))
    assert len(ch.sent) == 1 and "Daily report – 2026-05-04" in ch.sent[0].content
    assert f"#{w.sid} Main (bot offline)" in ch.sent[0].content
