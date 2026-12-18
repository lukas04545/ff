"""The control panel's 🧠 Management AI chat: owners talk to the management AI in the browser – risky actions wait
for their ✅, they're never the bot owner, and on hosted servers it's only there where the host switched it on."""
import asyncio
from types import SimpleNamespace as NS

from tests.test_manager_ai import _call, env, mgr  # noqa: F401
from tests.test_web import H, bot, run  # noqa: F401


def test_panel_request_asks_in_the_browser_and_is_no_master(mgr, monkeypatch):  # noqa: F811
    from cogs.manager_ai import ManagerAI
    script, users = [], []

    async def chat(messages, **kw):
        users.extend(m["content"] for m in messages if m["role"] == "user")
        assert "Master" not in messages[0]["content"]
        return script.pop(0) if script else {"content": "Done.", "tool_calls": []}
    monkeypatch.setattr(ManagerAI, "ai", property(lambda self: NS(chat=chat)))
    asked = []

    async def no(text):
        asked.append(text)
        return False
    script += [{"content": "", "tool_calls": [_call("run_console_command", command="env.time 12")]},
               {"content": "Cancelled.", "tool_calls": []}]
    out = asyncio.run(mgr.cog.run_for_panel("anna", "set the time to noon", [], no))
    assert out["ok"] and "env.time 12" not in mgr.sent and asked and "env.time 12" in asked[0]
    assert out["done"][0].startswith("✖️ cancelled") and users[-1].startswith("anna (control panel): ")

    async def yes(text):
        return True
    script += [{"content": "", "tool_calls": [_call("run_console_command", command="env.time 12")]},
               {"content": "Time set.", "tool_calls": []}]
    out = asyncio.run(mgr.cog.run_for_panel("anna", "set the time to noon", [{"role": "user", "content": "hi"}], yes))
    assert out["answer"] == "Time set." and "env.time 12" in mgr.sent
    from cogs.manager_ai import _PanelUser
    names = [t["function"]["name"] for t in mgr.cog.tools(_PanelUser("anna"))]
    assert not any("role" in n and ("give" in n or "take" in n) for n in names)        # no role powers
    script += [{"content": "", "tool_calls": [_call("run_console_command", command="quit")]},
               {"content": "Blocked.", "tool_calls": []}]
    asyncio.run(mgr.cog.run_for_panel("anna", "stop the server", [], yes))
    assert "quit" not in mgr.sent                                                    # hard limits stay


