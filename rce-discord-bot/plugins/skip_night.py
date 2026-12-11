"""Skip night: players vote in game with a quick chat emote to skip the night.

When it gets dark the bot says so in game. Every player who uses the vote emote (default "Hurry up!") counts once;
when enough of the online players voted (default 1/3), the bot sets the time to the morning (env.time).
A vote stays open for a few minutes; if not enough players join in, it ends and the night stays.
"""
from __future__ import annotations

import math
import re
import time
from fractions import Fraction

from discord.ext import tasks

from plugin_api import Plugin, Setting
from rce.rcon_client import RconError

SHARES = ("1/4", "1/3", "1/2", "2/3", "3/4")
TIME = re.compile(r"(\d{1,2}(?:\.\d+)?)")


def parse_time(reply: str) -> float | None:
    """The hour from the server's env.time answer (e.g. 'env.time: "21.43"'), None if it can't be read."""
    numbers = [float(n) for n in TIME.findall(str(reply or "").split(":", 1)[-1])]
    hour = numbers[-1] if numbers else None
    return hour if hour is not None and 0 <= hour < 24 else None


def needed(online: int, share: str) -> int:
    """Votes needed: the share of the online players, rounded up, at least 1."""
    return max(1, math.ceil(online * Fraction(share if share in SHARES else "1/3")))


