"""Tool calls the AI writes as text ("<｜｜DSML｜｜ calls>…") are run or removed – never posted as an answer."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from cogs.manager_ai import MAX_ROUNDS, ManagerAI
from support.deepseek import DeepSeekClient, DeepSeekError

LEAK = """<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="admin_website">
<｜｜DSML｜｜ parameter name="method" string="true">GET</｜｜DSML｜｜ parameter>
<｜｜DSML｜｜ parameter name="path" string="true">/api/plugins?brief=1</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>"""
TOOLS = [{"type": "function"}]


def client(*answers):
    """A real client whose API gives these answers in turn (the last one again and again)."""
    ai, left, asked = DeepSeekClient("k", model="m", base_url="http://x"), list(answers), []

    async def request(method, path, payload=None):
        asked.append(payload)
        content = left.pop(0) if len(left) > 1 else left[0]
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    ai._request = request
    ai.asked = asked
    return ai


def test_client_never_returns_tool_text():
    msgs = [{"role": "user", "content": "x"}]
    out = asyncio.run(client(LEAK).chat(msgs, tools=TOOLS))
    assert out["content"] == "" and out["tool_calls"][0]["function"]["name"] == "admin_website"
    out = asyncio.run(client("Let me look.\n" + LEAK).chat(msgs, json_mode=False))
    assert out["content"] == "Let me look." and not out["tool_calls"]
    for tools in (None, TOOLS):                                                    # cut off in the middle
        out = asyncio.run(client("One moment. " + LEAK[:120]).chat(msgs, tools=tools, json_mode=False))
        assert out["content"] == "One moment."
    with pytest.raises(DeepSeekError):
        asyncio.run(client(LEAK).chat(msgs, json_mode=False))
    plain = 'Use `invoke name="x"` in  your config\n'
    assert asyncio.run(client(plain).chat(msgs, json_mode=False))["content"] == plain


def run(ai, done=()):
    ran = []

    async def run_tool(name, args, message):
        ran.append((name, args))
        return {"ok": True}
    cog = NS(ai=ai, tools=lambda author: TOOLS, run_tool=run_tool)
    cog._ask = lambda messages, tools: ManagerAI._ask(cog, messages, tools)
    return asyncio.run(ManagerAI._run(cog, [{"role": "user", "content": "x"}], NS(author=None), list(done))), ran


def test_out_of_steps_gives_a_readable_answer():
    ai = client(LEAK)
    answer, ran = run(ai, ["🎁 kit VIP"])
    assert len(ran) == MAX_ROUNDS and ran[0] == ("admin_website", {"method": "GET", "path": "/api/plugins?brief=1"})
    assert "DSML" not in answer and "ran out of steps" in answer and "kit VIP" in answer
    assert "tools" not in ai.asked[-1] and "Don't call any more tools" in ai.asked[-1]["messages"][-1]["content"]
    answer, _ = run(client(*[LEAK] * MAX_ROUNDS, "The raffles are still in #events."))
    assert answer == "The raffles are still in #events."
