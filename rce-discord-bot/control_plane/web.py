"""Two separate web apps on two separate listeners:

* PORTAL (public, behind Caddy): customers sign up, subscribe (Stripe), add servers (only while a slot is free),
  set each server's bot token, open each server's own panel/website, remove servers. Plus the Stripe webhook and the
  "paused" page for suspended sites. There is NO route, form field or parameter here that changes slots.
* OWNER: every customer, subscription, slot, server and health in one place; grant/revoke slots; suspend,
  reactivate, restart, remove, purge. Login: owner password + TOTP code. Runs on its private listener (127.0.0.1) and
  – unless CP_OWNER_PATH=off – also as a website on the portal under /management (mount_owner): its own cookie
  (path /management), noindex, rate limits per IP and per username, optional IP allowlist (CP_OWNER_ALLOW_IPS).

Both: signed session cookies (HttpOnly, SameSite=Strict, Secure behind HTTPS), CSRF token on every form, ownership
checks on every customer action (a customer can only ever touch rows with their own customer_id).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import re
import secrets
import time
from pathlib import Path
from typing import Awaitable, Callable

from aiohttp import web

from urllib.parse import quote, quote_plus

from control_plane import (actions, billing, features, hostproxy, manage_ai, owner_ui, plans, provisioning, shop_ui,
                           slots, updates, websettings)
from control_plane.crypto import SecretBox
from control_plane.db import DB
from control_plane.settings import Settings
from web.passkeys import (Challenges, PasskeyError, PasskeyStore, authentication_options, registration_options,
                          verify_authentication, verify_registration)
from web.ratelimit import RateLimiter

SESSION_TTL = 12 * 3600
CSS = """body{font-family:system-ui,sans-serif;background:#111418;color:#e8e8e8;margin:0}main{max-width:1100px;
margin:2rem auto;padding:0 1rem}a{color:#f7931e}table{width:100%;border-collapse:collapse;margin:.5rem 0 1.5rem}
td,th{padding:.4rem .5rem;border-bottom:1px solid #2a2f36;text-align:left;font-size:.9rem;vertical-align:top}
.card{background:#1a1e24;border:1px solid #2a2f36;border-radius:10px;padding:1rem 1.2rem;margin:1rem 0}
input,button,select{padding:.45rem .6rem;border-radius:6px;border:1px solid #3a404a;background:#0e1114;color:#eee}
button{background:#f7931e;color:#111;border:0;font-weight:600;cursor:pointer}button.danger{background:#c0392b;color:#fff}
.pill{padding:.1rem .5rem;border-radius:99px;font-size:.8rem;background:#2a2f36}.ok{background:#1e7e34}
.warn{background:#9a6a00}.bad{background:#a12a2a}form.inline{display:inline}.muted{color:#999}.err{color:#ff8a80}
code{background:#0e1114;padding:.1rem .3rem;border-radius:4px}"""
OK_STATES = {"active", "running", "trialing", "comped", "trial"}


def esc(value) -> str:
    return html.escape("" if value is None else str(value))


def pill(text: str) -> str:
    tone = "ok" if text in OK_STATES else ("bad" if text in ("suspended", "canceled", "crashloop", "unpaid",
                                                              "over_limit", "deleted", "crashed", "disabled") else "warn")
    return f'<span class="pill {tone}">{esc(text)}</span>'


def page(title: str, body: str) -> web.Response:
    return web.Response(text=f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport "
                             f"content='width=device-width,initial-scale=1'><title>{esc(title)}</title><style>{CSS}"
                             f"</style></head><body><main>{body}</main></body></html>", content_type="text/html",
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                                            "form-action 'self' https://checkout.stripe.com "
                                                            "https://billing.stripe.com https://www.paypal.com https://www.sandbox.paypal.com; frame-ancestors 'none'",
                                 "Referrer-Policy": "no-referrer"})


class Sessions:
    """HMAC-signed cookie "<subject>.<expires>.<nonce>.<sig>"; a different key per app (portal/owner)."""

    def __init__(self, secret: str, purpose: str, cookie: str) -> None:
        if len(secret) < 32:
            raise ValueError("CP_SESSION_SECRET must be at least 32 characters.")
        self.key = hmac.new(secret.encode(), purpose.encode(), hashlib.sha256).digest()
        self.cookie = cookie

    def _sig(self, msg: str) -> str:
        return hmac.new(self.key, msg.encode(), hashlib.sha256).hexdigest()

    def issue(self, resp: web.StreamResponse, subject: str, request: web.Request, *, path: str = "/",
              at: int | None = None) -> None:
        """at: the issue time to stamp (default now) – later than a password change, for the login that stays."""
        msg = f"{subject}.{max(at or 0, int(time.time())) + SESSION_TTL}.{secrets.token_hex(8)}"
        resp.set_cookie(self.cookie, f"{msg}.{self._sig(msg)}", httponly=True, samesite="Strict", max_age=SESSION_TTL,
                        secure=request.headers.get("X-Forwarded-Proto") == "https" or request.secure, path=path)

    def subject(self, request: web.Request) -> str | None:
        raw = request.cookies.get(self.cookie, "")
        parts = raw.split(".")
        if len(parts) != 4 or not parts[1].isdigit() or int(parts[1]) < time.time():
            return None
        msg = ".".join(parts[:3])
        return parts[0] if hmac.compare_digest(parts[3], self._sig(msg)) else None

    def issued(self, request: web.Request) -> int:
        """When this (valid) session cookie was issued – 0 if there's none."""
        parts = request.cookies.get(self.cookie, "").split(".")
        return int(parts[1]) - SESSION_TTL if len(parts) == 4 and parts[1].isdigit() else 0

    def csrf(self, request: web.Request) -> str:
        return self._sig("csrf:" + request.cookies.get(self.cookie, ""))[:32]

    async def form(self, request: web.Request) -> dict:
        """The POSTed form after checking the CSRF token (and that the request comes from this site)."""
        data = dict(await request.post())
        token = str(data.get("csrf", ""))
        if not request.cookies.get(self.cookie) or not hmac.compare_digest(token, self.csrf(request)):
            raise web.HTTPForbidden(text="Form expired – go back and reload the page.")
        origin = request.headers.get("Origin")
        if origin and origin != "null" and origin.split("://", 1)[-1] != request.host:
            raise web.HTTPForbidden(text="Cross-site request refused.")
        return data


OWNER_VIEW_TTL = 60


def owner_view_token(db: DB, customer_id: int, owner: str) -> str:
    """The owner panel → a one-time token (60 s) that signs the owner into this customer's shop dashboard."""
    token = secrets.token_urlsafe(32)
    row = db.one("SELECT value FROM settings_kv WHERE key = 'owner_view'")
    data = json.loads(row["value"]) if row else {}
    now = time.time()
    data = {h: v for h, v in data.items() if v.get("until", 0) > now}
    data[hashlib.sha256(token.encode()).hexdigest()] = {"cid": int(customer_id), "by": owner,
                                                        "until": int(now) + OWNER_VIEW_TTL}
    db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('owner_view', ?)", (json.dumps(data),))
    return token


def use_owner_view_token(db: DB, token: str) -> dict | None:
    """Portal side: {"cid", "by"} once, if the token is fresh – it's used up either way."""
    row = db.one("SELECT value FROM settings_kv WHERE key = 'owner_view'")
    if not row or not token:
        return None
    data = json.loads(row["value"])
    found = data.pop(hashlib.sha256(str(token).encode()).hexdigest(), None)
    db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('owner_view', ?)", (json.dumps(data),))
    return found if found and found.get("until", 0) >= time.time() else None


# Staff accounts (owners.role = 'staff'): customer work only – everything else in the owner panel is refused.
STAFF_CAN = tuple((m, re.compile(p)) for m, p in (
    ("GET", r"^/?$"), ("GET", r"^/customers$"), ("GET", r"^/customers/\d+$"), ("GET", r"^/servers$"),
    ("GET", r"^/settings$"), ("GET", r"^/passkey\.js$"), ("GET", r"^/suggestions$"),
    ("POST", r"^/suggestions/\d+$"),
    ("POST", r"^/customers/new$"), ("POST", r"^/customers/\d+/(trial|days|server|dashboard)$"),
    ("POST", r"^/servers/\d+/(open|password-link|rcon-reset)$"),
    ("POST", r"^/passkeys(/options)?$"), ("POST", r"^/passkeys/[A-Za-z0-9_-]+/remove$"), ("POST", r"^/logout$"),
    ("GET", r"^/account$"), ("POST", r"^/account/(password|2fa)$"),       # their own login only
))
MIN_OWNER_PASSWORD = 16
ROLES = {"owner": "Owner – everything", "staff": "Staff – customers only"}


def password_link(db: DB, box: SecretBox, settings: Settings, server_id: int, made_by: str) -> str | None:
    """A one-time link (48 h) where the customer chooses their server panel's owner password – first login or
    forgotten. None when the server has no running setup yet."""
    import saas_mode
    s = db.one("SELECT slug, status FROM servers WHERE id = ?", (server_id,))
    health = provisioning.get_secret(db, box, server_id, "health_token") if s else None
    if s is None or s["status"] == "deleted" or not health:
        return None
    token = saas_mode.owner_login_token(provisioning.manage_token(health), made_by, purpose="password")
    return f"{settings.url_for(s['slug'])}/saas/password?t={token}"


def _same_origin(request: web.Request) -> None:
    """Forms that work without a session (sign in / sign up) only from this site – no login CSRF."""
    origin = request.headers.get("Origin")
    if origin and origin != "null" and origin.split("://", 1)[-1] != request.host:
        raise web.HTTPForbidden(text="Cross-site request refused.")


def _client_ip(request: web.Request) -> str:
    return (request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", "").split(",")[0]
            or request.remote or "?").strip()[:64]


class OAuthError(Exception):
    pass


async def exchange_code(settings: Settings, code: str) -> str:
    """Discord OAuth2 "add bot" code -> the id of the Discord server it was added to (from Discord, not the URL)."""
    import aiohttp
    if not code:
        raise OAuthError("Discord didn't send a code – try again.")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.post("https://discord.com/api/v10/oauth2/token",
                                data={"grant_type": "authorization_code", "code": code,
                                      "redirect_uri": f"{settings.portal_url}/discord/callback"},
                                auth=aiohttp.BasicAuth(settings.shared_client_id, settings.shared_client_secret)) as resp:
            data = await resp.json(content_type=None)
    guild = (data or {}).get("guild") or {}
    if not guild.get("id"):
        raise OAuthError("Discord didn't confirm the server – try again.")
    return str(guild["id"])


AFTER_LOGIN = ("/app", "/dashboard")      # where a login may go back to (?next=) – nothing else

# ================================================================== PORTAL (customers)

def build_portal(db: DB, box: SecretBox, settings: Settings, changed: Callable[[], Awaitable[None]]) -> web.Application:
    # every website (<slug>.<domain>) can come in through this listener too (one Cloudflare tunnel): hostproxy
    app = web.Application(client_max_size=hostproxy.MAX_BODY, middlewares=[hostproxy.middleware(db, settings)])
    sess = Sessions(settings.session_secret, "portal", "cp_c")
    limiter = RateLimiter(10, 300)
    plans.seed(db)                                       # a new shop starts with example packages

    def me(request) -> dict | None:
        sub = sess.subject(request)
        if not sub or not sub.startswith("c"):
            return None
        row = db.one("SELECT * FROM customers WHERE id = ? AND status != 'deleted'", (int(sub[1:]),))
        if row is None or (row["pw_changed_at"] or 0) >= sess.issued(request):
            return None                                  # gone, or signed out from the security panel
        return dict(row)

    def need(request) -> dict:
        c = me(request)
        if c is None:
            raise web.HTTPSeeOther("/")
        return c

    def own_server(customer: dict, server_id: int) -> dict:
        """Ownership check: the server must belong to THIS customer – otherwise it doesn't exist for them."""
        row = db.one("SELECT * FROM servers WHERE id = ? AND customer_id = ? AND status != 'deleted'",
                     (server_id, customer["id"]))
        if row is None:
            raise web.HTTPNotFound(text="No such server.")
        return dict(row)

    async def owner_view(request):
        """The platform owner opens this customer's dashboard from the owner panel (one-time token)."""
        found = use_owner_view_token(db, request.query.get("t", ""))
        if found is None or db.one("SELECT 1 FROM customers WHERE id = ? AND status != 'deleted'",
                                   (found["cid"],)) is None:
            raise web.HTTPNotFound(text="This link expired or was used – open the dashboard again from the owner "
                                        "panel.")
        db.audit(f"owner:{found['by']}", "customer.dashboard_opened", customer_id=found["cid"],
                 detail=_client_ip(request))
        resp = web.HTTPSeeOther("/dashboard?m=" + quote_plus(f"Signed in as this customer by the owner "
                                                             f"({found['by']})."))
        sess.issue(resp, f"c{found['cid']}", request)
        raise resp

    async def customer_password_link(request):
        c = need(request)
        await sess.form(request)
        s = own_server(c, int(request.match_info["sid"]))
        link = password_link(db, box, settings, s["id"], f"customer {c['email']}")
        if link is None:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus("This server isn't set up yet – try again in a minute."))
        db.audit(f"customer:{c['id']}", "server.password_link", customer_id=c["id"], server_id=s["id"])
        # a page with a link, not a redirect: the shop's form-action CSP doesn't allow posting on to another site
        return web.Response(text=f'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url='
                                 f'{esc(link)}"><title>Opening …</title><p>Opening … <a href="{esc(link)}">continue</a></p>',
                            content_type="text/html",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "Content-Security-Policy": "default-src 'none'"})

    def shop(request, title: str, body: str) -> web.Response:
        c = me(request)
        if c:
            nav = (f"<a href=/servers>Servers</a><a href=/dashboard>Dashboard</a><form method=post action=/logout class=inline>"
                   f"<input type=hidden name=csrf value={sess.csrf(request)}><button class='ghost small'>Sign out"
                   f"</button></form>")
        else:
            nav = "<a href=/servers>Servers</a><a href=/#plans>Packages</a><a href=/login>Sign in</a><a class='btn small' href=/signup>Get started</a>"
        return shop_ui.shop_page(settings.shop_name, title, body, nav=nav)

    def flash(request) -> str:
        msg = request.query.get("m") or request.query.get("e") or ""
        return f"<div class=flash>{esc(msg)}</div>" if msg else ""

    async def index(request):
        """The shop: what the bot does and the packages."""
        signed_in = me(request) is not None

        def choose(p):
            if signed_in:
                return (f"<form method=post action=/billing/checkout><input type=hidden name=csrf "
                        f"value={sess.csrf(request)}><input type=hidden name=plan value={p['id']}>"
                        f"<button>Choose {esc(p['name'])}</button></form>")
            return f"<a class=btn href='/signup?plan={esc(p['slug'])}'>Choose {esc(p['name'])}</a>"
        items = plans.listed(db)
        cards = (shop_ui.plan_cards(items, action=choose) if items else
                 "<p class=section>Packages are coming soon.</p>")
        return shop(request, "Discord bot for Rust Console servers", f"""{flash(request)}
<section class=hero><h1>Your Rust Console server,<br><em>run by one smart bot</em></h1>
<p>Kits, shop, points, tickets, stats, events and an AI that does the admin work – set up in minutes, hosted for
you. No PC that has to stay on.</p><a class=btn href=#plans>See the packages</a>
 <a class="btn ghost" href=/servers>Browse the servers</a>
{'' if signed_in else ' <a class="btn ghost" href=/login>Sign in</a>'}</section>
<div class=feats><div class=feat><b>🎁 Kits &amp; shop</b><span>Kit claims with emotes, a points shop and a web store
for your players.</span></div><div class=feat><b>🎫 Tickets &amp; moderation</b><span>Support tickets, reports,
watchlists – with AI help if you want it.</span></div><div class=feat><b>📊 Stats &amp; events</b><span>Leaderboards,
bounties, battle royale, weekly recaps and more.</span></div><div class=feat><b>🛡️ Hosted &amp; protected</b>
<span>Your own admin website, encrypted database, DDoS protection, daily backups.</span></div></div>
<h2 class=section id=plans>Packages</h2><p class=section>Monthly, cancel any time. Sign up to create an account.</p>
{cards}""")

    hub_cache: dict = {"at": 0.0, "rows": []}

    def hub_servers() -> list[dict]:
        """The servers on the public list: running, paid for, and not switched off by their customer – busiest
        first. Kept for 20 seconds (the page is public)."""
        if time.time() - hub_cache["at"] < 20:
            return hub_cache["rows"]
        out = []
        for s in db.q("SELECT s.id, s.slug, s.name, s.customer_id, h.discord_ready, h.guild_name, h.rcon_connected, "
                      "h.players_online FROM servers s JOIN customers c ON c.id = s.customer_id LEFT JOIN health h ON "
                      "h.server_id = s.id WHERE s.status = 'active' AND s.listed = 1 AND c.status = 'active'"):
            if not billing.subscription_ok(db, s["customer_id"]):
                continue
            out.append({"name": s["name"], "url": provisioning.public_url(db, settings, s["id"], s["slug"]),
                        "online": bool(s["rcon_connected"]), "players": int(s["players_online"] or 0),
                        "discord": s["guild_name"] if s["discord_ready"] else None})
        out.sort(key=lambda r: (-r["online"], -r["players"], r["name"].lower()))
        hub_cache.update(at=time.time(), rows=out)
        return out

    async def hub(request):
        """The hub: every server on the platform with a button to its own website."""
        rows = hub_servers()

        def card(r):
            hue = sum(ord(ch) * (i + 7) for i, ch in enumerate(r["name"].lower())) % 360
            letter = next((ch for ch in r["name"] if ch.isalnum()), "?").upper()
            return (f"<div class=srv><div class=top><span class=av style='background:linear-gradient(135deg,"
                    f"hsl({hue} 62% 46%),hsl({(hue + 40) % 360} 58% 30%))'>{esc(letter)}</span><div class=names>"
                    f"<h3>{esc(r['name'])}</h3><div class=sub>{esc(r['discord'] or 'Rust Console Edition')}</div></div></div>"
                    f"<div class=facts><span class='pill {'ok' if r['online'] else 'bad'}'><span class='dotl"
                    f"{' on' if r['online'] else ''}'></span>{'Online' if r['online'] else 'Offline'}</span>"
                    + (f"<span class=pill>👥 {r['players']} playing</span>" if r["online"] else "")
                    + f"</div><a class=btn href='{esc(r['url'])}/' rel=noopener>Visit website →</a></div>")
        online = sum(1 for r in rows if r["online"])
        body = (f"<section class=hero style='padding-bottom:10px'><h1>All <em>servers</em></h1><p>Every Rust Console "
                f"server running on {esc(settings.shop_name or 'this platform')} – pick one and open its website: "
                f"leaderboards, store, rules and how to join.</p></section>"
                f"<div class=hubstats><div><b>{len(rows)}</b><span>servers</span></div><div><b>{online}</b>"
                f"<span>online now</span></div><div><b>{sum(r['players'] for r in rows)}</b><span>players in game"
                f"</span></div></div>"
                + (f"<div class=hub>{''.join(card(r) for r in rows)}</div>" if rows else
                   "<div class=card><p class=muted>No servers are listed yet – be the first: "
                   "<a href=/#plans>see the packages</a>.</p></div>"))
        resp = shop(request, "Servers", body)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    async def set_listed(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        on = 1 if str(data.get("on", "")) == "1" else 0
        db.run("UPDATE servers SET listed = ? WHERE id = ?", (on, s["id"]))
        db.audit(f"customer:{c['id']}", "server.listed" if on else "server.unlisted", customer_id=c["id"],
                 server_id=s["id"])
        hub_cache["at"] = 0.0
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(
            f"{s['name']} is {'shown on' if on else 'hidden from'} the public server list."))

    async def signup_page(request):
        if me(request):
            raise web.HTTPSeeOther("/dashboard")
        plan = plans.get(db, slug=request.query.get("plan", "")) if request.query.get("plan") else None
        chosen = (f"<p>Package: <b>{esc(plan['name'])}</b> – {esc(plans.price_text(plan))} / month "
                  f"<a href=/#plans>change</a></p><input type=hidden name=plan value={esc(plan['slug'])}>"
                  if plan and plan["active"] else "")
        return shop(request, "Create your account", f"""<div class=auth>{flash(request)}<div class=card>
<h2>Create your account</h2><form method=post action=/signup>{chosen}
<label>Community name<input name=name placeholder="e.g. Kryvon Empire"></label>
<label>E-mail<input name=email type=email required autocomplete=email></label>
<label>Password<input name=password type=password minlength=10 required autocomplete=new-password
placeholder="10+ characters"></label><button style="width:100%">{'Continue to payment' if chosen else 'Sign up'}
</button></form><p class=muted>Already have an account? <a href=/login>Sign in</a></p></div></div>""")

    async def login_page(request):
        nxt = request.query.get("next", "")
        nxt = nxt if nxt in AFTER_LOGIN else ""
        if me(request):
            raise web.HTTPSeeOther(nxt or "/dashboard")
        return shop(request, "Sign in", f"""<div class=auth>{flash(request)}<div class=card><h2>Sign in</h2>
<form method=post action=/login>{f'<input type=hidden name=next value={nxt}>' if nxt else ''}<label>E-mail or username<input name=email required autocomplete=username></label>
<label>Password<input name=password type=password required autocomplete=current-password></label>
<button style="width:100%">Sign in</button></form><p class=muted>New here? <a href=/signup>Create an account</a></p>
</div></div>""")

    async def start_checkout(request, c: dict, plan: dict) -> web.HTTPSeeOther:
        """Stripe Checkout for this package (its Stripe price is created on the fly when needed)."""
        try:
            price = await plans.ensure_stripe_price(db, settings, plan["id"])
            if not price:
                raise billing.BillingError("Payments aren't set up yet – we'll switch you on by hand.")
            base = settings.portal_url
            url = await billing.checkout_url(settings, c, f"{base}/dashboard?m=Thanks!+Your+package+is+active.",
                                             f"{base}/dashboard", price_id=price, plan_id=plan["id"])
        except (billing.BillingError, plans.PlanError) as exc:
            return web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc)))
        return web.HTTPSeeOther(url)

    async def signup(request):
        _same_origin(request)
        data = dict(await request.post())
        if limiter.hit("signup:" + _client_ip(request)) is not None:
            raise web.HTTPSeeOther("/signup?e=Too+many+attempts,+try+later")
        try:
            cid = provisioning.create_customer(db, str(data.get("email", "")), str(data.get("password", "")),
                                               str(data.get("name", "")))
        except provisioning.ProvisionError as exc:
            raise web.HTTPSeeOther("/signup?e=" + quote_plus(str(exc))) from None
        plan = plans.get(db, slug=str(data.get("plan", ""))) if data.get("plan") else None
        if plan and plan["active"]:
            resp = await start_checkout(request, dict(db.one("SELECT * FROM customers WHERE id = ?", (cid,))), plan)
        else:
            resp = web.HTTPSeeOther("/dashboard")
        sess.issue(resp, f"c{cid}", request)
        raise resp

    async def login(request):
        from web.users import verify_password
        _same_origin(request)
        data = dict(await request.post())
        email = str(data.get("email", "")).strip().lower()
        if limiter.hit("login:" + _client_ip(request)) is not None or limiter.hit("login:" + email) is not None:
            raise web.HTTPSeeOther("/login?e=Too+many+attempts,+try+later")
        row = db.one("SELECT id, password_hash, login_disabled FROM customers WHERE email = ? AND status != 'deleted'", (email,))
        if row is None or not verify_password(str(data.get("password", "")), row["password_hash"]):
            raise web.HTTPSeeOther("/login?e=Wrong+login+or+password")
        if row["login_disabled"]:
            raise web.HTTPSeeOther("/login?e=This+account+is+switched+off")
        nxt = str(data.get("next", ""))
        resp = web.HTTPSeeOther(nxt if nxt in AFTER_LOGIN else "/dashboard")
        sess.issue(resp, f"c{row['id']}", request)
        raise resp

    async def logout(request):
        resp = web.HTTPSeeOther("/")
        resp.del_cookie(sess.cookie, path="/")
        raise resp

    async def dashboard(request):
        c = need(request)
        csrf = sess.csrf(request)
        hidden = f"<input type=hidden name=csrf value={csrf}>"
        from control_plane import paypal_billing
        if db.one("SELECT 1 FROM paypal_payments WHERE customer_id = ? AND status = 'pending'", (c["id"],)):
            if await paypal_billing.check_pending(db, settings, c["id"]):       # paid, but never came back
                await changed()
        sub = db.one("SELECT * FROM subscriptions WHERE customer_id = ?", (c["id"],))
        paid_ok = billing.subscription_ok(db, c["id"])
        plan = plans.current(db, c["id"])
        sl = slots.summary(db, c["id"])
        addons = features.active(db, c["id"])
        own_bot = "custom_bot" in addons
        servers = db.q("SELECT s.*, h.process, h.discord_ready, h.guild_name, h.rcon_connected, h.players_online, "
                       "h.bot_user "
                       "FROM servers s LEFT JOIN health h ON h.server_id = s.id WHERE s.customer_id = ? AND "
                       "s.status != 'deleted' ORDER BY s.id", (c["id"],))
        first = dict(servers[0]) if servers else None
        # ---- the set-up steps
        has_server = first is not None
        in_discord = bool(first and ((first["bot_mode"] == "shared" and first["guild_id"]) or
                                     first["bot_mode"] == "custom"))
        rcon = any(s["rcon_connected"] for s in servers)
        order = [paid_ok, has_server, in_discord, rcon]
        now = order.index(False) if False in order else 4

        def state(i):
            return "done" if order[i] else ("now" if i == now else "later")
        pick = shop_ui.plan_cards(plans.listed(db), action=lambda p: (
            (f"<form method=post action=/billing/checkout>{hidden}<input type=hidden name=plan value={p['id']}>"
             f"<button class=small>Choose {esc(p['name'])}</button></form>" if settings.stripe_secret_key or
             not paypal_billing.configured(settings) else "") + paypal_form(hidden, p)))
        steps = "".join([
            shop_ui.step(1, state(0), "Choose your package",
                         (f"Free trial{' of ' + esc(plan['name']) if plan else ''} until "
                          f"{time.strftime('%Y-%m-%d', time.gmtime(sub['current_period_end']))} – pick a package "
                          "before it ends to keep your servers running."
                          if paid_ok and sub and sub["status"] == "trial" else
                          f"{esc(plan['name'])} – {esc(plans.price_text(plan))} / month" if plan and paid_ok else
                          "Your free trial has ended – pick a package to switch your servers on again."
                          if sub and sub["status"] == "trial" else
                          "Pick a package – you pay securely with Stripe."), pick),
            shop_ui.step(2, state(1), "Create your server", "Give it a name – you get its own admin website.",
                         f"<form method=post action=/servers class=row>{hidden}<input name=name required "
                         f"placeholder='Server name, e.g. Kryvon EU'><button>Create</button></form>"),
            shop_ui.step(3, state(2), "Add the bot to your Discord",
                         "One click – Discord asks which server, and the bot is locked to it.",
                         (f"<a class=btn href=/servers/{first['id']}/discord>➕ Add the bot to Discord</a>"
                          if first else "")),
            shop_ui.step(4, state(3), "Connect your Rust server",
                         "Open your admin panel → Settings and enter your G-Portal RCON IP, port and password. "
                         "(To disconnect it later: Settings → RCON → switch off \"Connected to the game server\".)",
                         (f"<a class=btn href='{esc(provisioning.panel_url(settings, first))}' target=_blank>"
                          f"Open my admin panel</a>" if first else "")),
        ])
        done = now == 4
        rows = "".join(
            f"<tr><td><b>{esc(s['name'])}</b><br><a href='/servers/{s['id']}/panel' target=_blank "
            f"title='Opens its admin panel, already signed in'>Admin panel</a> · <a href='{esc(settings.url_for(s['slug']))}' target=_blank>Website</a>"
            f"</td><td>{pill(s['status'])}"
            f"{'<br><span class=muted>' + esc(s['suspend_reason']) + '</span>' if s['suspend_reason'] else ''}</td>"
            f"<td>{'🟢 ' + esc(s['guild_name'] or 'online') if s['discord_ready'] else '⚪ offline'}"
            f"{' · RCON ✅' if s['rcon_connected'] else ''}"
            f"{' · ' + str(s['players_online']) + ' online' if s['players_online'] else ''}</td>"
            f"<td>{bot_cell(s, csrf, own_bot)}"
            f"<form method=post action=/servers/{s['id']}/password-link class=inline target=_blank>{hidden}<button "
            f"class='ghost small' title='First login or forgot it? Choose your panel password'>🔑 Panel password"
            f"</button></form> "
            f"<form method=post action=/servers/{s['id']}/listed class=inline>{hidden}<input type=hidden name=on "
            f"value={'0' if s['listed'] else '1'}><button class='ghost small' title='The public list of all servers "
            f"(/servers) links to your website'>{'🌐 Listed – hide' if s['listed'] else '🌐 Hidden – list it'}</button>"
            f"</form> "
            f"<form method=post action=/servers/{s['id']}/remove class=inline onsubmit=\"return confirm('Remove "
            f"this server? Its data is kept for a while.')\">{hidden}<button class='danger small'>Remove</button>"
            f"</form></td></tr>"
            for s in servers)
        add = (f"<form method=post action=/servers class=row>{hidden}<input name=name placeholder='Server name' "
               f"required><button>Add server</button></form>" if sl["free"] and has_server else
               ("" if not has_server else "<p class=muted>All your server slots are in use – a bigger package gives "
                                          "you more.</p>"))
        billing_btn = (f"<form method=post action=/billing/portal class=inline>{hidden}<button class='ghost small'>"
                       f"Invoices &amp; payment</button></form>" if c.get("stripe_customer_id") else "")
        switch = ""
        if paid_ok and sub and sub["stripe_subscription_id"]:
            others = [p for p in plans.listed(db) if not plan or p["id"] != plan["id"]]
            switch = "".join(
                f"<form method=post action=/billing/switch class=inline>{hidden}<input type=hidden name=plan "
                f"value={p['id']}><button class='ghost small'>Switch to {esc(p['name'])} "
                f"({esc(plans.price_text(p))})</button></form> " for p in others)
        package = (f"<b>{esc(plan['name'])}</b> · {esc(plans.price_text(plan))} / month · " if plan else "") + \
            f"{pill(sub['status'] if sub else 'none')}"
        info = billing.summary(db, c["id"])
        if info["status"] != "none":                      # one clear line: what runs, how it's paid, until when
            warn = info["left"] is not None and info["left"] < 7 * 86400
            package += (f"<p>{'⏳ ' if warn else ''}{esc(info['text'])}"
                        f"{' Extend it in time so your servers keep running.' if warn else ''}"
                        f"<br><span class=muted>{esc(info['via'])}</span></p>")
        if info["status"] == "paid" and plan:             # paid in advance: extend (or pay again when it's over)
            package += paypal_form(hidden, plan, "Extend with PayPal" if info["running"] else "Pay with PayPal")
        return shop(request, "Dashboard", f"""{flash(request)}
<h1>Hi {esc(c['name'] or c['email'])} 👋</h1>
{'' if done else f"<div class=card><h2>Get started</h2><div class=steps>{steps}</div></div>"}
<div class=card><h2>Your package</h2><p>{package} {billing_btn}</p>
<p class=muted>{sl['used']} of {sl['limit']} slots used · AI features {'✅' if 'ai' in addons else '–'} · own bot
{'✅' if own_bot else '–'}</p>{switch}</div>
<div class=card><h2>Servers <span class=muted>({sl['used']} of {sl['limit']} slots)</span></h2>
<table><tr><th>Server</th><th>Status</th><th>Live</th><th></th></tr>
{rows or '<tr><td colspan=4 class=muted>No server yet – start with the steps above.</td></tr>'}</table>{add}</div>
{''.join(website_card(dict(s), hidden, 'custom_domain' in addons) for s in servers)}
{support_card(c)}
<div class=card><h2>📲 Android app</h2><p>Your control panel as an app on your phone: <a class=btn href=/app/rce-panel.apk>
Download the app</a></p><p class=muted>Install it (Android asks once to allow apps from your browser), then open your
admin panel on the phone and tap <b>📲 Android app → Add this panel to the app</b>. Several servers: add each one and
switch in the app's menu.</p><p><a class='btn ghost' href='rcepanel://add?kind=shop&url={quote_plus(settings.portal_url)}&name={quote_plus(settings.shop_name or "My servers")}'>
➕ Add my account to the app</a> <span class=muted>– then the app shows all your servers and opens each panel signed
in.</span></p></div>""")

    def support_card(c) -> str:
        """The code to link their Discord account in the support Discord (customer tickets, hq_tickets.py)."""
        if not settings.hq_guild_id:
            return ""
        from control_plane.hq_tickets import link_code
        return (f"<div class=card><h2>💬 Discord support</h2><p>Open a ticket in our support Discord (#get-started) – "
                f"the assistant sets up your bot with you. Your link code:</p><p><code style='font-size:1.2rem;"
                f"user-select:all'>{esc(link_code(settings, c['id']))}</code></p><p class=muted>Only give it to the "
                f"assistant in your own ticket – it links your Discord account to this account.</p></div>")

    def move_form(s: dict, hostname: str, hidden: str) -> str:
        """Move an own domain to another of the customer's servers."""
        others = db.q("SELECT id, name FROM servers WHERE customer_id = ? AND id != ? AND status != 'deleted' "
                      "ORDER BY id", (s["customer_id"], s["id"]))
        if not others:
            return ""
        opts = "".join(f"<option value={o['id']}>{esc(o['name'])}</option>" for o in others)
        return (f"<form method=post action=/servers/{s['id']}/domains/move class=inline>{hidden}<input type=hidden "
                f"name=hostname value='{esc(hostname)}'><select name=to>{opts}</select> <button class='ghost small'>"
                f"Move to this server</button></form> ")

    def website_card(s: dict, hidden: str, can_domain: bool) -> str:
        """The server's websites: its address on our domain (changeable), its own domains, the look."""
        sid, base = s["id"], settings.base_domain
        own = provisioning.domains(db, sid)
        rows = "".join(
            f"<tr><td><a href='https://{esc(d['hostname'])}' target=_blank>{esc(d['hostname'])}</a></td><td>"
            f"{pill('active' if d['status'] == 'active' else 'waiting')}"
            f"{'<br><span class=muted>' + esc(d['note']) + '</span>' if d['note'] else ''}</td><td>"
            f"{move_form(s, d['hostname'], hidden)}"
            f"<form method=post action=/servers/{sid}/domains/remove class=inline>{hidden}<input type=hidden "
            f"name=hostname value='{esc(d['hostname'])}'><button class='danger small'>Remove</button></form></td></tr>"
            for d in own)
        main_now = provisioning.public_url(db, settings, sid, s["slug"])
        choices = [(provisioning.FREE_ADDRESS, settings.url_for(s["slug"]))] + [
            (d["hostname"], f"https://{d['hostname']}") for d in own if d["status"] == "active"]
        main_part = ""
        if len(choices) > 1:                              # an own domain is live: which one is the main address
            opts = "".join(f"<option value='{esc(v)}'{' selected' if url == main_now else ''}>{esc(url)}</option>"
                           for v, url in choices)
            main_part = (f"<form method=post action=/servers/{sid}/main-address class=row>{hidden}<span>Main address"
                         f"</span><select name=choice>{opts}</select><button class=ghost>Use as main address</button>"
                         f"</form><p class=muted>The main address is used in the bot's links (Discord, the panel, the "
                         f"shop). The others keep working.</p>")
        olds = provisioning.old_addresses(db, settings, sid)
        old_part = ("<p class=muted>Old addresses that still forward here: " + " ".join(
            f"<form method=post action=/servers/{sid}/old-address/release class=inline>{hidden}<input type=hidden "
            f"name=host value='{esc(h)}'><code>{esc(h)}</code> <button class='ghost small' title='Stop forwarding – "
            f"the address is free again'>Release</button></form>" for h in olds) + "</p>") if olds else ""
        if can_domain:
            domain_part = (f"<h3>Your own domain</h3><table>{rows}</table>"
                           f"<form method=post action=/servers/{sid}/domains class=row>{hidden}<input name=hostname "
                           f"placeholder='www.yourserver.com' required><button>Connect domain</button></form>"
                           f"<p class=muted>At your domain's DNS add a <b>CNAME</b> record: <code>www</code> (or the "
                           f"name you entered) → <code>sites.{esc(base)}</code>. The certificate (https) comes by "
                           f"itself – it can take a few minutes after we've connected it.</p>")
        else:
            price = plans.addon_price(db, settings)
            buy = (f"<form method=post action=/billing/addon/domain/on>{hidden}<button>⭐ Get your own domain – "
                   f"{esc(price['text'])} / month</button></form>" if price else
                   "<a href=/#plans>See the packages</a>")
            domain_part = ("<p>⭐ <b>Premium: your own domain</b> – e.g. <code>www.yourserver.com</code> instead of "
                           f"the address above. Your website stays free.</p>{buy}")
        addon_row = db.one("SELECT granted_by FROM features WHERE customer_id = ? AND feature = 'custom_domain' AND "
                           "revoked_at IS NULL", (s["customer_id"],))
        if addon_row is not None and addon_row["granted_by"] == plans.ADDON_OWNER:
            domain_part += (f"<form method=post action=/billing/addon/domain/off class=inline onsubmit=\"return "
                            f"confirm('Cancel the own-domain add-on?')\">{hidden}<button class='ghost small'>Cancel "
                            f"the own-domain add-on</button></form>")
        return (f"<div class=card><h2>🌐 {esc(s['name'])} – website <span class=muted style='font-size:.9rem'>"
                f"(free)</span></h2><p class=muted>Your players' website with live status, leaderboards, rules and "
                f"your web shop (PayPal). Logo, header picture, server pictures, colours and texts: admin panel → "
                f"Plugins → Website. Your shop's kits and prices: admin panel → Store; PayPal: Settings → Store.</p>"
                f"<p>Address: <a href='{esc(settings.url_for(s['slug']))}' target=_blank>"
                f"{esc(settings.url_for(s['slug']))}</a></p>"
                f"<form method=post action=/servers/{sid}/address class=row>{hidden}<input name=address "
                f"value='{esc(s['slug'])}' pattern='[a-z0-9-]{{3,30}}' required><span class=muted>.{esc(base)}</span>"
                f"<button class=ghost>Change address</button></form><p class=muted>The old address keeps working "
                f"(forwarding) until you release it.</p>{old_part}{main_part}"
                f"{domain_part}<p class=muted>🎨 Look: open your <a href='{esc(provisioning.panel_url(settings, s))}' "
                f"target=_blank>admin panel</a> → Plugins → Website → <b>Look (theme)</b> – logo, colours, texts.</p>"
                f"</div>")

    def disconnect_form(s, hidden: str) -> str:
        return (f"<form method=post action=/servers/{s['id']}/discord/disconnect class=inline onsubmit=\"return "
                f"confirm('Disconnect the bot from your Discord? Your settings and data are kept.')\">{hidden}"
                f"<label class=muted style='font-size:.8rem'><input type=checkbox name=leave value=1 checked> "
                f"also remove it from my Discord server</label> <button class='ghost small'>🔌 Disconnect from "
                f"Discord</button></form><br>")

    def bot_cell(s, csrf: str, own_bot: bool) -> str:
        sid = s["id"]
        hidden = f"<input type=hidden name=csrf value={csrf}>"
        if s["bot_mode"] == "custom":
            out = (f"🤖 <b>Own bot</b> {'· ' + esc(s['bot_user']) if s['bot_user'] else ''}"
                   f"{disconnect_form(s, hidden) if s['status'] == 'active' else ''}<form method=post "
                   f"action=/servers/{sid}/token>{hidden}<input name=token type=password placeholder='New bot token' "
                   f"required> <button>Save token</button></form><form method=post action=/servers/{sid}/shared "
                   f"class=inline>{hidden}<button>Use our bot instead</button></form> ")
        else:
            out = (f"🤖 Our bot – {'connected to Discord ' + esc(s['guild_name'] or s['guild_id']) if s['guild_id'] else 'not in a Discord yet'}"
                   f"<br><a href=/servers/{sid}/discord>{'🔁 Switch to another Discord' if s['guild_id'] else '➕ Add the bot to your Discord'}</a><br>"
                   f"{disconnect_form(s, hidden) if s['guild_id'] else ''}")
            if own_bot:
                out += (f"<form method=post action=/servers/{sid}/token>{hidden}<input name=token type=password "
                        f"placeholder='Own bot token' required> <button>Use my own bot</button></form> ")
        return out

    def install_state(customer_id: int, server_id: int) -> str:
        exp = int(time.time()) + 900
        return f"{server_id}.{exp}.{sess._sig(f'install:{customer_id}:{server_id}:{exp}')[:40]}"

    async def discord_install(request):
        """"Add the bot to your Discord": Discord's own install page; the answer tells us WHICH server it went to
        (and only someone allowed to add bots there can do it)."""
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        if s["bot_mode"] != "shared":
            raise web.HTTPSeeOther("/dashboard")
        if not settings.shared_client_id:
            raise web.HTTPSeeOther("/dashboard?m=The+shared+bot+isn't+set+up+yet")
        from urllib.parse import urlencode
        query = urlencode({"client_id": settings.shared_client_id, "permissions": settings.shared_permissions,
                           "scope": "bot applications.commands", "response_type": "code",
                           "redirect_uri": f"{settings.portal_url}/discord/callback",
                           "state": install_state(c["id"], s["id"]), "integration_type": "0"})
        raise web.HTTPSeeOther(f"https://discord.com/oauth2/authorize?{query}")

    async def discord_callback(request):
        c = need(request)
        state = request.query.get("state", "").split(".")
        if len(state) != 3 or not state[0].isdigit() or not state[1].isdigit() or int(state[1]) < time.time() or \
                not hmac.compare_digest(state[2], sess._sig(f"install:{c['id']}:{state[0]}:{state[1]}")[:40]):
            raise web.HTTPSeeOther("/dashboard?m=That+link+expired+–+try+again")
        s = own_server(c, int(state[0]))
        try:
            guild = await exchange_code(settings, request.query.get("code", ""))
            before = db.one("SELECT guild_id FROM servers WHERE id = ?", (s["id"],))["guild_id"]
            provisioning.bind_guild(db, s["id"], guild, actor=f"customer:{c['id']}")
        except (provisioning.ProvisionError, OAuthError) as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + str(exc).replace(" ", "+")) from None
        moved = bool(before) and str(before) != str(guild)
        if moved and str(before) != str(settings.hq_guild_id or ""):
            await provisioning.leave_guild(settings.shared_bot_token, str(before))     # switched: out of the old one
        await changed()
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(
            "Switched to your other Discord – the bot left the old one and starts there in a few seconds. Check the "
            "admin roles in your panel (Settings → Permissions): roles of the old Discord don't exist there."
            if moved else "Bot added – it starts in a few seconds"))

    async def use_shared(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        await sess.form(request)
        provisioning.use_shared_bot(db, s["id"], actor=f"customer:{c['id']}")
        await changed()
        raise web.HTTPSeeOther("/dashboard?m=Switched+to+our+bot+–+add+it+to+your+Discord")

    async def open_my_panel(request):
        """A customer opens one of THEIR servers' control panels – signed in right away (a one-time, 60-second link,
        like the owner's "Open panel"). Used by the dashboard and by the server switcher inside every panel."""
        import saas_mode
        c = me(request)
        if c is None and request.query.get("r") != "1":
            # coming from a panel on another site: the session cookie is SameSite=Strict – one same-site hop
            here = f"/servers/{int(request.match_info['sid'])}/panel?r=1"
            return web.Response(text=f'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url='
                                     f'{here}"><title>Opening …</title><p><a href="{here}">continue</a></p>',
                                content_type="text/html", headers={"Cache-Control": "no-store",
                                                                    "Content-Security-Policy": "default-src 'none'"})
        if c is None:
            raise web.HTTPSeeOther("/login?e=" + quote_plus("Log in to switch between your servers' panels"))
        s = own_server(c, int(request.match_info["sid"]))
        health = provisioning.get_secret(db, box, s["id"], "health_token")
        if s["status"] not in ("active", "awaiting_token") or not health:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(f"{s['name']} isn't running right now."))
        token = saas_mode.owner_login_token(provisioning.manage_token(health), f"customer:{c['id']}")
        db.audit(f"customer:{c['id']}", "server.open_panel", customer_id=c["id"], server_id=s["id"])
        url = f"{settings.url_for(s['slug'])}/saas/login?t={token}"
        return web.Response(text=f'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url='
                                 f'{esc(url)}"><title>Opening {esc(s["name"])} …</title><p>Opening the panel of '
                                 f'{esc(s["name"])} … <a href="{esc(url)}">continue</a></p>', content_type="text/html",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "Content-Security-Policy": "default-src 'none'"})

    async def disconnect_discord(request):
        """The customer disconnects the bot from their Discord (and, ticked by default, makes it leave there)."""
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        try:
            out = provisioning.disconnect_discord(db, box, s["id"], actor=f"customer:{c['id']}")
        except provisioning.ProvisionError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        left = False
        if data.get("leave") and out["guild_id"] != str(settings.hq_guild_id or ""):
            left = await provisioning.leave_guild(out["token"] or settings.shared_bot_token, out["guild_id"]) \
                if out["guild_id"] else False
        await changed()
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(
            "The bot is disconnected from your Discord" + (" and left your Discord server" if left else "")
            + ". Your admin panel keeps working – add the bot again any time."))

    async def add_server(request):
        c = need(request)
        data = await sess.form(request)
        try:
            out = provisioning.provision_server(db, box, settings, c["id"], str(data.get("name", "")),
                                                actor=f"customer:{c['id']}")
        except (slots.SlotError, provisioning.ProvisionError) as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        await changed()
        return shop(request, "Server created", f"""<div class=card><h2>✅ {esc(data.get('name'))} is ready</h2>
<p><b>Your admin panel</b> (a secret address – bookmark it):<br><a href='{esc(out['panel_url'])}' target=_blank>
{esc(out['panel_url'])}</a></p>
<p><b>Panel password</b> – shown only this once, save it now:<br><code style="font-size:1.15rem">
{esc(out['panel_password'])}</code></p>
<p class=muted>Next: add the bot to your Discord, then enter your Rust server's RCON details in the panel.</p>
<a class=btn href=/servers/{out['id']}/discord>➕ Add the bot to Discord</a>
<a class="btn ghost" href=/dashboard>Back to the dashboard</a></div>""")

    async def set_token(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        try:
            provisioning.set_bot_token(db, box, s["id"], str(data.get("token", "")), actor=f"customer:{c['id']}")
        except provisioning.ProvisionError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + str(exc).replace(" ", "+")) from None
        await changed()
        raise web.HTTPSeeOther("/dashboard?m=Own+bot+saved+–+it+starts+in+a+few+seconds")

    async def change_address(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        try:
            new = provisioning.change_address(db, settings, s["id"], str(data.get("address", "")),
                                              actor=f"customer:{c['id']}")
        except provisioning.ProvisionError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        await changed()                                  # its website gets the new address (restart)
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(f"New address: {settings.url_for(new)}"))

    async def add_domain(request):
        from control_plane import cftunnel
        from support.cloudflare import CloudflareError
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        try:
            host = provisioning.add_domain(db, settings, s["id"], str(data.get("hostname", "")),
                                           actor=f"customer:{c['id']}")
        except provisioning.ProvisionError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        msg = f"{host} added – now add the CNAME record at your DNS. We connect it shortly."
        if settings.cf_saas_token:                       # the owner chose automatic connecting
            try:
                await cftunnel.request_custom_hostname(db, settings, settings.cf_saas_token, host)
                msg = f"{host} connected – add the CNAME record at your DNS and it's live in a few minutes."
            except CloudflareError as exc:
                db.run("UPDATE domains SET note = ? WHERE hostname = ?", (str(exc)[:300], host))
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(msg))

    async def move_domain(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        host = str(data.get("hostname", ""))[:255]
        try:
            target = own_server(c, int(data.get("to", "0") or 0))
            provisioning.move_domain(db, host, s["id"], target["id"], actor=f"customer:{c['id']}")
        except (provisioning.ProvisionError, ValueError) as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        await changed()                                  # both websites restart with their new addresses
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(f"{host} now shows {target['name']}'s website."))

    async def main_address(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        try:
            provisioning.set_main_address(db, s["id"], str(data.get("choice", "")), actor=f"customer:{c['id']}")
        except provisioning.ProvisionError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        await changed()
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(
            f"Main address: {provisioning.public_url(db, settings, s['id'], s['slug'])} – the bot uses it in a moment."))

    async def release_address(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        try:
            provisioning.release_old_address(db, s["id"], str(data.get("host", ""))[:255], actor=f"customer:{c['id']}")
        except provisioning.ProvisionError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        await changed()
        raise web.HTTPSeeOther("/dashboard?m=Old+address+released+–+it+no+longer+forwards")

    async def remove_domain(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        data = await sess.form(request)
        provisioning.remove_domain(db, s["id"], str(data.get("hostname", "")), actor=f"customer:{c['id']}")
        raise web.HTTPSeeOther("/dashboard?m=Domain+removed")

    async def remove(request):
        c = need(request)
        s = own_server(c, int(request.match_info["sid"]))
        await sess.form(request)
        provisioning.remove_server(db, s["id"], actor=f"customer:{c['id']}")
        await changed()
        raise web.HTTPSeeOther("/dashboard?m=Server+removed")

    async def checkout(request):
        c = need(request)
        data = await sess.form(request)
        plan = plans.get(db, str(data.get("plan", "0"))) if str(data.get("plan", "")).isdigit() else None
        if plan is None or not plan["active"]:
            raise web.HTTPSeeOther("/#plans")
        raise await start_checkout(request, c, plan)

    async def app_home(request):
        """The customer's servers at a glance – the Android app's start page (phone-sized, a card per server)."""
        c = me(request)
        if c is None:
            raise web.HTTPSeeOther("/login?next=/app")
        rows = db.q("SELECT s.*, h.discord_ready, h.guild_name, h.rcon_connected, h.players_online, h.error "
                    "FROM servers s LEFT JOIN health h ON h.server_id = s.id WHERE s.customer_id = ? AND "
                    "s.status != 'deleted' ORDER BY s.id", (c["id"],))
        plan = plans.current(db, c["id"])
        running = billing.subscription_ok(db, c["id"])
        cards = ""
        for s_ in rows:
            on = s_["status"] in ("active", "awaiting_token")
            facts = " · ".join(x for x in (
                ("🟢 Discord" + (f" ({esc(s_['guild_name'])})" if s_["guild_name"] else "")) if s_["discord_ready"]
                else "⚪ Discord offline",
                "🟢 RCON" if s_["rcon_connected"] else "⚪ RCON off",
                f"👥 {s_['players_online']} online" if s_["players_online"] else "") if x)
            cards += (f"<div class=card><h2>{esc(s_['name'])} {pill(s_['status'])}</h2><p>{facts}</p>"
                      + (f"<p class=err>{esc(s_['error'])[:160]}</p>" if s_["error"] else "")
                      + (f"<p class=row><a class=btn href=/servers/{s_['id']}/panel>🎛️ Open panel</a> "
                         f"<a class='btn ghost' href='{esc(settings.url_for(s_['slug']))}'>🌐 Website</a></p>"
                         if on else "<p class=muted>This server isn't running right now.</p>")
                      + "</div>")
        until = f"<br><span class=muted>{esc(billing.summary(db, c['id'])['text'])}</span>"
        head = (f"<div class=card><h2>Hi {esc(c['name'] or c['email'])} 👋</h2><p>"
                f"{esc(plan['name']) if plan else 'No package'} · {pill('running' if running else 'stopped')}{until}"
                f"</p><p><a href=/dashboard>Full dashboard (billing, domains, new servers) →</a></p></div>")
        return shop(request, "My servers", f"{flash(request)}{head}"
                    + (cards or "<div class=card><p class=muted>No server yet – create one on the "
                                "<a href=/dashboard>dashboard</a>.</p></div>"))

    async def android_versions(request):
        from web.server import app_versions
        return app_versions()

    async def android_app(request):
        from web.server import apk_response
        return apk_response(request.match_info.get("name", "rce-panel"))

    async def paypal_start(request):
        from control_plane import paypal_billing
        c = need(request)
        data = await sess.form(request)
        try:
            url = await paypal_billing.start(db, settings, c, int(data.get("plan", 0) or 0), int(data.get("months", 1) or 1))
        except (paypal_billing.PayPalBillingError, ValueError) as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        raise web.HTTPSeeOther(url)

    def _hop(target: str) -> web.Response:
        """Back from PayPal (another site): the SameSite=Strict login cookie comes with the next, same-site request."""
        return web.Response(text=f'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url='
                                 f'{esc(target)}"><title>Back to the shop …</title><p><a href="{esc(target)}">'
                                 f'Continue</a></p>', content_type="text/html",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "Content-Security-Policy": "default-src 'none'"})

    async def paypal_return(request):
        from control_plane import paypal_billing
        pay = await paypal_billing.complete(db, settings, request.query.get("o", ""))
        if pay is None:
            return _hop("/dashboard")
        if pay["status"] == "paid":
            await changed()                                      # stopped servers start again
            msg = (f"Thanks! Paid with PayPal – your package runs until "
                   f"{time.strftime('%Y-%m-%d', time.gmtime(pay['until'] or time.time()))}.")
        elif pay["status"] == "review":
            msg = "PayPal hasn't confirmed the payment yet – we'll check it and switch you on."
        else:
            msg = "The payment isn't finished yet – if you paid, it shows up here in a minute."
        return _hop("/dashboard?m=" + quote_plus(msg))

    async def paypal_cancel(request):
        from control_plane import paypal_billing
        paypal_billing.cancel(db, request.query.get("o", ""))
        return _hop("/dashboard?m=" + quote_plus("PayPal payment cancelled – nothing was charged. If PayPal declined it, try "
                                                    "another funding source in PayPal or contact us – we can switch "
                                                    "you on after another way of payment."))

    def paypal_form(hidden: str, plan: dict, label: str = "Pay with PayPal") -> str:
        from control_plane import paypal_billing
        if not paypal_billing.configured(settings):
            return ""
        sym = plans.CURRENCIES.get(plan["currency"], plan["currency"].upper() + " ")
        opts = "".join(f"<option value={m}>{m} month{'s' if m != 1 else ''} – {sym}{paypal_billing.amount(plan, m):.2f}"
                       f"</option>" for m in paypal_billing.MONTHS)
        return (f"<form method=post action=/billing/paypal class=row style='margin-top:.4rem'>{hidden}"
                f"<input type=hidden name=plan value={plan['id']}><select name=months>{opts}</select>"
                f"<button class='ghost small'>🅿️ {esc(label)}</button></form>")

    async def domain_addon(request):
        """The premium add-on (own domain) is added to / removed from the running subscription."""
        c = need(request)
        await sess.form(request)
        on = request.match_info["on"] == "on"
        sub = db.one("SELECT stripe_subscription_id FROM subscriptions WHERE customer_id = ?", (c["id"],))
        if not sub or not sub["stripe_subscription_id"]:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus("Choose a package first – the own domain is added "
                                                                "to it."))
        try:
            price = await plans.ensure_addon_stripe_price(db, settings)
            if not price:
                raise plans.PlanError("The own-domain add-on isn't for sale right now.")
            await plans.change_addon(settings, sub["stripe_subscription_id"], price, on)
        except plans.PlanError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        db.audit(f"customer:{c['id']}", "addon.domain." + ("requested" if on else "cancel_requested"),
                 customer_id=c["id"])
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(
            "Own domain added – connect it below in a few seconds." if on else "Own-domain add-on cancelled."))

    async def switch_plan(request):
        """A subscriber moves to another package (Stripe prorates; the webhook applies the new package)."""
        c = need(request)
        data = await sess.form(request)
        plan = plans.get(db, str(data.get("plan", "0"))) if str(data.get("plan", "")).isdigit() else None
        sub = db.one("SELECT stripe_subscription_id FROM subscriptions WHERE customer_id = ?", (c["id"],))
        if plan is None or not plan["active"] or not sub or not sub["stripe_subscription_id"]:
            raise web.HTTPSeeOther("/dashboard")
        try:
            price = await plans.ensure_stripe_price(db, settings, plan["id"])
            if not price:
                raise plans.PlanError("Payments aren't set up yet.")
            await plans.switch_subscription(settings, sub["stripe_subscription_id"], price)
        except plans.PlanError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(str(exc))) from None
        db.audit(f"customer:{c['id']}", "plan.switch_requested", customer_id=c["id"], detail=plan["slug"])
        raise web.HTTPSeeOther("/dashboard?m=" + quote_plus(f"Switching to {plan['name']} – it's active in a few "
                                                            "seconds."))

    async def billing_portal(request):
        c = need(request)
        await sess.form(request)
        try:
            url = await billing.portal_url(settings, c["stripe_customer_id"],
                                           f"https://portal.{settings.base_domain}/dashboard")
        except billing.BillingError as exc:
            raise web.HTTPSeeOther("/dashboard?m=" + str(exc).replace(" ", "+")) from None
        raise web.HTTPSeeOther(url)

    async def stripe_webhook(request):
        payload = await request.read()
        try:
            event = billing.verify_signature(payload, request.headers.get("Stripe-Signature", ""),
                                             settings.stripe_webhook_secret)
        except billing.BillingError as exc:
            return web.Response(status=400, text=str(exc))
        billing.handle_event(db, event, grace_days=settings.grace_days)
        await changed()
        return web.json_response({"received": True})

    async def paused(request):
        s = db.one("SELECT name FROM servers WHERE slug = ?", (request.match_info["slug"],))
        return shop(request, "Paused", f"<div class=card><h1>⏸️ {esc(s['name'] if s else 'This server')}</h1><p>This "
                                       "server's bot and website are paused right now. The community's admins can "
                                       "reactivate it – everything is kept.</p></div>")

    from control_plane import app_api
    app_api.register_portal(app, db, box, settings, limiter, _client_ip)       # the Android app's native screens
    app.add_routes([web.get("/", index), web.get("/signup", signup_page), web.get("/login", login_page),
                    web.post("/billing/switch", switch_plan),
                    web.post("/billing/addon/domain/{on:on|off}", domain_addon),
                    web.get("/app/{name:rce-panel|rce-companion}.apk", android_app), web.get("/app", app_home),
                    web.get("/app/versions.json", android_versions),
                    web.post("/billing/paypal", paypal_start), web.get("/billing/paypal/return", paypal_return),
                    web.get("/billing/paypal/cancel", paypal_cancel),
                    web.post(r"/servers/{sid:\d+}/address", change_address),
                    web.post(r"/servers/{sid:\d+}/domains", add_domain),
                    web.post(r"/servers/{sid:\d+}/domains/remove", remove_domain),
                    web.post(r"/servers/{sid:\d+}/domains/move", move_domain),
                    web.post(r"/servers/{sid:\d+}/main-address", main_address),
                    web.post(r"/servers/{sid:\d+}/old-address/release", release_address),
                    web.post("/signup", signup), web.post("/login", login),
                    web.post("/logout", logout), web.get("/dashboard", dashboard), web.post("/servers", add_server),
                    web.post(r"/servers/{sid:\d+}/token", set_token), web.post(r"/servers/{sid:\d+}/remove", remove),
                    web.get("/servers", hub), web.post(r"/servers/{sid:\d+}/listed", set_listed),
                    web.post("/billing/checkout", checkout), web.post("/billing/portal", billing_portal),
                    web.post("/stripe/webhook", stripe_webhook), web.get("/paused/{slug}", paused),
                    web.get(r"/servers/{sid:\d+}/discord", discord_install), web.get("/discord/callback", discord_callback),
                    web.post(r"/servers/{sid:\d+}/shared", use_shared),
                    web.post(r"/servers/{sid:\d+}/discord/disconnect", disconnect_discord),
                    web.get(r"/servers/{sid:\d+}/panel", open_my_panel),
                    web.post(r"/servers/{sid:\d+}/password-link", customer_password_link),
                    web.get("/as-customer", owner_view)])
    return app


