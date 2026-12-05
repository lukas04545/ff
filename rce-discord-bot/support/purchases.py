"""What a Discord account bought – on this server and on the bot's other servers (servers.py).

Used by the ticket AI's store credit offers (cogs/ticket_orders.py): "everyone who bought a kit on another server
gets a 15 USD gift card". Only real records count, never what a player says or shows in a picture:
  * web store orders that were paid (PayPal / gift card – not the admin key), by Discord account or linked player
  * kit purchases staff approved in a ticket (kit requests)
Each server keeps its own records; the others are asked through /internal/purchases.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

KIT_KINDS = ("kit", "custom", "addon", "cart")       # web store orders that are kits (a basket holds kits/bundles)
PAID = ("paid", "delivered")
WHERE = ("other", "this", "any")                     # or one server's id
BOUGHT = ("kit", "anything")
MAX_ROWS = 5000


def _epoch(value) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0


def local_purchases(db, server_id: str, *, user_id: int | None = None, player: str | None = None) -> list[dict]:
    """This server's purchases: [{"user_id", "player", "server", "what", "kind", "amount", "currency", "at",
    "source"}] – of one account (user_id and/or their linked player) or, without both, of everyone."""
    out: list[dict] = []
    columns = {r["name"] for r in db._db.execute("PRAGMA table_info(store_orders)")}
    sql = ("SELECT * FROM store_orders WHERE status IN (?, ?) AND admin_key = 0 AND total > 0"
           + (" AND parent_id IS NULL" if "parent_id" in columns else ""))
    args: list = list(PAID)
    if user_id is not None or player:
        sql += " AND (user_id = ? OR (? != '' AND LOWER(player) = LOWER(?)))"
        args += [int(user_id or 0), player or "", player or ""]
    for r in db._db.execute(sql + " ORDER BY id DESC LIMIT ?", [*args, MAX_ROWS]).fetchall():
        shop = (r["shop_server"] if "shop_server" in columns else None) or server_id
        out.append({"user_id": r["user_id"], "player": r["player"], "server": shop, "what": r["title"],
                    "kind": "kit" if r["kind"] in KIT_KINDS else r["kind"], "amount": r["total"],
                    "currency": r["currency"], "at": _epoch(r["paid_at"] or r["created_at"]), "source": "web store"})
    sql, args = "SELECT * FROM kit_requests WHERE status = 'approved'", []
    if user_id is not None or player:
        sql += " AND user_id = ?"
        args.append(int(user_id or 0))
    for r in db._db.execute(sql + " ORDER BY id DESC LIMIT ?", [*args, MAX_ROWS]).fetchall():
        out.append({"user_id": r["user_id"], "player": None, "server": server_id, "what": r["kit"], "kind": "kit",
                    "amount": None, "currency": None, "at": _epoch(r["decided_at"] or r["created_at"]),
                    "source": "ticket (approved by staff)"})
    return out


async def purchases_everywhere(db, *, user_id: int | None = None, player: str | None = None,
                               only: str | None = None) -> tuple[list[dict], list[str]]:
    """Purchases on every server of this bot (only=<server id>: just that one). -> (purchases, servers that
    couldn't be asked)."""
    import servers
    me = servers.server_id()
    found: list[dict] = []
    missing: list[str] = []
    for s in servers.all_servers():
        sid = s["id"]
        if only and sid != only:
            continue
        if sid == me:
            found += local_purchases(db, me, user_id=user_id, player=player)
            continue
        if not s.get("enabled", True):
            continue
        data = await servers.ask_server(sid, "purchases", {"user_id": user_id, "player": player or ""}, timeout=8)
        if not isinstance(data, dict) or not isinstance(data.get("purchases"), list):
            missing.append(servers.server_name(sid))
            continue
        found += [p for p in data["purchases"] if isinstance(p, dict)]
    return found, missing


def matching(rule: dict, purchases: list[dict], this_server: str) -> list[dict]:
    """The purchases that fulfil an offer's rule: {"bought": kit|anything, "where": other|this|any|<id>,
    "since": epoch|None}."""
    bought, where, since = rule.get("bought", "kit"), rule.get("where", "any"), int(rule.get("since") or 0)
    out = []
    for p in purchases:
        if bought == "kit" and p.get("kind") != "kit":
            continue
        server = p.get("server") or this_server
        if where == "other" and server == this_server or where == "this" and server != this_server \
                or where not in WHERE and server != where:
            continue
        if since and int(p.get("at") or 0) < since:
            continue
        out.append(p)
    return out


def describe_rule(rule: dict, server_name) -> str:
    """"bought a kit on another server since 2026-11-01" (server_name: id -> name)."""
    what = "bought a kit" if rule.get("bought", "kit") == "kit" else "bought anything"
    where = rule.get("where", "any")
    place = {"other": " on another server", "this": " on this server", "any": ""}.get(where) \
        or f" on {server_name(where)}"
    since = int(rule.get("since") or 0)
    when = f" since {time.strftime('%Y-%m-%d', time.gmtime(since))}" if since else ""
    return what + place + when
