"""FAQ: answers to common questions from a list you write. /faq shows them, and (optionally) the bot answers a
question in chat automatically when it clearly matches an entry. Works without any AI service."""
from __future__ import annotations

import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS

WORD_RE = re.compile(r"[a-z0-9äöüß]{3,}")
STOP = {"the", "and", "how", "can", "what", "where", "when", "why", "who", "does", "you", "are", "there", "this",
        "that", "with", "for", "get", "have", "has", "your", "any", "is", "do", "i", "to", "on", "of", "a", "in"}


def words(text: str) -> set[str]:
    return {w for w in WORD_RE.findall(text.lower()) if w not in STOP}


def best_match(question: str, entries: list[dict], threshold: float = 0.5) -> dict | None:
    """The entry whose keywords (or question words) overlap the question the most."""
    q = words(question)
    if not q:
        return None
    best, score = None, 0.0
    for entry in entries:
        keys = {k.lower() for k in entry.get("keywords") or []} or words(entry.get("question", ""))
        if not keys:
            continue
        s = len(q & keys) / len(keys)
        if s > score:
            best, score = entry, s
    return best if score >= threshold else None


class Faq(Module):
    NAME = "faq"
    DESCRIPTION = "FAQ list and automatic answers to matching questions."
    DEFAULTS = {
        # [{"question": "How do I join?", "answer": "…", "keywords": ["join", "connect"]}]
        "entries": [],
        "auto_answer": False,
        "auto_answer_channel_ids": [],     # empty = everywhere
        "cooldown_seconds": 60,
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.last: dict[int, float] = {}

    async def _questions(self, interaction, current: str):
        return [app_commands.Choice(name=e["question"][:100], value=str(i))
                for i, e in enumerate(self.get("entries") or []) if current.lower() in e["question"].lower()][:25]

    @app_commands.command(description="Answers to common questions")
    @app_commands.autocomplete(question=_questions)
    async def faq(self, interaction: discord.Interaction, question: str = ""):
        entries = self.get("entries") or []
        entry = entries[int(question)] if question.isdigit() and int(question) < len(entries) else \
            (best_match(question, entries, 0.3) if question else None)
        if entry:
            embed = discord.Embed(title=f"❓ {entry['question']}", description=entry["answer"], color=0x5865F2)
            return await interaction.response.send_message(embed=embed)
        lines = [f"• {e['question']}" for e in entries]
        await interaction.response.send_message(embed=discord.Embed(
            title="❓ FAQ", description="\n".join(lines)[:4000] or "No FAQ entries yet.", color=0x5865F2),
            ephemeral=bool(question))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self.get("auto_answer") or message.author.bot or message.guild is None or "?" not in message.content:
            return
        channels = set(map(int, self.get("auto_answer_channel_ids") or []))
        if channels and message.channel.id not in channels:
            return
        if time.monotonic() - self.last.get(message.channel.id, -1e9) < float(self.get("cooldown_seconds")):
            return
        entry = best_match(message.content, self.get("entries") or [])
        if entry:
            self.last[message.channel.id] = time.monotonic()
            embed = discord.Embed(title=f"❓ {entry['question']}", description=entry["answer"], color=0x5865F2)
            embed.set_footer(text="Automatic answer from the FAQ")
            await message.reply(embed=embed, allowed_mentions=NO_MENTIONS, mention_author=False)


async def setup(bot):
    await bot.add_cog(Faq(bot))
