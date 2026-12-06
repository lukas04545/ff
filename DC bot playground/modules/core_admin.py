"""/modules – list, switch on/off and configure modules from Discord (writes config.json). Admins only."""
from __future__ import annotations

import importlib
import json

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


class CoreAdmin(Module):
    NAME = "core"
    DESCRIPTION = "Module manager and shared settings."
    DEFAULTS = {"staff_role_ids": []}

    group = app_commands.Group(name="modules", description="Manage the bot's modules",
                               default_permissions=discord.Permissions(manage_guild=True), guild_only=True)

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
        if key not in cls.DEFAULTS:
            return await interaction.response.send_message(
                f"Unknown setting. Settings of {name}: {', '.join(cls.DEFAULTS) or 'none'}", ephemeral=True)
        parsed = parse_value(value)
        expected = type(cls.DEFAULTS[key])
        if expected is list and not isinstance(parsed, list):
            parsed = [parsed]
        elif expected is bool and not isinstance(parsed, bool):
            return await interaction.response.send_message("This setting is true or false.", ephemeral=True)
        elif expected is int and not isinstance(parsed, int):
            return await interaction.response.send_message("This setting is a number or an ID.", ephemeral=True)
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
