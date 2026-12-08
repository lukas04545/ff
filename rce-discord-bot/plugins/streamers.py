"""Streamers: who streams on the server – live streams on the player website (/streams) and in Discord.

The owner lists the streamers (platform | channel | in-game name). Every few minutes the bot checks who is live:
  * Twitch  – the official API (Client ID + Secret from dev.twitch.tv, free)
  * Kick    – Kick's public channel data
  * YouTube – the channel's /live page (no API key – YouTube's API quota is far too small for this)
  * TikTok  – the account's public /live page (best effort: TikTok has no free API; the website links to the stream
              instead of embedding it)
When someone goes live, an alert is posted in the chosen Discord channel (optionally pinging a role once per stream):
your own text, an embed with the streamer's picture, platform, "live since", title and viewers, and a "Watch on …"
button. The alert keeps itself up to date and says so when the stream ends. The website shows the live streams embedded (watch right there) and the
other streamers. With "Only while on our server" a stream only counts while the streamer's in-game player is online.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from plugin_api import Plugin, Setting

PLATFORMS = ("twitch", "kick", "youtube", "tiktok")
ICONS = {"twitch": "🟣", "kick": "🟢", "youtube": "🔴", "tiktok": "⚫"}
COLOURS = {"twitch": 0x9146FF, "kick": 0x53FC18, "youtube": 0xFF0000, "tiktok": 0xFE2C55}
NAMES = {"twitch": "Twitch", "kick": "Kick", "youtube": "YouTube", "tiktok": "TikTok"}
DEFAULT_MESSAGE = "{streamer} is live!"
LINE = re.compile(r"^\s*(twitch|kick|youtube|tiktok)\s*\|\s*([^|]{1,80}?)\s*(?:\|\s*([^|]{0,64}?)\s*)?$", re.I)
CHANNEL_NAME = re.compile(r"^[@\w.\-]{2,80}$")
UA = "Mozilla/5.0 (compatible; RCE-Bot streamers; +https://discord.com)"
JUNK_TITLE = re.compile(r"download tiktok|make your day|^tiktok\b", re.I)    # app banners, not a stream title
OFFLINE_CHECKS = 2              # checks in a row without the stream before it counts as ended (no flapping)
REANNOUNCE_AFTER = 30 * 60      # a stream back within this time continues the old message instead of a new ping
EVERYONE_GAP = 60 * 60          # at most one @everyone alert per hour (several streamers at once don't spam it)


@dataclass
class Streamer:
    platform: str
    channel: str
    player: str = ""

    @property
    def key(self) -> str:
        return f"{self.platform}:{self.channel.lower()}"

    @property
    def url(self) -> str:
        if self.platform == "twitch":
            return f"https://www.twitch.tv/{self.channel}"
        if self.platform == "kick":
            return f"https://kick.com/{self.channel}"
        if self.platform == "tiktok":
            return f"https://www.tiktok.com/@{self.channel}/live"
        return (f"https://www.youtube.com/{self.channel}" if self.channel.startswith("@")
                else f"https://www.youtube.com/channel/{self.channel}")

    @property
    def channel_url(self) -> str:
        """The channel itself (for an alert after the stream ended)."""
        return f"https://www.tiktok.com/@{self.channel}" if self.platform == "tiktok" else self.url


@dataclass
class Live:
    title: str = ""
    game: str = ""
    viewers: int | None = None
    thumbnail: str = ""
    video_id: str = ""              # YouTube
    avatar: str = ""                # the streamer's profile picture
    name: str = ""                  # display name on the platform
    started: float = field(default_factory=time.time)
    since: float | None = None      # when the platform says the stream started


def parse_streamers(text: str) -> tuple[list[Streamer], list[str]]:
    """'platform | channel | in-game name' per line -> streamers, problems."""
    out, problems, seen = [], [], set()
    for n, line in enumerate(str(text or "").splitlines(), 1):
        if not line.strip() or line.strip().startswith("#"):
            continue
        m = LINE.match(line)
        channel = m.group(2).strip() if m else ""
        if not m or not CHANNEL_NAME.match(channel):
            problems.append(f"Line {n}: use  platform | channel | in-game name  (platform: twitch, kick, youtube or tiktok).")
            continue
        platform = m.group(1).lower()
        if platform == "youtube" and not (channel.startswith("@") or channel.startswith("UC")):
            channel = "@" + channel                              # a handle without the @
        s = Streamer(platform, channel.removeprefix("@") if platform != "youtube" else channel,
                     (m.group(3) or "").strip())
        if s.key not in seen:
            seen.add(s.key)
            out.append(s)
    return out, problems


def parse_youtube_live(html: str) -> Live | None:
    """From a channel's /live page: live right now? (title, video id). None = not live."""
    if '"isLiveNow":true' not in html and '"isLive":true' not in html:
        return None
    vid = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{6,20})"', html) \
        or re.search(r'"videoId":"([\w-]{6,20})"', html)
    if vid is None:
        return None
    title = re.search(r'<meta (?:property|name)="og:title" content="([^"]{0,300})"', html)
    viewers = re.search(r'"concurrentViewers":"(\d+)"', html)
    avatar = re.search(r'"(?:channelThumbnail|avatar)":\{"thumbnails":\[\{"url":"(https://yt3\.[^"]{1,400})"', html)
    name = re.search(r'"ownerChannelName":"([^"]{1,100})"', html)
    return Live(title=_unescape(title.group(1)) if title else "", video_id=vid.group(1),
                thumbnail=f"https://i.ytimg.com/vi/{vid.group(1)}/hqdefault_live.jpg",
                viewers=int(viewers.group(1)) if viewers else None,
                avatar=_json_str(avatar.group(1)) if avatar else "", name=_json_str(name.group(1)) if name else "")


