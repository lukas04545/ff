"""Staff @mention the AI in any channel: admins get the management AI, other staff the chat AI, tickets the
ticket AI (even after staff took over). Players' mentions outside the AI chat channels stay unanswered."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from tests.test_aichat import chat, send  # noqa: F401
from tests.test_kit_requests import env  # noqa: F401

ME = NS(id=999)


@pytest.fixture
def staff(chat, monkeypatch):  # noqa: F811
    import cogs.aichat as ac
    import saas_mode
    monkeypatch.setattr(ac, "CHANNEL_GAP", 0)
    monkeypatch.setattr(ac, "is_admin", lambda bot, user: user.id == 1)
    monkeypatch.setattr(saas_mode, "manager_ai_in_discord", lambda: True)
    monkeypatch.setattr(chat.env.tickets, "is_staff", lambda user: user.id in (1, 2))
    handled = []

    class Manager:
        ai = object()

        async def handle(self, message, text):
            handled.append((message.id, text))
    manager = Manager()
    real = chat.env.bot.get_cog
    monkeypatch.setattr(chat.env.bot, "get_cog", lambda name: manager if name == "ManagerAI" else real(name))
    chat.handled = handled
    return chat


def test_staff_mentions_anywhere(staff):
    c = staff
    send(c, c.message(1, "<@999> give Bob the raid kit", uid=1, ch=c.other, mentions=[ME]))   # admin
    assert c.handled == [(1, "give Bob the raid kit")] and c.calls == []
    send(c, c.message(2, "<@999> when is the wipe?", uid=2, ch=c.other, mentions=[ME]))       # support staff
    assert len(c.calls) == 1 and c.calls[0][-1]["content"] == "user2 wrote to you: Rusty when is the wipe?"
    assert c.replies[-1][0] == 2
    send(c, c.message(3, "<@999> hi", uid=7, ch=c.other, mentions=[ME]))                      # a player: no
    send(c, c.message(4, "no tag here", uid=1, ch=c.other))                                   # not tagged: no
    assert len(c.calls) == 1 and len(c.handled) == 1
    # AI chat channel: staff skip the cooldown
    send(c, c.message(5, "<@999> one", uid=2, mentions=[ME]))
    send(c, c.message(6, "<@999> two", uid=2, mentions=[ME]))
    assert len(c.calls) == 3
    # tickets and the management channels have their own AI
    send(c, c.message(7, "<@999> hi", uid=1, ch=NS(id=100, typing=c.other.typing), mentions=[ME]))
    c.env.bot.config = replace(c.env.bot.config, manager_ai_channel_ids=frozenset({601}))
    send(c, c.message(8, "<@999> hi", uid=1, ch=c.other, mentions=[ME]))
    assert len(c.handled) == 1
    # switched off
    c.env.bot.config = replace(c.env.bot.config, manager_ai_channel_ids=frozenset(), ai_staff_mentions=False)
    send(c, c.message(9, "<@999> hi", uid=1, ch=c.other, mentions=[ME]))
    assert len(c.handled) == 1


def test_admin_without_management_ai_gets_chat(staff, monkeypatch):
    c = staff
    real = c.env.tickets.bot.get_cog
    monkeypatch.setattr(c.env.bot, "get_cog", lambda name: None if name == "ManagerAI" else real(name))
    send(c, c.message(1, "<@999> hello", uid=1, ch=c.other, mentions=[ME]))
    assert c.handled == [] and len(c.calls) == 1


class _NoCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def test_ticket_ai_answers_staff_even_after_takeover(env, monkeypatch):  # noqa: F811
    t = env.tickets
    monkeypatch.setattr(type(env.bot), "user", property(lambda self: NS(id=999, display_name="RCE Bot")))
    env.db.update_ticket(env.ticket["id"], staff_joined=1, escalated=1)

    async def chat_json(messages):
        return '{"reply": "Bob can claim the Ak Kit again in 2 hours.", "escalate": true, "reason": "x", "close": true}'

    async def history(channel, ticket, images=None):
        return [("user", "[Staff] Mod: @AI when can he claim again?")]
    t.ai = NS(enabled=True, model="m", base_url="u", chat_json=chat_json)
    monkeypatch.setattr(t, "_ai_tools", lambda: [])
    monkeypatch.setattr(t, "_history", history)
    closed = []

    async def fake_close(*a):
        closed.append(a)
    monkeypatch.setattr(t, "_close", fake_close)
    env.channel.typing = lambda: _NoCtx()
    msg = NS(author=env.staff, guild=env.channel.guild, channel=env.channel, content="<@999> when can he claim?",
             mentions=[NS(id=999)])
    env.staff.bot = False
    env.staff.display_name = "Mod"
    tasks = []
    monkeypatch.setattr("cogs.tickets.asyncio.create_task", lambda coro: tasks.append(coro))
    asyncio.run(t.on_message(msg))
    assert len(tasks) == 1 and not any("taken over" in (p[0] or "") for p in env.posted)
    asyncio.run(tasks[0])
    assert env.posted[-1][0].endswith("Bob can claim the Ak Kit again in 2 hours.")
    assert closed == [] and len(env.posted) == 1                     # no close, no staff ping
    assert env.db.ticket_by_channel(100)["ai_replies"] == 0
    # without a tag, staff take over as before
    plain = NS(author=env.staff, guild=env.channel.guild, channel=env.channel, content="hi", mentions=[])
    env.db.update_ticket(env.ticket["id"], staff_joined=0)
    asyncio.run(t.on_message(plain))
    assert "taken over" in env.posted[-1][0]
