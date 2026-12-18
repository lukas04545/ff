"""Built-in reverse proxy: lets ONE listener (the portal's) serve every website, so a single Cloudflare tunnel
(*.<domain> -> the portal port) is enough – no Caddy, no open ports, no certificates on the server.

  portal.<domain> (and <domain>)   -> the portal itself (and the owner panel under /management)
  <slug>.<domain>                  -> that server's own web port on 127.0.0.1 (running), or its "paused" page
  an old address of an adopted server (host_alias:<host> in settings_kv) -> that server
  a customer's own domain (domains table, paid add-on; arrives via Cloudflare for SaaS) -> that server

Banned IP addresses (ipbans.py, owner panel → 🚫 IP bans) get "Access blocked" here, before anything else.
X-Forwarded-For is always set to the visitor (the tenant treats 127.0.0.1 WITHOUT it as "this PC" – trusted), and
the Host header is kept, so the tenant's own same-origin checks see its real address.
"""
from __future__ import annotations

import aiohttp
from aiohttp import web
from multidict import CIMultiDict

from control_plane import ipbans
from control_plane.db import DB
from control_plane.settings import Settings

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length"}
MAX_BODY = 2 * 1024 * 1024
BLOCKED_PAGE = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                "<title>Access blocked</title><body style='font-family:sans-serif;background:#0b0e1a;color:#e8ecf8;"
                "display:flex;align-items:center;justify-content:center;height:90vh;margin:0;text-align:center'>"
                "<div><h1>⛔ Access blocked</h1><p>Your address isn't allowed on this site.</p></div>")


def _host(request: web.Request) -> str:
    return (request.headers.get("Host") or "").split(":")[0].strip().lower().rstrip(".")


def portal_host(settings: Settings) -> str:
    return settings.portal_url.split("://", 1)[-1].split("/", 1)[0].split(":")[0].lower()


def resolve(db: DB, settings: Settings, host: str) -> tuple[str, dict | None]:
    """("portal" | "tenant" | "paused" | "unknown", server row)."""
    domain = settings.base_domain.lower()
    if not host or host in (portal_host(settings), f"portal.{domain}", domain, "127.0.0.1", "localhost"):
        return "portal", None
    alias = db.one("SELECT value FROM settings_kv WHERE key = ?", (f"host_alias:{host}",))
    own = None if alias else db.one("SELECT server_id FROM domains WHERE hostname = ? AND status != 'removed'", (host,))
    if alias or own:                                 # an old address, or the customer's own domain
        sid = int(alias["value"]) if alias else own["server_id"]
        row = db.one("SELECT * FROM servers WHERE id = ? AND status != 'deleted'", (sid,))
    elif host.endswith("." + domain) and "." not in host[:-len(domain) - 1]:
        row = db.one("SELECT * FROM servers WHERE slug = ? AND status != 'deleted'", (host[:-len(domain) - 1],))
    else:
        return "portal", None                       # any other name: the portal answers as usual
    if row is None:
        return "unknown", None
    # waiting for its bot ("awaiting_token") runs too: its control panel works before the bot is in a Discord
    return ("tenant" if row["status"] in ("active", "awaiting_token") else "paused"), dict(row)


def middleware(db: DB, settings: Settings):
    session: dict[str, aiohttp.ClientSession] = {}

    @web.middleware
    async def proxy(request: web.Request, handler):
        # every website, the portal and the owner panel; both the visitor Cloudflare names and the connection itself
        if any(ipbans.banned(db, ip) is not None
               for ip in {(request.headers.get("CF-Connecting-IP") or "").strip(), request.remote or ""} if ip):
            raise web.HTTPForbidden(text=BLOCKED_PAGE, content_type="text/html",
                                    headers={"Cache-Control": "no-store"})
        kind, row = resolve(db, settings, _host(request))
        if kind == "portal":
            return await handler(request)
        if kind == "unknown":
            raise web.HTTPNotFound(text="There's no server at this address.")
        if kind == "paused":
            raise web.HTTPSeeOther(f"{settings.portal_url}/paused/{row['slug']}")
        if request.content_length and request.content_length > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(MAX_BODY, request.content_length)
        body = await request.read()
        if len(body) > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(MAX_BODY, len(body))
        headers = CIMultiDict((k, v) for k, v in request.headers.items() if k.lower() not in HOP)
        visitor = (request.headers.get("CF-Connecting-IP") or request.remote or "").strip()
        headers["X-Forwarded-For"] = visitor or "0.0.0.0"
        headers["X-Forwarded-Proto"] = request.headers.get("X-Forwarded-Proto") or "https"
        headers["Host"] = request.headers.get("Host", "")
        if "s" not in session or session["s"].closed:
            session["s"] = aiohttp.ClientSession(auto_decompress=False, timeout=aiohttp.ClientTimeout(total=120),
                                                 cookie_jar=aiohttp.DummyCookieJar())
        try:
            async with session["s"].request(request.method, f"http://127.0.0.1:{row['web_port']}{request.path_qs}",
                                            headers=headers, data=body or None, allow_redirects=False) as resp:
                data = await resp.read()
                out = CIMultiDict((k, v) for k, v in resp.headers.items() if k.lower() not in HOP)
                return web.Response(body=data, status=resp.status, headers=out)
        except (aiohttp.ClientError, OSError, TimeoutError):
            return web.Response(status=502, text="This server's website is starting – try again in a moment.")

    return proxy
