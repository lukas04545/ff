"""💣 Nuke leaderboard: who dropped the most nukes in a month, with one entry per 5 spent on nukes."""
import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from tests.test_economy import eco  # noqa: F401  (fixture)

DEC = int(datetime(2026, 12, 10, tzinfo=timezone.utc).timestamp())
NOV = int(datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp())


def drop(db, buyer, at):
    drop_id = db.create_nuke(buyer, "💣 Nuke", 100, 0, at + 3600)
    db._db.execute("UPDATE nuke_drops SET created_at = ? WHERE id = ?", (at, drop_id))
    db._db.commit()


def order(db, user, total, at, *, status="delivered", admin_key=0):
    db.add_store_order(token=uuid.uuid4().hex, kind="nuke", title="💣 Nuke", player="", user_id=user, total=total,
                       currency="USD", status=status, admin_key=admin_key, created_at=at, paid_at=at)


def test_month_bounds_and_recent_months():
    from cogs.economy import entries, month_bounds, recent_months
    key, start, end = month_bounds(None, now=DEC)
    assert key == "2026-12" and start == int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
    assert end == int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
    assert month_bounds("2026-02")[2] - month_bounds("2026-02")[1] == 28 * 86400
    assert recent_months(3, now=int(datetime(2027, 1, 5, tzinfo=timezone.utc).timestamp())) == \
        ["2027-01", "2026-12", "2026-11"]
    for bad in ("2026-13", "december", ""):
        if bad:
            try:
                month_bounds(bad)
            except ValueError as exc:
                assert "YYYY-MM" in str(exc)
            else:
                raise AssertionError(bad)
    assert [entries(x, 5) for x in (4.99, 5, 9.99, 10, 14.95, 25)] == [0, 1, 1, 2, 2, 5]
    assert entries(50, 0) == 0


def test_leaderboard_counts_drops_and_paid_spend_per_month(eco, monkeypatch):  # noqa: F811
    db, cog = eco.db, eco.cog
    for _ in range(3):
        drop(db, 7, DEC)
        order(db, 7, 4.0, DEC)                       # 3 nukes, 12 spent -> 2 entries
    drop(db, 8, DEC)
    order(db, 8, 25.0, DEC)                          # 1 nuke, 25 spent -> 5 entries
    drop(db, 9, DEC)
    order(db, 9, 30.0, DEC, admin_key=1)             # free with the admin key -> no entries
    order(db, 8, 10.0, DEC, status="failed")         # never paid -> doesn't count
    order(db, 8, 10.0, DEC, status="pending")
    drop(db, 7, NOV)
    order(db, 7, 100.0, NOV)                         # last month
    drop(db, 999, DEC)                               # the bot's own auto nuke
    monkeypatch.setattr(type(eco.bot), "user", property(lambda self: SimpleNamespace(id=999)))
    monkeypatch.setattr("cogs.economy.time.time", lambda: DEC)

    key, rows = cog.nuke_rows()
    assert key == "2026-12"
    assert [(r["user_id"], r["nukes"], r["spent"], r["entries"]) for r in rows] == \
        [(7, 3, 12.0, 2), (8, 1, 25.0, 5), (9, 1, 0.0, 0)]
    assert [(r["user_id"], r["nukes"], r["entries"]) for r in cog.nuke_rows("2026-11")[1]] == [(7, 1, 20)]

    embed = cog.nuke_embed()
    assert embed.title == "☢️  NUKE LEADERBOARD  ☢️"
    d = embed.description
    assert d.startswith("### 📅 DECEMBER 2026\n⏳ Resets <t:")
    assert "🥇 <@7>\n┗ 💣 **3 nukes** · 🎟️ 2 entries" in d and "🥈 <@8>\n┗ 💣 **1 nuke** · 🎟️ 5 entries" in d
    fields = {f.name: f.value for f in embed.fields}
    assert fields == {"💥 Nukes dropped": "**5**", "🎟️ Entries": "**7**", "👑 Top nuker": "<@7>"}
    assert embed.image.url == "attachment://nuke_leaderboard.jpg" and cog.nuke_file().filename == "nuke_leaderboard.jpg"
    assert "1 entry per" in embed.footer.text
    assert "🏁 Final standings" in cog.nuke_embed("2026-11").description

    small = cog.nuke_embed(size=1, viewer=9)         # the viewer's own place below the top
    assert small.description.splitlines()[-1] == "`# 3` <@9> – 💣 **1 nuke** · 🎟️ 0 entries *(you)*"

    import dataclasses
    monkeypatch.setattr(eco.bot, "config", dataclasses.replace(eco.bot.config, nuke_entry_amount=0.0))
    plain = cog.nuke_embed()
    assert "entr" not in plain.description and "entry per" not in plain.footer.text
    assert "🎟️ Entries" not in {f.name for f in plain.fields}


