"""The security panel: every login of the platform, opened only with a one-time link from the server's console."""
import asyncio
import re
import time

from aiohttp.test_utils import TestClient, TestServer

from control_plane import app_api, provisioning, security
from tests.test_control_plane import cp, csrf_of  # noqa: F401
from tests.test_web import H, bot, run  # noqa: F401

TOKEN = "h" * 40
PW = "a-new-password-1"


def _server(cp, cid, port, slug="kryvon"):  # noqa: F811
    cp.db.run("INSERT INTO servers (customer_id, slug, name, status, home_dir, web_port, created_at) VALUES "
              "(?, ?, 'Kryvon', 'active', ?, ?, ?)", (cid, slug, str(cp.tmp / slug), port, int(time.time())))
    sid = cp.db.one("SELECT id FROM servers WHERE slug = ?", (slug,))["id"]
    provisioning.put_secret(cp.db, cp.box, sid, "health_token", TOKEN)
    return sid


def _owner(cp, name="boss", role="owner"):  # noqa: F811
    from web.totp import new_secret
    from web.users import hash_password
    secret = new_secret()
    cp.db.run("INSERT INTO owners (username, password_hash, totp_secret, role) VALUES (?, ?, ?, ?)",
              (name, hash_password("owner-password-123"), secret, role))
    return secret


