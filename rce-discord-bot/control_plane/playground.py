"""The playground bot – a free extra product, managed ONLY in the owner panel (🧪 Playground).

Per server the owner switches it on and sets its own Discord bot token. The supervisor then runs a second process
next to that server's RCE bot: ``DC bot playground/bot.py`` from the shared code folder, with its own folder
``<server home>/playground`` (config.json, data/, logs/) and only the environment built here. Customers can't see
or change any of it; they configure the playground bot's modules in their Discord (/modules, Manage Server).

Both bots of a server talk through the bridge (../bridge) on 127.0.0.1 only: two ports per server
(BRIDGE_PORT_BASE + 2 × id and + 1) and a secret derived from the server's health token, so another tenant's
process on the same host can't talk to them. The RCE bot opens its bridge only while its playground runs
(``SAAS_BRIDGE=1``), and everything over the bridge is read-only.

The playground token is stored encrypted (AES-GCM, bound to "playground:<id>:token"); one token runs one bot, and
it can never be a server's RCE bot token or the shared bot's.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import signal
import sqlite3
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from control_plane.crypto import SecretBox
from control_plane.db import DB
from control_plane.settings import Settings

log = logging.getLogger("cp.playground")
BRIDGE_PORT_BASE = int(os.environ.get("CP_BRIDGE_PORT_BASE", "40000") or 40000)
FOLDER = "DC bot playground"
BACKOFF = (5, 15, 30, 60, 120, 300)
CRASHLOOP_COUNT, CRASHLOOP_WINDOW = 5, 600
STOP_TIMEOUT = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS playgrounds (
    server_id INTEGER PRIMARY KEY REFERENCES servers(id),
    enabled INTEGER NOT NULL DEFAULT 0,
    ciphertext TEXT,                      -- its Discord bot token (AES-GCM, "playground:<id>:token")
    fingerprint TEXT UNIQUE,              -- one token runs one playground bot
    updated_at INTEGER NOT NULL
);
"""


class PlaygroundError(Exception):
    pass


def ensure(db: DB) -> None:
    db.conn.executescript(SCHEMA)


def code_dir(settings: Settings) -> Path | None:
    """The playground bot's code: installed next to the bot by the updater, or the repository's folder."""
    for d in (settings.bot_dir / FOLDER, settings.bot_dir.parent / FOLDER):
        if (d / "bot.py").is_file():
            return d
    return None


def ports(server_id: int) -> tuple[int, int]:
    """(the RCE bot's bridge port, the playground bot's bridge port) of a server."""
    return BRIDGE_PORT_BASE + 2 * server_id, BRIDGE_PORT_BASE + 2 * server_id + 1


def bridge_secret(health_token: str) -> str:
    return hashlib.sha256(f"{health_token}:bridge".encode()).hexdigest()


def row(db: DB, server_id: int):
    ensure(db)
    return db.one("SELECT * FROM playgrounds WHERE server_id = ?", (server_id,))


def info(db: DB, server_id: int) -> dict:
    r = row(db, server_id)
    return {"enabled": bool(r and r["enabled"]), "has_token": bool(r and r["ciphertext"])}


def active(db: DB, server_id: int) -> bool:
    """Switched on and has a token (the supervisor runs it while its server runs)."""
    i = info(db, server_id)
    return i["enabled"] and i["has_token"]


def token(db: DB, box: SecretBox, server_id: int) -> str:
    r = row(db, server_id)
    return box.decrypt(r["ciphertext"], f"playground:{server_id}:token") if r and r["ciphertext"] else ""


def _server(db: DB, server_id: int):
    s = db.one("SELECT * FROM servers WHERE id = ? AND status != 'deleted'", (server_id,))
    if s is None:
        raise PlaygroundError("No such server.")
    return s


def set_token(db: DB, box: SecretBox, settings: Settings, server_id: int, value: str, *, actor: str) -> None:
    from control_plane.provisioning import TOKEN_SHAPE
    value = (value or "").strip()
    if not TOKEN_SHAPE.match(value):
        raise PlaygroundError("That doesn't look like a Discord bot token (Developer Portal → Bot → Reset Token).")
    s = _server(db, server_id)
    fp = box.fingerprint(value)
    used = db.one("SELECT server_id FROM secrets WHERE kind = 'discord_token' AND fingerprint = ?", (fp,))
    if used is not None or (settings.shared_bot_token and value == settings.shared_bot_token.strip()):
        raise PlaygroundError("That token belongs to an RCE bot – the playground needs its own bot "
                              "(Developer Portal → New Application).")
    ensure(db)
    try:
        db.run("INSERT INTO playgrounds (server_id, enabled, ciphertext, fingerprint, updated_at) VALUES "
               "(?, 0, ?, ?, ?) ON CONFLICT(server_id) DO UPDATE SET ciphertext = excluded.ciphertext, "
               "fingerprint = excluded.fingerprint, updated_at = excluded.updated_at",
               (server_id, box.encrypt(value, f"playground:{server_id}:token"), fp, int(time.time())))
    except sqlite3.IntegrityError:
        raise PlaygroundError("This token already runs another server's playground bot.") from None
    db.audit(actor, "playground.token_set", customer_id=s["customer_id"], server_id=server_id)


