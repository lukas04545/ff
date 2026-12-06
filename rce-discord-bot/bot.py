"""Discord bot for Rust Console Edition (G-Portal) via WebRCON.

Start:  python bot.py   (or start.bat / start.sh – they set everything up automatically)
"""
from __future__ import annotations

import asyncio
import atexit
import itertools
import json
import logging
import logging.handlers
import os
import sys
import time
from collections import deque
from pathlib import Path

# Emergency restore (full_backup.py): put a requested full backup in place BEFORE any of the bot's own modules are
# imported – works even if the code is broken – then start bot.py again with the restored files. Main server only.
if __name__ == "__main__" and not os.environ.get("RCE_SERVER_ID"):
    import full_backup as _restore_backup
    if _restore_backup.run_pending():
        os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve())])

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from config import Config, ConfigError, load_config, required_intents
from logbuffer import memory_log
from permcheck import check_permissions, explain_forbidden
from rce import log_parser
from rce.rcon_client import RconClient, RconError, RconMessage
from storage import Storage
from utils import ChannelBuffer, NotAdmin

log = logging.getLogger("rce.bot")

# Exit code for errors a restart won't fix (start.bat/start.sh then don't restart)
EXIT_FATAL = 3
# Exit code after an automatic update – start.bat/start.sh start the new version right away
EXIT_UPDATED = 4
BASE_DIR = Path(__file__).resolve().parent

COGS = ("cogs.status", "cogs.feeds", "cogs.admin", "cogs.stats", "cogs.kits", "cogs.custom_kits", "cogs.tickets",
        "cogs.community", "cogs.moderation", "cogs.giveaways", "cogs.updates", "cogs.timed_roles", "cogs.monitor",
        "cogs.economy", "cogs.wipe", "cogs.schedule", "cogs.reports", "cogs.abuse", "cogs.kit_requests", "cogs.store", "cogs.automod", "cogs.abusewatch",
        "cogs.webshop", "cogs.aichat", "cogs.manager_ai", "cogs.ticket_orders", "cogs.staff_announcements", "cogs.teleports", "cogs.binds_panel", "cogs.full_backups", "cogs.countdown", "cogs.prison", "cogs.player_accounts",
        "cogs.multiserver", "cogs.auto_setup", "cogs.bridge_link", "cogs.playground")

# Event class -> Discord event name (listeners are then called on_<name>)
EVENT_NAMES: dict[type, str] = {
    log_parser.ChatEvent: "rce_chat",
    log_parser.KillEvent: "rce_kill",
    log_parser.SuicideEvent: "rce_suicide",
    log_parser.RespawnEvent: "rce_respawn",
    log_parser.BanEvent: "rce_ban",
    log_parser.RoleEvent: "rce_role",
    log_parser.TeamEvent: "rce_team",
    log_parser.AdminActionEvent: "rce_admin_action",
    log_parser.ServerEvent: "rce_server_event",
    log_parser.SaveEvent: "rce_save",
}


