"""The admin abuse protection's exclusion list ("Allowed in-game names", ABUSE_EXEMPT_PLAYERS) for the management AI:
read it, add names, take names off. The .env stays the one place it's kept, so the panel shows the same list."""
from __future__ import annotations

import re
from pathlib import Path

from config import load_config, player_key
from envfile import read_env, update_env

KEY = "ABUSE_EXEMPT_PLAYERS"
MAX_NAME, MAX_PER_CALL = 64, 25


def _path(bot) -> Path:
    return Path(getattr(getattr(bot, "web", None), "env_path", None) or ".env")


def names(bot) -> list[str]:
    """As written in the settings (without duplicates)."""
    out: dict[str, str] = {}
    for part in re.split(r"[,;\r\n]", read_env(_path(bot)).get(KEY) or ""):
        if player_key(part):
            out.setdefault(player_key(part), " ".join(part.split()))
    return list(out.values())


def clean(raw) -> tuple[list[str], list[str]]:
    """(usable names, problems) of what the AI passed. Separators inside a name would make two entries of it."""
    good: dict[str, str] = {}
    bad = []
    for item in ([raw] if isinstance(raw, str) else raw if isinstance(raw, list) else [])[:MAX_PER_CALL]:
        # Discord's escape backslashes, quotes and invisible characters aren't part of a gamertag
        name = " ".join(re.sub(r"[\\\"`\u200b-\u200f\u2060\ufeff]", "", str(item)).split())
        if not name:
            continue
        if len(name) > MAX_NAME or re.search(r"[,;<>]", name):
            bad.append(f"“{name[:MAX_NAME]}” isn't an in-game name")
        else:
            good.setdefault(player_key(name), name)
    return list(good.values()), bad


def locked() -> str | None:
    """Why this server can't change its list (None = it can)."""
    from web.server import locked_settings
    if KEY in locked_settings():
        return ("This server uses the main server's abuse protection settings – change the list there (or switch on "
                "“This server has its own abuse protection settings”).")
    return None


async def save(bot, new: list[str]) -> None:
    """Writes the list and applies it at once, like saving the settings page."""
    path = _path(bot)
    update_env(path, {KEY: ", ".join(new)})
    cfg = load_config(path)
    web = getattr(bot, "web", None)
    await (web._apply_live(cfg) if web is not None else bot.apply_config(cfg))
