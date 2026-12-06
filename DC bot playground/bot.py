"""DC bot playground – a second Discord bot with community modules (welcome, moderation, levels, economy, tickets,
giveaways, games, …). It can exchange data with the Rust Console Edition bot through ../bridge.

Start: python bot.py  (from this folder; see README.md)
"""
from __future__ import annotations

import importlib
import os
import logging
import sys
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

HERE = Path(__file__).resolve().parent
# Where config.json, .env and data/ live. Normally this folder; the hosting control plane gives every server's
# playground bot its own folder (PLAYGROUND_HOME) while they all run the same code.
HOME = Path(os.environ.get("PLAYGROUND_HOME") or HERE).resolve()
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from core.config import Config  # noqa: E402
from core.storage import Store  # noqa: E402
from core.util import SAFE_MENTIONS  # noqa: E402

log = logging.getLogger("playground")

# Every module (file in modules/). Each can be switched off with /modules disable <name>.
MODULES = (
    "core_admin", "welcomer", "moderation", "levels", "economy", "tickets", "reaction_roles", "polls", "giveaways",
    "suggestions", "starboard", "voice", "reminders", "automation", "channel_stats", "afk", "ping_guard", "fun",
    "info", "games", "uno", "status", "roles", "staff", "admin_tools", "birthdays", "modmail", "invites", "faq",
    "twitch", "rce_link",
)
ALWAYS_ON = ("core_admin",)


def import_bridge():
    """The shared bridge package from the repository root (../bridge). None if missing."""
    root = str(HERE.parent)
    if root not in sys.path:
        sys.path.append(root)
    try:
        return importlib.import_module("bridge")
    except ImportError:
        return None


class PlaygroundBot(commands.Bot):
    def __init__(self, config: Config, store: Store | None = None):
        intents = discord.Intents.default()
        intents.members = True              # welcome, invites, levels, role modules
        intents.message_content = True      # automod, levels, counting, sticky, quotes, AFK
        intents.presences = bool(config.module("status", {}).get("status_roles"))   # status roles only
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, allowed_mentions=SAFE_MENTIONS,
                         help_command=None)
        self.config = config
        self.store = store or Store(config.database)
        self.bridge = None
        self.loaded_modules: list[str] = []
        self.tree.on_error = self.on_app_command_error

    async def setup_hook(self) -> None:
        await self.start_bridge()
        for name in MODULES:
            if name in ALWAYS_ON or self.config.enabled(name):
                await self.load_module(name)
        await self.sync_commands()

    async def load_module(self, name: str) -> bool:
        try:
            await self.load_extension(f"modules.{name}")
        except commands.ExtensionAlreadyLoaded:
            return True
        except Exception:
            log.exception("module %s failed to load", name)
            return False
        self.loaded_modules.append(name)
        return True

    async def unload_module(self, name: str) -> None:
        try:
            await self.unload_extension(f"modules.{name}")
        except commands.ExtensionNotLoaded:
            pass
        if name in self.loaded_modules:
            self.loaded_modules.remove(name)

    async def sync_commands(self) -> None:
        try:
            if self.config.guild_id:
                guild = discord.Object(self.config.guild_id)
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
            else:
                await self.tree.sync()
        except discord.HTTPException as e:
            log.warning("Could not sync slash commands: %s", e)

    async def start_bridge(self) -> None:
        cfg = self.config
        if not cfg.bridge_secret:
            return
        mod = import_bridge()
        if mod is None:
            log.warning("BRIDGE_SECRET is set but ../bridge is missing – bridge off.")
            return
        try:
            self.bridge = mod.Bridge(cfg.bridge_secret, "playground", peer_url=cfg.bridge_peer_url)
            await self.bridge.start(cfg.bridge_host, cfg.bridge_port)
        except (ValueError, OSError) as e:
            log.warning("Bridge off: %s", e)
            self.bridge = None

    async def close(self) -> None:
        if self.bridge is not None:
            await self.bridge.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) – %d modules", self.user, getattr(self.user, "id", "?"),
                 len(self.loaded_modules))

    async def on_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CommandInvokeError):
            log.error("command %s failed", interaction.command and interaction.command.qualified_name,
                      exc_info=error.original)
            text = "Something went wrong."
        elif isinstance(error, (app_commands.MissingPermissions, app_commands.CheckFailure)):
            text = "You are not allowed to use this."
        elif isinstance(error, app_commands.CommandOnCooldown):
            text = f"Slow down – try again in {error.retry_after:.0f}s."
        else:
            text = str(error)[:300] or "That did not work."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = Config(HOME / "config.json")
    if not config.path.exists():
        example = HERE / "config.example.json"
        if example.exists():
            HOME.mkdir(parents=True, exist_ok=True)
            config.path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            config = Config(HOME / "config.json")
    if not config.token:
        sys.exit("DISCORD_TOKEN is missing – copy .env.example to .env and put your bot token in.")
    from core.instance import ALREADY_RUNNING, claim
    lock = claim(HOME / "data")
    if lock is None:
        log.error("The playground bot is already running (only one copy at a time).")
        sys.exit(ALREADY_RUNNING)
    PlaygroundBot(config).run(config.token, log_handler=None)
    lock.close()


if __name__ == "__main__":
    main()
