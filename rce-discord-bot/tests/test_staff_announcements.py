"""Staff announcements: hired / left / promoted / demoted posts from role changes."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from cogs.staff_announcements import DOWN, HIRED, LEFT, MOVED, UP, StaffAnnouncements, classify
from tests.test_kit_requests import env  # noqa: F401

MOD, ADMIN, HELPER, OTHER = (NS(id=i, position=p, mention=f"<@&{i}>") for i, p in ((42, 20, ), (1, 30), (43, 20),
                                                                                    (77, 50)))


def test_classify():
    assert classify([], [MOD]) == HIRED and classify([MOD], []) == LEFT
    assert classify([MOD], [ADMIN]) == UP and classify([ADMIN], [MOD]) == DOWN
    assert classify([MOD], [HELPER]) == MOVED and classify([MOD], [MOD]) is None and classify([], []) is None


@pytest.fixture
def ann(env):  # noqa: F811
    posted = []

    async def send(content=None, embed=None, allowed_mentions=None):
        posted.append((content, embed, allowed_mentions))
    channel = NS(id=900, send=send)
    guild = NS(id=1, get_channel=lambda cid: channel if cid == 900 else None)
    env.bot.config = replace(env.bot.config, staff_announce_channel_id=900, staff_announce_role_ids=frozenset(),
                             staff_announce_ping=True)
    cog = StaffAnnouncements(env.bot)

    def member(*roles, bot=False):
        return NS(id=55, bot=bot, guild=guild, roles=[OTHER, *roles], mention="<@55>", display_name="Spoofy",
                  display_avatar=NS(url="https://cdn/a.png"))
    return NS(cog=cog, env=env, posted=posted, member=member)


def run(a, before, after):
    asyncio.run(a.cog.on_member_update(before, after))


def test_posts(ann):
    a = ann
    assert a.cog.staff_role_ids() >= {42, 1}                     # default: support + admin roles
    run(a, a.member(), a.member(MOD))
    content, embed, allowed = a.posted[-1]
    assert embed.title == "🎉 New on the team" and "<@&42>" in embed.description and content == "<@55>"
    assert allowed.everyone is False and allowed.roles is False and [u.id for u in allowed.users] == [55]
    run(a, a.member(MOD), a.member(ADMIN))
    assert a.posted[-1][1].title == "⬆️ Promoted"
    run(a, a.member(ADMIN), a.member(MOD))
    content, embed, allowed = a.posted[-1]
    assert embed.title == "⬇️ Demoted" and content is None and allowed.users is False     # no ping
    run(a, a.member(MOD), a.member())
    assert a.posted[-1][1].title == "👋 Left the team" and a.posted[-1][0] is None
    run(a, a.member(), a.member())                               # no staff change: nothing
    run(a, a.member(), a.member(MOD, bot=True))                  # bots: nothing
    assert len(a.posted) == 4
    asyncio.run(a.cog.on_member_remove(a.member(MOD)))          # left the Discord as staff
    assert a.posted[-1][1].title == "👋 Left the team" and len(a.posted) == 5
    asyncio.run(a.cog.on_member_remove(a.member()))
    assert len(a.posted) == 5


def test_own_roles_no_ping_and_off(ann):
    a = ann
    a.env.bot.config = replace(a.env.bot.config, staff_announce_role_ids=frozenset({43}), staff_announce_ping=False)
    run(a, a.member(), a.member(MOD))                            # 42 isn't staff with own roles
    assert a.posted == []
    run(a, a.member(), a.member(HELPER))
    assert a.posted[-1][0] is None and a.posted[-1][1].title == "🎉 New on the team"
    a.env.bot.config = replace(a.env.bot.config, staff_announce_channel_id=None)
    run(a, a.member(HELPER), a.member())
    assert len(a.posted) == 1
    from config import required_intents
    a.env.bot.config = replace(a.env.bot.config, staff_announce_channel_id=900)
    assert any("Staff announcements" in x for x in required_intents(a.env.bot.config)["members"])
