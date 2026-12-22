"""The security panel: every login of the platform in one place – owner-panel accounts, customer accounts and the
accounts of every server's own control panel – to rename them, set passwords, switch them off or sign them out.

It opens ONLY with a one-time link made on the server (`python3 -m control_plane security-link`): being signed in to
the owner panel isn't enough and there's no button for it anywhere. The link works once, for 15 minutes; the visit it
opens lasts 30 minutes, there's only one at a time, and a new link ends it.

The server panels' accounts live in each server's own files, so they're read and changed through that server's bot
(GET/POST /saas/users on 127.0.0.1, the same bearer token as /saas/manage). Passwords are never shown: only hashes
exist.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from control_plane import app_api, owner_reset, provisioning
from control_plane.db import DB

LINK_TTL = 15 * 60
VISIT_TTL = 30 * 60
COOKIE = "cp_s"
MIN_OWNER, MIN_OTHER, MAX_PASSWORD = 16, 10, 256
OWNER_NAME = re.compile(r"[A-Za-z0-9_.-]{3,32}")
CUSTOMER_LOGIN = re.compile(r"[^\s<>\"'&]{3,200}")
FETCH_TIMEOUT = 6


class SecurityError(Exception):
    """A message for the page."""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _get(db: DB, key: str) -> dict:
    row = db.one("SELECT value FROM settings_kv WHERE key = ?", (key,))
    return json.loads(row["value"]) if row else {}


def _token_ok(db: DB, key: str, token: str) -> bool:
    data = _get(db, key)
    return bool(token) and hmac.compare_digest(str(data.get("hash", "")), _hash(token)) \
        and data.get("until", 0) >= time.time()


def _new_token(db: DB, key: str, ttl: int) -> str:
    token = secrets.token_urlsafe(32)
    db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES (?, ?)",
           (key, json.dumps({"hash": _hash(token), "until": int(time.time()) + ttl})))
    return token


def new_link(db: DB) -> str:
    """Server console only. Ends an open visit and replaces an older link. Only the hash is stored."""
    db.run("DELETE FROM settings_kv WHERE key = 'security_visit'")
    token = _new_token(db, "security_link", LINK_TTL)
    db.audit("cli", "security.link")
    return token


def link_ok(db: DB, token: str) -> bool:
    return _token_ok(db, "security_link", token)


def open_visit(db: DB, token: str) -> str | None:
    """Uses the link up and starts the visit. None = wrong, expired or used."""
    if not link_ok(db, token) or db.run("DELETE FROM settings_kv WHERE key = 'security_link'").rowcount != 1:
        return None
    return _new_token(db, "security_visit", VISIT_TTL)


# ------------------------------------------------------------------ owner panel + customer accounts

def end_customer_logins(db: DB, cid: int) -> None:
    """Every browser session of the shop issued before now, and every app token, stops working."""
    db.run("UPDATE customers SET pw_changed_at = ? WHERE id = ?", (int(time.time()), cid))
    app_api.revoke_subject(db, "c", str(cid))


def _owner(db: DB, name: str) -> dict:
    row = db.one("SELECT username, role, disabled FROM owners WHERE username = ?", (name,))
    if row is None:
        raise SecurityError("That login doesn't exist (any more).")
    return dict(row)


def _not_last_owner(db: DB, row: dict) -> None:
    if (row["role"] or "owner") == "owner" and not row["disabled"] and db.one(
            "SELECT COUNT(*) AS n FROM owners WHERE role = 'owner' AND disabled = 0")["n"] <= 1:
        raise SecurityError("That's the last active owner – somebody has to be able to open the owner panel.")


def change_owner(db: DB, name: str, action: str, data: dict) -> tuple[str, str]:
    """-> (message, the login's name afterwards)"""
    from web.totp import new_secret, otpauth_uri
    from web.users import hash_password
    row = _owner(db, name)
    if action == "password":
        db.run("UPDATE owners SET password_hash = ? WHERE username = ?", (hash_password(data["password"]), name))
        owner_reset.end_logins(db, name)
        return f"New password for {name}. The 2FA key stays the same.", name
    if action == "rename":
        new = str(data.get("new") or "").strip()
        if not OWNER_NAME.fullmatch(new):
            raise SecurityError("Username: 3–32 letters, digits, _ . or -")
        if db.one("SELECT 1 FROM owners WHERE lower(username) = ? AND username != ?", (new.lower(), name)):
            raise SecurityError("That username exists already.")
        owner_reset.end_logins(db, name)
        keys = _get(db, "owner_passkeys")
        if name.lower() in keys:
            keys[new.lower()] = keys.pop(name.lower())
            db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('owner_passkeys', ?)", (json.dumps(keys),))
        db.run("UPDATE owners SET username = ? WHERE username = ?", (new, name))
        return f"{name} is now called {new}.", new
    if action == "role":
        role = str(data.get("role") or "")
        if role not in ("owner", "staff"):
            raise SecurityError("Choose owner or staff.")
        if role == "staff":
            _not_last_owner(db, row)
        db.run("UPDATE owners SET role = ? WHERE username = ?", (role, name))
        return f"{name} is now {role}.", name
    if action == "disable":
        _not_last_owner(db, row)
        db.run("UPDATE owners SET disabled = 1 WHERE username = ?", (name,))
        owner_reset.end_logins(db, name)
        return f"{name} is switched off.", name
    if action == "enable":
        db.run("UPDATE owners SET disabled = 0 WHERE username = ?", (name,))
        return f"{name} can sign in again.", name
    if action == "signout":
        owner_reset.end_logins(db, name)
        return f"{name} is signed out everywhere.", name
    if action == "2fa":
        totp = new_secret()
        db.run("UPDATE owners SET totp_secret = ? WHERE username = ?", (totp, name))
        owner_reset.remove_passkeys(db, name)
        owner_reset.end_logins(db, name)
        return (f"New 2FA key for {name} (shown only now): {totp}  –  {otpauth_uri(totp, name, 'RCE SaaS owner')}  –  "
                "the old key and the passkeys don't work any more."), name
    raise SecurityError("That isn't possible for this login.")


def change_customer(db: DB, cid: int, action: str, data: dict) -> str:
    from web.users import hash_password
    row = db.one("SELECT email FROM customers WHERE id = ? AND status != 'deleted'", (cid,))
    if row is None:
        raise SecurityError("That customer doesn't exist (any more).")
    email = row["email"]
    if action == "password":
        db.run("UPDATE customers SET password_hash = ? WHERE id = ?", (hash_password(data["password"]), cid))
        end_customer_logins(db, cid)
        return f"New password for {email}."
    if action == "rename":
        new = str(data.get("new") or "").strip().lower()
        if not CUSTOMER_LOGIN.fullmatch(new):
            raise SecurityError("The login (email) needs 3–200 characters without spaces.")
        try:
            db.run("UPDATE customers SET email = ? WHERE id = ?", (new, cid))
        except sqlite3.IntegrityError:
            raise SecurityError("Another customer uses that login already.") from None
        return f"{email} now signs in as {new}."
    if action == "disable":
        db.run("UPDATE customers SET login_disabled = 1 WHERE id = ?", (cid,))
        end_customer_logins(db, cid)
        return f"{email} is switched off. Their servers keep running."
    if action == "enable":
        db.run("UPDATE customers SET login_disabled = 0 WHERE id = ?", (cid,))
        return f"{email} can sign in again."
    if action == "signout":
        end_customer_logins(db, cid)
        return f"{email} is signed out everywhere."
    raise SecurityError("That isn't possible for this login.")


# ------------------------------------------------------------------ the servers' own control panels

async def _server_call(db: DB, box, sid: int, payload: dict | None = None) -> dict:
    s = db.one("SELECT web_port, status FROM servers WHERE id = ? AND status != 'deleted'", (sid,))
    if s is None:
        raise SecurityError("No such server.")
    if s["status"] not in ("active", "awaiting_token"):
        raise SecurityError(f"not running ({s['status'].replace('_', ' ')}) – nobody can sign in there right now")
    health = provisioning.get_secret(db, box, sid, "health_token")
    if not health:
        raise SecurityError("not set up yet")
    headers = {"Authorization": f"Bearer {provisioning.manage_token(health)}"}
    url = f"http://127.0.0.1:{s['web_port']}/saas/users"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT)) as http:
            async with (http.get(url, headers=headers) if payload is None else
                        http.post(url, headers=headers, json=payload)) as resp:
                if resp.status in (404, 405):
                    raise SecurityError("runs an older version of the bot – restart it after the update")
                out = await resp.json(content_type=None)
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
        raise SecurityError("not reachable – is it running?") from None
    if not isinstance(out, dict) or not out.get("ok"):
        raise SecurityError(str((out or {}).get("error") or "The server refused that.") if isinstance(out, dict)
                            else "The server gave no usable answer.")
    return out


