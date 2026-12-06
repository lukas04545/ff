"""Starts and stops the "DC bot playground" bot (the repository's second bot) as its own process on this PC.

The switch (web panel → Settings, or /playground in Discord) is PLAYGROUND_AUTOSTART in the .env: on = the
playground bot runs whenever this bot runs and is restarted if it crashes (a few times). The child process gets a
clean environment – none of this bot's secrets (Discord token, RCON password, PayPal …) – plus:

* DISCORD_TOKEN = PLAYGROUND_TOKEN if set here (otherwise the playground's own .env is used)
* BRIDGE_SECRET / BRIDGE_PEER_URL / BRIDGE_PORT, wired to this bot's bridge when BRIDGE_SECRET is set here

Only one copy runs at a time: the playground bot locks data/playground.lock in its folder. That lock also tells
this runner whether a copy started elsewhere (by hand, or left over from a crash) is running, and
data/playground.pid lets it stop that copy.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("rce.playground")

BOT_DIR = Path(__file__).resolve().parent
DEFAULT_DIR = BOT_DIR.parent / "DC bot playground"
ALREADY_RUNNING = 3                   # exit code of the playground bot when another copy holds the lock
MAX_CRASHES = 5                       # within CRASH_WINDOW seconds -> stop restarting
CRASH_WINDOW = 600
LOG_MAX = 2 * 1024 * 1024
# Only these variables of this process are passed on (system basics, proxies, certificates) – never secrets
ENV_ALLOW = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "HOME", "USERPROFILE", "USERNAME",
             "USER", "LOGNAME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
             "LC_CTYPE", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY",
             "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "PYTHONIOENCODING", "PYTHONUTF8")


def try_lock(path: Path):
    """Same lock as the playground bot (core/instance.py): the open locked file, or None if another process
    holds it."""
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def child_env(config) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in ENV_ALLOW}
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    token = (getattr(config, "playground_token", "") or "").strip()
    if token:
        env["DISCORD_TOKEN"] = token
    if config.bridge_secret:
        peer = urlparse(config.bridge_peer_url or "")
        env["BRIDGE_SECRET"] = config.bridge_secret
        env["BRIDGE_PORT"] = str(peer.port or 8791)
        env["BRIDGE_HOST"] = "127.0.0.1"
        env["BRIDGE_PEER_URL"] = f"http://127.0.0.1:{config.bridge_port}"
    return env


class PlaygroundRunner:
    def __init__(self, config, log_path: Path):
        self.config = config
        self.folder = Path(getattr(config, "playground_dir", "") or DEFAULT_DIR).expanduser()
        self.log_path = log_path
        self.proc: asyncio.subprocess.Process | None = None
        self.started_at: float | None = None
        self.last_exit: int | None = None
        self.last_error = ""
        self.crashes: deque[float] = deque()
        self._stopping = False
        self._watch: asyncio.Task | None = None
        self._log_file = None
        self.want_running = False

    # ------------------------------------------------------------ checks
    @property
    def data_dir(self) -> Path:
        return self.folder / "data"

    def problem(self) -> str:
        """Why it can't start (empty = fine)."""
        if not (self.folder / "bot.py").is_file():
            return f"The playground bot was not found in {self.folder}."
        own = (self.config.discord_token or "").strip()
        token = (getattr(self.config, "playground_token", "") or "").strip()
        if token and token == own:
            return "The playground bot needs its own bot token – not the token of this bot."
        if not token and not self._token_in_env_file():
            return "No bot token for the playground bot: set it here (Playground bot token) or in its .env."
        return ""

    def _token_in_env_file(self) -> bool:
        env = self.folder / ".env"
        try:
            lines = env.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        own = (self.config.discord_token or "").strip()
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip() == "DISCORD_TOKEN":
                value = value.strip().strip("\"'")
                return bool(value) and value != own
        return False

    def python(self) -> str:
        for rel in ("Scripts/python.exe", "bin/python"):
            exe = self.folder / ".venv" / rel
            if exe.is_file():
                return str(exe)
        return sys.executable                  # this bot's Python has discord.py and aiohttp already

    def foreign_running(self) -> bool:
        """A copy this runner did not start holds the lock."""
        if self.proc is not None and self.proc.returncode is None:
            return False
        path = self.data_dir / "playground.lock"
        if not path.is_file():
            return False
        handle = try_lock(path)
        if handle is None:
            return True
        handle.close()
        return False

    @property
    def running(self) -> bool:
        return (self.proc is not None and self.proc.returncode is None) or self.foreign_running()

    # ------------------------------------------------------------ start / stop
    async def start(self) -> str:
        """Start it (also keeps it running). Returns a short message; raises RuntimeError if it can't start."""
        self.want_running = True
        if self.proc is not None and self.proc.returncode is None:
            return "already running"
        if self.foreign_running():
            return "already running (started outside this bot)"
        why = self.problem()
        if why:
            self.last_error = why
            raise RuntimeError(why)
        await self._spawn()
        return "started"

    async def _spawn(self) -> None:
        self._rotate_log()
        self._log_file = open(self.log_path, "ab")
        self._log_file.write(f"\n===== start {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n".encode())
        self._log_file.flush()
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        self.proc = await asyncio.create_subprocess_exec(
            self.python(), "bot.py", cwd=str(self.folder), env=child_env(self.config),
            stdin=asyncio.subprocess.DEVNULL, stdout=self._log_file, stderr=asyncio.subprocess.STDOUT, **kwargs)
        self.started_at, self.last_error, self._stopping = time.time(), "", False
        log.info("Playground bot started (pid %s)", self.proc.pid)
        self._watch = asyncio.create_task(self._watcher(self.proc), name="playground-watch")

    async def _watcher(self, proc) -> None:
        code = await proc.wait()
        self.last_exit = code
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
        if self._stopping or proc is not self.proc:
            return
        if code == ALREADY_RUNNING:
            self.last_error = "Another copy of the playground bot is already running."
            return
        uptime = time.time() - (self.started_at or time.time())
        now = time.time()
        self.crashes.append(now)
        while self.crashes and self.crashes[0] < now - CRASH_WINDOW:
            self.crashes.popleft()
        tail = self.log_tail(5)
        self.last_error = f"Stopped with exit code {code}" + (f": {tail[-1]}" if tail else "")
        log.warning("Playground bot stopped (exit %s after %.0fs)", code, uptime)
        if not self.want_running:
            return
        if len(self.crashes) >= MAX_CRASHES:
            self.last_error += f" – crashed {MAX_CRASHES}× in {CRASH_WINDOW // 60} minutes, not restarting."
            self.want_running = False
            return
        await asyncio.sleep(min(60, 5 * len(self.crashes)))
        if self.want_running and not self._stopping and not self.running and not self.problem():
            await self._spawn()

    async def stop(self) -> str:
        self.want_running = False
        self._stopping = True
        proc = self.proc
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 15)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            log.info("Playground bot stopped")
            return "stopped"
        if self.foreign_running():
            try:
                pid = int((self.data_dir / "playground.pid").read_text().strip())
                os.kill(pid, signal.SIGTERM)
            except (OSError, ValueError):
                raise RuntimeError("It runs outside this bot and could not be stopped – close it there.") from None
            for _ in range(30):
                await asyncio.sleep(0.5)
                if not self.foreign_running():
                    return "stopped"
            raise RuntimeError("It runs outside this bot and did not stop – close it there.")
        return "was not running"

    async def close(self) -> None:
        """This bot shuts down: the playground bot stops with it."""
        if self.proc is not None and self.proc.returncode is None:
            await self.stop()
        if self._watch is not None:
            self._watch.cancel()

    # ------------------------------------------------------------ status / log
    def _rotate_log(self) -> None:
        try:
            if self.log_path.stat().st_size > LOG_MAX:
                data = self.log_path.read_bytes()[-LOG_MAX // 4:]
                self.log_path.write_bytes(data)
        except OSError:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log_tail(self, lines: int = 40) -> list[str]:
        try:
            data = self.log_path.read_bytes()[-20000:]
        except OSError:
            return []
        text = data.decode("utf-8", "replace").splitlines()
        return [ln[:300] for ln in text if ln.strip()][-lines:]

    def status(self) -> dict:
        own = self.proc is not None and self.proc.returncode is None
        return {"running": self.running, "managed": own, "pid": self.proc.pid if own else None,
                "since": self.started_at if own else None, "autostart": bool(self.config.playground_autostart),
                "folder": str(self.folder), "found": (self.folder / "bot.py").is_file(), "problem": self.problem(),
                "last_error": self.last_error, "last_exit": self.last_exit,
                "bridge": bool(self.config.bridge_secret), "log": self.log_tail()}