def test_chat_api_confirm_cancel_and_access(bot, monkeypatch):  # noqa: F811
    from cogs.manager_ai import ManagerAI
    monkeypatch.setattr(ManagerAI, "ai", property(lambda self: NS(chat=None)))
    seen = []

    async def scenario(c):
        cog = ManagerAI(bot)
        await bot.add_cog(cog)

        async def fake(user, text, history, ask, **kw):
            seen.append((user, text, history))
            ok = await ask("Run the console command `env.time 12`?")
            return {"ok": True, "answer": "Time set." if ok else "Left it.", "done": ["✅ env.time 12"] if ok else []}
        cog.run_for_panel = fake
        await c.post("/api/login", json={"password": "secret123"}, headers=H)
        assert (await (await c.get("/api/me")).json())["ai_chat"] is True
        st = await (await c.get("/api/ai-chat")).json()
        assert st["available"] and st["history"] == [] and not st["running"] and st["chats"] == []
        assert (await c.post("/api/ai-chat", json={"message": "noon"})).status == 403          # CSRF header
        assert (await c.post("/api/ai-chat", json={"message": " "}, headers=H)).status == 400
        r = await (await c.post("/api/ai-chat", json={"message": "make it noon"}, headers=H)).json()
        assert r["running"] and r["history"][0]["content"] == "make it noon" and r["chat"]
        chat = r["chat"]
        q = f"/api/ai-chat?chat={chat}"
        assert (await c.post("/api/ai-chat", json={"message": "again", "chat": chat},
                             headers=H)).status == 400                                  # one at a time per chat
        for _ in range(50):
            st = await (await c.get(q)).json()
            if st["pending"]:
                break
            await asyncio.sleep(0.02)
        assert "env.time 12" in st["pending"]["text"]
        assert (await c.post("/api/ai-chat/confirm", json={"id": 999, "ok": True}, headers=H)).status == 409
        assert (await c.post("/api/ai-chat/confirm", json={"id": st["pending"]["id"], "ok": True},
                             headers=H)).status == 200
        for _ in range(50):
            st = await (await c.get(q)).json()
            if not st["running"]:
                break
            await asyncio.sleep(0.02)
        assert st["history"][-1] == {"role": "assistant", "content": "Time set.", "done": ["✅ env.time 12"]}
        assert seen[0][0] == "owner" and seen[0][2] == []
        await c.post("/api/ai-chat", json={"message": "second", "chat": chat}, headers=H)   # earlier messages go along
        for _ in range(50):
            st = await (await c.get(q)).json()
            if st["pending"]:
                break
            await asyncio.sleep(0.02)
        await c.post("/api/ai-chat/confirm", json={"id": st["pending"]["id"], "ok": False}, headers=H)
        for _ in range(50):
            st = await (await c.get(q)).json()
            if not st["running"]:
                break
            await asyncio.sleep(0.02)
        assert st["history"][-1]["content"] == "Left it." and len(seen[1][2]) == 2
        await c.post("/api/ai-chat/clear", headers=H)
        assert (await (await c.get(q)).json())["history"] == []
        # panel admins (not owners) don't get it – the AI works with the panel's owner rights
        await c.post("/api/users", json={"username": "bob", "password": "bobpassword1", "role": "admin"}, headers=H)
        await c.post("/api/logout", headers=H)
        await c.post("/api/login", json={"username": "bob", "password": "bobpassword1"}, headers=H)
        assert (await c.get("/api/ai-chat")).status == 403
        assert (await c.post("/api/ai-chat", json={"message": "x"}, headers=H)).status == 403
    run(bot, scenario)
    from web.server import WebInterface
    assert WebInterface.ai_blocked("POST", "/api/ai-chat") and WebInterface.ai_blocked("GET", "/api/ai-chat")


def test_several_chats_like_chatgpt(bot, monkeypatch):  # noqa: F811
    from cogs.manager_ai import ManagerAI
    from web.ai_chat import PanelChat, title_of
    monkeypatch.setattr(ManagerAI, "ai", property(lambda self: NS(chat=None)))
    seen = []

    async def scenario(c):
        cog = ManagerAI(bot)
        await bot.add_cog(cog)

        async def fake(user, text, history, ask, **kw):
            seen.append((text, [m["content"] for m in history]))
            return {"ok": True, "answer": f"re: {text}", "done": []}
        cog.run_for_panel = fake
        await c.post("/api/login", json={"password": "secret123"}, headers=H)

        async def wait(chat):
            for _ in range(50):
                st = await (await c.get(f"/api/ai-chat?chat={chat}")).json()
                if not st["running"]:
                    return st
                await asyncio.sleep(0.02)
        a = (await (await c.post("/api/ai-chat", json={"message": "make a kit Starter with a stone pickaxe and 500 wood please"},
                                 headers=H)).json())["chat"]
        b = (await (await c.post("/api/ai-chat", json={"message": "list the zones"}, headers=H)).json())["chat"]
        assert a != b                                                    # two chats working at the same time
        await wait(a)
        await wait(b)
        await c.post("/api/ai-chat", json={"message": "and a Pro kit", "chat": a}, headers=H)
        st = await wait(a)
        assert [m["content"] for m in st["history"]][-2:] == ["and a Pro kit", "re: and a Pro kit"]
        assert seen[-1][1] == ["make a kit Starter with a stone pickaxe and 500 wood please",
                               "re: make a kit Starter with a stone pickaxe and 500 wood please"]   # only chat a
        assert [x["id"] for x in st["chats"]] == [a, b]                   # the latest first
        assert st["title"].startswith("make a kit Starter") and st["title"].endswith("…")
        assert (await c.post("/api/ai-chat/rename", json={"chat": b, "title": "Zones"}, headers=H)).status == 200
        assert (await c.post("/api/ai-chat", json={"message": "x", "chat": "nope"}, headers=H)).status == 400
        # kept in the database: a fresh chat store (= after a restart) still has both
        again = PanelChat(bot)
        assert {x["title"] for x in again.state("owner")["chats"]} == {st["title"], "Zones"}
        assert again.state("owner", b)["history"][-1]["content"] == "re: list the zones"
        assert (await c.post("/api/ai-chat/clear", json={"chat": b}, headers=H)).status == 200
        assert [x["id"] for x in (await (await c.get("/api/ai-chat")).json())["chats"]] == [a]
        assert PanelChat(bot).state("owner", b)["chat"] is None
    run(bot, scenario)
    assert title_of("  hi   there ") == "hi there"