class SkipNight(Plugin):
    NAME = "Skip night"
    ICON = "🌙"
    DESCRIPTION = ("Players vote in game with an emote to skip the night – when 1/3 of the online players vote "
                   "(adjustable), the bot makes it morning.")
    SETTINGS = (
        Setting("emote", "Vote emote", default="Hurry up!",
                help="The quick chat emote players use to vote. It can't give a kit while this plugin is on."),
        Setting("share", "Votes needed (share of online players)", "choice", "1/3", choices=SHARES,
                help="Rounded up, at least one vote – e.g. 1/3 with 7 players online = 3 votes."),
        Setting("night_from", "Night starts at (hour)", "int", 20, min=12, max=23),
        Setting("morning", "Skip to (hour)", "int", 8, min=0, max=12,
                help="The time the bot sets when the vote passes. Night ends at this hour too."),
        Setting("vote_minutes", "Vote open for … minutes", "int", 3, min=1, max=15),
        Setting("cooldown_minutes", "Wait after a failed vote (minutes)", "int", 3, min=0, max=60,
                help="Before players can start a new vote."),
        Setting("announce", "Announce the night in game", "bool", True,
                help="\"🌙 Night! Use the emote Hurry up! to vote to skip it.\""),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.votes: set[str] = set()
        self.ends = 0.0                      # when the open vote ends (0 = none open)
        self.blocked_until = 0.0             # cooldown after a failed vote
        self.was_night: bool | None = None

    # ------------------------------------------------------------ lifecycle / emote

    async def on_load(self) -> None:
        from support import emote_binds
        emote_binds.reserve(self.NAME, self.reserved_emotes)

    async def on_unload(self) -> None:
        from support import emote_binds
        emote_binds.release(self.NAME)

    def vote_raw(self) -> str | None:
        text = str(self.setting("emote") or "").strip()
        return self.emote_raw(text) if text else None

    def reserved_emotes(self) -> set[str]:
        raw = self.vote_raw()
        return {raw} if raw else set()

    def emote_name(self) -> str:
        from rce import quickchat
        raw = self.vote_raw()
        return quickchat.all_phrases().get(raw, str(self.setting("emote") or "")) if raw else ""

    # ------------------------------------------------------------ time

    def is_night(self, hour: float) -> bool:
        return hour >= int(self.setting("night_from")) or hour < int(self.setting("morning"))

    async def hour(self) -> float | None:
        try:
            return parse_time(await self.bot.rcon.command("env.time"))
        except RconError as exc:
            self.log.debug("env.time failed: %s", exc)
            return None

    # ------------------------------------------------------------ voting

    def online_voters(self) -> set[str]:
        online = {n.lower() for n in self.online_players()}
        return {v for v in self.votes if v in online}

    def progress(self) -> tuple[int, int]:
        return len(self.online_voters()), needed(len(self.online_players()), str(self.setting("share")))

    @Plugin.listener()
    async def on_rce_chat(self, ev) -> None:
        if ev.channel == "SERVER":
            return
        raw = self.vote_raw()
        if raw and raw == ev.raw:
            await self.vote(self.online_name(ev.player) or ev.player)

    async def vote(self, player: str) -> str:
        """A player's vote. Returns what happened: 'day', 'cooldown', 'counted', 'again' or 'skipped'."""
        now = time.time()
        if self.ends and now >= self.ends:
            await self._fail()
        hour = await self.hour()
        if hour is not None and not self.is_night(hour):
            await self.say(f"🌙 {player}: it's daytime – there is no night to skip.")
            return "day"
        if not self.ends and now < self.blocked_until:
            wait = max(1, math.ceil((self.blocked_until - now) / 60))
            await self.say(f"🌙 {player}: a new vote is possible in {wait} min.")
            return "cooldown"
        key = player.lower()
        again = key in self.votes
        self.votes.add(key)
        if not self.ends:
            self.ends = now + int(self.setting("vote_minutes")) * 60
        have, need = self.progress()
        if have >= need:
            await self._skip(have, need)
            return "skipped"
        if again:
            await self.say(f"🌙 {player}, you already voted – {have}/{need}, {need - have} more needed.")
            return "again"
        await self.say(f"🌙 {player} wants to skip the night – {have}/{need} votes. "
                       f"Use the emote {self.emote_name()} to vote too.")
        return "counted"

    async def _skip(self, have: int, need: int) -> None:
        morning = int(self.setting("morning"))
        try:
            await self.bot.rcon.command(f"env.time {morning}", expect_response=False)
        except RconError as exc:
            self.log.warning("Skipping the night failed: %s", exc)
            await self.say("🌙 The vote passed, but the server didn't change the time – try again.")
            self._reset()
            return
        await self.say(f"☀️ Night skipped – {have}/{need} players voted. Good morning!")
        self.audit(f"Night skipped by vote ({have}/{need})")
        self.data.set("skipped", int(self.data.get("skipped", 0)) + 1)
        self.was_night = False
        self._reset()

    async def _fail(self) -> None:
        have, need = self.progress()
        self._reset()
        self.blocked_until = time.time() + int(self.setting("cooldown_minutes")) * 60
        await self.say(f"🌙 Not enough votes to skip the night ({have}/{need}). The night stays.")

    def _reset(self) -> None:
        self.votes.clear()
        self.ends = 0.0

    @tasks.loop(seconds=30)
    async def watch(self) -> None:
        """Ends votes that ran out and announces the night."""
        if not self.bot.rcon.connected:
            return
        if self.ends and time.time() >= self.ends:
            await self._fail()
        if not self.setting("announce") or not self.online_players():
            return
        hour = await self.hour()
        if hour is None:
            return
        night = self.is_night(hour)
        if night and self.was_night is False and self.vote_raw():
            share = str(self.setting("share"))
            await self.say(f"🌙 Night! Use the emote {self.emote_name()} to vote to skip it "
                           f"({share} of the players needed).")
        self.was_night = night

    # ------------------------------------------------------------ panel

    def problems(self) -> list[str]:
        out = []
        text = str(self.setting("emote") or "").strip()
        if not text:
            out.append("Pick a vote emote – without it nobody can vote.")
        elif not self.vote_raw():
            out.append(f"Vote emote: “{text}” is not a quick chat emote.")
        elif kit := self.emote_clash(self.vote_raw()):
            out.append(f"The vote emote also gives the kit “{kit}” – pick another emote or unbind it.")
        if int(self.setting("morning")) >= int(self.setting("night_from")):
            out.append("The morning must be before the night starts.")
        return out

    def status(self) -> dict:
        have, need = self.progress()
        return {"Nights skipped": int(self.data.get("skipped", 0)),
                "Vote now": f"{have}/{need}" if self.ends else "–"}