class RceBot(commands.Bot):
    def __init__(self, config: Config, *, disabled_intents: set[str] | frozenset[str] = frozenset(),
                 intent_warning: str | None = None, intent_fix_url: str | None = None) -> None:
        intents = discord.Intents.default()
        # Only request privileged intents when a feature needs them (see config.required_intents);
        # they must be enabled in the Developer Portal under Bot → Privileged Gateway Intents.
        # If they're missing there, the bot keeps running without them (limited mode) instead of not at all.
        needed = required_intents(config)
        intents.message_content = bool(needed["message_content"]) and "message_content" not in disabled_intents
        intents.members = bool(needed["members"]) and "members" not in disabled_intents
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)

        self.config = config
        self.intent_warning = intent_warning
        self.intent_fix_url = intent_fix_url
        # Links shared across all Rust servers of this bot: a separate SQLite file in the shared data folder. Only
        # when several servers actually run (a child, or the main server with a registry) – a single server keeps
        # its links in the main database as before.
        import servers
        multi = bool(os.environ.get(servers.ENV_SHARED)) or (not servers.is_child() and bool(servers.load_registry()))
        links_path = (servers.shared_data() / "linked_players.db") if multi else None
        import dbcrypt
        # DB_ENCRYPTION: databases encrypted with SQLCipher, key outside the bot folder (dbcrypt.py)
        dbcrypt.enable(dbcrypt.adopt_env_key() if config.db_encryption else None)
        self.db = Storage(config.database_path, links_path=links_path)
        self.rcon = RconClient(config.rcon_host, config.rcon_port, config.rcon_password)
        self.rcon.enabled = config.rcon_enabled

        # Live state, maintained by cogs/status.py
        self.online_players: dict[str, dict] = {}
        self.server_info: dict | None = None

        self._feeds: dict[int, ChannelBuffer] = {}

        # Recent console lines for the web interface (id, timestamp, text)
        self.console_buffer: deque[dict] = deque(maxlen=1000)
        self._console_ids = itertools.count(1)
        self.web = None  # web.server.WebInterface, if enabled
        self.bridge = None  # bridge.Bridge to another bot (cogs/bridge_link.py), if BRIDGE_SECRET is set
        self.playground = None  # playground_runner.PlaygroundRunner (cogs/playground.py)
        self.plugins = None  # plugin_manager.PluginManager (set in setup_hook)
        self._global_commands_cleared = False
        self.restart_requested = False
        self.update_restart = False   # new version installed -> restart the whole process
        self.launched_by_script = os.environ.get("RCE_LAUNCHER") == "1"   # start.bat/start.sh restart us
        self._first_start = True
        # Result of the last automatic RCON diagnosis (for the web interface)
        self.rcon_diagnosis: dict | None = None

    # ------------------------------------------------------------ Lifecycle

    async def setup_hook(self) -> None:
        import saas_fence
        if saas_fence.install(self):             # hosted tenant on the shared bot: only its own guild, in and out
            self._global_commands_cleared = True  # never touch global commands – they're every tenant's
        self.rcon.add_message_listener(self._on_rcon_message)
        self.rcon.add_state_listener(self._on_rcon_state)
        # The control panel first: whatever happens below (Discord rate limits, a slow plugin, RCON off), the panel
        # stays reachable
        await self._start_web()

        for cog in COGS:
            await self.load_extension(cog)

        # Plugins (plugins/ and data/plugins/) – a broken plugin never stops the bot
        from plugin_manager import PluginManager
        self.plugins = PluginManager(self)
        try:
            await self.plugins.load_all()
        except Exception:
            log.exception("Loading plugins failed")

        self.tree.on_error = self.on_app_command_error
        # Slash-command flood guard (support/command_guard.py): one member can't tie up the bot; admins are exempt
        from support.command_guard import CommandGuard
        from utils import is_admin
        self.command_guard = CommandGuard(getattr(self.config, "ddos_commands_per_30s", 12) or 12)

        async def _guard(interaction: discord.Interaction) -> bool:
            if not getattr(self.config, "ddos_protection", True) or is_admin(self, interaction.user):
                return True
            note = self.command_guard.check(interaction.user.id)
            if note is None:
                return True
            try:
                await interaction.response.send_message(f"⏳ {note}", ephemeral=True)
            except discord.HTTPException:
                pass
            return False
        self.tree.interaction_check = _guard
        import discord_router
        discord_router.setup(self)        # several servers on one Discord bot: each event to the right server
        # In the background: Discord may make a command update wait (rate limits) – that must never hold up the start
        asyncio.create_task(self._sync_commands_at_start(), name="command-sync")

        await self.rcon.start()
        asyncio.create_task(self._rcon_watchdog(), name="rcon-watchdog")

    async def _start_web(self) -> None:
        if not self.config.web_enabled or self.web is not None:
            return
        from web.server import WebInterface
        self.web = WebInterface(self)
        # Only open the browser on the very first start, not on every restart from the web interface
        if not await self.web.start(open_browser=None if self._first_start else False):
            asyncio.create_task(self._retry_web(), name="web-retry")

    async def _retry_web(self) -> None:
        """The port was still taken (e.g. the old process hadn't let go yet): keep trying, the panel must come up."""
        while not self.is_closed():
            await asyncio.sleep(5)
            try:
                await self.web.stop()
            except Exception:
                pass
            if await self.web.start(open_browser=False):
                log.info("Web interface is up now.")
                return

    def _commands_digest(self) -> str:
        import hashlib
        import json as _json
        import discord_router
        import servers
        own = [command.to_dict(self.tree) for command in self.tree._get_all_commands(guild=None)]
        others = {sid: discord_router.read_commands(sid) for sid in discord_router.shared_bot_servers()} \
            if getattr(self, "router", None) is not None else {}
        raw = _json.dumps([own, others, self.config.guild_id, servers.server_id()], sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()

    async def _sync_commands_at_start(self) -> None:
        """Registers the slash commands – only if they changed since the last time (Discord allows only a few
        updates a day per Discord server; restarting often must not use them up), and never blocking the start."""
        try:
            digest = self._commands_digest()
            if self.db.get_value("commands_synced") == digest:
                log.info("Slash commands unchanged – not sent to Discord again.")
                return
            synced = await asyncio.wait_for(self.sync_commands(), 120)
            self.db.set_value("commands_synced", digest)
            log.info("Synced %d slash commands.", len(synced))
        except asyncio.TimeoutError:
            log.warning("Discord is holding back the slash command update (rate limit) – the commands are updated "
                        "on a later start. Everything else works.")
        except Exception:
            log.exception("Syncing the slash commands failed – everything else works")

    async def sync_commands(self) -> list:
        """Registers the slash commands with Discord (at the start and when a plugin is switched on/off)."""
        import discord_router
        import servers
        own = [command.to_dict(self.tree) for command in self.tree._get_all_commands(guild=None)]
        if getattr(self, "router", None) is not None:
            discord_router.write_commands(servers.server_id(), own)     # which server has which command (routing)
        if discord_router.uses_main_bot():
            return []        # on the main server's bot: the main server registers every server's commands
        others = {sid: discord_router.read_commands(sid) or [] for sid in discord_router.shared_bot_servers()}
        if getattr(self, "router", None) is not None and others:
            names = {sid: servers.server_name(sid) for sid in others}
            payload = discord_router.merged_payload(own, others, names)
            if self.config.guild_id:
                guild = discord.Object(id=self.config.guild_id)
                self.tree.clear_commands(guild=guild)
                self.tree.copy_global_to(guild=guild)
                return await self.http.bulk_upsert_guild_commands(self.application_id, guild.id, payload=payload)
            return await self.http.bulk_upsert_global_commands(self.application_id, payload=payload)
        if self.config.guild_id:
            # Guild sync: commands show up immediately (global can take up to 1 h)
            guild = discord.Object(id=self.config.guild_id)
            self.tree.clear_commands(guild=guild)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            if not self._global_commands_cleared:
                # Remove old global registrations (e.g. from a start without GUILD_ID or an older version with
                # other command names) – otherwise Discord shows them next to the current commands. The local
                # command tree stays complete, so later syncs (plugins) still have every command.
                try:
                    await self.http.bulk_upsert_global_commands(self.application_id, [])
                    self._global_commands_cleared = True
                except discord.HTTPException as exc:
                    log.warning("Could not remove old global slash commands: %s", exc)
            return synced
        return await self.tree.sync()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (ID %s).", self.user, self.user.id if self.user else "?")
        import discord_router
        if not self.config.guild_id and not getattr(self, "_guild_commands_cleaned", False) \
                and not discord_router.uses_main_bot():
            # Commands are global: remove old server-only registrations (from a start with GUILD_ID)
            self._guild_commands_cleaned = True
            for guild in self.guilds:
                try:
                    await self.tree.sync(guild=guild)
                except discord.HTTPException as exc:
                    log.warning("Could not remove old slash commands on %s: %s", guild.name, exc)
        failures = self.plugins.startup_failures if self.plugins is not None else []
        if failures and not getattr(self, "_plugin_failures_reported", False):
            self._plugin_failures_reported = True        # once per start (on_ready also runs after reconnects)
            for pid, error in failures:
                log.warning("Plugin %s is switched on but couldn't start: %s", pid, error)
                self.audit(f"🧩 ⚠️ Plugin **{pid}** is switched on but couldn't start: `{error[:300]}` – a plugin made "
                           "for an older bot version may need a small change (web interface → 🧩 Plugins).")
        problems = check_permissions(self)
        if problems:
            log.warning("The bot is missing Discord permissions (details also in the web interface → Overview):")
            for problem in problems:
                log.warning("  - %s", problem)
        else:
            log.info("Discord permissions: all good.")

    async def _rcon_watchdog(self) -> None:
        """If RCON is not working, find the cause automatically and show it in the log/web interface."""
        from rce.diagnostics import diagnose_rcon

        await asyncio.sleep(20)  # give the first connection attempt some time
        while not self.is_closed():
            stale = self.rcon_diagnosis is None or time.time() - self.rcon_diagnosis["ts"] > 600
            if not self.rcon.connected and self.rcon.failed_attempts and stale:
                cfg = self.config
                result = await diagnose_rcon(cfg.rcon_host, cfg.rcon_port, cfg.rcon_password)
                self.rcon_diagnosis = {"ts": time.time(), "ok": result.ok, "steps": result.steps}
                log.warning("RCON diagnosis (automatic, because there is no connection):")
                for step in result.steps:
                    log.warning("  [%s] %s", step["level"].upper(), step["text"])
                if not result.ok:
                    log.warning("  → Fix it in the web interface under ⚙️ Settings → Rust server (RCON).")
            await asyncio.sleep(30)

    def request_restart(self) -> None:
        """Shuts the bot down cleanly; main() then starts it again with the reloaded .env."""
        self.restart_requested = True
        asyncio.get_running_loop().call_later(0.5, lambda: asyncio.ensure_future(self.close()))

    # Settings that only take effect after a restart (everything else is applied live)
    RESTART_FIELDS = {"discord_token": "Bot token", "guild_id": "Discord server", "database_path": "Database file",
                      "web_enabled": "Web interface on/off", "web_host": "Web interface: reachable from",
                      "web_port": "Web interface port", "db_encryption": "Encrypt the databases",
                      "ddos_protection": "Flood (DDoS) protection", "ddos_requests_per_ip": "Flood protection limit",
                      "ddos_ban_minutes": "Flood protection ban time"}

    async def apply_config(self, new: Config) -> list[str]:
        """Applies changed settings without a restart. Returns what still needs a restart (labels)."""
        old = self.config
        needs = [label for key, label in self.RESTART_FIELDS.items() if getattr(old, key) != getattr(new, key)]
        wanted = required_intents(new)
        if wanted["message_content"] and not self.intents.message_content:
            needs.append("Message Content intent (" + ", ".join(wanted["message_content"]) + ")")
        if wanted["members"] and not self.intents.members:
            needs.append("Server Members intent (" + ", ".join(wanted["members"]) + ")")
        self.config = new
        await self.rcon.reconfigure(new.rcon_host, new.rcon_port, new.rcon_password)
        await self.rcon.set_enabled(new.rcon_enabled)
        # Cogs that keep something from the settings (loops, intervals, AI client …) adjust themselves
        for cog in list(self.cogs.values()):
            handler = getattr(cog, "on_config_changed", None)
            if handler is not None:
                try:
                    await handler(old, new)
                except Exception:
                    log.exception("Applying new settings in %s failed", type(cog).__name__)
        log.info("Settings applied without restart%s.", f" (restart needed for: {', '.join(needs)})" if needs else "")
        return needs

    def request_update_restart(self) -> None:
        """A new version was installed: shut down, main() then restarts the process (new code is loaded)."""
        self.update_restart = True
        asyncio.get_running_loop().call_later(2, lambda: asyncio.ensure_future(self.close()))

    async def close(self) -> None:
        if self.web is not None:
            await self.web.stop()
        if self.plugins is not None:
            await self.plugins.unload_all()
        await self.rcon.close()
        for buffer in self._feeds.values():
            await buffer.flush()
        await super().close()
        self.db.close()

    # ------------------------------------------------------------ Feeds

    def feed(self, channel_id: int | None, *, code_block: bool = False) -> ChannelBuffer | None:
        """Buffered output channel; None if the channel is not configured."""
        if not channel_id:
            return None
        if channel_id not in self._feeds:
            self._feeds[channel_id] = ChannelBuffer(self, channel_id, code_block=code_block)
        return self._feeds[channel_id]

    def discord_log(self, embed: discord.Embed) -> None:
        """Entry in the Discord log channel (members, messages, moderation, giveaways)."""
        feed = self.feed(self.config.discord_log_channel_id)
        if feed:
            if embed.timestamp is None:
                embed.timestamp = discord.utils.utcnow()
            feed.add_embed(embed)

    def audit(self, text: str) -> None:
        """Entry in the admin log channel (if configured)."""
        feed = self.feed(self.config.admin_log_channel_id)
        if feed:
            feed.add_line(text)

    # ------------------------------------------------------------ RCON -> Events

    async def _on_rcon_message(self, msg: RconMessage) -> None:
        self.dispatch("rce_console", msg)
        now = time.time()
        for line in msg.text.splitlines():
            if line.strip():
                self.console_buffer.append({"id": next(self._console_ids), "ts": now, "text": line.strip()})

        # Fallback: Rust PC format, in case a server sends chat as JSON (Type "Chat").
        if msg.type == "Chat":
            try:
                data = json.loads(msg.text)
                text = str(data.get("Message", ""))
                from rce import quickchat
                raw = quickchat.normalize(text)
                self.dispatch("rce_chat", log_parser.ChatEvent(
                    "GLOBAL", str(data.get("Username", "?")), raw, quickchat.translate(raw)))
                return
            except (json.JSONDecodeError, AttributeError):
                pass

        for line in msg.text.splitlines():
            event = log_parser.parse_line(line)
            if event is not None:
                self.dispatch(EVENT_NAMES[type(event)], event)

    async def _on_rcon_state(self, connected: bool) -> None:
        self.dispatch("rce_connection", connected)

    # ------------------------------------------------------------ Errors

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        original = getattr(error, "original", error)
        if isinstance(error, NotAdmin):
            text = "⛔ You don't have permission for this (configured admin roles/users only)."
        elif isinstance(error, app_commands.NoPrivateMessage):
            text = "This command only works on the Discord server, not in DMs."
        elif isinstance(error, app_commands.MissingPermissions):
            text = "⛔ You're missing the Discord permission: " + ", ".join(error.missing_permissions)
        elif isinstance(error, app_commands.BotMissingPermissions):
            text = "⚠️ The bot is missing the Discord permission: " + ", ".join(error.missing_permissions)
        elif isinstance(original, discord.Forbidden):
            text = explain_forbidden(original, self)
            log.warning("/%s: %s", interaction.command and interaction.command.qualified_name, text.replace("\n", " "))
        elif isinstance(original, RconError):
            text = f"⚠️ {original}"
        else:
            log.error("Unexpected error in /%s", interaction.command and interaction.command.name,
                      exc_info=original)
            text = "❌ Unexpected error. Details are in the bot log."

        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass


def disable_console_quick_edit() -> None:
    """Windows: clicking/selecting text in the bot window ("QuickEdit") pauses the whole program until
    Esc/Enter – the bot, the web interface and the tunnel would stop answering. Switch it off for this window
    (copying via right-click → Mark still works)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
            kernel32.SetConsoleMode(handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS)
    except Exception:  # no console (e.g. started as a service) – nothing to do
        pass


def setup_logging() -> None:
    # Windows console: force UTF-8, otherwise umlauts/emojis break in log lines
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    Path("logs").mkdir(exist_ok=True)       # in the working folder: the bot folder, or servers/<id> (servers.py)
    file_handler = logging.handlers.RotatingFileHandler(
        Path("logs") / "bot.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    console = logging.StreamHandler()
    for handler in (file_handler, console, memory_log):
        handler.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[console, file_handler, memory_log])
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


def fatal(message: str) -> None:
    log.critical(message)
    sys.exit(EXIT_FATAL)


async def run_setup(error: str, fix_url: str | None = None) -> None:
    """Setup mode: only the web interface runs until a valid configuration has been saved."""
    from web.server import WebInterface, web_settings_from_env

    done = asyncio.Event()
    web = WebInterface(None, web_settings=web_settings_from_env(), setup_error=error, setup_fix_url=fix_url,
                       on_config_saved=done.set)
    if not await web.start():
        fatal("Setup not possible: the web interface couldn't start (port in use?). "
              "Change WEB_PORT in the .env or fill in the .env by hand.")
    await done.wait()
    await asyncio.sleep(1.5)  # still deliver the response to the browser
    await web.stop()


START_CRASHES = 3
PAUSED_TEXT = ("The bot is switched off – it's not in your Discord and not connected to your Rust server. "
               "Turn it on again with \"Turn the bot on\" (your settings and data are kept).")


def bot_paused() -> bool:
    """BOT_PAUSED in the .env: the owner switched the bot off in the panel – only the control panel runs."""
    from envfile import read_env
    try:
        value = read_env(Path(".env")).get("BOT_PAUSED", "")
    except OSError:
        value = ""
    return str(value).strip().lower() in ("1", "true", "yes", "on")


PRIVILEGED_INTENTS_HELP = (
    "A privileged intent is not enabled in the Developer Portal. Under Bot → Privileged Gateway Intents, enable "
    "\"Message Content Intent\" (chat bridge, tickets, Discord log) and \"Server Members Intent\" (welcome, "
    "auto role, join/leave log) – then click \"Start bot with saved settings\" here. Or clear the affected channels.")


def main() -> None:
    # Working directory = bot folder, so .env, database and knowledge base are found
    # even when started by double-click or autostart. An extra server (servers.py) runs in its own folder.
    import servers
    os.chdir(os.environ.get(servers.ENV_HOME) or BASE_DIR)
    disable_console_quick_edit()
    setup_logging()
    import saas_mode
    if servers.is_child():
        servers.watch_parent()          # an extra server ends with the main bot
    elif saas_mode.enabled():
        pass                            # hosted tenant: servers come from the control plane, never from here
    else:
        # The main server starts the extra servers (servers/<id>) and stops them when it stops
        servers.manager = servers.ServerManager()
        if servers.load_registry():
            servers.hash_main_password()
        servers.manager.start_all()
        atexit.register(servers.manager.stop_all)
    from web.server import discord_preflight, intent_warning, intents_fix_url, web_settings_from_env

    setup_error: str | None = None
    setup_fix_url: str | None = None
    first_start = True
    forced_off: set[str] = set()  # intents Discord rejected despite the check
    crashes = 0                   # crashes in a row (START_CRASHES → the panel opens with the reason)
    while True:
        if setup_error is None and saas_mode.enabled() and os.environ.get("SAAS_WAITING_DISCORD") == "1":
            # hosted, bot not added to a Discord yet: the panel works already (settings, RCON …), Discord later
            setup_error = ("Your bot isn't in your Discord yet – add it from your dashboard (\"Add the bot to "
                           "Discord\"). Everything else can be set up here already; the bot starts by itself once "
                           "it's added.")
        if setup_error is None and bot_paused():
            setup_error = PAUSED_TEXT                    # switched off: no Discord, no RCON – the panel only
        if setup_error is None:
            try:
                config = load_config()
            except ConfigError as exc:
                setup_error = f"Configuration incomplete: {exc}"
        if setup_error is not None:
            # Instead of aborting: let the user enter settings in the browser
            if not web_settings_from_env().enabled:
                fatal(f"{setup_error} (Web interface is disabled – please fix the .env by hand.)")
            log.warning(setup_error)
            asyncio.run(run_setup(setup_error, setup_fix_url))
            setup_error = setup_fix_url = None
            first_start = False  # browser is already open
            continue

        # Check with Discord up front (token, intents). Otherwise the bot hangs for minutes in
        # "session has been invalidated" and doesn't answer any commands.
        preflight = asyncio.run(discord_preflight(config)) or {}
        if preflight.get("preflight_error"):
            setup_error, setup_fix_url = preflight["preflight_error"], preflight["fix_url"]
            continue
        disabled = set(preflight.get("missing_intents") or []) | forced_off
        warning = intent_warning(config, sorted(disabled)) if disabled else None
        fix_url = preflight.get("fix_url") or (intents_fix_url(None) if disabled else None)
        if warning:
            log.warning(warning)
            log.warning("Fix: %s", fix_url)

        try:
            bot = RceBot(config, disabled_intents=disabled, intent_warning=warning, intent_fix_url=fix_url)
        except Exception as exc:
            import dbcrypt
            if not isinstance(exc, dbcrypt.KeyError_):
                raise
            setup_error = f"Database encryption: {exc}"      # the panel opens in setup mode with this message
            continue
        bot._first_start = first_start
        first_start = False
        try:
            bot.run(config.discord_token, log_handler=None)
        except discord.LoginFailure:
            setup_error = "Discord rejected the bot token – please enter a new token."
            continue
        except discord.PrivilegedIntentsRequired:
            if forced_off >= {"message_content", "members"}:
                setup_error = PRIVILEGED_INTENTS_HELP  # shouldn't happen: without intents there's nothing to reject
                continue
            # Discord rejects the intents even though the check found nothing -> restart without them
            log.warning("Discord rejected the privileged intents – starting in limited mode without them.")
            forced_off = {"message_content", "members"}
            continue
        except (aiohttp.ClientError, OSError) as exc:
            # e.g. PC just booted and no internet yet – simply try again later
            log.error("No connection to Discord (%s). Retrying in 30 seconds …", exc)
            time.sleep(30)
            continue
        except Exception as exc:
            # Any other crash: try again twice, then open the panel with the reason (it must stay reachable)
            crashes += 1
            log.exception("The bot stopped because of an error (%s of %s)", crashes, START_CRASHES)
            if crashes < START_CRASHES:
                time.sleep(10)
                continue
            setup_error = (f"The bot stopped because of an error: {type(exc).__name__}: {str(exc)[:200]} – fix it "
                           "(or update) and click \"Start bot with saved settings\".")
            crashes = 0
            continue
        crashes = 0
        if bot.update_restart:
            restart_after_update(bot.launched_by_script)
        if bot.restart_requested:
            log.info("Restarting with new settings …")
            continue
        break


def restart_after_update(launched_by_script: bool) -> None:
    """Starts the freshly installed version: via start.bat/start.sh, or by replacing this process."""
    if launched_by_script:
        from web.tunnel import detach_tunnel
        log.warning("Restarting with the new version …")
        detach_tunnel()      # the new process takes over the running tunnel – same link
        sys.exit(EXIT_UPDATED)
    from web.tunnel import detach_tunnel
    log.warning("Restarting with the new version (python bot.py) …")
    detach_tunnel()      # the new process takes over the running tunnel – same link
    import servers
    if servers.manager is not None:
        servers.manager.stop_all()      # exec skips atexit: the new version starts them again
    logging.shutdown()
    os.execv(sys.executable, [sys.executable, str(BASE_DIR / "bot.py")])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