def _code(secret):
    from web.totp import code_at
    return code_at(secret, int(time.time() // 30))


async def _site(cp):  # noqa: F811
    from control_plane.web import build_owner, build_portal, mount_owner

    async def changed():
        pass
    portal = build_portal(cp.db, cp.box, cp.settings, changed)
    mount_owner(portal, build_owner(cp.db, cp.box, cp.settings, changed, prefix="/management"), "/management")
    c = TestClient(TestServer(portal))
    await c.start_server()
    return c


async def _open(c, cp):  # noqa: F811
    r = await c.post(f"/management/security/open/{security.new_link(cp.db)}")
    page = await r.text()
    assert r.status == 200 and "Every login" in page
    return csrf_of(page)


def test_only_a_one_time_link_opens_it(cp):  # noqa: F811
    secret = _owner(cp)

    async def scenario():
        c = await _site(cp)
        try:
            r = await c.post("/management/login", data={"username": "boss", "password": "owner-password-123",
                                                         "code": _code(secret)})
            assert "Owner panel" in await r.text()
            text = await (await c.get("/management/security")).text()        # a full owner login isn't enough
            assert "only opens with a one-time" in text and "boss" not in text
            r = await c.post("/management/security/user/disable", data={"kind": "owner", "id": "boss"},
                             allow_redirects=False)
            assert r.headers["Location"].endswith("/security/closed")
            assert (await c.get("/management/security/open/wrong")).status == 404
            link = security.new_link(cp.db)
            for _ in range(2):                                               # a preview doesn't use it up
                assert (await c.get(f"/management/security/open/{link}")).status == 200
            r = await c.post(f"/management/security/open/{link}", allow_redirects=False)
            cookie = r.headers["Set-Cookie"]
            assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/management/security" in cookie
            assert (await c.post(f"/management/security/open/{link}")).status == 404            # once
            page = await (await c.get("/management/security")).text()
            assert "boss" in page
            r = await c.post("/management/security/user/disable", data={"kind": "owner", "id": "boss"})
            assert r.status == 403                                                               # CSRF
            security.new_link(cp.db)                                                             # ends the visit
            assert "only opens with" in await (await c.get("/management/security")).text()
            await _open(c, cp)
            cp.db.run("UPDATE settings_kv SET value = json_set(value, '$.until', 1) WHERE key = 'security_visit'")
            assert "only opens with" in await (await c.get("/management/security")).text()       # timed out
            old = security.new_link(cp.db)
            cp.db.run("UPDATE settings_kv SET value = json_set(value, '$.until', 1) WHERE key = 'security_link'")
            assert (await c.post(f"/management/security/open/{old}")).status == 404
            t = await _open(c, cp)
            await c.post("/management/security/close", data={"csrf": t})
            assert cp.db.one("SELECT 1 FROM settings_kv WHERE key = 'security_visit'") is None
        finally:
            await c.close()
    asyncio.run(scenario())


def test_owner_logins(cp):  # noqa: F811
    boss, mate = _owner(cp), _owner(cp, "mate", "staff")

    async def scenario():
        c, m = await _site(cp), await _site(cp)
        try:
            login = {"username": "mate", "password": "owner-password-123", "code": _code(mate)}
            await m.post("/management/login", data=login)
            assert "Not for staff" not in await (await m.get("/management/security")).text()     # own check, not staff's
            assert (await m.get("/management/customers", allow_redirects=False)).status == 200
            app = app_api.issue(cp.db, "o", "mate")
            t = await _open(c, cp)

            async def act(action, who, **data):
                r = await c.post(f"/management/security/user/{action}", data={"csrf": t, "kind": "owner", "id": who, **data})
                return await r.text()
            assert "last active owner" in await act("disable", "boss")
            assert "last active owner" in await act("role", "boss", role="staff")
            assert "switched off" in await act("disable", "mate")
            assert (await m.get("/management/customers", allow_redirects=False)).status == 303   # signed out
            r = await m.post("/management/login", data=login, allow_redirects=False)
            assert "switched+off" in r.headers["Location"]
            r = await c.get("/management/app/api/overview", headers={"Authorization": f"Bearer {app}"})
            assert r.status == 401
            r = await c.post("/management/app/api/login", json={**login, "code": _code(mate)})
            assert r.status == 403 and "switched off" in await r.text()
            await act("enable", "mate")
            assert "16 to" in await act("password", "mate", password="short", password2="short")
            assert "the same" in (await act("password", "mate", password=PW, password2=PW + "x"))
            assert "New password for mate" in await act("password", "mate", password=PW, password2=PW)
            assert "exists already" in await act("rename", "mate", new="BOSS")
            assert "now called helper" in await act("rename", "mate", new="helper")
            r = await m.post("/management/login", data={"username": "helper", "password": PW, "code": _code(mate)},
                             allow_redirects=False)
            assert r.headers["Location"] == "/management/"
            page = await act("2fa", "helper")
            new = cp.db.one("SELECT totp_secret FROM owners WHERE username = 'helper'")["totp_secret"]
            assert new != mate and new in page
            assert boss == cp.db.one("SELECT totp_secret FROM owners WHERE username = 'boss'")["totp_secret"]
            log = " ".join(r["detail"] for r in cp.db.q("SELECT detail FROM audit_log WHERE action LIKE 'security.%'"))
            assert "owner mate -> helper" in log and PW not in log and new not in log
        finally:
            await c.close()
            await m.close()
    asyncio.run(scenario())


def test_customer_logins(cp):  # noqa: F811
    cid = provisioning.create_customer(cp.db, "a@x.io", "password1234")
    provisioning.create_customer(cp.db, "b@x.io", "password1234")

    async def scenario():
        c, m = await _site(cp), await _site(cp)
        try:
            await m.post("/login", data={"email": "a@x.io", "password": "password1234"})
            assert (await m.get("/dashboard", allow_redirects=False)).status == 200
            t = await _open(c, cp)

            async def act(action, **data):
                r = await c.post(f"/management/security/user/{action}",
                                 data={"csrf": t, "kind": "customer", "id": cid, **data})
                return await r.text()
            assert "servers keep running" in await act("disable")
            assert (await m.get("/dashboard", allow_redirects=False)).status == 303
            r = await m.post("/login", data={"email": "a@x.io", "password": "password1234"}, allow_redirects=False)
            assert "switched+off" in r.headers["Location"]
            r = await m.post("/app/api/login", json={"email": "a@x.io", "password": "password1234"})
            assert r.status == 403
            assert cp.db.one("SELECT status FROM customers WHERE id = ?", (cid,))["status"] == "active"
            await act("enable")
            assert "uses that login" in await act("rename", new="B@x.io")
            assert "now signs in as c@x.io" in await act("rename", new="c@x.io")
            await act("password", password=PW, password2=PW)
            r = await m.post("/login", data={"email": "c@x.io", "password": PW}, allow_redirects=False)
            assert r.headers["Location"] == "/dashboard"
            page = await (await c.get("/management/security?q=c@x")).text()
            assert "c@x.io" in page and "b@x.io" not in page
        finally:
            await c.close()
            await m.close()
    asyncio.run(scenario())


def test_server_panel_logins(cp, bot, monkeypatch):  # noqa: F811
    """The real thing: the security panel talks to a real server panel."""
    monkeypatch.setenv("RCE_SAAS", "1")
    monkeypatch.setenv("SAAS_MANAGE_TOKEN", provisioning.manage_token(TOKEN))
    cid = provisioning.create_customer(cp.db, "a@x.io", "password1234")

    async def scenario(p):
        sid = _server(cp, cid, p.server.port)
        _server(cp, cid, 1, "gone")                                         # not reachable
        assert (await p.get("/saas/users")).status == 404                    # no token
        assert (await p.post("/saas/users", json={"action": "disable", "username": "owner"})).status == 404

        async def sign_in(name, password):
            r = await p.post("/api/login", json={"username": name, "password": password}, headers=H)
            return r.status
        assert await sign_in("owner", "secret123") == 200
        r = await p.post("/api/users", json={"username": "Bob", "password": "bobs-password", "role": "admin"}, headers=H)
        assert r.status == 200, await r.text()
        c = await _site(cp)
        try:
            t = await _open(c, cp)
            page = await (await c.get("/management/security")).text()
            assert "Bob" in page and "(main login)" in page and "not reachable" in page and "pbkdf2" not in page

            async def act(action, who, **data):
                r = await c.post(f"/management/security/user/{action}",
                                 data={"csrf": t, "kind": "panel", "id": sid, "name": who, **data})
                return await r.text()

            async def me():
                return (await p.get("/api/me")).status
            assert await sign_in("Bob", "bobs-password") == 200
            assert "signed out everywhere" in await act("signout", "Bob")
            assert await me() == 401 and await sign_in("Bob", "bobs-password") == 200
            assert "switched off" in await act("disable", "Bob")
            assert await me() == 401 and await sign_in("Bob", "bobs-password") == 401
            await act("enable", "Bob")
            assert "10 to" in await act("password", "Bob", password="short", password2="short")
            await act("password", "Bob", password=PW, password2=PW)
            assert "is now called Robert" in await act("rename", "Bob", new="Robert")
            assert await sign_in("Bob", PW) == 401 and await sign_in("Robert", PW) == 200
            assert "role owner" in await act("role", "Robert", role="owner")
            assert "Role must be" in await act("role", "Robert", role="god")
            assert "be renamed" in await act("rename", "owner", new="other")
            # the main login
            assert await sign_in("owner", "secret123") == 200
            await act("signout", "owner")
            assert await me() == 401 and await sign_in("owner", "secret123") == 200
            await act("disable", "owner")
            assert await me() == 401 and await sign_in("owner", "secret123") == 401
            import saas_mode
            link = saas_mode.owner_login_token(provisioning.manage_token(TOKEN), "boss")
            assert (await p.get(f"/saas/login?t={link}")).status == 403 and await me() == 401
            await act("enable", "owner")
            await act("password", "owner", password=PW, password2=PW)
            assert await sign_in("owner", "secret123") == 401 and await sign_in("owner", PW) == 200
        finally:
            await c.close()
    run(bot, scenario)


def test_owner_state_survives_a_restart(tmp_path):
    from web.users import UserStore
    s = UserStore(tmp_path / "u.json")
    s.disable_owner(True)
    s.sign_out("owner")
    again = UserStore(tmp_path / "u.json")
    assert again.owner_disabled and again.owner_session == s.owner_session


def test_console_command_prints_the_link(cp, capsys):  # noqa: F811
    from control_plane.cli import cmd_security_link
    assert cmd_security_link(None, cp.settings) == 0
    token = re.search(r"/security/open/(\S+)", capsys.readouterr().out)[1]
    assert security.link_ok(cp.db, token)