def remove_token(db: DB, server_id: int, *, actor: str) -> None:
    s = _server(db, server_id)
    ensure(db)
    db.run("UPDATE playgrounds SET ciphertext = NULL, fingerprint = NULL, enabled = 0, updated_at = ? "
           "WHERE server_id = ?", (int(time.time()), server_id))
    db.audit(actor, "playground.token_removed", customer_id=s["customer_id"], server_id=server_id)


def set_enabled(db: DB, server_id: int, on: bool, *, actor: str) -> None:
    s = _server(db, server_id)
    ensure(db)
    if on and not info(db, server_id)["has_token"]:
        raise PlaygroundError("Set the playground bot's token first.")
    db.run("INSERT INTO playgrounds (server_id, enabled, updated_at) VALUES (?, ?, ?) ON CONFLICT(server_id) "
           "DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at",
           (server_id, int(bool(on)), int(time.time())))
    db.audit(actor, f"playground.{'on' if on else 'off'}", customer_id=s["customer_id"], server_id=server_id)


# ------------------------------------------------------------ environments

def rce_bridge_env(db: DB, server_id: int, health_token: str) -> dict[str, str]:
    """Added to the RCE bot's environment. Always set (pinned over the tenant's .env), empty while off."""
    if not active(db, server_id) or not health_token:
        return {"SAAS_BRIDGE": "0", "BRIDGE_SECRET": "", "BRIDGE_PEER_URL": "", "BRIDGE_PORT": "",
                "BRIDGE_HOST": "127.0.0.1"}
    rce, play = ports(server_id)
    return {"SAAS_BRIDGE": "1", "BRIDGE_SECRET": bridge_secret(health_token), "BRIDGE_HOST": "127.0.0.1",
            "BRIDGE_PORT": str(rce), "BRIDGE_PEER_URL": f"http://127.0.0.1:{play}"}


def home(server_home: str | Path) -> Path:
    return Path(server_home) / "playground"


def environment(db: DB, box: SecretBox, settings: Settings, server_id: int) -> dict[str, str]:
    """The ONLY environment the playground process gets."""
    from control_plane.provisioning import PASS_ENV, get_secret
    s = db.one("SELECT home_dir FROM servers WHERE id = ?", (server_id,))
    h = home(s["home_dir"])
    env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    rce, play = ports(server_id)
    health = get_secret(db, box, server_id, "health_token") or ""
    env.update({"PLAYGROUND_HOME": str(h), "HOME": str(h), "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
                "DISCORD_TOKEN": token(db, box, server_id), "DATABASE_PATH": str(h / "data" / "playground.db"),
                "BRIDGE_SECRET": bridge_secret(health) if health else "", "BRIDGE_HOST": "127.0.0.1",
                "BRIDGE_PORT": str(play), "BRIDGE_PEER_URL": f"http://127.0.0.1:{rce}"})
    return env


# ------------------------------------------------------------ processes (driven by the supervisor)

@dataclass
class Proc:
    server_id: int
    process: asyncio.subprocess.Process | None = None
    state: str = "stopped"                # running, crashed, crashloop, stopped
    started: float = 0.0
    restarts: int = 0
    next_start: float = 0.0
    crashes: deque = field(default_factory=lambda: deque(maxlen=CRASHLOOP_COUNT))
    tail: deque = field(default_factory=lambda: deque(maxlen=60))
    env_hash: str = ""
    stopping: bool = False
    error: str = ""


