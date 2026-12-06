"""/modules – list, switch on/off and configure modules from Discord (writes config.json). Admins only.

The same over the bridge for the RCE bot's playground website (its panel login): ``modules`` (list with settings),
``module_toggle``, ``module_set`` and ``discord_lists`` (channels and roles to pick from). Same checks as /modules.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import re

import discord
from discord import app_commands

from core.module import Module


def parse_value(text: str):
    """'123' -> 123, 'true' -> True, '[1,2]' -> list, '#123' / '<#123>' / '<@&123>' -> 123, otherwise the text."""
    text = text.strip()
    stripped = text.strip("<>#@&!")
    if stripped.isdigit() and text != stripped:
        return int(stripped)
    try:
        return json.loads(text)
    except ValueError:
        return text


def module_class(name: str):
    mod = importlib.import_module(f"modules.{name}")
    return next((v for v in vars(mod).values() if isinstance(v, type) and issubclass(v, Module)
                 and v.__module__ == mod.__name__), None)


MAX_VALUE_JSON = 20000           # a setting's value, as JSON
MAX_TEXT = 4000
SNOWFLAKE = re.compile(r"^\d{15,21}$")


def _ids(value):
    """Discord IDs arrive from the website as text (JavaScript can't hold them as numbers): back to int."""
    if isinstance(value, str) and SNOWFLAKE.match(value):
        return int(value)
    if isinstance(value, list):
        return [_ids(v) for v in value]
    if isinstance(value, dict):
        return {k: _ids(v) for k, v in value.items()}
    return value


def coerce(cls, key: str, value):
    """A new value for setting ``key`` of module class ``cls``, checked against its default's type.
    ``value`` is typed (JSON from the website) or text (Discord). Raises ValueError with a readable message."""
    if key not in cls.DEFAULTS:
        raise ValueError(f"Unknown setting. Settings of {cls.NAME}: {', '.join(cls.DEFAULTS) or 'none'}")
    if isinstance(value, str) and not isinstance(cls.DEFAULTS[key], str):
        value = parse_value(value)
    expected = type(cls.DEFAULTS[key])
    if expected in (list, dict):
        value = _ids(value)
    if expected is list and not isinstance(value, list):
        value = [value]
    if expected is list and key.endswith("_ids"):
        value = [int(v) if isinstance(v, str) and v.isdigit() else v for v in value]
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
            raise ValueError("This setting is a list of IDs.")
    if expected is bool and not isinstance(value, bool):
        raise ValueError("This setting is true or false.")
    if expected is int and (isinstance(value, bool) or not isinstance(value, int)):
        raise ValueError("This setting is a number or an ID.")
    if expected is float and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise ValueError("This setting is a number.")
    if expected is dict and not isinstance(value, dict):
        raise ValueError('This setting is a JSON object, e.g. {"5": 123}.')
    if expected is str and not isinstance(value, str):
        value = str(value)
    if isinstance(value, str) and len(value) > MAX_TEXT:
        raise ValueError(f"Too long (max {MAX_TEXT} characters).")
    if len(json.dumps(value, ensure_ascii=False)) > MAX_VALUE_JSON:
        raise ValueError("This value is too large.")
    return value


class CoreAdmin(Module):
    NAME = "core"
    DESCRIPTION = "Module manager and shared settings."
    DEFAULTS = {"staff_role_ids": []}

    group = app_commands.Group(name="modules", description="Manage the bot's modules",
                               default_permissions=discord.Permissions(manage_guild=True), guild_only=True)

    async def cog_load(self) -> None:
        bridge = self.bot.bridge
        if bridge is None:
            return
        bridge.on_request("modules")(self.req_modules)
        bridge.on_request("module_toggle")(self.req_toggle)
        bridge.on_request("module_set")(self.req_set)
        bridge.on_request("discord_lists")(self.req_lists)

    async def cog_unload(self) -> None:
        if self.bot.bridge is not None:
            self.bot.bridge.remove_handlers(self)

    # ------------------------------------------------------------ the website (via the RCE bot's bridge)

    @staticmethod
    def _cls(name) -> type:
        from bot import MODULES
        cls = module_class(name) if isinstance(name, str) and name in MODULES else None
        if cls is None:
            raise ValueError("Unknown module.")
        return cls

    async def req_modules(self, data: dict, sender: str) -> dict:
        from bot import ALWAYS_ON, MODULES
        out = []
        for name in MODULES:
            cls = module_class(name)
            if cls is None:
                continue
            out.append({"name": name, "description": cls.DESCRIPTION, "always_on": name in ALWAYS_ON,
                        "enabled": name in ALWAYS_ON or self.bot.config.enabled(name),
                        "loaded": name in self.bot.loaded_modules,
                        "defaults": cls.DEFAULTS, "settings": self.bot.config.module(cls.NAME, cls.DEFAULTS)})
        return {"bot": str(self.bot.user or ""), "modules": out}

    async def req_toggle(self, data: dict, sender: str) -> dict:
        from bot import ALWAYS_ON
        name, on = data.get("name"), data.get("enabled")
        cls = self._cls(name)
        if name in ALWAYS_ON or not isinstance(on, bool):
            raise ValueError("This module can't be switched off.")
        self.bot.config.set_enabled(name, on)
        ok = True
        if on:
            ok = await self.bot.load_module(name)
        else:
            await self.bot.unload_module(name)
        self._sync = asyncio.create_task(self.bot.sync_commands())   # takes a while – the website doesn't wait
        return {"name": cls.NAME, "enabled": on, "loaded": name in self.bot.loaded_modules, "ok": ok}

    async def req_set(self, data: dict, sender: str) -> dict:
        cls = self._cls(data.get("name"))
        key = data.get("key")
        if not isinstance(key, str):
            raise TypeError("Setting missing.")
        value = coerce(cls, key, data.get("value"))
        self.bot.config.set(cls.NAME, key, value)
        return {"name": cls.NAME, "key": key, "value": value}

    async def req_lists(self, data: dict, sender: str) -> dict:
        """Text/voice channels, categories and roles of the servers this bot is in (names for the pickers)."""
        out = []
        for guild in self.bot.guilds[:10]:
            out.append({"id": str(guild.id), "name": guild.name,
                        "channels": [{"id": str(c.id), "name": c.name, "type": str(c.type)}
                                     for c in guild.channels][:500],
                        "roles": [{"id": str(r.id), "name": r.name} for r in guild.roles
                                  if not r.is_default() and not r.managed][:250]})
        return {"guilds": out}

    async def _names(self, interaction, current: str):
        from bot import MODULES
        return [app_commands.Choice(name=n, value=n) for n in MODULES if current.lower() in n][:25]

    @group.command(name="list", description="All modules and whether they are on")
    async def list_(self, interaction: discord.Interaction):
        from bot import ALWAYS_ON, MODULES
        lines = []
        for name in MODULES:
            cls = module_class(name)
            on = name in self.bot.loaded_modules
            state = "🟢" if on else ("⚪" if not self.bot.config.enabled(name) else "🔴 failed")
            desc = cls.DESCRIPTION if cls else ""
            lines.append(f"{state} **{name}**{' (always on)' if name in ALWAYS_ON else ''} – {desc}")
        embed = discord.Embed(title="Modules", description="\n".join(lines)[:4000], color=0x5865F2)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="enable", description="Switch a module on")
    @app_commands.autocomplete(name=_names)
    async def enable(self, interaction: discord.Interaction, name: str):
        await self._toggle(interaction, name, True)

    @group.command(name="disable", description="Switch a module off")
    @app_commands.autocomplete(name=_names)
    async def disable(self, interaction: discord.Interaction, name: str):
        await self._toggle(interaction, name, False)

    async def _toggle(self, interaction: discord.Interaction, name: str, on: bool):
        from bot import ALWAYS_ON, MODULES
        if name not in MODULES or name in ALWAYS_ON:
            return await interaction.response.send_message("Unknown module (or it can't be switched off).",
                                                           ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        self.bot.config.set_enabled(name, on)
        ok = True
        if on:
            ok = await self.bot.load_module(name)
        else:
            await self.bot.unload_module(name)
        await self.bot.sync_commands()
        await interaction.followup.send(f"**{name}** is now {'on' if on and ok else 'off'}"
                                        f"{'' if ok else ' (it failed to load – see the console)'}.", ephemeral=True)

    @group.command(name="show", description="Show a module's settings")
    @app_commands.autocomplete(name=_names)
    async def show(self, interaction: discord.Interaction, name: str):
        from bot import MODULES
        cls = module_class(name) if name in MODULES else None
        if cls is None:
            return await interaction.response.send_message("Unknown module.", ephemeral=True)
        cfg = self.bot.config.module(cls.NAME, cls.DEFAULTS)
        body = json.dumps(cfg, indent=2, ensure_ascii=False)
        await interaction.response.send_message(f"**{name}** settings (change with `/modules set`):\n"
                                                f"```json\n{body[:1800]}\n```", ephemeral=True)

    @group.command(name="set", description="Change a module setting (value: number, true/false, JSON or text)")
    @app_commands.autocomplete(name=_names)
    async def set_(self, interaction: discord.Interaction, name: str, key: str, value: str):
        from bot import MODULES
        cls = module_class(name) if name in MODULES else None
        if cls is None:
            return await interaction.response.send_message("Unknown module.", ephemeral=True)
        try:
            parsed = coerce(cls, key, value)
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        self.bot.config.set(cls.NAME, key, parsed)
        await interaction.response.send_message(f"`{name}.{key}` = `{json.dumps(parsed)[:300]}`", ephemeral=True)

    @app_commands.command(name="help", description="All commands of this bot")
    async def help_cmd(self, interaction: discord.Interaction):
        lines = []
        for cog_name, cog in sorted(self.bot.cogs.items()):
            names = []
            for cmd in cog.walk_app_commands():
                if isinstance(cmd, app_commands.Command):
                    names.append(f"`/{cmd.qualified_name}`")
            if names:
                lines.append(f"**{cog_name}**: {' '.join(names)}")
        embed = discord.Embed(title="🧪 Commands", description="\n".join(lines)[:4000], color=0x5865F2)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(CoreAdmin(bot))