def test_hosted_only_where_the_host_switched_it_on(bot, monkeypatch):  # noqa: F811
    from cogs.manager_ai import ManagerAI
    monkeypatch.setenv("RCE_SAAS", "1")
    monkeypatch.setenv("SAAS_OWNER_AI_KEY", "platform-key")
    monkeypatch.setenv("SAAS_MANAGER_AI", "0")

    async def scenario(c):
        await bot.add_cog(ManagerAI(bot))
        await c.post("/api/login", json={"password": "secret123"}, headers=H)
        assert (await (await c.get("/api/me")).json())["ai_chat"] is False
        st = await (await c.get("/api/ai-chat")).json()
        assert not st["available"] and "isn't switched on" in st["why_not"]
        r = await c.post("/api/ai-chat", json={"message": "hi"}, headers=H)
        assert r.status == 400 and "isn't switched on" in (await r.json())["error"]
        monkeypatch.setenv("SAAS_MANAGER_AI", "1")
        assert (await (await c.get("/api/me")).json())["ai_chat"] is True
    run(bot, scenario)


KIT_FILE = """kit add "comp kit" "gears" 50 1 Main
kit add "comp kit" "metalpipe" 50 1 Main
kit add "comp kit" "gears" 50 1 Main

kit add "vip" "rifle.ak" 5 1 Belt
kit add "vip" "metal.facemask" 1 1 Wear
kit add "vip" "nonsense.item" 1 1 Main
kit add "starter" "wood" 100 1 Main
this line is something else
"""


def test_kit_command_files_are_parsed():
    from cogs.manager_ai import files_prompt, parse_kit_commands
    entries, problems = parse_kit_commands(KIT_FILE)
    assert [(e["kit"], e["item"], e["amount"], e["container"]) for e in entries][:2] == [
        ("comp kit", "gears", 50, "Main"), ("comp kit", "metalpipe", 50, "Main")]
    assert len(entries) == 7 and problems == ["line 9: not a kit add command"]       # duplicates stay (stacks)
    big = files_prompt({"1": {"name": "kits.txt", "text": KIT_FILE * 2000}})
    assert "first lines only" in big and len(big) < 7000
    assert files_prompt({"1": {"name": "a.txt", "text": "hello"}}).endswith("hello")