class Playgrounds:
    """Runs one playground bot per server where it's switched on, while that server itself should run."""

    def __init__(self, db: DB, box: SecretBox, settings: Settings, memory_mb: int | None = None) -> None:
        self.db, self.box, self.settings = db, box, settings
        self.procs: dict[int, Proc] = {}
        self.memory = (memory_mb or settings.memory_mb) * 1024 * 1024
        ensure(db)

    def _env(self, sid: int) -> tuple[dict, str]:
        import json
        env = environment(self.db, self.box, self.settings, sid)
        return env, hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()

    async def reconcile(self, servers_wanted: set[int]) -> None:
        want = {sid for sid in servers_wanted if active(self.db, sid)} if code_dir(self.settings) else set()
        now = time.time()
        for sid, p in list(self.procs.items()):
            if sid not in want and p.state in ("running", "crashed"):
                await self.stop(sid)
            if sid not in want and p.state == "crashloop":
                p.state = "stopped"               # switched off: a later "on" starts fresh
        for sid in want:
            p = self.procs.setdefault(sid, Proc(sid))
            if p.state == "running" and p.env_hash and self._env(sid)[1] != p.env_hash:
                await self.stop(sid)              # new token etc.
            if p.state in ("stopped", "crashed") and now >= p.next_start:
                await self.start(sid)

    async def start(self, sid: int) -> None:
        p = self.procs.setdefault(sid, Proc(sid))
        code = code_dir(self.settings)
        s = self.db.one("SELECT home_dir, slug FROM servers WHERE id = ?", (sid,))
        if code is None or s is None:
            return
        h = home(s["home_dir"])
        for d in (h, h / "data", h / "logs"):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
        env, p.env_hash = self._env(sid)
        p.stopping, p.error = False, ""
        memory = self.memory

        def limits() -> None:
            try:
                import resource
                resource.setrlimit(resource.RLIMIT_AS, (memory * 4, memory * 4))
            except (ImportError, ValueError, OSError):
                pass
            os.setsid()
        try:
            p.process = await asyncio.create_subprocess_exec(
                self.settings.python, str(code / "bot.py"), cwd=str(h), env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                preexec_fn=limits if sys.platform != "win32" else None)
        except Exception as exc:
            self._crashed(p, f"start failed: {exc}")
            return
        p.state, p.started = "running", time.time()
        asyncio.create_task(self._watch(p, h / "logs" / "playground.log"))
        log.info("playground of server %s (%s) started, pid %s", sid, s["slug"], p.process.pid)

    async def _watch(self, p: Proc, logfile: Path) -> None:
        proc = p.process
        out = open(logfile, "ab")
        try:
            if proc.stdout is not None:
                async for line in proc.stdout:
                    out.write(line)
                    p.tail.append(line.decode("utf-8", "replace").rstrip()[:300])
                    if out.tell() > 10 * 1024 * 1024:
                        out.close()
                        os.replace(logfile, logfile.with_suffix(".log.1"))
                        out = open(logfile, "ab")
        finally:
            out.close()
        code = await proc.wait()
        if p.stopping:
            p.state = "stopped"
            return
        self._crashed(p, f"exited with code {code}")

    def _crashed(self, p: Proc, why: str) -> None:
        now = time.time()
        p.crashes.append(now)
        p.restarts += 1
        p.error = why + (f": {p.tail[-1]}" if p.tail else "")
        if len(p.crashes) >= CRASHLOOP_COUNT and now - p.crashes[0] < CRASHLOOP_WINDOW:
            p.state = "crashloop"
            self.db.audit("system", "playground.crashloop", server_id=p.server_id, detail=why)
        else:
            p.state = "crashed"
            p.next_start = now + BACKOFF[min(len(p.crashes) - 1, len(BACKOFF) - 1)]

    async def stop(self, sid: int) -> None:
        p = self.procs.get(sid)
        if p is None or p.process is None or p.process.returncode is not None:
            if p is not None and p.state != "crashloop":
                p.state = "stopped"
            return
        p.stopping = True
        try:
            os.killpg(p.process.pid, signal.SIGTERM) if sys.platform != "win32" else p.process.terminate()
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(p.process.wait(), STOP_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                os.killpg(p.process.pid, signal.SIGKILL) if sys.platform != "win32" else p.process.kill()
            except ProcessLookupError:
                pass
        p.state = "stopped"

    async def restart(self, sid: int) -> None:
        await self.stop(sid)
        p = self.procs.setdefault(sid, Proc(sid))
        p.crashes.clear()
        p.state, p.next_start, p.error = "stopped", 0, ""

    async def stop_all(self) -> None:
        await asyncio.gather(*(self.stop(sid) for sid in list(self.procs)))

    def status(self, sid: int) -> dict:
        p = self.procs.get(sid)
        return {"state": p.state if p else "stopped", "pid": p.process.pid if p and p.process and
                p.state == "running" else None, "since": p.started if p and p.state == "running" else None,
                "restarts": p.restarts if p else 0, "error": p.error if p else "",
                "tail": list(p.tail)[-25:] if p else []}
