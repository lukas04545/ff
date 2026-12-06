"""Settings: secrets in .env, module settings in config.json (editable with /modules in Discord)."""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path


def load_env(path: str | os.PathLike) -> dict[str, str]:
    """KEY=VALUE lines (# comments, optional quotes). Real environment variables win."""
    values: dict[str, str] = {}
    p = Path(path)
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip()] = value
    for key in list(values):
        if key in os.environ:
            values[key] = os.environ[key]
    for key, value in os.environ.items():
        values.setdefault(key, value)
    return values


def _int(value: str | None, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


class Config:
    def __init__(self, path: str | os.PathLike = "config.json", env: dict[str, str] | None = None):
        self.path = Path(path)
        env = env if env is not None else load_env(self.path.with_name(".env"))
        self.token = env.get("DISCORD_TOKEN", "").strip()
        self.guild_id = _int(env.get("GUILD_ID")) or None                       # instant command sync
        self.owner_ids = {_int(x) for x in env.get("OWNER_IDS", "").replace(";", ",").split(",") if _int(x)}
        self.database = Path(env.get("DATABASE_PATH", "") or self.path.with_name("data") / "playground.db")
        self.bridge_secret = env.get("BRIDGE_SECRET", "").strip()
        self.bridge_peer_url = env.get("BRIDGE_PEER_URL", "").strip()
        self.bridge_port = _int(env.get("BRIDGE_PORT"), 8791) or 8791
        self.bridge_host = env.get("BRIDGE_HOST", "").strip() or "127.0.0.1"
        self.twitch_client_id = env.get("TWITCH_CLIENT_ID", "").strip()
        self.twitch_client_secret = env.get("TWITCH_CLIENT_SECRET", "").strip()
        self.data: dict = {}
        if self.path.is_file():
            self.data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        self.data.setdefault("modules", {})

    # ---------- modules ----------
    def raw(self, name: str) -> dict:
        return self.data["modules"].setdefault(name, {})

    def enabled(self, name: str, default: bool = True) -> bool:
        return bool(self.data["modules"].get(name, {}).get("enabled", default))

    def module(self, name: str, defaults: dict) -> dict:
        """The module's settings: its defaults, overridden by config.json."""
        merged = copy.deepcopy(defaults)
        for key, value in self.data["modules"].get(name, {}).items():
            if key != "enabled":
                merged[key] = value
        return merged

    def set(self, name: str, key: str, value) -> None:
        self.raw(name)[key] = value
        self.save()

    def set_enabled(self, name: str, on: bool) -> None:
        self.set(name, "enabled", bool(on))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".config-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)