def test_import_kit_file_in_one_go_after_one_confirm(mgr, monkeypatch):  # noqa: F811
    from cogs.manager_ai import ManagerAI
    script, seen = [], []

    async def chat(messages, **kw):
        seen.append([dict(m) for m in messages])
        return script.pop(0) if script else {"content": "Done.", "tool_calls": []}
    monkeypatch.setattr(ManagerAI, "ai", property(lambda self: NS(chat=chat)))
    asked = []

    async def yes(text):
        asked.append(text)
        return True
    script += [{"content": "", "tool_calls": [_call("import_kit_commands", file="1")]},
               {"content": "Imported.", "tool_calls": []}]
    out = asyncio.run(mgr.cog.run_for_panel("anna", "add these kits", [], yes,
                                            files=[{"name": "kits.txt", "text": KIT_FILE}]))
    assert out["ok"] and "kits.txt" in seen[0][-1]["content"] and 'kit add "vip"' in seen[0][-1]["content"]
    assert len(asked) == 1 and "Import 2 in-game kit(s)" in asked[0] and "already exist: starter" in asked[0]          # starter exists
    assert "nonsense.item" in asked[0]
    adds = [c for c in mgr.sent if c.startswith("kit add")]
    assert len(adds) == 5 and adds[0] == 'kit add "comp kit" "gears" "50" "1" "Main"'
    assert not any('"starter"' in c.lower() or "nonsense" in c for c in adds)
    assert any("kit(s) imported" in d for d in out["done"])
    names = [t["function"]["name"] for t in mgr.cog.tools(NS(id=9, files={"1": {}}))]
    assert "import_kit_commands" in names and "import_kit_commands" not in [
        t["function"]["name"] for t in mgr.cog.tools(NS(id=9))]                     # only with a file attached

    async def no(text):
        return False
    mgr.sent.clear()
    script += [{"content": "", "tool_calls": [_call("import_kit_commands", file="1")]},
               {"content": "Left it.", "tool_calls": []}]
    asyncio.run(mgr.cog.run_for_panel("anna", "add these kits", [], no, files=[{"name": "k.txt", "text": KIT_FILE}]))
    assert not any(c.startswith("kit add") for c in mgr.sent)


def test_chat_api_takes_files_and_pictures(bot, monkeypatch):  # noqa: F811
    import base64
    import io

    from PIL import Image

    from cogs.manager_ai import ManagerAI
    monkeypatch.setattr(ManagerAI, "ai", property(lambda self: NS(chat=None)))
    got = []
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 50, 50)).save(buf, "PNG")
    png = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    async def scenario(c):
        cog = ManagerAI(bot)
        await bot.add_cog(cog)

        async def fake(user, text, history, ask, *, files=None, images=None):
            got.append((text, files, images))
            return {"ok": True, "answer": "Seen."}
        cog.run_for_panel = fake
        await c.post("/api/login", json={"password": "secret123"}, headers=H)
        files = [{"kind": "text", "name": "kits.txt", "text": KIT_FILE}, {"kind": "picture", "name": "a.png", "data": png}]
        r = await (await c.post("/api/ai-chat", json={"message": "", "files": files}, headers=H)).json()
        assert r["history"][0]["done"] == ["📎 kits.txt", "📎 a.png"]
        for _ in range(50):
            if got:
                break
            await asyncio.sleep(0.02)
        text, f, imgs = got[0]
        assert text == "Have a look at the attached file(s)." and f == [{"name": "kits.txt", "text": KIT_FILE}]
        assert imgs[0][0] == "[Picture 1: a.png]" and imgs[0][1].startswith("data:image/jpeg;base64,")
        for _ in range(50):
            if not (await (await c.get("/api/ai-chat")).json())["running"]:
                break
            await asyncio.sleep(0.02)
        bad = [{"kind": "picture", "name": "x.svg", "data": "data:image/svg+xml;base64,PHN2Zz4="}]
        assert (await c.post("/api/ai-chat", json={"message": "x", "files": bad}, headers=H)).status == 400
        huge = [{"kind": "text", "name": "big.txt", "text": "a" * 300_001}]
        r = await c.post("/api/ai-chat", json={"message": "x", "files": huge}, headers=H)
        assert r.status == 400 and "too big" in (await r.json())["error"]
        many = [{"kind": "text", "name": f"{i}.txt", "text": "x"} for i in range(6)]
        assert (await c.post("/api/ai-chat", json={"message": "x", "files": many}, headers=H)).status == 400
    run(bot, scenario)