# ================================================================== OWNER (only you)

def build_owner(db: DB, box: SecretBox, settings: Settings, changed: Callable[[], Awaitable[None]],
                supervisor=None, *, prefix: str = "", allow_ips: frozenset[str] = frozenset(),
                ai_history: dict | None = None, restart: Callable[[], None] | None = None) -> web.Application:
    """The owner panel. prefix="" on its private listener; prefix="/management" when it's also mounted on the
    public portal (a sub-app there) – then allow_ips (if set) limits who even sees the login page."""
    P = prefix.rstrip("/")

    import contextvars
    is_staff = contextvars.ContextVar("is_staff", default=False)

    def page(title: str, body: str) -> web.Response:      # the owner panel's own look (owner_ui.py)
        return owner_ui.owner_frame(title, body, prefix=P, shop=settings.shop_name, staff=is_staff.get())

    def role_of(username: str) -> str:
        row = db.one("SELECT role FROM owners WHERE username = ?", (username,))
        return (row["role"] if row and row["role"] in ROLES else "owner") if row else ""

    @web.middleware
    async def guard(request, handler):
        if allow_ips and _client_ip(request) not in allow_ips:
            raise web.HTTPNotFound()                     # don't even show that a panel exists here
        sub = sess.subject(request)
        passkeys.reload()                                # resets from the command line take effect at once
        staff = bool(sub and sub.startswith("o:") and role_of(sub[2:]) == "staff")
        is_staff.set(staff)
        if staff:
            path = request.path[len(P):] if P and request.path.startswith(P) else request.path
            if not any(m == request.method and rx.match(path) for m, rx in STAFF_CAN) \
                    and path != "/security" \
                    and not path.startswith(("/login", "/once/", "/invite/", "/security/")):
                resp = page("Not for staff", f"<div class=card><h1>⛔ Staff accounts can't do that</h1><p>Staff can "
                                             f"add and look after customers. Ask an owner for anything else.</p>"
                                             f"<p><a href={P}/customers>← customers</a></p></div>")
                resp.set_status(403)
                return resp
        resp = await handler(request)
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    app = web.Application(client_max_size=64 * 1024, middlewares=[guard])
    sess = Sessions(settings.session_secret, "owner", "cp_o")
    plans.seed(db)
    limiter = RateLimiter(5, 900)
    user_limiter = RateLimiter(10, 900)                  # per username too (IP headers can be spoofed)

    def go(path: str) -> web.HTTPSeeOther:
        return web.HTTPSeeOther(P + path)

    def owner(request) -> str:
        sub = sess.subject(request)
        row = db.one("SELECT pw_changed_at FROM owners WHERE username = ? AND disabled = 0", (sub[2:],)) \
            if sub and sub.startswith("o:") else None
        if row is None or (row["pw_changed_at"] or 0) >= sess.issued(request):
            raise go("/login")                           # gone, or the password changed since this login
        return sub[2:]

    def hidden(request) -> str:
        return f"<input type=hidden name=csrf value={sess.csrf(request)}>"

    def button(request, action: str, label: str, *, danger: bool = False, confirm: str = "") -> str:
        js = f" onsubmit=\"return confirm('{esc(confirm)}')\"" if confirm else ""
        return (f"<form method=post action='{esc(P + action)}' class=inline{js}>{hidden(request)}"
                f"<button{' class=danger' if danger else ''}>{esc(label)}</button></form>")

    async def login_page(request):
        msg = esc(request.query.get("e", ""))
        return page("Owner login", f"""<h1>Owner panel</h1>{f'<p class=err>{msg}</p>' if msg else ''}<div class=card>
<form method=post action={P}/login><input name=username placeholder=Username required> <input name=password
type=password placeholder=Password required> <input name=code inputmode=numeric placeholder="2FA code" required>
<button>Sign in</button></form>
<form class=passkey-form><p><button type=button data-passkey=login data-passkey-url="{P}/login/passkey">🔑 Sign in with
a passkey</button> <span class="passkey-msg err"></span></p></form><p class=muted>No login yet, or locked out? On the
server run <code>python3 -m control_plane login-link</code> – it prints a one-time link (it can also set a new
password and 2FA key) – or <code>python3 -m control_plane reset-login &lt;name&gt;</code>.</p></div>""")

    # ------------------------------------------------------------ Passkeys (web/passkeys.py)

    def _pk_load():
        row = db.one("SELECT value FROM settings_kv WHERE key = 'owner_passkeys'")
        return json.loads(row["value"]) if row else {}

    def _pk_save(data):
        db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('owner_passkeys', ?)", (json.dumps(data),))

    passkeys = PasskeyStore(load=_pk_load, save=_pk_save)
    challenges = Challenges()

    def pk_site(request) -> tuple[str, set[str]]:
        host = request.host or ""
        https = request.secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"
        return host.split(":")[0].lower(), {f"{'https' if https else 'http'}://{host}"}

    def pk_error(text: str, status: int = 400) -> web.Response:
        return web.json_response({"error": text}, status=status, headers={"Cache-Control": "no-store"})

    async def passkey_js(request):
        path = Path(__file__).resolve().parent.parent / "web" / "static" / "passkey.js"
        return web.Response(text=path.read_text(encoding="utf-8"), content_type="application/javascript",
                            headers={"Cache-Control": "public, max-age=3600"})

    async def passkey_login_options(request):
        _same_origin(request)
        if limiter.hit("pk:" + _client_ip(request)) is not None:
            return pk_error("Too many attempts – try later.", 429)
        rp_id, _ = pk_site(request)
        cid, challenge = challenges.new("login")
        return web.json_response({"challenge_id": cid,
                                  "publicKey": authentication_options(rp_id=rp_id, challenge=challenge)})

    async def passkey_login(request):
        _same_origin(request)
        ip = _client_ip(request)
        if limiter.hit("pk:" + ip) is not None:
            return pk_error("Too many attempts – try later.", 429)
        data = dict(await request.post())
        rp_id, origins = pk_site(request)
        try:
            answer = json.loads(str(data.get("answer") or "{}"))
            challenge = challenges.take(str(data.get("challenge_id") or ""), "login")
            found = passkeys.find(str(answer.get("id") or "")) if isinstance(answer, dict) else None
            if found is None:
                raise PasskeyError("This passkey isn't saved here (any more) – sign in with your password.")
            user, cred, handle = found
            count = verify_authentication(answer, challenge=challenge, origins=origins, rp_id=rp_id,
                                          credential=cred, user_handle=handle)
        except (PasskeyError, ValueError) as exc:
            db.audit("system", "owner.login_failed", detail=f"{ip} (passkey)")
            return pk_error(str(exc), 401)
        row = db.one("SELECT username FROM owners WHERE lower(username) = ? AND disabled = 0", (user,))
        if row is None:
            return pk_error("This account doesn't exist any more or is switched off.", 401)
        passkeys.used(user, cred["id"], count)
        db.audit(f"owner:{row['username']}", "owner.login", detail=f"{ip} (passkey: {cred.get('name')})"[:200])
        resp = web.json_response({"ok": True, "next": (P or "") + "/"})
        sess.issue(resp, f"o:{row['username']}", request, path=P or "/")
        return resp

    def passkey_card(request, who: str) -> str:
        rows = "".join(
            f"<tr><td>{esc(k['name'])}</td><td class=muted>{esc(k.get('rp_id') or '')}</td><td class=muted>"
            f"{time.strftime('%Y-%m-%d', time.gmtime(k['last_used'])) if k.get('last_used') else 'never used'}</td>"
            f"<td>{button(request, '/passkeys/' + k['id'] + '/remove', 'Remove', danger=True)}</td></tr>"
            for k in passkeys.keys(who))
        return (f"<div class=card><h2>🔑 Passkeys</h2><p class=muted>Sign in with Face ID, a fingerprint, Windows "
                f"Hello, your phone or a security key instead of password + 2FA code. A passkey works on the address "
                f"it was made on.</p>{f'<table>{rows}</table>' if rows else '<p class=muted>No passkeys yet.</p>'}"
                f"<form>{hidden(request)}<p><input name=passkey_name maxlength=60 placeholder='Name, e.g. My phone'> "
                f"<button type=button data-passkey=register data-passkey-url='{P}/passkeys'>Create a passkey</button> "
                f"<span class='passkey-msg err'></span></p></form></div>")

    async def passkey_register_options(request):
        who = owner(request)
        await sess.form(request)
        rp_id, _ = pk_site(request)
        cid, challenge = challenges.new("register", who.lower())
        return web.json_response({"challenge_id": cid, "publicKey": registration_options(
            rp_id=rp_id, rp_name=f"{settings.shop_name or 'RCE'} owner panel", user_handle=passkeys.handle(who),
            username=who, challenge=challenge, exclude=[k["id"] for k in passkeys.keys(who)])})

    async def passkey_register(request):
        who = owner(request)
        data = await sess.form(request)
        rp_id, origins = pk_site(request)
        try:
            challenge = challenges.take(str(data.get("challenge_id") or ""), "register", who.lower())
            cred = verify_registration(json.loads(str(data.get("answer") or "{}")), challenge=challenge,
                                       origins=origins, rp_id=rp_id)
            key = passkeys.add(who, cred, str(data.get("name") or ""), rp_id)
        except (PasskeyError, ValueError) as exc:
            return pk_error(str(exc))
        db.audit(f"owner:{who}", "owner.passkey_added", detail=key["name"])
        return web.json_response({"ok": True, "next": f"{P}/settings"})

    async def passkey_remove(request):
        who = owner(request)
        await sess.form(request)
        if passkeys.remove(who, request.match_info["cid"]):
            db.audit(f"owner:{who}", "owner.passkey_removed")
        raise go("/settings")

    async def login(request):
        from web.totp import matching_step
        from web.users import verify_password
        _same_origin(request)
        data = dict(await request.post())
        ip = _client_ip(request)
        if limiter.hit("ip:" + ip) is not None or user_limiter.hit("user:" + str(data.get("username", ""))[:64]) is not None:
            raise go("/login?e=Too+many+attempts")
        row = db.one("SELECT * FROM owners WHERE username = ?", (str(data.get("username", "")),))
        if row is None or not verify_password(str(data.get("password", "")), row["password_hash"]) \
                or matching_step(row["totp_secret"], str(data.get("code", ""))) is None:
            db.audit("system", "owner.login_failed", detail=ip)
            raise go("/login?e=Wrong+login")
        if row["disabled"]:
            db.audit("system", "owner.login_failed", detail=f"{ip} ({row['username']} is disabled)")
            raise go("/login?e=This+login+is+switched+off")
        db.audit(f"owner:{row['username']}", "owner.login", detail=ip)
        resp = go("/")
        sess.issue(resp, f"o:{row['username']}", request, path=P or "/")
        raise resp

    async def logout(request):
        resp = go("/login")
        resp.del_cookie(sess.cookie, path=P or "/")
        raise resp

    def server_rows(request, where: str = "", args: tuple = ()) -> str:
        rows = db.q("SELECT s.*, c.email, h.process, h.restarts, h.discord_ready, h.bot_user, h.guild_id, h.guild_name, "
                    "h.rcon_connected, h.players_online, h.latency_ms, h.setup_mode, h.error, h.checked_at "
                    f"FROM servers s JOIN customers c ON c.id = s.customer_id LEFT JOIN health h ON h.server_id = s.id "
                    f"{where} ORDER BY s.id", args)
        out = []
        for s in rows:
            sid = s["id"]
            acts = []
            if s["status"] == "deleted":
                acts.append(button(request, f"/servers/{sid}/purge", "Purge", danger=True,
                                   confirm="Shred the keys and delete all data of this server for good?"))
            else:
                if s["status"] in ("suspended", "stopped"):
                    acts.append(button(request, f"/servers/{sid}/reactivate", "Reactivate"))
                elif s["status"] == "active":
                    acts.append(button(request, f"/servers/{sid}/suspend", "Suspend"))
                    acts.append(button(request, f"/servers/{sid}/restart", "Restart"))
                if s["status"] in ("active", "awaiting_token"):
                    acts.append(f"<form method=post action='{P}/servers/{sid}/password-link' class=inline>"
                                f"{hidden(request)}<button>🔗 Password link</button></form>")
                    acts.append(f"<form method=post action='{P}/servers/{sid}/open' class=inline target=_blank>"
                                f"{hidden(request)}<button>🔑 Open panel</button></form>")
                    acts.append(button(request, f"/servers/{sid}/rcon-reset", "🔌 Reset RCON",
                                       confirm="Disconnect this server's RCON and clear its IP, port and password, so "
                                               "the customer can enter a fresh one? The bot keeps running."))
                acts.append(f"<a href={P}/servers/{sid}/ai>🧠 Management AI</a>")
                acts.append(button(request, f"/servers/{sid}/manager-ai/{'off' if s['manager_ai'] else 'on'}",
                                   ("Discord AI: on → switch off" if s["manager_ai"] else "Discord AI: off → switch on")))
                acts.append(button(request, f"/servers/{sid}/remove", "Remove", danger=True,
                                   confirm="Remove this server? (kept for restore until purged)"))
                if s["bot_mode"] != "shared" or not s["guild_id"]:
                    acts.append(f"<form method=post action='{P}/servers/{sid}/shared-bot' class=inline>"
                                f"{hidden(request)}<input name=guild_id inputmode=numeric size=14 placeholder='"
                                f"{esc(provisioning.tenant_guild(dict(s))) or 'Discord server id'}'>"
                                f"<button>Use the shared bot</button></form>")
                acts.append(f"<form method=post action='{P}/servers/{sid}/token' class=inline>{hidden(request)}"
                            f"<input name=token type=password autocomplete=off placeholder='"
                            f"{'Bot token needed!' if s['status'] == 'awaiting_token' else 'New bot token'}' size=14>"
                            f"<button>Set bot token</button></form>")
            live = (f"{'🟢' if s['discord_ready'] else '🔴'} {esc(s['bot_user'] or '')}<br>"
                    f"<span class=muted>Discord: {esc(s['guild_name'] or '–')} {esc(s['guild_id'] or '')}</span><br>"
                    f"RCON {'✅' if s['rcon_connected'] else '❌'} · {s['players_online'] or 0} online"
                    f"{' · setup mode' if s['setup_mode'] else ''}") if s["checked_at"] else "–"
            out.append(f"<tr><td>#{sid} <b>{esc(s['name'])}</b><br><a href='{esc(settings.url_for(s['slug']))}' "
                       f"target=_blank>{esc(s['slug'])}</a> · port {s['web_port']}<br><span class=muted>"
                       f"{'own bot' if s['bot_mode'] == 'custom' else 'shared bot · guild ' + esc(s['guild_id'] or '–')}"
                       f"</span></td>"
                       f"<td><a href={P}/customers/{s['customer_id']}>{esc(s['email'])}</a></td>"
                       f"<td>{pill(s['status'])}<br>{pill(s['process'] or 'not started')}"
                       f"{' ↻' + str(s['restarts']) if s['restarts'] else ''}"
                       f"{'<br><span class=err>' + esc(s['error'])[:120] + '</span>' if s['error'] else ''}</td>"
                       f"<td>{live}</td><td>{' '.join(acts)}</td></tr>")
        return ("<table><tr><th>Server</th><th>Customer</th><th>State</th><th>Health</th><th></th></tr>"
                + ("".join(out) or "<tr><td colspan=5>None.</td></tr>") + "</table>")

    def serverless_card(request) -> str:
        """Customers who have no server yet (e.g. just added by hand) – with a quick "create one for them"."""
        rows = db.q("SELECT c.*, s.status AS sub_status, s.current_period_end AS trial_until, p.name AS plan_name "
                    "FROM customers c LEFT JOIN subscriptions s ON s.customer_id = c.id LEFT JOIN plans p ON "
                    "p.id = s.plan_id WHERE c.status != 'deleted' AND NOT EXISTS (SELECT 1 FROM servers v WHERE "
                    "v.customer_id = c.id AND v.status != 'deleted') ORDER BY c.id DESC")
        if not rows:
            return ""
        body = "".join(
            f"<tr><td><a href={P}/customers/{c['id']}>#{c['id']} {esc(c['email'])}</a><br><span class=muted>"
            f"{esc(c['name'])}</span></td><td>{pill(c['status'])}</td><td>{pill(c['sub_status'] or 'none')}"
            f"{trial_note(c)}{'<br><span class=muted>' + esc(c['plan_name']) + '</span>' if c['plan_name'] else ''}"
            f"</td><td>{new_server_form(request, c['id'])}</td></tr>" for c in rows)
        return (f"<div class=card><h2>🕓 Customers without a server yet ({len(rows)})</h2><p class=muted>They signed "
                f"up or you added them, but no server exists yet – they create it on their dashboard, or you do it "
                f"here.</p><table><tr><th>Customer</th><th>Account</th><th>Package</th><th>Create a server for them"
                f"</th></tr>{body}</table></div>")

    def new_server_form(request, cid: int) -> str:
        return (f"<form method=post action='{P}/customers/{cid}/server' class=inline>{hidden(request)}<input "
                f"name=name required minlength=2 maxlength=60 placeholder='Server name' size=16> <button>Create "
                f"server</button></form>")

    async def customer_server(request):
        who = owner(request)
        data = await sess.form(request)
        cid = int(request.match_info["id"])
        try:
            out = provisioning.provision_server(db, box, settings, cid, str(data.get("name", "")),
                                                actor=f"owner:{who}")
        except (slots.SlotError, provisioning.ProvisionError) as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/customers/{cid}>"
                                        "Back</a></div>")
        await changed()
        return page("Server created", f"""<p><a href={P}/customers/{cid}>← customer</a></p><h1>✅ {esc(data.get('name'))}
is created</h1><div class=card><p><b>Admin panel</b> (secret address):<br><a href='{esc(out['panel_url'])}'
target=_blank>{esc(out['panel_url'])}</a></p><p><b>Panel password</b> (owner account) – shown only this once:<br>
<code style="font-size:1.15rem">{esc(out['panel_password'])}</code></p><p class=muted>Send both to the customer – or
open it yourself with 🔑 Open panel on the server's row. It still needs its Discord bot and the RCON details.</p>
<a class=btn href={P}/customers/{cid}>Open the customer</a></div>""")

    def update_card(request) -> str:
        st = updates.status(db)
        cur, latest, last = st.get("current") or {}, st.get("latest") or {}, st.get("last_install") or {}
        lines = [f"Installed: <code>{esc((cur.get('sha') or '?')[:10])}</code> {esc(cur.get('title') or '')}"]
        if latest.get("sha"):
            lines.append(f"Newest: <code>{esc(latest['sha'][:10])}</code> {esc(latest.get('title') or '')} "
                         + (pill("update available") if st.get("available") else pill("active")))
        if last:
            lines.append(f"Last install: {esc(last.get('status'))} {esc(last.get('message') or '')} – "
                         f"{last.get('restarted', 0)} server(s) restarted")
        if st.get("control_plane_restart_needed"):
            lines.append("<span class=err>The control plane still runs the old code – press <b>Restart control "
                         "plane</b>.</span>")
        again = (" " + button(request, '/update/restart', 'Restart control plane (new code)', danger=bool(
            st.get("control_plane_restart_needed")), confirm="Restart the control plane? Every server restarts too "
                                                              "(back within seconds).")) if restart else ""
        return (f"<div class=card><h2>Updates (only here – tenants can't update)</h2>{'<br>'.join(lines)}<br><br>"
                f"{button(request, '/update/check', 'Check for updates')} "
                f"{button(request, '/update/install', 'Install update for ALL servers', danger=True, confirm='Install the newest version and restart every server one by one?')}"
                f"{again}</div>")

    def customer_rows(customers) -> str:
        return "".join(
            f"<tr><td><a href={P}/customers/{c['id']}>#{c['id']} {esc(c['email'])}</a><br><span class=muted>"
            f"{esc(c['name'])}</span></td><td>{pill(c['status'])}</td><td>{pill(c['sub_status'] or 'none')}"
            f"{trial_note(c)}"
            f"{'<br><span class=muted>' + esc(c['plan_name']) + '</span>' if c['plan_name'] else ''}</td>"
            f"<td>{slots.slots_used(db, c['id'])} / {slots.slot_limit(db, c['id'])}</td></tr>" for c in customers)

    def trial_note(c) -> str:
        if c["sub_status"] != "trial" or not c["trial_until"]:
            return ""
        left = (c["trial_until"] - time.time()) / 86400
        return (f"<br><span class=muted>until {time.strftime('%Y-%m-%d', time.gmtime(c['trial_until']))}"
                f"{f' ({left:.0f} days left)' if left > 0 else ' – ended'}</span>")

    def all_customers():
        return db.q("SELECT c.*, s.status AS sub_status, s.grace_until, s.current_period_end AS trial_until, "
                    "p.name AS plan_name FROM customers c "
                    "LEFT JOIN subscriptions s ON s.customer_id = c.id LEFT JOIN plans p ON p.id = s.plan_id "
                    "WHERE c.status != 'deleted' ORDER BY c.id")

    async def dashboard(request):
        who = owner(request)
        customers = all_customers()
        counts = db.one("SELECT COUNT(*) AS n, SUM(status = 'active') AS a FROM servers WHERE status != 'deleted'")
        running = sum(1 for p in (supervisor.procs.values() if supervisor else []) if p.state == "running")
        live = db.one("SELECT SUM(h.discord_ready) AS d, SUM(h.rcon_connected) AS r, SUM(h.players_online) AS p "
                      "FROM health h JOIN servers s ON s.id = h.server_id WHERE s.status = 'active'")
        mrr = db.q("SELECT p.price_cents, p.currency FROM subscriptions s JOIN plans p ON p.id = s.plan_id "
                   "WHERE s.status IN ('active', 'trialing')")
        totals: dict[str, int] = {}
        for r in mrr:
            totals[r["currency"]] = totals.get(r["currency"], 0) + r["price_cents"]
        money = " + ".join(f"{plans.CURRENCIES.get(cur, cur)}{cents / 100:.2f}" for cur, cents in totals.items()) or "–"
        problems = db.q("SELECT s.id, s.name, h.error, h.process FROM servers s LEFT JOIN health h ON h.server_id = s.id "
                        "WHERE s.status = 'active' AND (h.error IS NOT NULL OR h.discord_ready = 0 OR "
                        "h.process IN ('crashed', 'crashloop'))")
        attention = "".join(f"<tr><td>#{p['id']} {esc(p['name'])}</td><td>{pill(p['process'] or 'not started')}</td>"
                            f"<td class=err>{esc((p['error'] or 'Discord offline')[:160])}</td></tr>" for p in problems)
        paying = sum(1 for c in customers if c["sub_status"] in ("active", "trialing"))
        own_url = (settings.portal_url.rstrip("/") + P) if P else \
            f"{request.headers.get('X-Forwarded-Proto', request.scheme)}://{request.host}"
        app_link = (f"<p class=muted style='margin:.2rem 0 .8rem'>📲 <a href='rcepanel://add?kind=owner&url="
                    f"{quote_plus(own_url)}&name={quote_plus('Manager – ' + (settings.shop_name or 'all customers'))}'>"
                    f"Add the owner panel to the Android app</a> (on your phone, with the app installed – "
                    f"<a href='{esc(settings.portal_url)}/app/rce-panel.apk'>get the app</a>)</p>")
        return page("Owner", f"""<div class=kicker>LIVE PLATFORM OPERATIONS</div><h1>Owner panel · Overview <span class=muted
style="font-size:1rem">· {esc(who)}</span></h1>{app_link}
<div class=stats>{owner_ui.stat("Customers", len(customers), f"{paying} paying")}
{owner_ui.stat("Servers", f"{counts['a'] or 0} / {counts['n'] or 0}", f"{running} processes running")}
{owner_ui.stat("Bots online", live['d'] or 0, f"RCON {live['r'] or 0}")}
{owner_ui.stat("Players now", live['p'] or 0)}
{owner_ui.stat("Monthly revenue", money, "active subscriptions")}
{owner_ui.stat("Need attention", len(problems))}</div>
{f"<div class=card><h2>⚠️ Need attention</h2><table><tr><th>Server</th><th>Process</th><th>Problem</th></tr>{attention}</table></div>" if problems else ""}
{update_card(request)}
{f"<div class=card><h2>🤖 Shared bot</h2><p>One bot for every server. Add it to a Discord: <a href='{esc(provisioning.shared_invite(settings))}' target=_blank>invite link</a>. Then press <b>Use the shared bot</b> on that server's row (its Discord server id is filled in when known).</p></div>" if settings.shared_client_id else ""}
<div class=card><h2>Newest customers</h2><table><tr><th>Customer</th><th>Account</th><th>Package</th><th>Slots</th></tr>
{customer_rows(list(customers)[-5:][::-1]) or '<tr><td colspan=4>None yet.</td></tr>'}</table>
<a href={P}/customers>All customers →</a></div>
{serverless_card(request)}
<div class=card><h2>All servers</h2>{server_rows(request, "WHERE s.status != 'deleted'")}</div>""")

    def hq_link_code(cid: int) -> str:
        from control_plane.hq_tickets import link_code
        return link_code(settings, cid)

    def plan_options(empty: str = "") -> str:
        return ((f"<option value=0>{esc(empty)}</option>" if empty else "") + "".join(
            f"<option value={p['id']}>{esc(p['name'])} – {esc(plans.price_text(p))} ({p['slots']} servers)</option>"
            for p in plans.listed(db, all_=True)))

    async def customers_page(request):
        owner(request)
        return page("Customers", f"""<div class=kicker>CUSTOMERS</div><h1>Customers</h1>
<div class=card><h2>➕ New customer</h2><p class=muted>For free trials, friends or customers who pay you another way.
They sign in on the shop with this username (or e-mail) and password and set up their server themselves – no
e-mail needed.</p>
<form method=post action={P}/customers/new>{hidden(request)}<input name=email placeholder="Username or e-mail" required
autocomplete=off>
<input name=name placeholder="Community name (optional)"> <input name=password placeholder="Password (empty = make one)"
minlength=10 autocomplete=off><br><br><select name=plan>{plan_options("No package")}</select>
<select name=access><option value=trial>Free trial</option><option value=comped>Free (no end)</option>
<option value=none>Pays with Stripe</option></select> <input name=days type=number min=1 max=365 value=14
style="width:5rem"> days (trial) <button>Create customer</button></form></div>
<div class=card><table>
<tr><th>Customer</th><th>Account</th><th>Package</th><th>Slots (used / limit)</th></tr>
{customer_rows(all_customers()) or '<tr><td colspan=4>None yet.</td></tr>'}</table></div>""")

    async def customer_new(request):
        who = owner(request)
        data = await sess.form(request)
        actor = f"owner:{who}"
        password = str(data.get("password") or "").strip()
        made = not password
        if made:
            password = secrets.token_urlsafe(12)
        try:
            cid = provisioning.create_customer(db, str(data.get("email", "")), password, str(data.get("name", "")),
                                               actor=actor, allow_username=True)
            plan_id = int(data.get("plan") or 0)
            if plan_id:
                plans.apply(db, cid, plan_id, actor=actor)
            access = str(data.get("access") or "none")
            until = None
            if access == "trial":
                until = billing.start_trial(db, cid, int(data.get("days") or 14), actor=actor)
            elif access == "comped":
                db.run("UPDATE subscriptions SET status = 'comped', updated_at = ? WHERE customer_id = ?",
                       (int(time.time()), cid))
                db.audit(actor, "subscription.comped", customer_id=cid)
        except (provisioning.ProvisionError, plans.PlanError, ValueError) as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/customers>Back</a>"
                                        "</div>")
        await changed()
        c = db.one("SELECT email FROM customers WHERE id = ?", (cid,))
        access_text = (f"free trial until {time.strftime('%Y-%m-%d', time.gmtime(until))}" if until else
                       "free (no end)" if access == "comped" else "pays with Stripe (picks a package after signing in)")
        return page("Customer created", f"""<p><a href={P}/customers>← customers</a></p><h1>✅ Customer #{cid} created</h1>
<div class=card><p>Send them this (the password is shown only now{' – it was made for them' if made else ''}):</p>
<pre style="white-space:pre-wrap">Sign in: {esc(settings.portal_url)}/login
{'E-mail' if '@' in c['email'] else 'Username'}: {esc(c['email'])}
Password: {esc(password)}</pre><p class=muted>Access: {esc(access_text)}.</p>
<p><a class=btn href={P}/customers/{cid}>Open the customer</a></p></div>""")

    async def customer_days(request):
        who = owner(request)
        data = await sess.form(request)
        cid = int(request.match_info["id"])
        if db.one("SELECT 1 FROM customers WHERE id = ?", (cid,)) is None:
            raise web.HTTPNotFound()
        try:
            billing.add_days(db, cid, int(data.get("days") or 30), actor=f"owner:{who}")
        except ValueError as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/customers/{cid}>Back</a>"
                                        "</div>")
        await changed()
        raise go(f"/customers/{cid}")

    async def customer_trial(request):
        who = owner(request)
        data = await sess.form(request)
        cid = int(request.match_info["id"])
        if db.one("SELECT 1 FROM customers WHERE id = ?", (cid,)) is None:
            raise web.HTTPNotFound()
        try:
            billing.start_trial(db, cid, int(data.get("days") or 14), actor=f"owner:{who}")
        except ValueError as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/customers/{cid}>Back</a>"
                                        "</div>")
        await changed()
        raise go(f"/customers/{cid}")

    async def servers_page(request):
        owner(request)
        return page("Servers", f"""<div class=kicker>CUSTOMERS</div><h1>Servers</h1>
<div class=card><h2>All servers</h2>{server_rows(request, "WHERE s.status != 'deleted'")}</div>
{serverless_card(request)}
<div class=card><h2>Removed (restorable until purged)</h2>{server_rows(request, "WHERE s.status = 'deleted'")}</div>""")

    async def system_page(request):
        owner(request)
        info = host_stats(supervisor, db)
        rows = "".join(f"<tr><td>#{p['id']} {esc(p['name'])}</td><td>{esc(p['pid'] or '–')}</td>"
                       f"<td>{esc(p['mem'])}</td><td>{pill(p['state'])}</td></tr>" for p in info["procs"])
        return page("System", f"""<div class=kicker>CONTROL</div><h1>System</h1>
<p class=muted>The VPS every server runs on (what used to be each server's System page – it belongs here).</p>
<div class=stats>{owner_ui.stat("CPU load", info['load'], f"{info['cores']} cores")}
{owner_ui.stat("Memory", info['mem'], info['mem_sub'])}{owner_ui.stat("Disk", info['disk'], info['disk_sub'])}
{owner_ui.stat("Up for", info['uptime'])}</div>
<div class=card><h2>Server processes</h2><table><tr><th>Server</th><th>Process ID</th><th>Memory</th><th>State</th></tr>
{rows or '<tr><td colspan=4>No processes.</td></tr>'}</table></div>""")

    async def customer(request):
        owner(request)
        cid = int(request.match_info["cid"])
        c = db.one("SELECT * FROM customers WHERE id = ?", (cid,))
        if c is None:
            raise web.HTTPNotFound()
        sub = db.one("SELECT * FROM subscriptions WHERE customer_id = ?", (cid,))
        sl = slots.summary(db, cid)
        grants = db.q("SELECT * FROM slot_grants WHERE customer_id = ? ORDER BY id DESC", (cid,))
        grows = "".join(
            f"<tr><td>#{g['id']}</td><td>+{g['slots']}</td><td>{esc(g['reason'])}</td><td>{esc(g['granted_by'])} "
            f"{time.strftime('%Y-%m-%d', time.gmtime(g['granted_at']))}</td><td>"
            + (f"revoked by {esc(g['revoked_by'])}" if g["revoked_at"] else
               button(request, f"/grants/{g['id']}/revoke", "Revoke", danger=True, confirm="Revoke these slots?"))
            + "</td></tr>" for g in grants)
        on = features.active(db, cid)
        addon_rows = "".join(
            f"<p>{esc(label)}: {pill('active' if f in on else 'off')} "
            + (button(request, f"/customers/{cid}/feature/{f}/off", "Switch off", danger=True,
                      confirm=f"Switch {label} off for this customer?") if f in on
               else button(request, f"/customers/{cid}/feature/{f}/on", "Switch on")) + "</p>"
            for f, label in features.FEATURES.items())
        acct = (button(request, f"/customers/{cid}/reactivate", "Reactivate account") if c["status"] == "suspended"
                else button(request, f"/customers/{cid}/suspend", "Suspend account", danger=True,
                            confirm="Stop all servers of this customer?"))
        comp = button(request, f"/customers/{cid}/comp", "Comp (free, no Stripe)" if (sub and sub["status"]) != "comped"
                      else "Remove comp")
        return page(f"Customer {cid}", f"""<p><a href={P}/>← all</a></p><h1>#{cid} {esc(c['email'])}</h1>
<div class=card>Account {pill(c['status'])} {esc(c['suspend_reason'] or '')} · Subscription
{pill(sub['status'] if sub else 'none')} {esc(sub['stripe_subscription_id'] or '') if sub else ''}
{('· grace until ' + time.strftime('%Y-%m-%d %H:%M', time.gmtime(sub['grace_until']))) if sub and sub['grace_until'] else ''}
<p><b>{esc(billing.summary(db, cid)['text'])}</b><br><span class=muted>{esc(billing.summary(db, cid)['via'])}</span></p>
{paypal_list(cid)}<br><br><form method=post action={P}/customers/{cid}/dashboard class=inline target=_blank>{hidden(request)}<button>
🔑 Open dashboard</button></form> {acct} {comp} {button(request, f'/customers/{cid}/remove', 'Remove customer', danger=True,
                                       confirm='Remove the customer and all their servers?')}
<form method=post action={P}/customers/{cid}/trial class=inline>{hidden(request)}<input name=days type=number min=1
max=365 value=14 style="width:5rem"> days <button>{'Extend' if sub and sub['status'] == 'trial' else 'Start'} free trial
</button></form>
<form method=post action={P}/customers/{cid}/days class=inline title="For customers who paid another way (bank
transfer, PayPal directly …) – added to the time they still have">{hidden(request)}<input name=days type=number min=1
max=3660 value=30 style="width:5rem"> days <button>➕ Add paid time</button></form></div>
<div class=card><h2>Package</h2><p>{esc((plans.current(db, cid) or {}).get('name') or 'none')}
<span class=muted>– sets the server slots and the add-ons below (paid packages come from Stripe by themselves)</span></p>
<form method=post action={P}/customers/{cid}/plan>{hidden(request)}<select name=plan>{''.join(f"<option value={p['id']}>{esc(p['name'])} – {esc(plans.price_text(p))} ({p['slots']} servers)</option>" for p in plans.listed(db, all_=True))}</select>
<label><input type=checkbox name=comp value=1 checked> free (comped – no Stripe)</label> <button>Set package</button></form></div>
<div class=card><h2>Add-ons</h2>{addon_rows}</div>
<div class=card><h2>💬 Support Discord</h2><p>Link code (the customer gives it to the assistant in their HQ ticket):
<code style="user-select:all">{esc(hq_link_code(cid))}</code></p>
<p class=muted>Linked Discord accounts: {esc(', '.join(str(r['discord_id']) for r in db.q("SELECT discord_id FROM hq_links WHERE customer_id = ?", (cid,))) or 'none')}</p></div>
<div class=card><h2>Slots: {sl['used']} used of {sl['limit']} ({c['base_slots']} in the plan)</h2>
<form method=post action={P}/customers/{cid}/grant>{hidden(request)}<input name=slots type=number min=1 max=100 value=1>
<input name=reason placeholder="Reason (e.g. paid add-on)"> <button>Unlock slots</button></form>
<table><tr><th>Grant</th><th>Slots</th><th>Reason</th><th>Granted</th><th></th></tr>{grows or '<tr><td colspan=5>No extra slots.</td></tr>'}</table></div>
<div class=card><h2>Servers</h2>{server_rows(request, "WHERE s.customer_id = ?", (cid,))}
<p>{new_server_form(request, cid)}</p></div>""")

    async def act(request):
        who = owner(request)
        data = await sess.form(request)
        actor = f"owner:{who}"
        path = request.path[len(P):]
        try:
            if path.startswith("/customers/"):
                cid = int(request.match_info["id"])
                action = request.match_info["action"]
                actions.customer(db, cid, action, actor=actor, owner=who, slots_n=int(data.get("slots") or 1),
                                 reason=str(data.get("reason", "")))
                back = f"/customers/{cid}" if action != "remove" else "/"
            elif path.startswith("/grants/"):
                gid = int(request.match_info["id"])
                cid = db.one("SELECT customer_id FROM slot_grants WHERE id = ?", (gid,))["customer_id"]
                slots.revoke(db, gid, owner=who)
                back = f"/customers/{cid}"
            else:
                await actions.server(db, settings, supervisor, int(request.match_info["id"]),
                                     request.match_info["action"], actor=actor)
                back = "/"
        except (slots.SlotError, provisioning.ProvisionError, TypeError, ValueError) as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/>Back</a></div>")
        await changed()
        raise go(back)

    def paypal_list(cid: int) -> str:
        rows = db.q("SELECT p.*, pl.name FROM paypal_payments p LEFT JOIN plans pl ON pl.id = p.plan_id WHERE "
                    "p.customer_id = ? AND p.status != 'cancelled' ORDER BY p.id DESC LIMIT 12", (cid,))
        if not rows:
            return ""
        return ("<table style='margin-top:.6rem'><tr><th>PayPal</th><th>Package</th><th>Amount</th><th>State</th>"
                "<th>Capture</th></tr>" + "".join(
                    f"<tr><td>{time.strftime('%Y-%m-%d', time.gmtime(r['created_at']))}</td><td>{esc(r['name'] or '?')} × "
                    f"{r['months']}</td><td>{esc(r['amount'])} {esc(r['currency'])}</td><td>{pill(r['status'])}</td>"
                    f"<td class=muted>{esc(r['capture_id'] or r['paypal_order'] or '')}</td></tr>" for r in rows)
                + "</table>")

    def plan_form(p: dict | None, request) -> str:
        p = p or {"name": "", "tagline": "", "price_cents": 999, "currency": "eur", "slots": 1, "ai": 0,
                  "custom_bot": 0, "custom_domain": 0, "perks": "", "highlight": 0, "sort": 0, "active": 1}
        action = f"{P}/plans/{p['id']}" if p.get("id") else f"{P}/plans"
        cur = "".join(f"<option value={k}{' selected' if p['currency'] == k else ''}>{k.upper()}</option>"
                      for k in plans.CURRENCIES)
        def chk(name, label):
            return f"<label><input type=checkbox name={name} value=1{' checked' if p[name] else ''}> {label}</label> "
        return (f"<form method=post action={action}>{hidden(request)}<input name=name value='{esc(p['name'])}' "
                f"placeholder=Name required> <input name=price value='{p['price_cents'] / 100:.2f}' size=7> "
                f"<select name=currency>{cur}</select> / month · <input name=slots type=number min=1 max=100 "
                f"value={p['slots']} style='width:4rem'> servers · order <input name=sort type=number "
                f"value={p['sort']} style='width:4rem'><br><input name=tagline value='{esc(p['tagline'])}' "
                f"placeholder='Short line under the name' style='width:100%'><br><textarea name=perks rows=4 "
                f"style='width:100%' placeholder='One perk per line'>{esc(p['perks'])}</textarea><br>"
                f"{chk('ai', 'AI features')}{chk('custom_bot', 'own bot')}{chk('custom_domain', 'own domain')}"
                f"{chk('highlight', 'most popular')}"
                f"{chk('active', 'for sale')}<button>{'Save' if p.get('id') else 'Create package'}</button></form>")

    async def domains_page(request):
        owner(request)
        msg = esc(request.query.get("m", ""))
        rows = db.q("SELECT d.*, s.name, s.slug, c.email FROM domains d JOIN servers s ON s.id = d.server_id "
                    "JOIN customers c ON c.id = s.customer_id ORDER BY d.status = 'pending' DESC, d.created_at DESC")
        table = "".join(f"<tr><td><a href='https://{esc(r['hostname'])}' target=_blank>{esc(r['hostname'])}</a></td>"
                        f"<td>#{r['server_id']} {esc(r['name'])}<br><span class=muted>{esc(r['email'])}</span></td>"
                        f"<td>{pill(r['status'])}</td><td class=muted>{esc(r['note'])}"
                        f"{' – remove it in Cloudflare (SSL/TLS → Custom Hostnames)' if r['status'] == 'removed' and r['cf_id'] else ''}"
                        f"</td></tr>" for r in rows)
        waiting = sum(1 for r in rows if r["status"] == "pending")
        return page("Domains", f"""<p><a href={P}/>← owner panel</a></p><h1>🌐 Customers' own domains</h1>
{f'<p class=muted>{msg}</p>' if msg else ''}<p class=muted>Customers with the <b>own domain</b> add-on point a CNAME
at <code>sites.{esc(settings.base_domain)}</code>. Cloudflare then has to accept the domain (Cloudflare for SaaS,
SSL/TLS → Custom Hostnames – enable it once; the first 100 are free).
{'Automatic: a token for this is saved in Settings.' if settings.cf_saas_token else 'Connect waiting domains here with a Cloudflare token that has <b>Zone › SSL and Certificates › Edit</b> – it is used once and not saved.'}</p>
<div class=card><h2>➕ Give a server a domain</h2><p class=muted>For example your own server's domain when the
platform moves to a new one. A domain in <b>your</b> Cloudflare account is connected by the next
<a href={P}/settings>Set up Cloudflare</a> (the token then needs DNS rights for that domain too); others wait for
the customer's CNAME + the button below.</p><form method=post action={P}/domains/add>{hidden(request)}<select
name=server>{''.join(f"<option value={s['id']}>#{s['id']} {esc(s['name'])} ({esc(s['slug'])})</option>" for s in db.q("SELECT id, name, slug FROM servers WHERE status != 'deleted' ORDER BY id"))}</select>
<input name=hostname placeholder="e.g. kryvon3x.com or www.kryvon3x.com" required> <button>Add domain</button></form></div>
<div class=card><form method=post action={P}/domains/activate>{hidden(request)}<input name=token type=password
autocomplete=off placeholder="Cloudflare API token (not saved)" style="width:60%"> <button>Connect {waiting} waiting
domain(s)</button></form></div><table><tr><th>Domain</th><th>Server</th><th>State</th><th></th></tr>
{table or '<tr><td colspan=4>No own domains yet.</td></tr>'}</table>""")

    async def domains_add(request):
        who = owner(request)
        data = await sess.form(request)
        try:
            host = provisioning.add_domain(db, settings, int(data.get("server") or 0), str(data.get("hostname", "")),
                                           actor=f"owner:{who}", owner=True)
        except (provisioning.ProvisionError, ValueError) as exc:
            raise go("/domains?m=" + quote_plus(f"Not added: {exc}")) from None
        raise go("/domains?m=" + quote_plus(f"{host} added – run Set up Cloudflare (Settings) to connect it."))

    async def domains_activate(request):
        from control_plane import cftunnel
        from support.cloudflare import CloudflareError
        who = owner(request)
        data = await sess.form(request)
        token = str(data.get("token", "")).strip() or settings.cf_saas_token
        results: dict[str, str] = {}
        try:
            # domains in YOUR Cloudflare account go through the platform's tunnel (the Cloudflare setup routes them)
            own = await cftunnel.own_account_pending(db, settings, token)
            if own:
                out = await cftunnel.setup(db, box, settings, token)
                results.update({h: f"connected through the tunnel ({out['dns'].get(h, 'ok')})" for h in own})
            results.update(await cftunnel.activate_pending(db, settings, token))
        except CloudflareError as exc:
            raise go("/domains?m=" + quote_plus(str(exc))) from None
        db.audit(f"owner:{who}", "domains.activate", detail=", ".join(f"{h}: {v}" for h, v in results.items())[:500])
        raise go("/domains?m=" + quote_plus("; ".join(f"{h}: {v}" for h, v in results.items()) or "Nothing waiting."))

    async def plans_page(request):
        owner(request)
        msg = esc(request.query.get("m", ""))
        cards = "".join(
            f"<div class=card><h2>{esc(p['name'])} {pill('active' if p['active'] else 'off')} "
            f"<span class=muted>{esc(plans.price_text(p))} / month · Stripe: "
            f"{esc(p['stripe_price_id'] or 'created at the first sale')}</span></h2>{plan_form(p, request)}</div>"
            for p in plans.listed(db, all_=True))
        return page("Packages", f"""<p><a href={P}/>← owner panel</a> · <a href='{esc(settings.portal_url)}/#plans'
target=_blank>see the shop</a></p><h1>🛒 Packages</h1>{f'<p class=muted>{msg}</p>' if msg else ''}
<p class=muted>What customers can buy. A package decides how many servers they get and the AI / own-bot add-ons.
With Stripe set up (Settings), its monthly price is created in Stripe when you save – nothing to copy. Changing a
price makes a new Stripe price; current subscribers keep theirs. Packages are never deleted, only switched off.</p>
{cards}<div class=card><h2>New package</h2>{plan_form(None, request)}</div>""")

    async def plan_save(request):
        who = owner(request)
        data = await sess.form(request)
        try:
            pid = plans.save(db, data, actor=f"owner:{who}",
                             plan_id=int(request.match_info["id"]) if "id" in request.match_info else None)
            note = "Saved."
            if settings.stripe_secret_key:
                await plans.ensure_stripe_price(db, settings, pid)
                note = "Saved – Stripe price ready."
        except plans.PlanError as exc:
            return page("Not saved", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/plans>Back</a></div>")
        raise go("/plans?m=" + quote_plus(note))

    async def customer_plan(request):
        who = owner(request)
        data = await sess.form(request)
        cid = int(request.match_info["id"])
        try:
            plans.apply(db, cid, int(data.get("plan") or 0), actor=f"owner:{who}")
            if data.get("comp"):
                db.run("UPDATE subscriptions SET status = 'comped', updated_at = ? WHERE customer_id = ?",
                       (int(time.time()), cid))
                db.audit(f"owner:{who}", "subscription.comped", customer_id=cid)
        except (plans.PlanError, ValueError) as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/>Back</a></div>")
        await changed()
        raise go(f"/customers/{cid}")

    async def open_dashboard(request):
        """Signs the owner into this customer's shop dashboard (a one-time, 60-second link)."""
        who = owner(request)
        await sess.form(request)
        cid = int(request.match_info["id"])
        if db.one("SELECT 1 FROM customers WHERE id = ? AND status != 'deleted'", (cid,)) is None:
            raise web.HTTPNotFound()
        url = f"{settings.portal_url}/as-customer?t={owner_view_token(db, cid, who)}"
        # a page with a link, not a redirect: the panel's form-action CSP doesn't allow posting on to another site
        return web.Response(text=f'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url='
                                 f'{esc(url)}"><title>Opening …</title><p>Opening the dashboard … <a href="'
                                 f'{esc(url)}">continue</a></p>', content_type="text/html",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "Content-Security-Policy": "default-src 'none'"})

    async def owner_password_link(request):
        who = owner(request)
        await sess.form(request)
        sid = int(request.match_info["id"])
        link = password_link(db, box, settings, sid, who)
        if link is None:
            return page("Not possible", f"<div class=card><p class=err>This server isn't set up yet.</p>"
                                        f"<a href={P}/servers>Back</a></div>")
        s = db.one("SELECT name, customer_id FROM servers WHERE id = ?", (sid,))
        db.audit(f"owner:{who}", "server.password_link", customer_id=s["customer_id"], server_id=sid)
        return page("Password link", f"""<p><a href={P}/servers>← servers</a></p><h1>🔗 Password link for
{esc(s['name'])}</h1><div class=card><p>Send this to the customer. They open it, choose the password for their control
panel (username <b>owner</b>) and are signed in. It works <b>once</b>, for <b>48 hours</b> – the old password stops
working when they use it.</p><pre style="white-space:pre-wrap;user-select:all">{esc(link)}</pre></div>""")

    async def open_panel(request):
        """Signs the owner into this server's control panel (as its owner account) – a one-time, 60-second link."""
        import saas_mode
        who = owner(request)
        await sess.form(request)
        sid = int(request.match_info["id"])
        s = db.one("SELECT slug, status, customer_id FROM servers WHERE id = ?", (sid,))
        health = provisioning.get_secret(db, box, sid, "health_token") if s else None
        if s is None or s["status"] not in ("active", "awaiting_token") or not health:
            return page("Not possible", f"<div class=card><p class=err>This server isn't running.</p>"
                                        f"<a href={P}/servers>Back</a></div>")
        token = saas_mode.owner_login_token(provisioning.manage_token(health), who)
        db.audit(f"owner:{who}", "server.open_panel", customer_id=s["customer_id"], server_id=sid)
        url = f"{settings.url_for(s['slug'])}/saas/login?t={token}"
        # a page with a link, not a redirect: the panel's form-action CSP doesn't allow posting on to another site
        return web.Response(text=f'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url='
                                 f'{esc(url)}"><title>Opening the panel …</title><p>Opening the panel … '
                                 f'<a href="{esc(url)}">continue</a> (the link works once, for a minute)</p>',
                            content_type="text/html",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "Content-Security-Policy": "default-src 'none'"})

    async def update_action(request):
        who = owner(request)
        await sess.form(request)
        if request.match_info["action"] == "check":
            await updates.check(db, settings)
        elif request.match_info["action"] == "restart":
            if restart is None:
                raise go("/")
            db.audit(f"owner:{who}", "control_plane.restart")
            asyncio.get_running_loop().call_later(1.0, restart)       # after this page has been sent
            return page("Restarting", f"""<meta http-equiv=refresh content="20;url={P}/"><div class=card>
<h1>♻️ Restarting the control plane …</h1><p>Every server stops and starts again with the new code. This page
reloads by itself in 20 seconds (sign in again if it asks).</p><p><a href={P}/>Back to the owner panel</a></p></div>""")
        else:
            # with a restart available, the control plane's restart restarts every server anyway
            r = await updates.install(db, settings, None if restart else supervisor, owner=who)
            if r["last_install"]["status"] == "updated" and restart is not None:
                db.audit(f"owner:{who}", "control_plane.restart", detail="after an update")
                asyncio.get_running_loop().call_later(1.0, restart)       # after this page has been sent
                return page("Restarting", f"""<meta http-equiv=refresh content="30;url={P}/"><div class=card>
<h1>⬆️ Update installed – restarting …</h1><p>{esc(r['last_install']['message'])}</p><p>The control plane and every
server restart with the new version now. This page reloads by itself in 30 seconds (sign in again if it asks).</p>
<p><a href={P}/>Back to the owner panel</a></p></div>""")
        raise go("/")

    async def feature_action(request):
        who = owner(request)
        await sess.form(request)
        cid, feature = int(request.match_info["id"]), request.match_info["feature"]
        try:
            if request.match_info["on"] == "on":
                features.grant(db, cid, feature, owner=who)
            else:
                features.revoke(db, cid, feature, owner=who)
        except features.FeatureError as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/>Back</a></div>")
        await changed()                                  # running servers restart with the new setup
        raise go(f"/customers/{cid}")

    ai_history = {} if ai_history is None else ai_history      # shared by the private and the public mount

    async def ai_page(request):
        owner(request)
        sid = int(request.match_info["id"])
        srv = db.one("SELECT s.*, c.email FROM servers s JOIN customers c ON c.id = s.customer_id WHERE s.id = ?", (sid,))
        if srv is None:
            raise web.HTTPNotFound()
        hist = ai_history.get(sid, [])
        chat = "".join(
            f"<div class=card><b>{'You' if h['role'] == 'user' else '🧠 AI'}</b><br>"
            f"{esc(h['content']).replace(chr(10), '<br>')}"
            + (f"<br><span class=muted>{esc(' · '.join(h.get('done') or []))}</span>" if h.get("done") else "")
            + (f"<br><span class=muted>{esc(' · '.join(h.get('asked') or []))}</span>" if h.get("asked") else "")
            + "</div>" for h in hist[-20:])
        return page(f"Management AI – {srv['name']}", f"""<p><a href={P}/>← all</a></p>
<h1>🧠 Management AI – {esc(srv['name'])}</h1><p class=muted>Runs on this server's own bot with all its tools (kits,
emote binds, teleports, ZORP, custom kits, its admin website …). Customer: {esc(srv['email'])} · in their Discord:
{'on' if srv['manager_ai'] else 'off (only you, here)'}</p>{chat or '<p class=muted>Ask something, e.g. "list the emote binds".</p>'}
<div class=card><form method=post action={P}/servers/{sid}/ai>{hidden(request)}
<textarea name=message rows=3 style="width:100%" required placeholder="What should it do on this server?"></textarea>
<label><input type=checkbox name=allow_risky value=1> allow risky actions for this message (console commands,
deleting, a kit for everyone …)</label><br><br><button>Send</button></form>
{button(request, f'/servers/{sid}/ai/clear', 'Clear the conversation')}</div>""")

    async def ai_send(request):
        owner(request)
        data = await sess.form(request)
        sid = int(request.match_info["id"])
        text = str(data.get("message", "")).strip()[:3000]
        if not text:
            raise go(f"/servers/{sid}/ai")
        hist = ai_history.setdefault(sid, [])
        out = await manage_ai.ask(db, box, sid, text, [{"role": h["role"], "content": h["content"]} for h in hist],
                                  allow_risky=data.get("allow_risky") == "1")
        hist.append({"role": "user", "content": text})
        hist.append({"role": "assistant", "content": out.get("answer") or f"⚠️ {out.get('error', 'no answer')}",
                     "done": out.get("done") or [], "asked": out.get("asked") or []})
        del hist[:-40]
        db.audit(f"owner:{owner(request)}", "manager_ai.request", server_id=sid,
                 detail=f"{text[:200]} → {', '.join(out.get('done') or []) or 'no changes'}")
        raise go(f"/servers/{sid}/ai")

    async def ai_clear(request):
        owner(request)
        await sess.form(request)
        ai_history.pop(int(request.match_info["id"]), None)
        raise go(f"/servers/{request.match_info['id']}/ai")

    async def set_token(request):
        who = owner(request)
        data = await sess.form(request)
        sid = int(request.match_info["id"])
        row = db.one("SELECT customer_id FROM servers WHERE id = ?", (sid,))
        try:
            if row is None:
                raise provisioning.ProvisionError("No such server.")
            if not features.has(db, row["customer_id"], "custom_bot"):      # the owner may always set one
                features.grant(db, row["customer_id"], "custom_bot", owner=who)
            provisioning.set_bot_token(db, box, sid, str(data.get("token", "")), actor=f"owner:{who}")
        except (provisioning.ProvisionError, features.FeatureError) as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/>Back</a></div>")
        await changed()                                  # the server (re)starts on its own bot
        raise go("/")

    async def shared_bot(request):
        who = owner(request)
        data = await sess.form(request)
        try:
            provisioning.move_to_shared_bot(db, settings, int(request.match_info["id"]),
                                            str(data.get("guild_id", "")), actor=f"owner:{who}")
        except provisioning.ProvisionError as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/>Back</a></div>")
        await changed()                                  # it restarts on the shared bot, fenced to that Discord
        raise go("/")

    async def playground_page(request):
        owner(request)
        from control_plane import playground
        playground.ensure(db)
        msg = esc(request.query.get("m", ""))
        servers = db.q("SELECT s.id, s.name, s.slug, s.status, c.email FROM servers s JOIN customers c "
                       "ON c.id = s.customer_id WHERE s.status != 'deleted' ORDER BY s.id")
        code = playground.code_dir(settings)
        out = []
        for s in servers:
            sid, inf = s["id"], playground.info(db, s["id"])
            st = supervisor.playgrounds.status(sid) if supervisor else {"state": "stopped", "tail": [], "error": ""}
            state = st["state"] if inf["enabled"] else "off"
            acts = [(f"<form method=post action='{P}/servers/{sid}/playground/token' class=inline>{hidden(request)}"
                    f"<input name=token type=password autocomplete=off size=14 placeholder='"
                    f"{'New playground token' if inf['has_token'] else 'Playground bot token'}'>"
                    f"<button>Set token</button></form>")]
            if inf["has_token"]:
                acts.append(button(request, f"/servers/{sid}/playground/{'off' if inf['enabled'] else 'on'}",
                                   "Switch off" if inf["enabled"] else "Switch on"))
                if inf["enabled"]:
                    acts.append(button(request, f"/servers/{sid}/playground/restart", "Restart"))
                acts.append(button(request, f"/servers/{sid}/playground/remove", "Remove token", danger=True,
                                   confirm="Stop this server's playground bot and forget its token?"))
            tail = "\n".join(st["tail"][-12:])
            err = f"<br><span class=err>{esc(st['error'])}</span>" if st.get("error") else ""
            out.append(f"<tr><td>#{sid} <b>{esc(s['name'])}</b><br><span class=muted>{esc(s['email'])}</span></td>"
                       f"<td>{pill(state)}{'<br><span class=muted>token set</span>' if inf['has_token'] else ''}"
                       f"{err}"
                       f"</td><td>{' '.join(acts)}"
                       f"{f'<details><summary>Log</summary><pre>{esc(tail)}</pre></details>' if tail else ''}"
                       f"</td></tr>")
        return page("Playground", f"""<h1>🧪 Playground bot</h1>{f'<p class=muted>{msg}</p>' if msg else ''}
<p class=muted>A free extra for any server: a second Discord bot (the "DC bot playground" – welcome messages, levels,
tickets, polls, giveaways, …) that runs next to the server's RCE bot and talks to it over a private bridge (player
stats, who's online, join/leave and kill events). Customers can't switch it – only owners, here. Each server needs
its <b>own</b> bot application (Discord Developer Portal → New Application → Bot → token); an RCE bot's token is
refused. Switching it on or off restarts that server's RCE bot once. The customer then changes its modules on
its website – their panel → <b>🧪 Playground bot ↗</b> (same login).</p>
{'' if code else '<p class=err>The <code>DC bot playground</code> folder is missing next to the bot – install an update.</p>'}
<table><tr><th>Server</th><th>Playground</th><th>Actions</th></tr>{''.join(out) or
'<tr><td colspan=3 class=muted>No servers yet.</td></tr>'}</table>""")

    async def playground_action(request):
        who = owner(request)
        data = await sess.form(request)
        from control_plane import playground
        sid, action = int(request.match_info["id"]), request.match_info["action"]
        try:
            if action == "token":
                playground.set_token(db, box, settings, sid, str(data.get("token", "")), actor=f"owner:{who}")
            elif action == "remove":
                playground.remove_token(db, sid, actor=f"owner:{who}")
            elif action == "restart":
                if supervisor:
                    await supervisor.playgrounds.restart(sid)
            else:
                playground.set_enabled(db, sid, action == "on", actor=f"owner:{who}")
        except playground.PlaygroundError as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p>"
                                        f"<a href={P}/playground>Back</a></div>")
        await changed()                                  # starts/stops it (and gives the RCE bot its bridge)
        raise go("/playground")

    async def manager_toggle(request):
        who = owner(request)
        await sess.form(request)
        try:
            provisioning.set_manager_ai(db, int(request.match_info["id"]), request.match_info["on"] == "on",
                                        actor=f"owner:{who}")
        except provisioning.ProvisionError as exc:
            return page("Not possible", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/>Back</a></div>")
        await changed()                                  # the server restarts with it on/off
        raise go("/")

    once_limiter = RateLimiter(10, 900)

    async def once_page(request):
        token = request.match_info["token"]
        if not websettings.use_login_link(db, token, consume=False):
            return page("Link used", "<div class=card><h1>This link doesn't work (any more)</h1><p>A one-time link "
                                     "works once and for 15 minutes. Make a new one on the server: <code>python3 -m "
                                     "control_plane login-link</code></p></div>")
        first = db.one("SELECT 1 FROM owners") is None
        fields_ = ("<p>No owner account exists yet – create yours (you'll get a 2FA key for your authenticator app):"
                   "</p><input name=username placeholder=Username required pattern='[A-Za-z0-9_.-]{3,32}'> "
                   "<input name=password type=password placeholder='Password (16+ characters)' required minlength=16>"
                   "<br><br>") if first else (
            "<p><b>Forgot your password or lost your 2FA app?</b> Fill these in to set a new password – you also get a "
            "new 2FA key (the old one and your passkeys stop working, your other logins are signed out). Leave them "
            "empty to just sign in.</p><input name=username placeholder='Username (empty = the first owner)' "
            "pattern='[A-Za-z0-9_.-]{3,32}' autocomplete=username> <input name=password type=password "
            "placeholder='New password (16+ characters)' minlength=16 autocomplete=new-password> <input "
            "name=password2 type=password placeholder='New password again' autocomplete=new-password><br><br>")
        return page("One-time login", f"""<h1>Owner panel – one-time login</h1><div class=card>
<form method=post action={P}/once/{esc(token)}>{fields_}<button>{'Create account and sign in' if first else 'Sign in'}
</button></form><p class=muted>The link stops working after this.</p></div>""")

    async def once_use(request):
        from web.totp import new_secret, otpauth_uri
        from web.users import hash_password
        _same_origin(request)
        ip = _client_ip(request)
        if once_limiter.hit("once:" + ip) is not None:
            raise web.HTTPTooManyRequests(text="Too many tries – wait a few minutes.")
        data = dict(await request.post())
        first = db.one("SELECT 1 FROM owners") is None
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        if first and (not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username) or len(password) < 16):
            return page("Not possible", "<div class=card><p class=err>Username: 3–32 letters/digits; password: 16+ "
                                        f"characters.</p><a href={P}/once/{esc(request.match_info['token'])}>Back</a></div>")
        back = f"<a href={P}/once/{esc(request.match_info['token'])}>Back</a></div>"
        target = None
        if not first:                                     # an existing owner: maybe a new password + 2FA key
            target = db.one("SELECT username, disabled FROM owners WHERE username = ?", (username,)) if username else \
                db.one("SELECT username, disabled FROM owners ORDER BY disabled, rowid LIMIT 1")
            if target is None:
                return page("Not possible", f"<div class=card><p class=err>There's no login called "
                                            f"{esc(username)}.</p>{back}")
            if target["disabled"]:
                return page("Not possible", f"<div class=card><p class=err>{esc(target['username'])} is switched off. "
                                            f"Switch it on again in the security panel (on the server: <code>python3 "
                                            f"-m control_plane security-link</code>).</p>{back}")
            if password and (len(password) < 16 or password != str(data.get("password2", ""))):
                return page("Not possible", "<div class=card><p class=err>The new password needs 16+ characters, "
                                            f"the same twice.</p>{back}")
        if not websettings.use_login_link(db, request.match_info["token"]):
            db.audit("system", "owner.login_link_failed", detail=ip)
            raise go("/login?e=Link+expired+or+used")
        extra = ""
        stamp = 0
        if first:
            totp = new_secret()
            db.run("INSERT INTO owners (username, password_hash, totp_secret) VALUES (?, ?, ?)",
                   (username, hash_password(password), totp))
            db.audit(f"owner:{username}", "owner.create", detail=f"one-time link from {ip}")
            extra = (f"<div class=card><h2>Your 2FA key – add it now</h2><p>Authenticator app → add account → enter "
                     f"key manually (time-based, 6 digits):</p><p><code style='font-size:1.2rem'>{esc(totp)}</code></p>"
                     f"<p class=muted>Or open: <code>{esc(otpauth_uri(totp, username, 'RCE SaaS owner'))}</code></p>"
                     "<p>You need it with your password for every normal login.</p></div>")
        else:
            username = target["username"]
            if password:                                  # locked out: new password + new 2FA key
                totp = new_secret()
                db.run("UPDATE owners SET password_hash = ?, totp_secret = ? WHERE username = ?",
                       (hash_password(password), totp, username))
                passkeys.remove_user(username)
                stamp = end_logins(username)
                db.audit(f"owner:{username}", "owner.reset", detail=f"one-time link from {ip}")
                extra = (f"<div class=card><h2>✅ New password set – your new 2FA key, add it now</h2><p>Authenticator "
                         f"app → add account → enter key manually (time-based, 6 digits):</p><p><code "
                         f"style='font-size:1.2rem'>{esc(totp)}</code></p><p class=muted>Or open: <code>"
                         f"{esc(otpauth_uri(totp, username, 'RCE SaaS owner'))}</code></p><p>The old key and your "
                         "passkeys don't work any more – make a new passkey under Settings if you like.</p></div>")
        db.audit(f"owner:{username}", "owner.login", detail=f"one-time link from {ip}")
        resp = page("Signed in", f"<h1>Signed in as {esc(username)}</h1>{extra}<p><a href={P}/settings>⚙️ Settings"
                                 f"</a> · <a href={P}/>Owner panel</a></p>")
        sess.issue(resp, f"o:{username}", request, path=P or "/", at=stamp + 1 if stamp else None)
        return resp

    # ------------------------------------------------------------ More owners (invites)

    INVITE_TTL = 48 * 3600

    def _invites() -> dict:
        row = db.one("SELECT value FROM settings_kv WHERE key = 'owner_invites'")
        data = json.loads(row["value"]) if row else {}
        now = time.time()
        return {h: v for h, v in data.items() if v.get("until", 0) > now}

    def _save_invites(data: dict) -> None:
        db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('owner_invites', ?)", (json.dumps(data),))

    def _invite(token: str) -> tuple[str, dict] | None:
        key = hashlib.sha256(str(token or "").encode()).hexdigest()
        found = _invites().get(key)
        return (key, found) if found else None

    def base_url(request) -> str:
        proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() or request.scheme
        return f"{proto}://{request.host}{P}"

    async def owners_page(request, msg: str = ""):
        who = owner(request)
        def actions(name: str) -> str:
            if name == who:
                return f"<a class=btn href={P}/account>🔑 Change my password / 2FA</a>"
            return (f"<details class=inline><summary>Set password</summary><form method=post "
                    f"action='{esc(P)}/owners/{esc(name)}/password'>{hidden(request)}<input name=password type=password "
                    f"minlength={MIN_OWNER_PASSWORD} required autocomplete=new-password placeholder='New password "
                    f"({MIN_OWNER_PASSWORD}+ characters)'> <input name=password2 type=password required "
                    f"autocomplete=new-password placeholder='Again'> <input name=code inputmode=numeric required "
                    f"autocomplete=one-time-code placeholder='Your 2FA code'> <button>Set</button></form></details> "
                    + button(request, f"/owners/{name}/reset", "Reset link",
                             confirm=f"Make a one-time link for {name} to choose a new password and a new 2FA key? "
                                     f"Their current password, 2FA key and passkeys stop working when they use it.")
                    + " " + button(request, f"/owners/{name}/remove", "Remove", danger=True,
                                   confirm=f"Remove {name} from the owner panel?"))
        rows = "".join(
            f"<tr><td><b>{esc(o['username'])}</b>{' <span class=muted>(you)</span>' if o['username'] == who else ''}"
            f"</td><td>{pill('active' if (o['role'] or 'owner') == 'owner' else 'trial')} "
            f"{esc(ROLES.get(o['role'] or 'owner', ''))}{' ' + pill('disabled') if o['disabled'] else ''}</td><td>🔐 2FA app · {passkeys.count(o['username'])} "
            f"passkey(s)</td><td>{actions(o['username'])}</td></tr>"
            for o in db.q("SELECT username, role, disabled FROM owners ORDER BY rowid"))
        pending = "".join(
            f"<tr><td>{esc(v['username'])} <span class=muted>({'password reset' if v.get('reset') else esc(v.get('role', 'owner'))})</span></td><td "
            f"class=muted>by {esc(v.get('by', ''))}, until "
            f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(v['until']))} UTC</td><td>"
            + button(request, f"/owners/invites/{k[:16]}/cancel", "Cancel", danger=True) + "</td></tr>"
            for k, v in _invites().items())
        return page("Owners", f"""<div class=kicker>ADMIN</div><h1>Owners</h1>{msg}
<p class=muted><b>Owners</b> can do everything (customers, servers, billing, settings, updates, other owners).
<b>Staff</b> – e.g. your team mates – can add customers, start free trials, create servers, open customers' panels and
dashboards and make password links; nothing else (no settings, packages, domains, updates, removing or suspending).</p>
<div class=card><h2>People with access</h2><table>{rows}</table>
<p class=muted>🔐 <b>2FA is required for everyone:</b> every password login needs the 6-digit code from their
authenticator app – the only other way in is a passkey. <b>Set password</b> changes someone's password at once (you
confirm with your own 2FA code) and signs them out everywhere, the Android app too. <b>Reset link</b> lets them choose a
new password and get a new 2FA key themselves (e.g. a lost phone) – you never see it.</p>
<p class=muted>🔒 <b>Every login of the platform</b> (also customers and their servers' panels) is in the security panel. It
opens only with a one-time link from the server: <code>sudo python3 -m control_plane security-link</code></p></div>
<div class=card><h2>➕ Add a person</h2><p class=muted>You get a one-time link (48 hours). They open it, choose their
password and add the 2FA key to their authenticator app – you never see their password.</p>
<form method=post action={P}/owners/invite>{hidden(request)}<input name=username placeholder="Their username"
required pattern="[A-Za-z0-9_.-]{{3,32}}"> <select name=role><option value=staff>Staff – customers only</option>
<option value=owner>Owner – everything</option></select> <button>Create invite link</button></form>
{f'<h3>Open invites and reset links</h3><table>{pending}</table>' if pending else ''}</div>""")

    async def owners_get(request):
        return await owners_page(request)

    async def owner_invite(request):
        who = owner(request)
        data = await sess.form(request)
        username = str(data.get("username") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            return await owners_page(request, "<p class=err>Username: 3–32 letters, digits, _ . or -</p>")
        if db.one("SELECT 1 FROM owners WHERE lower(username) = ?", (username.lower(),)) or any(
                v["username"].lower() == username.lower() for v in _invites().values()):
            return await owners_page(request, "<p class=err>That username exists or is already invited.</p>")
        token = secrets.token_urlsafe(32)
        invites = _invites()
        role = str(data.get("role") or "staff")
        role = role if role in ROLES else "staff"
        invites[hashlib.sha256(token.encode()).hexdigest()] = {"username": username, "by": who, "role": role,
                                                               "until": int(time.time()) + INVITE_TTL}
        _save_invites(invites)
        db.audit(f"owner:{who}", "owner.invite", detail=f"{username} ({role})")
        link = f"{base_url(request)}/invite/{token}"
        return await owners_page(request, f"""<div class=card><h2>✅ Invite for {esc(username)}</h2><p>Send them this
link – it works once, for 48 hours (shown only now):</p><pre style="white-space:pre-wrap;user-select:all">{esc(link)}</pre>
</div>""")

    async def invite_cancel(request):
        who = owner(request)
        await sess.form(request)
        invites = _invites()
        for key in [k for k in invites if k.startswith(request.match_info["key"])]:
            db.audit(f"owner:{who}", "owner.invite_cancel", detail=invites.pop(key)["username"])
        _save_invites(invites)
        raise go("/owners")

    async def owner_remove(request):
        who = owner(request)
        await sess.form(request)
        name = request.match_info["name"]
        if name == who:
            return await owners_page(request, "<p class=err>You can't remove yourself.</p>")
        if db.one("SELECT 1 FROM owners WHERE username = ?", (name,)) is None:
            raise go("/owners")
        if role_of(name) == "owner" and db.one("SELECT 1 FROM owners WHERE role = 'owner' AND disabled = 0 AND "
                                               "username != ?", (name,)) is None:
            return await owners_page(request, "<p class=err>The last owner can't be removed.</p>")
        db.run("DELETE FROM owners WHERE username = ?", (name,))
        passkeys.remove_user(name)
        db.audit(f"owner:{who}", "owner.remove", detail=name)
        raise go("/owners")                              # their sessions end at once (owner() checks the table)

    def end_logins(name: str) -> int:
        """Every browser login (owner() compares the time) and every app token of this person stops working.
        Returns the stamp; a login that should stay is issued with at=stamp + 1."""
        from control_plane import owner_reset
        return owner_reset.end_logins(db, name)

    def new_password_problem(data: dict) -> str:
        password = str(data.get("password") or "")
        if len(password) < MIN_OWNER_PASSWORD:
            return f"The new password needs {MIN_OWNER_PASSWORD}+ characters."
        if password != str(data.get("password2") or ""):
            return "The two new passwords aren't the same."
        return ""

    def own_code_ok(name: str, code: str) -> bool:
        from web.totp import matching_step
        row = db.one("SELECT totp_secret FROM owners WHERE username = ?", (name,))
        return row is not None and matching_step(row["totp_secret"], str(code or "").strip()) is not None

    async def owner_set_password(request):
        """An owner sets another person's password (confirmed with the owner's own 2FA code)."""
        from web.users import hash_password
        who = owner(request)
        data = await sess.form(request)
        name = request.match_info["name"]
        if name == who:
            raise go("/account")
        if db.one("SELECT 1 FROM owners WHERE username = ?", (name,)) is None:
            raise go("/owners")
        if user_limiter.hit("setpw:" + who) is not None:
            return await owners_page(request, "<p class=err>Too many tries – wait a few minutes.</p>")
        problem = new_password_problem(data)
        if not problem and not own_code_ok(who, data.get("code")):
            problem = "Wrong 2FA code (yours, from your authenticator app)."
        if problem:
            return await owners_page(request, f"<p class=err>{esc(problem)}</p>")
        db.run("UPDATE owners SET password_hash = ? WHERE username = ?", (hash_password(str(data["password"])), name))
        end_logins(name)
        db.audit(f"owner:{who}", "owner.password_set", detail=name)
        return await owners_page(request, f"<p class=ok>✅ New password for <b>{esc(name)}</b> – they're signed out "
                                          f"everywhere. Their 2FA key stays the same.</p>")

    async def owner_reset_link(request):
        """A one-time link (48 h): they choose a new password and get a new 2FA key; their passkeys are removed."""
        who = owner(request)
        await sess.form(request)
        name = request.match_info["name"]
        if name == who or db.one("SELECT 1 FROM owners WHERE username = ?", (name,)) is None:
            raise go("/owners")
        invites = {k: v for k, v in _invites().items() if not (v.get("reset") and v["username"] == name)}
        token = secrets.token_urlsafe(32)
        invites[hashlib.sha256(token.encode()).hexdigest()] = {"username": name, "by": who, "reset": True,
                                                               "role": role_of(name), "until": int(time.time()) + INVITE_TTL}
        _save_invites(invites)
        db.audit(f"owner:{who}", "owner.reset_link", detail=name)
        link = f"{base_url(request)}/invite/{token}"
        return await owners_page(request, f"""<div class=card><h2>🔗 Reset link for {esc(name)}</h2><p>Send them this
link – it works once, for 48 hours (shown only now). Until they use it, their current login keeps working:</p>
<pre style="white-space:pre-wrap;user-select:all">{esc(link)}</pre></div>""")

    def ipbans_page(request, msg: str = "") -> web.Response:
        from control_plane import ipbans
        bans = sorted(ipbans.all_bans(db).items(), key=lambda kv: -kv[1].get("at", 0))
        rows = "".join(
            f"<tr><td><code>{esc(k)}</code></td><td>{esc(v.get('why') or '–')}</td><td class=muted>"
            f"{esc(v.get('by', ''))}, {time.strftime('%Y-%m-%d %H:%M', time.gmtime(v.get('at', 0)))} UTC</td><td>"
            + (f"until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(v['until']))} UTC" if v.get("until") else "for good")
            + "</td><td>" + button(request, "/ipbans/remove?target=" + quote(k, safe=""), "Lift", danger=True)
            + "</td></tr>" for k, v in bans)
        recent = db.q("SELECT at, actor, detail FROM audit_log WHERE action IN ('owner.login_failed', 'owner.login') "
                      "ORDER BY id DESC LIMIT 8")
        hint = "".join(f"<li><code>{esc(r['detail'] or '')}</code> <span class=muted>– {esc(r['actor'])}, "
                       f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['at']))} UTC</span></li>" for r in recent)
        return page("IP bans", f"""<div class=kicker>ADMIN</div><h1>🚫 IP bans</h1>{msg}
<p class=muted>A banned address can't open <b>anything</b> of the platform: the shop, this owner panel, every server's
control panel and player website, customers' own domains and the apps. It gets "Access blocked". The owner panel on
127.0.0.1 (on the server itself) always stays open – your way back in if you ever lock yourself out.</p>
<div class=card><h2>➕ Ban an address</h2><form method=post action={P}/ipbans>{hidden(request)}<input name=target
required placeholder="1.2.3.4 or 1.2.3.0/24"> <input name=why placeholder="Reason (only you see it)"> <select
name=minutes><option value=0>For good</option><option value=60>1 hour</option><option value=1440>1 day</option>
<option value=10080>7 days</option><option value=43200>30 days</option></select> <button>Ban</button></form>
<p class=muted>A single address, or a network up to /16 (IPv4) or /32 (IPv6). Your own current address
(<code>{esc(_client_ip(request))}</code>) can't be banned.</p></div>
<div class=card><h2>Banned ({len(bans)})</h2>{f'<table>{rows}</table>' if rows else '<p class=muted>Nobody.</p>'}</div>
{f'<div class=card><h2>Recent owner-panel logins</h2><ul>{hint}</ul></div>' if hint else ''}""")

    async def ipbans_get(request):
        owner(request)
        return ipbans_page(request)

    async def ipbans_add(request):
        from control_plane import ipbans
        who = owner(request)
        data = await sess.form(request)
        target = str(data.get("target") or "").strip()
        try:
            key = ipbans.normalize(target)
            import ipaddress
            mine = ipaddress.ip_address(_client_ip(request))
            if mine in ipaddress.ip_network(key, strict=False):
                return ipbans_page(request, "<p class=err>That's your own address – you'd lock yourself out.</p>")
        except ValueError as exc:
            return ipbans_page(request, f"<p class=err>{esc(str(exc))}</p>")
        try:
            minutes = max(0, min(int(data.get("minutes") or 0), 525_600))
        except ValueError:
            minutes = 0
        key = ipbans.add(db, key, why=str(data.get("why") or ""), by=who, minutes=minutes)
        db.audit(f"owner:{who}", "ip.ban", detail=f"{key}" + (f" for {minutes} min" if minutes else "")
                 + (f" – {str(data.get('why') or '')[:100]}" if data.get("why") else ""))
        return ipbans_page(request, f"<p class=ok>✅ <code>{esc(key)}</code> is banned from every website.</p>")

    async def ipbans_remove(request):
        from control_plane import ipbans
        who = owner(request)
        await sess.form(request)
        target = request.query.get("target", "")
        if ipbans.remove(db, target):
            db.audit(f"owner:{who}", "ip.unban", detail=target[:60])
            return ipbans_page(request, f"<p class=ok>✅ <code>{esc(target)}</code> can open the websites again.</p>")
        return ipbans_page(request)

    def account_page(request, who: str, msg: str = "") -> web.Response:
        pw = f"minlength={MIN_OWNER_PASSWORD} required autocomplete=new-password"
        return page("My login", f"""<p><a href={P}/>← owner panel</a></p><h1>🔑 My login – {esc(who)}</h1>{msg}
<div class=card><h2>Change my password</h2><form method=post action={P}/account/password>{hidden(request)}
<p><input name=current type=password required autocomplete=current-password placeholder="Current password"></p>
<p><input name=password type=password {pw} placeholder="New password ({MIN_OWNER_PASSWORD}+ characters)">
<input name=password2 type=password {pw} placeholder="New password again"></p>
<p><input name=code inputmode=numeric required autocomplete=one-time-code placeholder="2FA code"> <button>Change
password</button></p></form><p class=muted>Your other logins (other browsers, the Android app) are signed out.</p></div>
<div class=card><h2>📱 New 2FA key</h2><p class=muted>For a new phone or authenticator app. The old key stops working
at once – add the new one straight away.</p><form method=post action={P}/account/2fa>{hidden(request)}<input
name=current type=password required autocomplete=current-password placeholder="Current password"> <input name=code
inputmode=numeric required autocomplete=one-time-code placeholder="Current 2FA code"> <button>Make a new 2FA
key</button></form></div><p class=muted>Passkeys: <a href={P}/settings>Settings → Passkeys</a>.</p>""")

    async def account_get(request):
        return account_page(request, owner(request))

    def own_check(who: str, data: dict) -> str:
        from web.users import verify_password
        if user_limiter.hit(f"account:{who}") is not None:       # per account (not the sign-in budget of the IP)
            return "Too many tries – wait a few minutes."
        row = db.one("SELECT password_hash FROM owners WHERE username = ?", (who,))
        if row is None or not verify_password(str(data.get("current") or ""), row["password_hash"]):
            return "Your current password is wrong."
        if not own_code_ok(who, data.get("code")):
            return "Wrong 2FA code."
        return ""

    async def account_password(request):
        from web.users import hash_password
        who = owner(request)
        data = await sess.form(request)
        problem = own_check(who, data) or new_password_problem(data)
        if problem:
            return account_page(request, who, f"<p class=err>{esc(problem)}</p>")
        db.run("UPDATE owners SET password_hash = ? WHERE username = ?", (hash_password(str(data["password"])), who))
        stamp = end_logins(who)
        db.audit(f"owner:{who}", "owner.password_change", detail=_client_ip(request))
        resp = account_page(request, who, "<p class=ok>✅ Password changed. Your other logins are signed out.</p>")
        sess.issue(resp, f"o:{who}", request, path=P or "/", at=stamp + 1)          # this login stays
        return resp

    async def account_2fa(request):
        from web.totp import new_secret, otpauth_uri
        who = owner(request)
        data = await sess.form(request)
        problem = own_check(who, data)
        if problem:
            return account_page(request, who, f"<p class=err>{esc(problem)}</p>")
        totp = new_secret()
        db.run("UPDATE owners SET totp_secret = ? WHERE username = ?", (totp, who))
        db.audit(f"owner:{who}", "owner.2fa_change", detail=_client_ip(request))
        return account_page(request, who, f"""<div class=card><h2>✅ Your new 2FA key – add it now</h2><p>Authenticator
app → add account → enter key manually (time-based, 6 digits):</p><p><code style='font-size:1.2rem'>{esc(totp)}</code></p>
<p class=muted>Or open: <code>{esc(otpauth_uri(totp, who, 'RCE SaaS owner'))}</code></p><p>The old key doesn't work
any more.</p></div>""")

    async def invite_page(request):
        found = _invite(request.match_info["token"])
        if found is None:
            return page("Link used", "<div class=card><h1>This invite doesn't work (any more)</h1><p>An invite works "
                                     "once and for 48 hours – ask for a new one.</p></div>")
        if found[1].get("reset"):
            return page("New login", f"""<h1>New login for {esc(found[1]['username'])}</h1><div class=card>
<p>{esc(found[1].get('by', ''))} sent you this link. Choose a new password (16+ characters) – you get a new 2FA key next.
Your old password, 2FA key and passkeys stop working.</p>
<form method=post action={P}/invite/{esc(request.match_info['token'])}><input name=password type=password
minlength=16 required autocomplete=new-password placeholder="New password (16+ characters)"> <button>Set my new
login</button></form></div>""")
        return page("Owner invite", f"""<h1>Welcome, {esc(found[1]['username'])}</h1><div class=card>
<p>You were invited to the owner panel by {esc(found[1].get('by', ''))}. Choose your password (16+ characters):</p>
<form method=post action={P}/invite/{esc(request.match_info['token'])}><input name=password type=password
minlength=16 required autocomplete=new-password placeholder="Password (16+ characters)"> <button>Create my login</button>
</form><p class=muted>Next you get a 2FA key for your authenticator app.</p></div>""")

    async def invite_use(request):
        from web.totp import new_secret, otpauth_uri
        from web.users import hash_password
        _same_origin(request)
        ip = _client_ip(request)
        if once_limiter.hit("invite:" + ip) is not None:
            raise web.HTTPTooManyRequests(text="Too many tries – wait a few minutes.")
        data = dict(await request.post())
        password = str(data.get("password") or "")
        found = _invite(request.match_info["token"])
        if found is None:
            raise go("/login?e=Invite+expired+or+used")
        if len(password) < 16:
            return page("Owner invite", f"<div class=card><p class=err>The password needs 16+ characters.</p>"
                                        f"<a href={P}/invite/{esc(request.match_info['token'])}>Back</a></div>")
        key, inv = found
        invites = _invites()
        invites.pop(key, None)
        _save_invites(invites)                           # used up, whatever happens next
        username = inv["username"]
        totp = new_secret()
        stamp = 0
        if inv.get("reset"):                             # an existing login: new password + new 2FA key
            if db.one("SELECT 1 FROM owners WHERE username = ?", (username,)) is None:
                raise go("/login?e=That+login+doesn't+exist+any+more")
            db.run("UPDATE owners SET password_hash = ?, totp_secret = ? WHERE username = ?",
                   (hash_password(password), totp, username))
            passkeys.remove_user(username)
            stamp = end_logins(username)
            db.audit(f"owner:{username}", "owner.reset", detail=f"link by {inv.get('by', '')}, from {ip}")
        elif db.one("SELECT 1 FROM owners WHERE lower(username) = ?", (username.lower(),)):
            raise go("/login?e=That+username+exists+already")
        else:
            role = inv.get("role") if inv.get("role") in ROLES else "owner"
            db.run("INSERT INTO owners (username, password_hash, totp_secret, role) VALUES (?, ?, ?, ?)",
                   (username, hash_password(password), totp, role))
            db.audit(f"owner:{username}", "owner.create", detail=f"{role}, invited by {inv.get('by', '')} from {ip}")
        resp = page("Welcome", f"""<h1>✅ You're in, {esc(username)}</h1><div class=card><h2>Your 2FA key – add it now</h2>
<p>Authenticator app → add account → enter key manually (time-based, 6 digits):</p><p><code
style='font-size:1.2rem'>{esc(totp)}</code></p><p class=muted>Or open: <code>{esc(otpauth_uri(totp, username,
'RCE SaaS owner'))}</code></p><p>You need it with your password for every normal login – or create a passkey under
Settings.</p></div><p><a href={P}/>Open the owner panel</a></p>""")
        sess.issue(resp, f"o:{username}", request, path=P or "/", at=stamp + 1 if stamp else None)
        return resp

    def settings_form(request, msg: str = "") -> web.Response:
        insecure = request.headers.get("X-Forwarded-Proto", request.scheme) != "https" and request.host.split(":")[0] \
            not in ("127.0.0.1", "localhost")
        groups: dict[str, list[str]] = {}
        for f in websettings.FIELDS:
            cur = websettings.shown(f.key)
            if f.secret:
                inp = (f"<input name={f.key} type=password autocomplete=off style='width:100%' "
                       f"placeholder='{esc(cur)} – leave empty to keep'>"
                       + (f"<label><input type=checkbox name=clear_{f.key} value=1> remove</label>"
                          if cur != "not set" else ""))
            elif f.kind == "theme":
                from web.panel_themes import THEMES
                cur = websettings.panel_theme()
                inp = (f"<select name={f.key} style='width:100%'>" + "".join(
                    f"<option value={k}{' selected' if k == cur else ''}>{esc(label)}</option>"
                    for k, label in THEMES.items()) + "</select>")
            else:
                inp = f"<input name={f.key} value='{esc(cur)}' style='width:100%'>"
            groups.setdefault(f.group, []).append(
                f"<p><b>{esc(f.label)}</b>{' <span class="pill warn">restart</span>' if f.restart else ''}<br>{inp}"
                + (f"<br><span class=muted>{esc(f.help)}</span>" if f.help else "") + "</p>")
        body = "".join(f"<div class=card><h2>{esc(g)}</h2>{''.join(items)}</div>" for g, items in groups.items())
        warn = ("<p class=err>⚠️ This page isn't on HTTPS – keys you type travel unencrypted. Prefer the "
                "https://portal.&lt;domain&gt;/management address once it works.</p>") if insecure else ""
        return page("Settings", f"""<p><a href={P}/>← owner panel</a></p><h1>⚙️ Settings</h1>{warn}
{f'<p class=muted>{msg}</p>' if msg else ''}<p class=muted>Saved encrypted in the control plane's database; they win over
/etc/rce-saas.env. The master key and the session secret stay in that file only.</p>
<p><a class=btn href={P}/account>🔑 Change my password / 2FA key</a></p>
{passkey_card(request, owner(request))}
<form method=post action={P}/settings>{hidden(request)}{body}<button>Save</button></form>
<div class=card><h2>☁️ Set up Cloudflare (every website through one tunnel)</h2><p class=muted>Paste a Cloudflare API
token with <b>Account › Cloudflare Tunnel › Edit</b>, <b>Zone › DNS › Edit</b> and <b>Zone › Zone › Read</b>. It's used
once for the setup and <b>not stored</b>. Creates the tunnel, the record *.{esc(settings.base_domain)} and moves the old
addresses of your adopted servers. No Caddy and no open ports needed.</p>
<form method=post action={P}/cloudflare>{hidden(request)}<input name=api_token type=password autocomplete=off
style="width:100%" placeholder="Cloudflare API token" required><br><br><button>Set up Cloudflare</button></form></div>
<div class=card><h2>🅿️ PayPal</h2><p>Mode now: <b>{esc(settings.paypal_mode)}</b>
{'' if settings.paypal_client_id else '– no keys saved yet'}. Sandbox and live use <b>different</b> Client IDs and
Secrets – for real payments set the mode to <code>live</code> and enter the keys of your <b>Live</b> app.</p>
<form method=post action={P}/paypal-test>{hidden(request)}<button>🔌 Test PayPal</button></form>
<p class=muted>The test also creates a 1.00 test order (never paid) to see whether PayPal lets your account take
payments.</p>
<details><summary>A customer sees “Transaction declined – to comply with international regulations”</summary>
<p>That page comes from PayPal's own compliance check – the order was created correctly, PayPal then refuses the
payment. The bot can't switch this off. What causes it, most likely first:</p><ol>
<li><b>Your PayPal account isn't fully verified.</b> Log in on paypal.com and look at the bell / Resolution Centre:
finish everything PayPal asks for (confirm e-mail, identity, address, business details, bank account). The account
behind the Live keys must be a <b>Business</b> account.</li>
<li><b>The buyer.</b> Their country, a VPN, or a restriction on their PayPal account. Ask them to switch the VPN off
and try again, or to pay with another PayPal account.</li>
<li><b>You paid yourself</b> – a payment from the same PayPal account (or one linked to it) that receives the money
is always refused. Test with a different account.</li>
<li><b>Countries.</b> Some countries can only pay abroad or only receive from abroad (e.g. India, Turkey, Brazil,
Egypt) – buyer and seller in such a country don't work together.</li></ol>
<p>If the Test button above is green and it still happens for every buyer, only PayPal's support can tell you the
reason (ask for “compliance decline on Orders v2 checkout”). Until then: let the customer pay another way and use
<b>➕ Add paid time</b> on their customer page (or <b>+30 days</b> in their HQ channel).</p></details></div>""")

    async def paypal_test(request):
        owner(request)
        await sess.form(request)
        from support.paypal import diagnose
        first = next(iter(plans.listed(db)), None)
        out = await diagnose(settings.paypal_client_id, settings.paypal_secret, settings.paypal_mode,
                             probe_currency=(first["currency"] if first else "eur").upper())
        return settings_form(request, "PayPal test: " + esc(out["text"]))

    async def settings_page(request):
        who = owner(request)
        if is_staff.get():                               # staff: only their own passkeys
            return page("Settings", f"<div class=kicker>ACCOUNT</div><h1>Your account</h1>{passkey_card(request, who)}")
        return settings_form(request)

    async def settings_save(request):
        who = owner(request)
        data = await sess.form(request)
        try:
            changed_keys = websettings.save(db, box, data, actor=f"owner:{who}")
        except websettings.SettingsError as exc:
            return page("Not saved", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/settings>Back</a></div>")
        websettings.refresh(settings, list(websettings.saved(db, box)))
        if "CP_PANEL_THEME" in changed_keys:
            websettings.sync_panel_theme(db)
        await changed()                                  # servers pick up e.g. a new AI key (restart by themselves)
        restart = [k for k in changed_keys if websettings.BY_KEY[k].restart]
        msg = ("✅ Saved: " + ", ".join(changed_keys)) if changed_keys else "Nothing changed."
        if restart:
            msg += (" – restart the control plane for " + ", ".join(restart) +
                    " (systemctl restart rce-saas, or stop and start `run`).")
        return settings_form(request, esc(msg))

    async def cloudflare_setup(request):
        from control_plane import cftunnel
        from support.cloudflare import CloudflareError
        who = owner(request)
        data = await sess.form(request)
        try:
            out = await cftunnel.setup(db, box, settings, str(data.get("api_token", "")))
        except CloudflareError as exc:
            return page("Not done", f"<div class=card><p class=err>{esc(exc)}</p><a href={P}/settings>Back</a></div>")
        db.audit(f"owner:{who}", "cloudflare.setup.web")
        rows = "".join(f"<li><code>{esc(h)}</code>: {esc(v)}</li>" for h, v in out["dns"].items())
        return page("Cloudflare", f"""<p><a href={P}/settings>← settings</a></p><h1>☁️ Cloudflare is set up</h1>
<div class=card><p>Tunnel {esc(out['tunnel'])} for <b>{esc(out['domain'])}</b>. DNS:</p><ul>{rows}</ul>
<p>The API token wasn't saved. <b>Restart the control plane</b> (<code>systemctl restart rce-saas</code>) – it then
starts the tunnel and every website is online at its address.</p></div>""")

    async def suggestions_page(request):
        owner(request)
        from control_plane import hq_ideas
        msg = esc(request.query.get("m", ""))
        want = request.query.get("status", "")
        rows = hq_ideas.listing(db, want if want in hq_ideas.STATUSES else None, limit=500)
        counts = {k: db.one("SELECT COUNT(*) AS n FROM suggestions WHERE status = ?", (k,))["n"]
                  for k in hq_ideas.STATUSES}
        tabs = " · ".join([f"<a href={P}/suggestions>All</a>"] + [
            f"<a href='{P}/suggestions?status={k}'>{esc(hq_ideas.label(k))} ({counts[k]})</a>" for k in hq_ideas.STATUSES])
        def form(r) -> str:
            opts = "".join(f"<option value={k}{' selected' if k == r['status'] else ''}>{esc(hq_ideas.label(k))}</option>"
                           for k in hq_ideas.STATUSES)
            return (f"<form method=post action={P}/suggestions/{r['id']} class=inline>{hidden(request)}"
                    f"<select name=status>{opts}</select> <input name=note value='{esc(r['note'])}' maxlength=300 "
                    f"placeholder='Note for the board (optional)' style='width:40%'> <button>Save</button> "
                    "<button name=remove value=1 class=danger>Remove</button></form>")
        body = "".join(f"<tr><td>#{r['id']}</td><td>{esc(r['text'])}<br><span class=muted>{esc(r['author_name'])} · "
                       f"{time.strftime('%Y-%m-%d', time.gmtime(r['created_at']))} · 👍 {r['votes']}</span></td>"
                       f"<td>{form(r)}</td></tr>" for r in rows)
        return page("Suggestions", f"""<p><a href={P}/>← owner panel</a></p><h1>💡 Suggestions</h1>
{f'<p class=muted>{msg}</p>' if msg else ''}<p class=muted>Collected by the assistant in the HQ Discord's
<b>#{esc(settings.hq_ideas_channel or '(off)')}</b>. Change a status here – the pinned board updates and the person who
suggested it gets a notice in the channel within a minute.</p><p>{tabs}</p>
<table><tr><th>#</th><th>Suggestion</th><th>Status</th></tr>{body or '<tr><td colspan=3>No suggestions yet.</td></tr>'}
</table>""")

    async def suggestion_save(request):
        who = owner(request)
        data = await sess.form(request)
        from control_plane import hq_ideas
        sid = int(request.match_info["id"])
        try:
            if data.get("remove"):
                hq_ideas.remove(db, sid, f"owner:{who}")
                raise go(f"/suggestions?m=Removed+%23{sid}")
            hq_ideas.set_status(db, sid, str(data.get("status", "")), str(data.get("note", "")), f"owner:{who}")
        except ValueError as exc:
            raise go("/suggestions?m=" + quote_plus(str(exc))) from None
        raise go(f"/suggestions?m=Saved+%23{sid}")

    async def audit(request):
        owner(request)
        rows = db.q("SELECT * FROM audit_log ORDER BY id DESC LIMIT 300")
        body = "".join(f"<tr><td>{time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['at']))}</td><td>{esc(r['actor'])}</td>"
                       f"<td>{esc(r['action'])}</td><td>{esc(r['customer_id'])}</td><td>{esc(r['server_id'])}</td>"
                       f"<td>{esc(r['detail'])}</td></tr>" for r in rows)
        return page("Audit", f"<p><a href={P}/>← back</a></p><h1>Audit log</h1><table><tr><th>When (UTC)</th><th>Who</th>"
                             f"<th>What</th><th>Customer</th><th>Server</th><th>Detail</th></tr>{body}</table>")

    from control_plane import app_api
    from control_plane import security                   # opens only with a one-time link from the server's console
    security.register(app, db, box, prefix=P, frame=lambda title, body: owner_ui.owner_frame(title, body, prefix=P),
                      esc=esc, pill=pill, limiter=RateLimiter(20, 900), same_origin=_same_origin, client_ip=_client_ip)
    app_api.register_owner(app, db, box, settings, supervisor, limiter, user_limiter, role_of, _client_ip)
    app.add_routes([web.get("/login", login_page), web.post("/login", login), web.post("/logout", logout),
                    web.get("/passkey.js", passkey_js), web.post("/login/passkey/options", passkey_login_options),
                    web.post("/login/passkey", passkey_login), web.post("/passkeys/options", passkey_register_options),
                    web.post("/passkeys", passkey_register), web.post(r"/passkeys/{cid:[A-Za-z0-9_-]{1,1400}}/remove",
                                                                      passkey_remove),
                    web.get("/once/{token}", once_page), web.post("/once/{token}", once_use),
                    web.get("/owners", owners_get), web.post("/owners/invite", owner_invite),
                    web.post(r"/owners/invites/{key:[0-9a-f]{16}}/cancel", invite_cancel),
                    web.post(r"/owners/{name:[A-Za-z0-9_.-]{3,32}}/remove", owner_remove),
                    web.post(r"/owners/{name:[A-Za-z0-9_.-]{3,32}}/password", owner_set_password),
                    web.post(r"/owners/{name:[A-Za-z0-9_.-]{3,32}}/reset", owner_reset_link),
                    web.get("/ipbans", ipbans_get), web.post("/ipbans", ipbans_add),
                    web.post("/ipbans/remove", ipbans_remove),
                    web.get("/account", account_get), web.post("/account/password", account_password),
                    web.post("/account/2fa", account_2fa),
                    web.get("/invite/{token}", invite_page), web.post("/invite/{token}", invite_use),
                    web.get("/settings", settings_page), web.post("/settings", settings_save),
                    web.post("/cloudflare", cloudflare_setup), web.post("/paypal-test", paypal_test),
                    web.get("/plans", plans_page), web.post("/plans", plan_save),
                    web.get("/domains", domains_page), web.post("/domains/activate", domains_activate),
                    web.post("/domains/add", domains_add),
                    web.post(r"/plans/{id:\d+}", plan_save), web.post(r"/customers/{id:\d+}/plan", customer_plan),
                    web.get("/", dashboard), web.get(r"/customers/{cid:\d+}", customer), web.get("/audit", audit),
                    web.get("/customers", customers_page), web.get("/servers", servers_page),
                    web.get("/system", system_page), web.get("/suggestions", suggestions_page),
                    web.post(r"/suggestions/{id:\d+}", suggestion_save),
                    web.post(r"/customers/{id:\d+}/{action:grant|suspend|reactivate|comp|remove}", act),
                    web.post("/customers/new", customer_new), web.post(r"/customers/{id:\d+}/server", customer_server), web.post(r"/customers/{id:\d+}/trial", customer_trial),
                    web.post(r"/customers/{id:\d+}/days", customer_days),
                    web.post(r"/grants/{id:\d+}/revoke", act),
                    web.post(r"/servers/{id:\d+}/{action:suspend|reactivate|restart|remove|purge|rcon-reset}", act),
                    web.post(r"/customers/{id:\d+}/feature/{feature:custom_bot|ai|custom_domain}/{on:on|off}", feature_action),
                    web.post("/update/{action:check|install|restart}", update_action),
                    web.get(r"/servers/{id:\d+}/ai", ai_page), web.post(r"/servers/{id:\d+}/ai", ai_send),
                    web.post(r"/servers/{id:\d+}/ai/clear", ai_clear),
                    web.post(r"/servers/{id:\d+}/manager-ai/{on:on|off}", manager_toggle),
                    web.get("/playground", playground_page),
                    web.post(r"/servers/{id:\d+}/playground/{action:token|remove|restart|on|off}",
                             playground_action),
                    web.post(r"/servers/{id:\d+}/token", set_token),
                    web.post(r"/servers/{id:\d+}/shared-bot", shared_bot),
                    web.post(r"/servers/{id:\d+}/open", open_panel),
                    web.post(r"/servers/{id:\d+}/password-link", owner_password_link),
                    web.post(r"/customers/{id:\d+}/dashboard", open_dashboard)])
    return app


def host_stats(supervisor, db: DB) -> dict:
    """CPU load, memory, disk and uptime of the VPS plus each server process' memory (Linux /proc; best effort)."""
    import os
    import shutil

    def fmt(n: float) -> str:
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if n < 1024:
                return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} PB"
    out = {"cores": os.cpu_count() or "?", "load": "–", "mem": "–", "mem_sub": "", "disk": "–", "disk_sub": "",
           "uptime": "–", "procs": []}
    try:
        out["load"] = " / ".join(f"{x:.2f}" for x in os.getloadavg())
    except (OSError, AttributeError):
        pass
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            info = {k.strip(): int(v.split()[0]) * 1024 for k, v in
                    (line.split(":", 1) for line in f if ":" in line)}
        used = info["MemTotal"] - info.get("MemAvailable", info.get("MemFree", 0))
        out["mem"] = f"{100 * used / info['MemTotal']:.0f}%"
        out["mem_sub"] = f"{fmt(used)} of {fmt(info['MemTotal'])}"
    except (OSError, KeyError, ValueError):
        pass
    try:
        du = shutil.disk_usage("/")
        out["disk"], out["disk_sub"] = f"{100 * du.used / du.total:.0f}%", f"{fmt(du.free)} free"
    except OSError:
        pass
    try:
        with open("/proc/uptime", encoding="utf-8") as f:
            secs = float(f.read().split()[0])
        out["uptime"] = f"{int(secs // 86400)}d {int(secs % 86400 // 3600)}h"
    except (OSError, ValueError, IndexError):
        pass
    names = {r["id"]: r["name"] for r in db.q("SELECT id, name FROM servers")}
    for sid, p in sorted((supervisor.procs.items() if supervisor else [])):
        pid = getattr(getattr(p, "process", None), "pid", None) or getattr(p, "pid", None)
        mem = "–"
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        mem = fmt(int(line.split()[1]) * 1024)
        except (OSError, TypeError, ValueError):
            pass
        out["procs"].append({"id": sid, "name": names.get(sid, "?"), "pid": pid, "mem": mem,
                             "state": getattr(p, "state", "?")})
    return out


def mount_owner(portal: web.Application, owner_app: web.Application, prefix: str) -> None:
    """Puts the owner panel on the public portal under prefix (e.g. /management). Its own cookie (path = prefix),
    password + 2FA login, CSRF and rate limits stay the same; customers' portal sessions don't give access."""
    async def to_slash(request):
        raise web.HTTPSeeOther(prefix + "/")
    portal.router.add_get(prefix, to_slash)
    portal.add_subapp(prefix, owner_app)
