"""The playground bot as a free extra per hosted server – switched only by owners in the owner panel."""
import asyncio
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from control_plane import playground, provisioning
from tests.test_control_plane import TOKEN, TOKEN2, cp, csrf_of, customer, paid  # noqa: F401
from tests.test_owner_web import _owner

TOKEN3 = "MTAz" + "C" * 22 + ".Jklmno." + "x" * 30


def _server(cp):  # noqa: F811
    cid = customer(cp)
    paid(cp, cid)
    s = provisioning.provision_server(cp.db, cp.box, cp.settings, cid, "Main", actor="t")
    provisioning.set_bot_token(cp.db, cp.box, s["id"], TOKEN, actor="t")
    return s["id"]


def test_token_rules_and_switch(cp):  # noqa: F811
    sid = _server(cp)
    with pytest.raises(playground.PlaygroundError, match="token first"):
        playground.set_enabled(cp.db, sid, True, actor="t")
    with pytest.raises(playground.PlaygroundError, match="doesn't look like"):
        playground.set_token(cp.db, cp.box, cp.settings, sid, "nope", actor="t")
    with pytest.raises(playground.PlaygroundError, match="belongs to an RCE bot"):
        playground.set_token(cp.db, cp.box, cp.settings, sid, TOKEN, actor="t")
    playground.set_token(cp.db, cp.box, cp.settings, sid, TOKEN2, actor="t")
    assert TOKEN2 not in (playground.row(cp.db, sid)["ciphertext"] or "")
    assert playground.token(cp.db, cp.box, sid) == TOKEN2
    assert playground.info(cp.db, sid) == {"enabled": False, "has_token": True}
    playground.set_enabled(cp.db, sid, True, actor="t")
    assert playground.active(cp.db, sid)
    playground.remove_token(cp.db, sid, actor="t")
    assert playground.info(cp.db, sid) == {"enabled": False, "has_token": False}


def test_rce_bot_gets_the_bridge_only_while_its_playground_is_on(cp):  # noqa: F811
    sid = _server(cp)
    env = provisioning.environment(cp.db, cp.box, cp.settings, sid)
    assert env["SAAS_BRIDGE"] == "0" and env["BRIDGE_SECRET"] == ""
    playground.set_token(cp.db, cp.box, cp.settings, sid, TOKEN2, actor="t")
    playground.set_enabled(cp.db, sid, True, actor="t")
    env = provisioning.environment(cp.db, cp.box, cp.settings, sid)
    rce, play = playground.ports(sid)
    assert env["SAAS_BRIDGE"] == "1" and len(env["BRIDGE_SECRET"]) == 64 and env["BRIDGE_HOST"] == "127.0.0.1"
    assert env["BRIDGE_PORT"] == str(rce) and env["BRIDGE_PEER_URL"] == f"http://127.0.0.1:{play}"
    penv = playground.environment(cp.db, cp.box, cp.settings, sid)
    assert penv["DISCORD_TOKEN"] == TOKEN2 and penv["BRIDGE_SECRET"] == env["BRIDGE_SECRET"]
    assert penv["BRIDGE_PORT"] == str(play) and penv["BRIDGE_PEER_URL"] == f"http://127.0.0.1:{rce}"
    assert "DB_KEY" not in penv and "SAAS_HEALTH_TOKEN" not in penv and TOKEN not in penv.values()


def test_reconcile_runs_it_only_while_on_and_wanted(cp, tmp_path, monkeypatch):  # noqa: F811
    code = tmp_path / "pg"
    code.mkdir()
    (code / "bot.py").write_text("import os, time\nprint('playground up', os.environ['PLAYGROUND_HOME'], flush=True)\n"
                                 "time.sleep(60)\n")
    monkeypatch.setattr(playground, "code_dir", lambda settings: code)
    sid = _server(cp)
    playground.set_token(cp.db, cp.box, cp.settings, sid, TOKEN2, actor="t")
    pgs = playground.Playgrounds(cp.db, cp.box, cp.settings)

    async def scenario():
        await pgs.reconcile({sid})
        assert pgs.status(sid)["state"] == "stopped"          # token set, but switched off
        playground.set_enabled(cp.db, sid, True, actor="t")
        await pgs.reconcile(set())
        assert pgs.status(sid)["state"] == "stopped"          # server itself doesn't run
        await pgs.reconcile({sid})
        assert pgs.status(sid)["state"] == "running"
        for _ in range(50):
            if pgs.status(sid)["tail"]:
                break
            await asyncio.sleep(0.1)
        assert "playground up" in pgs.status(sid)["tail"][0]
        playground.set_enabled(cp.db, sid, False, actor="t")
        await pgs.reconcile({sid})
        assert pgs.status(sid)["state"] == "stopped"
        await pgs.stop_all()
    asyncio.run(scenario())


def test_owner_panel_page_and_actions(cp):  # noqa: F811
    from web.totp import code_at

    from control_plane.web import build_owner
    secret = _owner(cp)
    sid = _server(cp)
    calls = []

    async def changed():
        calls.append(1)

    async def scenario():
        c = TestClient(TestServer(build_owner(cp.db, cp.box, cp.settings, changed)))
        await c.start_server()
        try:
            assert (await c.get("/playground", allow_redirects=False)).status == 303     # owners only
            await c.post("/login", data={"username": "boss", "password": "owner-password-123",
                                         "code": code_at(secret, int(time.time() // 30))})
            page = await (await c.get("/playground")).text()
            assert "Playground bot" in page and "#" + str(sid) in page and "Switch on" not in page
            t = csrf_of(page)
            r = await c.post(f"/servers/{sid}/playground/token", data={"csrf": t, "token": TOKEN})
            assert "belongs to an RCE bot" in await r.text()
            r = await c.post(f"/servers/{sid}/playground/token", data={"csrf": t, "token": TOKEN3},
                             allow_redirects=False)
            assert r.headers["Location"] == "/playground"
            r = await c.post(f"/servers/{sid}/playground/on", data={"csrf": t}, allow_redirects=False)
            assert r.status == 303 and playground.active(cp.db, sid) and len(calls) == 2
            assert "Switch off" in await (await c.get("/playground")).text()
            assert (await c.post(f"/servers/{sid}/playground/off", data={})).status == 403      # CSRF
            await c.post(f"/servers/{sid}/playground/remove", data={"csrf": t})
            assert playground.info(cp.db, sid) == {"enabled": False, "has_token": False}
        finally:
            await c.close()
    asyncio.run(scenario())


def test_customers_settings_have_no_playground_switch():
    import settings_schema
    keys = {f.key for f in settings_schema.FIELDS}
    assert not any(k.startswith(("PLAYGROUND_", "BRIDGE_")) for k in keys)
