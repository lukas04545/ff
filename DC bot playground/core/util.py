"""Helpers shared by the modules."""
from __future__ import annotations

import re
import string
from datetime import timedelta

import discord

# The bot never pings @everyone, @here or roles. Users only where a module mentions specific people.
SAFE_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=False)
NO_MENTIONS = discord.AllowedMentions.none()
MAX_USER_PINGS = 5

_UNITS = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800, "mo": 2592000, "y": 31536000}
_DUR_RE = re.compile(r"(\d+)\s*(mo|min|sec|[smhdwy])", re.I)


def parse_duration(text: str) -> int | None:
    """'1d2h', '30m', '2w', '90s' -> seconds (None if not a duration). A bare number means minutes."""
    text = (text or "").strip().lower()
    if text.isdigit():
        return int(text) * 60 or None
    parts = _DUR_RE.findall(text)
    if not parts or _DUR_RE.sub("", text).strip(" ,"):
        return None
    total = sum(int(n) * _UNITS[u.lower()] for n, u in parts)
    return total or None


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    out = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        n, seconds = divmod(seconds, size)
        if n:
            out.append(f"{n}{unit}")
    return " ".join(out[:2])


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def render(template: str, **values) -> str:
    """'{user} joined {server}' – unknown placeholders stay as they are, never raises. @everyone/@here are
    defused (the bot's allowed mentions block them anyway)."""
    try:
        out = string.Formatter().vformat(str(template), (), _SafeDict(values))
    except (ValueError, IndexError, AttributeError):
        out = str(template)
    return out.replace("@everyone", "@​everyone").replace("@here", "@​here")


def user_pings(user_ids) -> str:
    """Mentions for at most MAX_USER_PINGS specific users."""
    return " ".join(f"<@{int(u)}>" for u in list(dict.fromkeys(user_ids))[:MAX_USER_PINGS])


def is_staff(member: discord.abc.User, staff_role_ids=()) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and (perms.administrator or perms.manage_guild):
        return True
    return any(r.id in set(map(int, staff_role_ids or ())) for r in getattr(member, "roles", ()))


def progress_bar(value: float, total: float, width: int = 12) -> str:
    filled = 0 if total <= 0 else max(0, min(width, round(width * value / total)))
    return "█" * filled + "░" * (width - filled)


def ago(delta: timedelta) -> str:
    return fmt_duration(delta.total_seconds())


def truncate(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"
