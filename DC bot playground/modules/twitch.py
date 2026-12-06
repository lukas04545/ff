"""Twitch notifications: a message when one of your streamers goes live. Needs a free Twitch app
(TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env – dev.twitch.tv/console/apps)."""
from __future__ import annotations

import logging
import time

import aiohttp
import discord
from discord.ext import tasks

from core.module import Module
from core.util import NO_MENTIONS, render

log = logging.getLogger("playground.twitch")
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
STREAMS_URL = "https://api.twitch.tv/helix/streams"


class Twitch(Module):
    NAME = "twitch"
    DESCRIPTION = "Live notifications for Twitch streamers."
    DEFAULTS = {
        "streamers": [],              # Twitch login names
        "channel": 0,
        "message": "🔴 **{name}** is live: {title}\nhttps://twitch.tv/{login}",
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.token, self.token_until = "", 0.0
        self.session: aiohttp.ClientSession | None = None

    async def cog_load(self) -> None:
        self.poller.start()

    async def cog_unload(self) -> None:
        self.poller.cancel()
        if self.session is not None:
            await self.session.close()

    async def _token(self) -> str:
        if self.token and time.time() < self.token_until - 60:
            return self.token
        cfg = self.bot.config
        async with self.session.post(TOKEN_URL, params={"client_id": cfg.twitch_client_id,
                                                        "client_secret": cfg.twitch_client_secret,
                                                        "grant_type": "client_credentials"}) as resp:
            data = await resp.json()
        self.token, self.token_until = data["access_token"], time.time() + float(data.get("expires_in", 3600))
        return self.token

    async def live_streams(self, logins: list[str]) -> list[dict]:
        token = await self._token()
        params = [("user_login", login.lower()) for login in logins[:100]]
        headers = {"Client-Id": self.bot.config.twitch_client_id, "Authorization": f"Bearer {token}"}
        async with self.session.get(STREAMS_URL, params=params, headers=headers) as resp:
            if resp.status == 401:
                self.token = ""
                return []
            return (await resp.json()).get("data", [])

    @tasks.loop(minutes=2)
    async def poller(self):
        cfg = self.bot.config
        streamers = self.get("streamers") or []
        channel = self.channel("channel")
        if not (cfg.twitch_client_id and cfg.twitch_client_secret and streamers and channel):
            return
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        try:
            streams = await self.live_streams(streamers)
        except (aiohttp.ClientError, KeyError, ValueError) as e:
            log.warning("Twitch check failed: %s", e)
            return
        live = {s["user_login"].lower(): s for s in streams}
        for login in streamers:
            login = login.lower()
            stream = live.get(login)
            if stream is None:
                self.data.delete(login)
                continue
            if self.data.get(login) == stream["id"]:
                continue                  # already announced this stream
            self.data.set(login, stream["id"])
            embed = discord.Embed(title=stream.get("title") or "Live", url=f"https://twitch.tv/{login}",
                                  color=0x9146FF)
            embed.add_field(name="Game", value=stream.get("game_name") or "–")
            embed.add_field(name="Viewers", value=str(stream.get("viewer_count", 0)))
            thumb = (stream.get("thumbnail_url") or "").replace("{width}", "640").replace("{height}", "360")
            if thumb:
                embed.set_image(url=f"{thumb}?t={int(time.time())}")
            await channel.send(render(self.get("message"), name=stream.get("user_name") or login, login=login,
                                      title=stream.get("title") or "", game=stream.get("game_name") or ""),
                               embed=embed, allowed_mentions=NO_MENTIONS)

    @poller.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Twitch(bot))
