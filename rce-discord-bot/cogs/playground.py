"""The on/off switch for the second bot ("DC bot playground"): /playground in Discord and Settings in the web
panel. Switching it on saves PLAYGROUND_AUTOSTART=true (it then runs whenever this bot runs), starts it now and
connects the bridge – a bridge secret is created when there is none yet. Not available on hosted servers.
The management AI has no access to this switch."""
from __future__ import annotations

import dataclasses
import logging
import secrets
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from envfile import update_env
from playground_runner import PlaygroundRunner
from utils import is_admin

log = logging.getLogger("rce.playground")
DEFAULT_PEER = "http://127.0.0.1:8791"


class Playground(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.runner: PlaygroundRunner | None = None

    async def cog_load(self) -> None:
        import saas_mode
        if saas_mode.enabled():
            return
        log_path = Path(self.bot.config.database_path).parent / "playground.log"
        self.runner = PlaygroundRunner(self.bot.config, log_path)
        self.bot.playground = self.runner
        if self.bot.config.playground_autostart:
            try:
                await self.connect_bridge(save=False)
                await self.runner.start()
            except RuntimeError as e:
                log.warning("Playground bot not started: %s", e)

    async def cog_unload(self) -> None:
        if self.runner is not None:
            await self.runner.close()
            self.bot.playground = None

    # ------------------------------------------------------------ switch (also used by the web panel)
    def _env_path(self) -> Path:
        return getattr(self.bot.web, "env_path", None) or Path(".env")

    def _set_config(self, **changes) -> None:
        self.bot.config = dataclasses.replace(self.bot.config, **changes)
        if self.runner is not None:
            self.runner.config = self.bot.config

    async def connect_bridge(self, *, save: bool = True) -> str:
        """Make sure both bots can talk: create a secret / the playground's address if missing, start the bridge."""
        cfg, updates = self.bot.config, {}
        if not cfg.bridge_secret and save:
            updates["BRIDGE_SECRET"] = secrets.token_urlsafe(24)
        if not cfg.bridge_peer_url and (cfg.bridge_secret or updates):
            updates["BRIDGE_PEER_URL"] = DEFAULT_PEER
        if updates:
            update_env(self._env_path(), updates)
            self._set_config(**{k.lower(): v for k, v in updates.items()})
        link = self.bot.get_cog("BridgeLink")
        ok = await link.enable() if link is not None else False
        return "bridge connected" if ok else "bridge off"

    async def switch(self, on: bool, *, by: str = "") -> str:
        """Turn the playground bot on (and keep it on) or off. Raises RuntimeError with the reason."""
        if self.runner is None:
            raise RuntimeError("Not available on hosted servers.")
        update_env(self._env_path(), {"PLAYGROUND_AUTOSTART": "true" if on else "false"})
        self._set_config(playground_autostart=on)
        log.warning("Playground bot switched %s%s", "on" if on else "off", f" by {by}" if by else "")
        if not on:
            return await self.runner.stop()
        why = self.runner.problem()
        if why:
            raise RuntimeError(why)
        bridge = await self.connect_bridge()
        return f"{await self.runner.start()} · {bridge}"

    # ------------------------------------------------------------ Discord
    group = app_commands.Group(name="playground", description="The second bot (DC bot playground)",
                               guild_only=True, default_permissions=discord.Permissions(administrator=True))

    async def _check(self, interaction: discord.Interaction) -> bool:
        if not is_admin(self.bot, interaction.user):
            await interaction.response.send_message("Only admins can do that.", ephemeral=True)
            return False
        if self.runner is None:
            await interaction.response.send_message("Not available on hosted servers.", ephemeral=True)
            return False
        return True

    @group.command(name="on", description="Start the playground bot (it then runs whenever this bot runs)")
    async def on(self, interaction: discord.Interaction):
        if not await self._check(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await self.switch(True, by=str(interaction.user))
        except RuntimeError as e:
            return await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        await interaction.followup.send(f"🧪 Playground bot: {result}.", ephemeral=True)

    @group.command(name="off", description="Stop the playground bot")
    async def off(self, interaction: discord.Interaction):
        if not await self._check(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await self.switch(False, by=str(interaction.user))
        except RuntimeError as e:
            return await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        await interaction.followup.send(f"🧪 Playground bot: {result}.", ephemeral=True)

    @group.command(name="status", description="Is the playground bot running?")
    async def status(self, interaction: discord.Interaction):
        if not await self._check(interaction):
            return
        st = self.runner.status()
        lines = [("🟢 Running" if st["running"] else "⚪ Not running")
                 + (f" (pid {st['pid']}, since <t:{int(st['since'])}:R>)" if st["managed"] else ""),
                 f"Switch: **{'on' if st['autostart'] else 'off'}** · bridge: {'on' if st['bridge'] else 'off'}"]
        if st["problem"]:
            lines.append(f"⚠️ {st['problem']}")
        elif st["last_error"]:
            lines.append(f"⚠️ {st['last_error'][:300]}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Playground(bot))