def _find_key(obj, key: str, depth: int = 0):
    """The first dict stored under `key` anywhere in parsed JSON."""
    if depth > 14:
        return None
    if isinstance(obj, dict):
        if isinstance(obj.get(key), dict):
            return obj[key]
        children = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return None
    for child in children:
        found = _find_key(child, key, depth + 1)
        if found is not None:
            return found
    return None


def _json_str(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except ValueError:
        return raw


def _clean_title(title) -> str:
    title = _unescape(str(title or "")).strip()
    return "" if JUNK_TITLE.search(title) else title[:200]


def _num(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_tiktok_live(html: str) -> Live | None:
    """From an account's public /live page: live right now? TikTok's page data marks a running room with status 2.
    Reads the page's JSON (SIGI_STATE / rehydration data); only text inside the live room counts, so app banners
    like "Download TikTok Lite" never become the title."""
    for m in re.finditer(r'<script[^>]*id="(?:SIGI_STATE|__UNIVERSAL_DATA_FOR_REHYDRATION__)"[^>]*>(.*?)</script>',
                         html, re.S):
        try:
            info = _find_key(json.loads(m.group(1)), "liveRoomUserInfo")
        except ValueError:
            continue
        if info is None:
            continue
        user = info.get("user") if isinstance(info.get("user"), dict) else {}
        room = info.get("liveRoom") if isinstance(info.get("liveRoom"), dict) else {}
        if 2 not in (_num(room.get("status")), _num(user.get("status"))):
            return None
        stats = room.get("liveRoomStats") if isinstance(room.get("liveRoomStats"), dict) else {}
        start = _num(room.get("startTime"))
        return Live(title=_clean_title(room.get("title")), viewers=_num(stats.get("userCount")),
                    avatar=str(user.get("avatarLarger") or user.get("avatarMedium") or user.get("avatarThumb") or ""),
                    name=str(user.get("nickname") or ""), thumbnail=str(room.get("coverUrl") or ""),
                    since=float(start) if start and start > 1_000_000_000 else None)
    # no page JSON found: look only inside the live room part of the page
    at = re.search(r'"liveRoom(?:UserInfo)?"', html)
    if at is None or not re.search(r'"status"\s*:\s*2\b', html[at.start():]):
        return None
    room = html[at.start():]
    title = re.search(r'"title"\s*:\s*"([^"]{0,200})"', room)
    viewers = re.search(r'"userCount"\s*:\s*(\d+)', room)
    avatar = re.search(r'"avatar(?:Larger|Medium|Thumb)"\s*:\s*"([^"]{1,600})"', html)
    name = re.search(r'"nickname"\s*:\s*"([^"]{1,80})"', room)
    start = re.search(r'"startTime"\s*:\s*(\d{10})\b', room)
    return Live(title=_clean_title(_json_str(title.group(1))) if title else "",
                viewers=int(viewers.group(1)) if viewers else None,
                avatar=_json_str(avatar.group(1)) if avatar else "", name=_json_str(name.group(1)) if name else "",
                since=float(start.group(1)) if start else None)


def _unescape(text: str) -> str:
    return (text.replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'").replace("&lt;", "<")
            .replace("&gt;", ">"))


def parse_kick(data) -> Live | None:
    stream = data.get("livestream") if isinstance(data, dict) else None
    if not isinstance(stream, dict) or not stream.get("is_live", True):
        return None
    cats = stream.get("categories") or []
    thumb = stream.get("thumbnail") or {}
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    return Live(title=str(stream.get("session_title") or ""), viewers=stream.get("viewer_count"),
                game=str(cats[0].get("name") or "") if cats and isinstance(cats[0], dict) else "",
                thumbnail=str(thumb.get("url") or "") if isinstance(thumb, dict) else "",
                avatar=str(user.get("profile_pic") or ""), name=str(user.get("username") or ""),
                since=_iso(stream.get("start_time") or stream.get("created_at")))


def parse_twitch(data) -> dict[str, Live]:
    out = {}
    for s in (data.get("data") or []) if isinstance(data, dict) else []:
        if s.get("type") != "live":
            continue
        out[str(s.get("user_login") or "").lower()] = Live(
            title=str(s.get("title") or ""), game=str(s.get("game_name") or ""), viewers=s.get("viewer_count"),
            thumbnail=str(s.get("thumbnail_url") or "").replace("{width}", "640").replace("{height}", "360"),
            name=str(s.get("user_name") or ""), since=_iso(s.get("started_at")))
    return out


def _iso(value) -> float | None:
    """'2026-12-08T17:55:00Z' (or '2026-12-08 17:55:00') -> a timestamp, None if it can't be read."""
    from datetime import datetime, timezone
    text = str(value or "").strip().replace(" ", "T")
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


class Streamers(Plugin):
    NAME = "Streamers"
    ICON = "📺"
    DESCRIPTION = ("Who streams on your server: live streams on the player website (/streams, watch right there) and "
                   "a live alert in Discord when someone goes live (picture, title, viewers, Watch button) – Twitch, Kick, YouTube and TikTok.")
    SETTINGS = (
        Setting("streamers", "Streamers", "textarea", "",
                help="One per line: platform | channel | in-game name (optional), e.g.  twitch | kryvon_live | "
                     "Gamer7  ·  kick | kryvon  ·  youtube | @KryvonRust  ·  tiktok | kryvonrust. Platforms: twitch, kick, youtube, tiktok."),
        Setting("only_on_server", "Only while they play on our server", "bool", False,
                help="A stream only counts while the streamer's in-game player (3rd column) is online on the server."),
        Setting("channel", "Discord channel for live announcements", "channel", None,
                help="Empty = no announcements (the website and /streams still show who's live)."),
        Setting("role", "Role to ping when someone goes live (optional)", "role", None,
                help="Pinged once per stream (not again if the stream comes back within 30 minutes)."),
        Setting("ping_everyone", "Ping @everyone when someone goes live", "bool", False,
                help="Once per stream and at most once an hour for all streamers together (otherwise the role above "
                     "is pinged). The bot needs the Mention Everyone permission in the channel. Only admins can "
                     "switch this on – not the AI."),
        Setting("message", "Alert text", "text", DEFAULT_MESSAGE,
                help="Shown above the alert. {streamer}, {platform} and {title} are filled in, e.g.  "
                     "Come join the live!! {streamer} is live on {platform}."),
        Setting("website", "Show the Streams page on the website", "bool", True),
        Setting("twitch_client_id", "Twitch Client ID", "text", "",
                help="Free: dev.twitch.tv/console → Register Your Application (category: Other, OAuth redirect "
                     "http://localhost) → Client ID + New Secret. Needed for Twitch only."),
        Setting("twitch_client_secret", "Twitch Client Secret", "text", ""),
        Setting("minutes", "Check every … minutes", "int", 2, min=1, max=30),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.live: dict[str, Live] = {}              # key -> live stream (counts: on server if required)
        self._misses: dict[str, int] = {}
        self._twitch_token: tuple[str, float] | None = None
        self._last_check = 0.0
        self._problem = ""
        self._session: aiohttp.ClientSession | None = None
        self._twitch_avatars: dict[str, str] = {}

    # ------------------------------------------------------------ Card

    def streamers(self) -> list[Streamer]:
        return parse_streamers(self.setting("streamers"))[0]

    def problems(self) -> list[str]:
        out = parse_streamers(self.setting("streamers"))[1]
        if any(s.platform == "twitch" for s in self.streamers()) and not (
                str(self.setting("twitch_client_id") or "").strip()
                and str(self.setting("twitch_client_secret") or "").strip()):
            out.append("Twitch streamers need the Twitch Client ID and Secret (see the setting's help).")
        if self.setting("only_on_server") and any(not s.player for s in self.streamers()):
            out.append("\"Only while on our server\" needs the in-game name (3rd column) of every streamer.")
        return out + ([self._problem] if self._problem else [])

    def status(self) -> dict:
        return {"Streamers": len(self.streamers()), "Live now": len(self.live)}

    async def on_unload(self) -> None:
        if self._session is not None:
            await self._session.close()

    # ------------------------------------------------------------ Checking who's live

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), headers={"User-Agent": UA})
        return self._session

    async def _twitch(self, logins: list[str]) -> dict[str, Live]:
        cid = str(self.setting("twitch_client_id") or "").strip()
        secret = str(self.setting("twitch_client_secret") or "").strip()
        if not logins or not cid or not secret:
            return {}
        http = self._http()
        if self._twitch_token is None or self._twitch_token[1] < time.time() + 60:
            async with http.post("https://id.twitch.tv/oauth2/token", params={
                    "client_id": cid, "client_secret": secret, "grant_type": "client_credentials"}) as r:
                data = await r.json(content_type=None)
            if "access_token" not in data:
                raise RuntimeError("Twitch refused the Client ID / Secret.")
            self._twitch_token = (data["access_token"], time.time() + int(data.get("expires_in") or 3600))
        out: dict[str, Live] = {}
        for i in range(0, len(logins), 100):
            async with http.get("https://api.twitch.tv/helix/streams",
                                params=[("user_login", login) for login in logins[i:i + 100]],
                                headers={"Client-Id": cid, "Authorization": f"Bearer {self._twitch_token[0]}"}) as r:
                if r.status == 401:
                    self._twitch_token = None
                    raise RuntimeError("Twitch login expired – trying again next time.")
                out.update(parse_twitch(await r.json(content_type=None)))
        missing = [login for login in out if login not in self._twitch_avatars]
        if missing:
            try:
                async with http.get("https://api.twitch.tv/helix/users", params=[("login", x) for x in missing[:100]],
                                    headers={"Client-Id": cid, "Authorization": f"Bearer {self._twitch_token[0]}"}) as r:
                    users = (await r.json(content_type=None)).get("data") or [] if r.status == 200 else []
                for u in users:
                    self._twitch_avatars[str(u.get("login") or "").lower()] = str(u.get("profile_image_url") or "")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError):
                pass                                            # the alert just has no picture
        for login, live in out.items():
            live.avatar = self._twitch_avatars.get(login, "")
        return out

    async def _kick(self, slug: str) -> Live | None:
        async with self._http().get(f"https://kick.com/api/v2/channels/{slug}",
                                    headers={"Accept": "application/json"}) as r:
            if r.status != 200:
                return None
            return parse_kick(await r.json(content_type=None))

    async def _youtube(self, channel: str) -> Live | None:
        path = channel if channel.startswith("@") else f"channel/{channel}"
        async with self._http().get(f"https://www.youtube.com/{path}/live",
                                    headers={"Accept-Language": "en", "Cookie": "CONSENT=YES+1"}) as r:
            if r.status != 200:
                return None
            return parse_youtube_live(await r.text())

    async def _tiktok(self, user: str) -> Live | None:
        async with self._http().get(f"https://www.tiktok.com/@{user}/live", headers={"Accept-Language": "en"}) as r:
            if r.status != 200:
                return None
            return parse_tiktok_live(await r.text())

    async def fetch_live(self) -> dict[str, Live]:
        """Asks the platforms who is live now. -> {streamer key: Live}."""
        streamers = self.streamers()
        found: dict[str, Live] = {}
        problems = []
        twitch = [s for s in streamers if s.platform == "twitch"]
        try:
            live = await self._twitch([s.channel.lower() for s in twitch])
            for s in twitch:
                if s.channel.lower() in live:
                    found[s.key] = live[s.channel.lower()]
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError) as exc:
            problems.append(f"Twitch: {exc}")
        for s in streamers:
            if s.platform == "twitch":
                continue
            try:
                fetch = {"kick": self._kick, "tiktok": self._tiktok}.get(s.platform, self._youtube)
                result = await fetch(s.channel)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                problems.append(f"{s.platform.title()} {s.channel}: {exc}")
                continue
            if result is not None:
                found[s.key] = result
        self._problem = "Last check: " + "; ".join(problems)[:300] if problems else ""
        return found

    def _on_server(self, s: Streamer) -> bool:
        if not s.player:
            return False
        return any(n.lower() == s.player.lower() for n in self.bot.online_players)

    async def check(self) -> None:
        """One round: who is live (and on the server if required); announce starts and ends."""
        streamers = {s.key: s for s in self.streamers()}
        found = await self.fetch_live()
        if self.setting("only_on_server"):
            found = {k: v for k, v in found.items() if k in streamers and self._on_server(streamers[k])}
        for key, info in found.items():
            self._misses.pop(key, None)
            if key in self.live:
                info.started = self.live[key].started
                self.live[key] = info
                await self._announce(streamers[key], info, update=True)
            else:
                self.live[key] = info
                await self._announce(streamers[key], info)
        for key in list(self.live):
            if key in found:
                continue
            self._misses[key] = self._misses.get(key, 0) + 1
            if self._misses[key] >= OFFLINE_CHECKS or key not in streamers:
                ended = self.live.pop(key)
                self._misses.pop(key, None)
                if key in streamers:
                    await self._ended(streamers[key], ended)

    @tasks.loop(minutes=1)
    async def tick(self) -> None:
        if time.monotonic() - self._last_check < self.setting("minutes") * 60 - 5:
            return
        self._last_check = time.monotonic()
        try:
            await self.check()
        except Exception as exc:                         # never let one bad answer stop the loop
            self.log.warning("Streamers: %s", exc)

    async def on_settings_changed(self) -> None:
        self._last_check = 0.0
        self._twitch_token = None

    # ------------------------------------------------------------ Discord

    def embed(self, s: Streamer, info: Live, *, ended: bool = False) -> discord.Embed:
        """The alert: who, where, since when, the title and viewers – with the streamer's picture."""
        who = discord.utils.escape_markdown(info.name or s.channel.lstrip("@"))
        platform = NAMES[s.platform]
        if ended:
            e = discord.Embed(title=f"⚫ {who} was live on {platform}"[:256], url=s.channel_url,
                              description=f"Stream ended after {_duration(time.time() - info.started)}.",
                              colour=discord.Colour(0x4F545C))
        else:
            e = discord.Embed(title=f"🔴 {who} is LIVE on {platform}!"[:256], url=s.url, description="Currently live",
                              colour=discord.Colour(COLOURS[s.platform]))
        e.add_field(name="Streamer", value=discord.utils.escape_markdown(s.channel)[:100])
        e.add_field(name="Platform", value=platform)
        if not ended:
            since = int(info.since or info.started)
            e.add_field(name="Live since", value=f"<t:{since}:f> (<t:{since}:R>)")
        if info.viewers is not None and not ended:
            e.add_field(name="Viewers", value=f"{info.viewers:,}".replace(",", " "))
        if info.game:
            e.add_field(name="Playing", value=info.game[:100])
        if s.player:
            e.add_field(name="In-game", value=s.player[:64])
        if info.title:
            e.add_field(name="Title", value=discord.utils.escape_markdown(info.title)[:1000], inline=False)
        if info.avatar.startswith("https://"):
            e.set_thumbnail(url=info.avatar)
        if not ended and info.thumbnail.startswith("https://"):
            e.set_image(url=info.thumbnail + ("&" if "?" in info.thumbnail else "?") + f"t={int(time.time() // 300)}")
        return e

    @staticmethod
    def buttons(s: Streamer, *, ended: bool = False) -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label=f"{'Channel' if ended else 'Watch'} on {NAMES[s.platform]}",
                                        url=s.channel_url if ended else s.url))
        return view

    def alert_text(self, s: Streamer, info: Live) -> str:
        """The admin's alert text with {streamer}, {platform}, {title}; mentions in it can't ping (only the setting)."""
        text = str(self.setting("message") or "").strip() or DEFAULT_MESSAGE
        values = {"streamer": f"**{discord.utils.escape_markdown(info.name or s.channel.lstrip('@'))}**",
                  "platform": NAMES[s.platform], "title": discord.utils.escape_markdown(info.title or "")}
        text = re.sub(r"\{(streamer|platform|title)\}", lambda m: values[m.group(1)], text)
        text = re.sub(r"@(everyone|here)", "@\u200b\\1", text)
        return f"{ICONS[s.platform]} {text}"[:1800]

    async def _send_alert(self, channel, s: Streamer, info: Live):
        """Posts a new alert. Pings @everyone if switched on (at most once an hour), else the chosen role."""
        content, embed, view = self.alert_text(s, info), self.embed(s, info), self.buttons(s)
        last = float(self.data.get("everyone_at") or 0)
        if self.setting("ping_everyone") and time.time() - last >= EVERYONE_GAP:
            try:
                msg = await channel.send(content="@everyone " + content, embed=embed, view=view,
                                         allowed_mentions=discord.AllowedMentions(everyone=True, users=False,
                                                                                  roles=False))
            except discord.HTTPException as exc:
                self.log.warning("Stream alert to #%s failed: %s", getattr(channel, "id", "?"), exc)
                return None
            self.data.set("everyone_at", time.time())
            return msg
        role = self.setting("role")
        return await self.post(channel, content, embed=embed, view=view, ping_role=int(role) if role else None)

    async def _announce(self, s: Streamer, info: Live, *, update: bool = False) -> None:
        channel = self.channel(self.setting("channel"))
        if channel is None:
            return
        saved = self.data.get(f"msg:{s.key}") or {}
        msg = None
        recent = saved and time.time() - saved.get("ended", time.time()) < REANNOUNCE_AFTER
        if saved.get("id") and (update or recent):
            if recent and not update:
                info.started = saved.get("started", info.started)
            try:
                msg = await channel.fetch_message(int(saved["id"]))
                await msg.edit(embed=self.embed(s, info), view=self.buttons(s))
            except discord.HTTPException:
                msg = None
            if msg is not None:
                self.data.set(f"msg:{s.key}", {"id": msg.id, "started": info.started})
                return
        if update:
            return
        msg = await self._send_alert(channel, s, info)
        if msg is not None:
            self.data.set(f"msg:{s.key}", {"id": msg.id, "started": info.started})

    async def _ended(self, s: Streamer, info: Live) -> None:
        channel = self.channel(self.setting("channel"))
        saved = self.data.get(f"msg:{s.key}") or {}
        if channel is None or not saved.get("id"):
            return
        try:
            msg = await channel.fetch_message(int(saved["id"]))
            await msg.edit(content=None, embed=self.embed(s, info, ended=True), view=self.buttons(s, ended=True))
        except discord.HTTPException:
            pass
        self.data.set(f"msg:{s.key}", {**saved, "ended": time.time()})

    @app_commands.command(name="streams", description="Who is streaming on the server right now.")
    async def streams_command(self, interaction: discord.Interaction) -> None:
        streamers = self.streamers()
        live = [(s, self.live[s.key]) for s in streamers if s.key in self.live]
        if not live:
            await interaction.response.send_message("📺 Nobody is live right now." + (
                f" Our streamers: {', '.join(f'[{s.channel}]({s.url})' for s in streamers[:15])}" if streamers else ""),
                ephemeral=True, suppress_embeds=True)
            return
        e = discord.Embed(title="📺 Live now", colour=discord.Colour(0x9146FF))
        for s, info in live[:20]:
            viewers = f" · {info.viewers} watching" if info.viewers is not None else ""
            e.add_field(name=f"{ICONS[s.platform]} {s.channel}"[:256],
                        value=f"[{(info.title or 'Watch')[:150]}]({s.url}){viewers}", inline=False)
        await interaction.response.send_message(embed=e, ephemeral=True)

    # ------------------------------------------------------------ Website

    def site_data(self) -> dict:
        """For the website's Streams page: live streams first, then the others."""
        streamers = self.streamers()
        live = [(s, self.live[s.key]) for s in streamers if s.key in self.live]
        live.sort(key=lambda x: -(x[1].viewers or 0))
        return {"live": live, "offline": [s for s in streamers if s.key not in self.live]}


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{max(1, minutes)} min"

