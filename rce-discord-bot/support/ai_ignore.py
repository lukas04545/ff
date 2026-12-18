"""Members the bot's AIs never answer ("never answer @Ryvex again"): the support/chat AI, the ticket AI and the
management AI skip their messages. Kept in the bot's database; the management AI adds and removes them (the bot owner
or the Discord server's owner asks). The bot owner and the Discord server's owner can't be put on it."""
from __future__ import annotations

import time

KEY = "users"


def _store(bot):
    from plugin_api import PluginData
    db = getattr(bot, "db", None)
    return PluginData(db, "ai_ignore") if db is not None else None


def all_ignored(bot) -> dict[str, dict]:
    """{user id: {"name", "why", "by", "at"}}"""
    store = _store(bot)
    if store is None:
        return {}
    try:
        data = store.get(KEY, {}) or {}
    except Exception:  # noqa: BLE001 – a broken store never stops the bot from answering
        return {}
    return data if isinstance(data, dict) else {}


def is_ignored(bot, user_id) -> bool:
    return str(user_id) in all_ignored(bot)


def add(bot, user_id: int, name: str, why: str = "", by: str = "") -> None:
    data = all_ignored(bot)
    data[str(user_id)] = {"name": str(name)[:100], "why": str(why)[:200], "by": str(by)[:100], "at": int(time.time())}
    _store(bot).set(KEY, data)


def remove(bot, user_id) -> bool:
    data = all_ignored(bot)
    if data.pop(str(user_id), None) is None:
        return False
    _store(bot).set(KEY, data)
    return True
