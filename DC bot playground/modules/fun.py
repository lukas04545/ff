"""Fun commands: hug/pat/high-five, coin flip, dice, 8-ball, random number, choose, rate."""
from __future__ import annotations

import random

import discord
from discord import app_commands

from core.module import Module
from core.util import NO_MENTIONS

ACTIONS = {
    "hug": ("🤗", ["{a} hugs {b} tightly!", "{a} gives {b} a big warm hug.", "{a} squeezes {b} in a bear hug!"]),
    "pat": ("🫳", ["{a} pats {b} on the head.", "{a} gives {b} gentle head pats."]),
    "highfive": ("✋", ["{a} high-fives {b}!", "{a} and {b} slap a loud high five!"]),
    "poke": ("👉", ["{a} pokes {b}.", "{a} pokes {b} again… and again."]),
    "wave": ("👋", ["{a} waves at {b}!", "{a} waves happily at {b}."]),
}
EIGHT_BALL = ["It is certain.", "Without a doubt.", "Yes – definitely.", "Most likely.", "Outlook good.", "Yes.",
              "Reply hazy, try again.", "Ask again later.", "Better not tell you now.", "Cannot predict now.",
              "Don't count on it.", "My reply is no.", "My sources say no.", "Very doubtful."]


class Fun(Module):
    NAME = "fun"
    DESCRIPTION = "Hug, pat, 8-ball, dice, coin flip and more."
    DEFAULTS = {}

    @app_commands.command(description="Do something nice to someone")
    @app_commands.choices(action=[app_commands.Choice(name=k, value=k) for k in ACTIONS])
    async def act(self, interaction: discord.Interaction, action: str, member: discord.Member):
        emoji, lines = ACTIONS[action]
        text = random.choice(lines).format(a=f"**{interaction.user.display_name}**", b=f"**{member.display_name}**")
        await interaction.response.send_message(f"{emoji} {text}", allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Flip a coin")
    async def coinflip(self, interaction: discord.Interaction):
        await interaction.response.send_message(f"🪙 **{random.choice(['Heads', 'Tails'])}**!")

    @app_commands.command(description="Roll dice, e.g. 2d6")
    async def roll(self, interaction: discord.Interaction, dice: str = "1d6"):
        try:
            n, _, sides = dice.lower().partition("d")
            n, sides = int(n or 1), int(sides)
            assert 1 <= n <= 20 and 2 <= sides <= 1000
        except (ValueError, AssertionError):
            return await interaction.response.send_message("Use NdS, e.g. 2d6 (max 20 dice).", ephemeral=True)
        rolls = [random.randint(1, sides) for _ in range(n)]
        await interaction.response.send_message(f"🎲 {' + '.join(map(str, rolls))} = **{sum(rolls)}**"
                                                if n > 1 else f"🎲 **{rolls[0]}**")

    @app_commands.command(name="8ball", description="Ask the magic 8-ball")
    async def eight_ball(self, interaction: discord.Interaction, question: str):
        await interaction.response.send_message(f"🎱 *{question[:200]}*\n**{random.choice(EIGHT_BALL)}**",
                                                allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="A random number")
    async def random(self, interaction: discord.Interaction, minimum: int = 1, maximum: int = 100):
        if minimum > maximum:
            minimum, maximum = maximum, minimum
        await interaction.response.send_message(f"🔢 **{random.randint(minimum, maximum)}**")

    @app_commands.command(description="Let the bot choose – separate the options with |")
    async def choose(self, interaction: discord.Interaction, options: str):
        opts = [o.strip() for o in options.split("|") if o.strip()]
        if len(opts) < 2:
            return await interaction.response.send_message("Give at least 2 options separated by |.", ephemeral=True)
        await interaction.response.send_message(f"🤔 I choose **{random.choice(opts)[:200]}**",
                                                allowed_mentions=NO_MENTIONS)

    @app_commands.command(description="Rate anything from 0 to 10")
    async def rate(self, interaction: discord.Interaction, thing: str):
        score = random.Random(thing.lower().strip()).randint(0, 10)
        await interaction.response.send_message(f"I rate **{thing[:100]}** a **{score}/10**.",
                                                allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Fun(bot))
