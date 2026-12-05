"""Management AI: console loops – one ✅ for the whole loop, runs in the background, ⏹ Stop, hard limits stay."""
import asyncio
from dataclasses import replace

import pytest

from tests.test_kit_requests import env  # noqa: F401
from tests.test_manager_ai import mgr  # noqa: F401


@pytest.fixture
def loops(mgr, monkeypatch):  # noqa: F811
    monkeypatch.setattr(type(mgr.bot.rcon), "connected", property(lambda self: True))
    real_wait_for = asyncio.wait_for

    async def quick_wait_for(aw, timeout):                    # no real waiting between runs
        return await real_wait_for(aw, timeout=0.01)
    monkeypatch.setattr(asyncio, "wait_for", quick_wait_for)
    asked = []

    async def confirm(message, text):
        asked.append(text)
        return True
    monkeypatch.setattr(mgr.cog, "confirm", confirm)
    mgr.asked = asked
    return mgr


def test_loop_runs_all_times_with_one_confirm(loops):
    m = loops
    msg = m.message("hurt him 15 times")

    async def main():
        r = await m.cog.run_tool("run_console_loop", {"commands": ["hurt \"Ryvex\" 5", "say round {i}"],
                                                      "times": 15, "every_seconds": 2}, msg)
        assert r["ok"] and r["loop_id"] == 1
        for _ in range(200):
            if not m.cog._loops:
                break
            await asyncio.sleep(0.01)
    asyncio.run(main())
    assert len(m.asked) == 1 and "**15×**, every 2 s" in m.asked[0]
    assert m.sent.count('hurt "Ryvex" 5') == 15 and "say round 1" in m.sent and "say round 15" in m.sent
    assert "Loop #1" in m.channel_msgs[0]


def test_stop_and_limits(loops):
    m = loops
    msg = m.message("x")

    async def main():
        r = await m.cog.run_tool("run_console_loop", {"commands": ["heal Bob"], "times": 200,
                                                      "every_seconds": 1}, msg)
        await asyncio.sleep(0.05)
        listed = await m.cog.run_tool("list_console_loops", {}, msg)
        assert listed["loops"][0]["loop_id"] == r["loop_id"]
        stopped = await m.cog.run_tool("stop_console_loops", {}, msg)
        assert stopped["stopped"] == [r["loop_id"]]
        for _ in range(100):
            if not m.cog._loops:
                break
            await asyncio.sleep(0.01)
        assert not m.cog._loops
    asyncio.run(main())
    assert 0 < m.sent.count("heal Bob") < 200
    run = lambda args: asyncio.run(m.cog.run_tool("run_console_loop", args, msg))      # noqa: E731
    assert "blocked" in run({"commands": ["quit"], "times": 2})["error"]
    assert "blocked" in run({"commands": ["entity.deleteentity vendingmachine.deployed"], "times": 2})["error"]
    assert "times" in run({"commands": ["say hi"], "times": 500})["error"]
    assert "At most" in run({"commands": ["a", "b", "c", "d", "e", "f"], "times": 2})["error"]
    assert len(m.asked) == 1                                       # refused loops never ask
    m.bot.config = replace(m.bot.config, manager_ai_console=False)
    assert all(t["function"]["name"] != "run_console_loop" for t in m.cog.tools())


def test_prompt_says_obey_and_loop(loops):
    prompt = loops.cog._prompt()
    assert "don't refuse" in prompt and "run_console_loop" in prompt and '"{i}"' in prompt


def test_prompt_has_the_command_list(loops):
    m = loops
    m.bot.config = replace(m.bot.config, item_give_template='inventory.giveto "{name}" "{item}" {amount} custom')
    prompt = m.cog._prompt()
    for cmd in ('server.printpos "{name}"', "entity.spawn {entity} {x},{y},{z}", "minicopter.entity",
                'global.teleportpos ({x},{y},{z}) "{name}"', 'global.killplayer "{name}"', "zones.createcustomzone",
                "relationshipmanager.teaminfoall", "kit givetoplayer", '{amount} custom', "banid", "env.time"):
        assert cmd in prompt, cmd
    msg = m.message("kill him")
    r = asyncio.run(m.cog.run_tool("run_console_command", {"command": 'global.killplayer "Jones_Ewan"'}, msg))
    assert r["ok"] and m.sent[-1] == 'global.killplayer "Jones_Ewan"'          # an admin order, with ✅
    r = asyncio.run(m.cog.run_tool("run_console_command", {"command": "entity.deleteentity vendingmachine.deployed"},
                                   msg))
    assert not r["ok"] and "blocked" in r["error"]
    m.bot.config = replace(m.bot.config, manager_ai_console=False)
    assert "server.printpos" not in m.cog._prompt()