async def server_users(db: DB, box) -> list[dict]:
    """Every server with its panel accounts: {"server": row, "users": [...]} or {"server": row, "error": text}."""
    rows = [dict(r) for r in db.q("SELECT s.id, s.name, s.customer_id, c.email FROM servers s JOIN customers c ON "
                                  "c.id = s.customer_id WHERE s.status != 'deleted' ORDER BY s.id")]
    gate = asyncio.Semaphore(20)

    async def one(s: dict) -> dict:
        try:
            async with gate:
                return {"server": s, "users": (await _server_call(db, box, s["id"]))["users"]}
        except SecurityError as exc:
            return {"server": s, "error": str(exc)}
    return list(await asyncio.gather(*(one(s) for s in rows)))


# ------------------------------------------------------------------ the pages

def register(app: web.Application, db: DB, box, *, prefix: str, frame, esc, pill, limiter, same_origin,
             client_ip) -> None:
    P = prefix + "/security"

    def visit(request) -> str:
        token = request.cookies.get(COOKIE, "")
        if not _token_ok(db, "security_visit", token):
            raise web.HTTPSeeOther(P + "/closed")
        return token

    def csrf(token: str) -> str:
        return hmac.new(token.encode(), b"security-csrf", hashlib.sha256).hexdigest()[:32]

    async def form(request) -> tuple[str, dict]:
        token = visit(request)
        same_origin(request)
        data = {k: v for k, v in (await request.post()).items() if isinstance(v, str)}
        if not hmac.compare_digest(data.get("csrf", "").encode(), csrf(token).encode()):
            raise web.HTTPForbidden(text="Form expired – go back and reload the page.")
        return token, data

    def when(ts) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) + " UTC" if ts else "–"

    def closed_page(status: int = 200) -> web.Response:
        resp = frame("Security closed", "<div class=card><h1>🔒 Security panel</h1><p>It only opens with a one-time "
                     "link made on the server – a normal owner login isn't enough:</p><p><code>sudo python3 -m "
                     "control_plane security-link</code></p><p class=muted>The link works once, for 15 minutes. The "
                     "panel then stays open for 30 minutes.</p></div>")
        resp.set_status(status)
        return resp

    async def closed(request):
        return closed_page()

    async def link_page(request):                    # only looks – chat apps that preview a link don't use it up
        if limiter.hit("sec:" + client_ip(request)) is not None:
            raise web.HTTPTooManyRequests(text="Too many tries – wait a few minutes.")
        token = request.match_info["token"]
        if not link_ok(db, token):
            return closed_page(404)
        return frame("Security link", f"<div class=card><h1>🔒 Security panel</h1><p>Every login of the platform. This "
                     f"link works once.</p><form method=post action='{esc(P)}/open/{esc(token)}'><button>Open the "
                     f"security panel</button></form></div>")

    async def link_use(request):
        same_origin(request)
        ip = client_ip(request)
        if limiter.hit("sec:" + ip) is not None:
            raise web.HTTPTooManyRequests(text="Too many tries – wait a few minutes.")
        token = open_visit(db, request.match_info["token"])
        if token is None:
            db.audit("system", "security.link_failed", detail=ip)
            return closed_page(404)
        db.audit("security", "security.open", detail=ip)
        resp = web.HTTPSeeOther(P)
        resp.set_cookie(COOKIE, token, httponly=True, samesite="Strict", max_age=VISIT_TTL, path=P,
                        secure=request.headers.get("X-Forwarded-Proto") == "https" or request.secure)
        raise resp

    async def close(request):
        await form(request)
        db.run("DELETE FROM settings_kv WHERE key = 'security_visit'")
        db.audit("security", "security.close", detail=client_ip(request))
        resp = web.HTTPSeeOther(P + "/closed")
        resp.del_cookie(COOKIE, path=P)
        raise resp

    def state(off) -> str:
        return pill("disabled") if off else pill("active")

    def manage(kind: str, ref, name: str = "") -> str:
        query = urlencode({"kind": kind, "id": ref, **({"name": name} if name else {})})
        return f"<a class=btn href='{esc(P)}/user?{esc(query)}'>Manage</a>"

    async def overview(request):
        token = visit(request)
        find = request.query.get("q", "").strip().lower()[:100]

        def hit(*texts) -> bool:
            return not find or any(find in str(t or "").lower() for t in texts)
        owners = [o for o in db.q("SELECT username, role, disabled FROM owners ORDER BY rowid") if hit(o["username"])]
        customers = [c for c in db.q("SELECT id, email, name, created_at, login_disabled FROM customers WHERE status "
                                     "!= 'deleted' ORDER BY id") if hit(c["email"], c["name"])]
        passkeys = _get(db, "owner_passkeys")
        panels, total, shown = "", 0, 0
        for entry in await server_users(db, box):
            s = entry["server"]
            head = f"<h3>#{s['id']} {esc(s['name'])} <span class=muted>– {esc(s['email'])}</span></h3>"
            if "error" in entry:
                if hit(s["name"], s["email"]):
                    panels += f"{head}<p class=err>Can't list its users: {esc(entry['error'])}</p>"
                continue
            total += len(entry["users"])
            users = [u for u in entry["users"] if hit(u["username"], s["name"], s["email"])]
            shown += len(users)
            if users:
                panels += head + "<table><tr><th>User</th><th>Role</th><th>State</th><th>2FA</th><th>Last login</th>" \
                    "<th></th></tr>" + "".join(
                        f"<tr><td><b>{esc(u['username'])}</b>{' <span class=muted>(main login)</span>' if u.get('builtin') else ''}"
                        f"</td><td>{esc(u['role'])}</td><td>{state(u.get('disabled'))}</td><td>"
                        f"{'🔐 on' if u.get('two_factor') else 'off'}{' · ' + str(int(u['passkeys'])) + ' passkey(s)' if u.get('passkeys') else ''}"
                        f"</td><td>{esc(when(u.get('last_login')))}</td><td>{manage('panel', s['id'], u['username'])}</td></tr>"
                        for u in users) + "</table>"
        msg = request.query.get("m", "")
        left = max(1, int((_get(db, "security_visit").get("until", 0) - time.time()) / 60))
        orow = "".join(
            f"<tr><td><b>{esc(o['username'])}</b></td><td>{esc(o['role'] or 'owner')}</td><td>{state(o['disabled'])}</td>"
            f"<td>🔐 on · {len((passkeys.get(o['username'].lower()) or {}).get('keys') or [])} passkey(s)</td>"
            f"<td>{manage('owner', o['username'])}</td></tr>" for o in owners)
        crow = "".join(
            f"<tr><td>#{c['id']}</td><td><b>{esc(c['email'])}</b></td><td>{esc(c['name'] or '–')}</td>"
            f"<td>{state(c['login_disabled'])}</td><td>{esc(when(c['created_at']))}</td>"
            f"<td>{manage('customer', c['id'])}</td></tr>" for c in customers)
        none = "<tr><td class=muted>Nobody</td></tr>"
        return frame("Security", f"""<div class=kicker>SECURITY</div><h1>🔒 Every login</h1>
{f'<p class=ok>✅ {esc(msg)}</p>' if msg else ''}<p class=muted>Closes by itself in {left} minutes. Passwords can't be shown –
only their hashes are stored – but you can set a new one.</p>
<form method=get action='{esc(P)}'><input name=q value="{esc(find)}" placeholder="Name, email or server"> <button>Search</button></form>
<form method=post action='{esc(P)}/close' class=inline><input type=hidden name=csrf value={csrf(token)}><button
class=danger>Close the security panel</button></form>
<div class=card><h2>🛡️ Owner panel ({len(owners)})</h2><table>{orow or none}</table></div>
<div class=card><h2>👤 Customers ({len(customers)})</h2><p class=muted>The shop, their dashboard and the Android app.</p>
<table>{crow or none}</table></div>
<div class=card><h2>🛰️ Servers' control panels ({shown if find else total})</h2><p class=muted>Every account of every
server's own panel.</p>{panels or '<p class=muted>Nobody</p>'}</div>""")

    async def find_user(kind: str, ref: str, name: str) -> dict:
        """What the manage page shows, for any kind of login."""
        if kind == "owner":
            o = _owner(db, ref)
            return {"title": o["username"], "where": "Owner panel", "off": o["disabled"], "min": MIN_OWNER,
                    "role": o["role"] or "owner", "roles": ("owner", "staff"), "rename": "Username",
                    "twofa": "New 2FA key (and remove passkeys)"}
        if kind == "customer" and ref.isdigit():
            c = db.one("SELECT email, login_disabled FROM customers WHERE id = ? AND status != 'deleted'", (int(ref),))
            if c:
                return {"title": c["email"], "where": "Customer account (shop, dashboard, app)",
                        "off": c["login_disabled"], "min": MIN_OTHER, "rename": "Login (email)",
                        "note": "This is only their shop account. Their servers' control panels have their own "
                                "logins – switch those off too if they shouldn't get in anywhere."}
        if kind == "panel" and ref.isdigit():
            users = (await _server_call(db, box, int(ref)))["users"]
            u = next((u for u in users if u["username"].lower() == name.lower()), None)
            if u:
                s = db.one("SELECT name FROM servers WHERE id = ?", (int(ref),))
                builtin = bool(u.get("builtin"))
                return {"title": u["username"], "where": f"Control panel of #{ref} {s['name']}", "off": u.get("disabled"),
                        "min": MIN_OTHER, "role": None if builtin else u["role"], "roles": ("admin", "owner"),
                        "rename": None if builtin else "Username",
                        "twofa": "Remove 2FA and passkeys" if u.get("two_factor") or u.get("passkeys") else None,
                        "note": "The main login of this panel – it can't be renamed. While it's off, "
                                "“Open panel”, the app and password links don't work for this server either."
                        if builtin else "Owners of this panel can switch this account on again on their Users page."}
        raise SecurityError("That login doesn't exist (any more).")

    async def user_page(request, *, error: str = "", note: str = "", at: tuple | None = None) -> web.Response:
        token = visit(request)
        kind, ref, name = at or (request.query.get("kind", ""), request.query.get("id", ""),
                                 request.query.get("name", ""))
        back = f"<p><a href='{esc(P)}'>← every login</a></p>"
        try:
            u = await find_user(kind, ref, name)
        except SecurityError as exc:
            return frame("Security", f"{back}<h1>Not possible</h1><p class=err>{esc(error or exc)}</p>")
        keep = (f"<input type=hidden name=csrf value={csrf(token)}><input type=hidden name=kind value='{esc(kind)}'>"
                f"<input type=hidden name=id value='{esc(ref)}'><input type=hidden name=name value='{esc(name)}'>")

        def act(action: str, inner: str) -> str:
            return f"<form method=post action='{esc(P)}/user/{action}'>{keep}{inner}</form>"
        cards = act("password", f"<h2>🔑 New password</h2><input name=password type=password minlength={u['min']} required "
                    f"autocomplete=new-password placeholder='New password ({u['min']}+ characters)'> <input "
                    f"name=password2 type=password required autocomplete=new-password placeholder='Again'> "
                    f"<button>Set password</button>")
        if u.get("rename"):
            cards += act("rename", f"<h2>✏️ {esc(u['rename'])}</h2><input name=new required value='{esc(u['title'])}'> "
                                   f"<button>Save</button>")
        if u.get("role"):
            options = "".join(f"<option value={r}{' selected' if r == u['role'] else ''}>{r}</option>" for r in u["roles"])
            cards += act("role", f"<h2>🎚️ Role</h2><select name=role>{options}</select> <button>Save</button>")
        cards += "<h2>🚪 Access</h2>" + (act("enable", "<button>Switch on again</button>") if u["off"] else
                                         act("disable", "<button class=danger>Disable this login</button>"))
        cards += act("signout", "<button>Sign out everywhere</button>")
        if u.get("twofa"):
            cards += act("2fa", f"<button class=danger>{esc(u['twofa'])}</button>")
        return frame("Security", f"""{back}<div class=kicker>SECURITY</div><h1>{esc(u['title'])} {state(u['off'])}</h1>
<p class=muted>{esc(u['where'])}</p>{f'<p class=err>{esc(error)}</p>' if error else ''}{f'<p class=ok>✅ {esc(note)}</p>' if note else ''}
{f"<p class=muted>{esc(u['note'])}</p>" if u.get('note') else ''}<div class=card>{cards}</div>
<p class=muted>A new password, a new name for an owner or panel login, and disabling also sign that person out.</p>""")

    async def user_get(request):
        return await user_page(request)

    async def user_act(request):
        _, data = await form(request)
        action = request.match_info["action"]
        kind, ref, name = data.get("kind", ""), data.get("id", ""), data.get("name", "")
        at = (kind, ref, name)
        try:
            if action == "password":
                low = MIN_OWNER if kind == "owner" else MIN_OTHER
                if not low <= len(data.get("password", "")) <= MAX_PASSWORD:
                    raise SecurityError(f"The new password needs {low} to {MAX_PASSWORD} characters.")
                if data["password"] != data.get("password2"):
                    raise SecurityError("The two passwords aren't the same.")
            customer_id = server_id = None
            who = ref
            if kind == "owner":
                note, new = change_owner(db, ref, action, data)
                at = (kind, new, "")
            elif kind == "customer" and ref.isdigit():
                note = change_customer(db, int(ref), action, data)
                customer_id = int(ref)
            elif kind == "panel" and ref.isdigit():
                server_id, who = int(ref), name
                sent = {k: data[k] for k in ("password", "new", "role") if k in data}
                out = await _server_call(db, box, server_id, {"action": action, "username": name, **sent})
                note, at = str(out.get("note") or "Saved."), (kind, ref, str(out.get("username") or name))
            else:
                raise SecurityError("That login doesn't exist (any more).")
        except SecurityError as exc:
            return await user_page(request, error=str(exc), at=at)
        extra = f" -> {data.get('new', '').strip()}" if action == "rename" else \
            f" -> {data.get('role')}" if action == "role" else ""
        db.audit("security", f"security.{action}", customer_id=customer_id, server_id=server_id,
                 detail=f"{kind} {who}{extra} from {client_ip(request)}")
        return await user_page(request, note=note, at=at)      # not a redirect: a new 2FA key must not be in a URL

    app.add_routes([web.get("/security", overview), web.get("/security/closed", closed),
                    web.get("/security/open/{token}", link_page), web.post("/security/open/{token}", link_use),
                    web.post("/security/close", close), web.get("/security/user", user_get),
                    web.post("/security/user/{action:password|rename|role|disable|enable|signout|2fa}", user_act)])
