"""The playground bot's website: under the panel's secret address, the panel's login, talks to it over the bridge."""
from tests.test_web import H, bot, run  # noqa: F401


class FakeBridge:
    peer_url = "http://127.0.0.1:1"

    def __init__(self):
        self.asked = []

    async def ask(self, action, data=None):
        self.asked.append((action, data))
        if action == "modules":
            return {"bot": "Lab#1", "modules": [{"name": "levels", "enabled": True, "loaded": True, "always_on": False,
                                                 "description": "XP", "defaults": {"no_xp_role_ids": []},
                                                 "settings": {"no_xp_role_ids": [123456789012345678]}}]}
        if action == "module_set":
            from cogs.bridge_link import import_bridge
            if data["key"] == "nope":
                raise import_bridge().BridgeError("Unknown setting.")
            return {"name": data["name"], "key": data["key"], "value": [int(x) for x in data["value"]]}
        if action == "module_toggle":
            return {"name": data["name"], "enabled": data["enabled"], "loaded": data["enabled"], "ok": True}
        return {"guilds": []}


def test_playground_site_and_api(bot):  # noqa: F811
    async def scenario(c):
        assert (await c.get("/api/playground")).status in (401, 404)          # no login, no panel address
        await c.post("/api/login", json={"password": "secret123"}, headers=H)
        me = await (await c.get("/api/me")).json()
        base = me["panel_path"]
        assert me["playground"] is False
        assert (await (await c.get("/api/playground")).json()) == {"connected": False, "modules": []}
        r = await c.post("/api/playground/modules/levels/toggle", json={"enabled": True}, headers=H)
        assert r.status == 409 and "isn't connected" in (await r.json())["error"]

        page = await c.get(f"{base}/playground")
        text = await page.text()
        assert page.status == 200 and "Playground bot" in text and f'data-panel="{base}"' in text
        assert "script-src 'self'" in page.headers["Content-Security-Policy"]
        assert "/static/playground.js?v=" in text and "{{PANEL}}" not in text
        assert (await c.get("/static/playground.js")).status == 200

        fake = FakeBridge()
        bot.bridge = fake
        assert (await (await c.get("/api/me")).json())["playground"] is True
        data = await (await c.get("/api/playground")).json()
        assert data["connected"] and data["bot"] == "Lab#1"
        assert data["modules"][0]["settings"]["no_xp_role_ids"] == ["123456789012345678"]    # IDs as text for JS
        assert (await c.post("/api/playground/modules/levels/toggle", json={"enabled": True})).status == 403  # CSRF
        r = await c.post("/api/playground/modules/levels/toggle", json={"enabled": "yes"}, headers=H)
        assert r.status == 400
        r = await c.post("/api/playground/modules/levels/toggle", json={"enabled": False}, headers=H)
        assert (await r.json())["enabled"] is False and fake.asked[-1] == ("module_toggle", {"name": "levels",
                                                                                           "enabled": False})
        r = await c.post("/api/playground/modules/levels/set", json={"key": "no_xp_role_ids",
                                                                     "value": ["123456789012345678"]}, headers=H)
        assert (await r.json())["value"] == ["123456789012345678"]
        r = await c.post("/api/playground/modules/levels/set", json={"key": "nope", "value": 1}, headers=H)
        assert r.status == 502 and "Unknown setting" in (await r.json())["error"]
        assert (await c.post("/api/playground/modules/Bad-Name/set", json={}, headers=H)).status == 404

        c.session.cookie_jar.clear()
        assert (await c.get("/api/playground")).status in (401, 404)          # signed out: nothing
        bot.bridge = None
    run(bot, scenario)


def test_management_ai_may_only_look():
    from web.server import WebInterface
    assert WebInterface.ai_blocked("GET", "/api/playground") is None
    assert WebInterface.ai_blocked("POST", "/api/playground/modules/levels/set")
    assert WebInterface.ai_blocked("POST", "/api/playground/modules/levels/toggle")
