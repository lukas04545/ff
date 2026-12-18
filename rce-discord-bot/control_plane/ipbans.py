"""IP bans for every website of the platform: the shop/portal, the owner panel, every server's control panel and
player website, customers' own domains and the apps' API – they all come in through the portal's listener
(hostproxy.py), which refuses a banned address before anything else.

Kept in settings_kv["ip_bans"] as {"<ip or network>": {"why", "by", "at", "until"}} (until 0 = for good). Single
addresses or networks (IPv4 /16 or narrower, IPv6 /32 or narrower); loopback can't be banned, so the owner panel on
127.0.0.1 always stays reachable as the way back in.
"""
from __future__ import annotations

import ipaddress
import json
import time

from control_plane.db import DB

KEY = "ip_bans"
CACHE_SECONDS = 5
MAX_BANS = 5000
_cache: dict[int, tuple[float, list]] = {}


def normalize(text: str) -> str:
    """'1.2.3.4' / '1.2.3.0/24' / '2001:db8::/48' -> the canonical form; ValueError with a reason otherwise."""
    raw = str(text or "").strip()
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        raise ValueError(f"'{raw[:60]}' isn't an IP address or network (e.g. 1.2.3.4 or 1.2.3.0/24).") from None
    if net.is_loopback or (net.version == 4 and net.prefixlen < 16) or (net.version == 6 and net.prefixlen < 32):
        raise ValueError("That range is too wide (or it's this machine) – at most a /16 (IPv4) or /32 (IPv6).")
    return str(net.network_address) if net.num_addresses == 1 else str(net)


def all_bans(db: DB) -> dict[str, dict]:
    row = db.one("SELECT value FROM settings_kv WHERE key = ?", (KEY,))
    try:
        data = json.loads(row["value"]) if row else {}
    except ValueError:
        data = {}
    now = time.time()
    return {k: v for k, v in data.items() if isinstance(v, dict) and not (v.get("until") and v["until"] < now)}


def _save(db: DB, data: dict) -> None:
    db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES (?, ?)", (KEY, json.dumps(data)))
    _cache.pop(id(db), None)


def add(db: DB, target: str, *, why: str = "", by: str = "", minutes: int = 0) -> str:
    key = normalize(target)
    data = all_bans(db)
    if key not in data and len(data) >= MAX_BANS:
        raise ValueError(f"At most {MAX_BANS} IP bans.")
    data[key] = {"why": str(why or "")[:200], "by": str(by or "")[:100], "at": int(time.time()),
                 "until": int(time.time()) + int(minutes) * 60 if minutes and int(minutes) > 0 else 0}
    _save(db, data)
    return key


def remove(db: DB, target: str) -> bool:
    data = all_bans(db)
    key = target if target in data else None
    if key is None:
        try:
            key = normalize(target)
        except ValueError:
            return False
    if data.pop(key, None) is None:
        return False
    _save(db, data)
    return True


def banned(db: DB, ip: str) -> dict | None:
    """The ban that covers this address, or None (cached for a few seconds – this runs on every request)."""
    try:
        addr = ipaddress.ip_address(str(ip or "").strip())
    except ValueError:
        return None
    if addr.is_loopback:
        return None
    hit = _cache.get(id(db))
    if hit is None or time.monotonic() - hit[0] > CACHE_SECONDS:
        rules = []
        for k, v in all_bans(db).items():
            try:
                rules.append((ipaddress.ip_network(k, strict=False), k, v))
            except ValueError:
                continue
        hit = (time.monotonic(), rules)
        _cache[id(db)] = hit
    now = time.time()
    for net, key, entry in hit[1]:
        if addr.version == net.version and addr in net and not (entry.get("until") and entry["until"] < now):
            return {"target": key, **entry}
    return None