def test_nukes_top_command_answers_and_rejects_bad_month(eco):  # noqa: F811
    drop(eco.db, 7, int(datetime.now(timezone.utc).timestamp()))
    sent = []

    async def send_message(*args, **kw):
        sent.append((args, kw))
    it = SimpleNamespace(user=SimpleNamespace(id=7), response=SimpleNamespace(send_message=send_message))
    asyncio.run(eco.cog.nukes_top.callback(eco.cog, it))
    assert "🥇 <@7>" in sent[0][1]["embed"].description and sent[0][1]["file"].filename == "nuke_leaderboard.jpg"
    assert sent[0][1]["allowed_mentions"].users is False
    asyncio.run(eco.cog.nukes_top.callback(eco.cog, it, "soon"))
    assert "YYYY-MM" in sent[1][0][0] and sent[1][1]["ephemeral"]
    choices = asyncio.run(eco.cog._month_ac(it, ""))
    assert len(choices) == 12 and choices[0].value == datetime.now(timezone.utc).strftime("%Y-%m")


def test_live_panel_has_a_nukes_category(eco):  # noqa: F811
    from plugins.leaderboard_panels import CATEGORIES, LeaderboardPanels
    assert "nukes" in CATEGORIES
    drop(eco.db, 8, int(datetime.now(timezone.utc).timestamp()))
    panel = LeaderboardPanels.__new__(LeaderboardPanels)
    panel.bot = eco.bot
    panel.setting = {"size": 10, "minutes": 5}.get
    embed = panel.embed("nukes")
    assert "NUKE LEADERBOARD" in embed.title and "<@8>" in embed.description
    assert "live · updated" in embed.footer.text


def test_nuke_panels_refresh_when_a_nuke_drops(eco):  # noqa: F811
    from tests.test_economy import NukeChannel
    calls = []

    class Panels:
        async def refresh(self, only=None):
            calls.append(only)
    eco.bot.plugins = SimpleNamespace(running={"leaderboard_panels": Panels()}.get)
    asyncio.run(eco.cog.drop_nuke(7, "💣 Nuke", 100, 0, NukeChannel()))
    assert calls == ["nukes"]


def test_panel_refresh_only_touches_one_category(eco):  # noqa: F811
    from plugins.leaderboard_panels import LeaderboardPanels
    edited = []

    class Channel:
        def get_partial_message(self, mid):
            async def edit(**kw):
                edited.append((mid, [a.filename for a in kw.get("attachments", [])]))
            return SimpleNamespace(edit=edit)
    panel = LeaderboardPanels.__new__(LeaderboardPanels)
    panel.bot = SimpleNamespace(get_channel=lambda cid: Channel(), get_cog=eco.bot.get_cog, db=eco.db,
                                config=eco.bot.config)
    panel.setting = {"size": 10, "minutes": 5}.get
    store = {"panels": [{"channel_id": 1, "message_id": 10, "category": "points"},
                        {"channel_id": 1, "message_id": 11, "category": "nukes"}]}
    panel.data = SimpleNamespace(get=lambda k, d=None: store.get(k, d), set=store.__setitem__)
    assert asyncio.run(panel.refresh(only="nukes")) == 1 and edited == [(11, ["nuke_leaderboard.jpg"])]
    assert len(store["panels"]) == 2
