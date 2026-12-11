"""Skip night: players vote with a quick chat emote; 1/3 of the online players make it morning."""
import asyncio

from plugins import skip_night as sn
from rce.log_parser import ChatEvent
from support import emote_binds
from tests.test_plugins import pb, plug  # noqa: F401


def run(coro):
    return asyncio.run(coro)


def test_time_and_votes_needed():
    assert sn.parse_time('env.time: "21.43"') == 21.43 and sn.parse_time("env.time 7") == 7
    assert sn.parse_time("") is None and sn.parse_time("Unknown command") is None
    assert [sn.needed(n, "1/3") for n in (1, 2, 3, 4, 7, 9, 10)] == [1, 1, 1, 2, 3, 3, 4]
    assert sn.needed(0, "1/3") == 1 and sn.needed(10, "1/2") == 5 and sn.needed(10, "bad") == 4


def _setup(pb, monkeypatch, hour="22.5"):  # noqa: F811
    clock = {"hour": hour}

    async def command(cmd, **kw):
        pb.said.append(cmd)
        return f'env.time: "{clock["hour"]}"' if cmd == "env.time" else ""
    monkeypatch.setattr(pb.bot.rcon, "command", command)
    p = plug(pb, "skip_night", emote="Hurry up!", share="1/3", night_from=20, morning=8, vote_minutes=3,
             cooldown_minutes=3, announce=True)
    return p, clock


def test_a_third_of_the_players_skip_the_night(pb, monkeypatch):  # noqa: F811
    p, _ = _setup(pb, monkeypatch)
    pb.bot.online_players.update({n: {} for n in ("Bob", "Ann", "Cat", "Dan", "Eve", "Fay", "Gus")})   # 7 → 3 votes
    hurry = emote_binds.find("Hurry up!")[0]
    run(p.on_rce_chat(ChatEvent("GLOBAL", "bob", hurry, "")))
    assert any("Bob wants to skip the night – 1/3" in c for c in pb.said)
    run(p.on_rce_chat(ChatEvent("GLOBAL", "Bob", hurry, "")))                       # twice counts once
    assert any("already voted – 1/3" in c for c in pb.said)
    run(p.on_rce_chat(ChatEvent("GLOBAL", "Ann", emote_binds.find("Hello")[0], "")))   # another emote: no vote
    run(p.on_rce_chat(ChatEvent("GLOBAL", "Ann", hurry, "")))
    assert "env.time 8" not in pb.said
    run(p.on_rce_chat(ChatEvent("GLOBAL", "Cat", hurry, "")))
    assert "env.time 8" in pb.said and any("Night skipped – 3/3" in c for c in pb.said)
    assert p.status()["Nights skipped"] == 1 and not p.votes


def test_daytime_failed_vote_and_cooldown(pb, monkeypatch):  # noqa: F811
    p, clock = _setup(pb, monkeypatch, hour="13.0")
    pb.bot.online_players.update({n: {} for n in ("Bob", "Ann", "Cat", "Dan")})        # 4 → 2 votes
    assert run(p.vote("Bob")) == "day" and any("daytime" in c for c in pb.said)
    clock["hour"] = "2.0"                                                             # after midnight is night too
    assert run(p.vote("Bob")) == "counted"
    p.ends = 1                                                                        # the vote ran out
    run(p.watch.coro(p))
    assert any("Not enough votes" in c and "1/2" in c for c in pb.said) and not p.votes
    assert run(p.vote("Ann")) == "cooldown"
    p.blocked_until = 0
    assert run(p.vote("Ann")) == "counted" and run(p.vote("Dan")) == "skipped"


def test_night_is_announced_once(pb, monkeypatch):  # noqa: F811
    p, clock = _setup(pb, monkeypatch, hour="19.5")
    pb.bot.online_players.update({"Bob": {}})
    run(p.watch.coro(p))
    clock["hour"] = "20.1"
    run(p.watch.coro(p))
    run(p.watch.coro(p))
    said = [c for c in pb.said if "Night! Use the emote Hurry up!" in c]
    assert len(said) == 1 and "1/3 of the players" in said[0]


def test_emote_is_reserved_and_checked(pb):  # noqa: F811
    p = plug(pb, "skip_night", emote="nonsense words", share="1/3", night_from=20, morning=8)
    assert any("not a quick chat emote" in x for x in p.problems())
    p = plug(pb, "skip_night", emote="Hurry up!", share="1/3", night_from=20, morning=8)
    assert p.problems() == [] and p.reserved_emotes() == {emote_binds.find("Hurry up!")[0]}
