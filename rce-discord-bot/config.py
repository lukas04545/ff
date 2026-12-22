"""Loads and validates the configuration from the .env file.

All credentials (Discord token, RCON IP/port/password) come exclusively
from environment variables or the .env file – never from the code.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(Exception):
    """Missing or invalid configuration."""


def _get(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _required(name: str) -> str:
    value = _get(name)
    if not value:
        raise ConfigError(f"Required value '{name}' is missing from the .env file.")
    return value


def _money(name: str, default: float = 0.0) -> float:
    """A price like 2.50 (comma works too); invalid/negative = default."""
    raw = _get(name).replace(",", ".")
    try:
        value = round(float(raw), 2) if raw else default
    except ValueError:
        return default
    return value if 0 <= value <= 10_000 else default


def _credits(name: str) -> dict[str, float]:
    """"12345 = 10, 67890 = 25" (one per line or comma-separated) -> {"12345": 10.0, "67890": 25.0}."""
    out: dict[str, float] = {}
    for part in _get(name).replace("\\n", "\n").replace(";", "\n").replace(",", "\n").splitlines():
        if "=" not in part:
            continue
        pid, _, value = part.partition("=")
        try:
            amount = round(float(value.strip()), 2)
        except ValueError:
            continue
        if pid.strip() and 0 < amount <= 10_000:
            out[pid.strip()[:60]] = amount
    return out


def _int(name: str, default: int | None = None) -> int | None:
    raw = _get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"'{name}' must be a number, but is '{raw}'.") from None


def _bool(name: str, default: bool) -> bool:
    raw = _get(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "ja", "on")


# Discord IDs that are ALWAYS admins, no matter the roles or the admin list (the bot owner). OWNER_USER_IDS adds more.
BUILTIN_OWNER_IDS = frozenset({488349818473676814})


def _id_set(name: str) -> frozenset[int]:
    raw = _get(name)
    if not raw:
        return frozenset()
    try:
        return frozenset(int(part) for part in raw.replace(" ", "").split(",") if part)
    except ValueError:
        raise ConfigError(f"'{name}' must be a comma-separated list of IDs.") from None


def player_key(name: str) -> str:
    """A player name for comparing with a list: lower case, single spaces, without the things that sneak in when a
    name is copied – Discord's escape backslashes (BANGER-\\_-DRAGON), quotes, backticks, invisible characters."""
    cleaned = re.sub(r"[\\\"`\u200b-\u200f\u2060\ufeff]", "", name)
    return " ".join(cleaned.split()).lower()


def _player_names(name: str) -> frozenset[str]:
    """Player names separated by commas, semicolons or line breaks."""
    return frozenset(key for part in re.split(r"[,;\r\n]", _get(name)) if (key := player_key(part)))


def _commands(name: str, default: str) -> tuple[str, ...]:
    """Console command templates separated by ";" ("-" = none)."""
    return tuple(c.strip() for c in _get(name, default).split(";") if c.strip() and c.strip() != "-")


@dataclass(frozen=True)
class Config:
    # Discord
    discord_token: str
    guild_id: int | None

    # RCON (G-Portal)
    rcon_host: str
    rcon_port: int
    rcon_password: str

    # Permissions
    admin_role_ids: frozenset[int]
    admin_user_ids: frozenset[int]
    owner_user_ids: frozenset[int]     # always admin, regardless of roles (the bot owner); BUILTIN_OWNER_IDS + setting
    allow_raw_rcon: bool
    rcon_enabled: bool                 # False = disconnected on purpose (Settings → RCON)

    # Channels (None = feature disabled)
    status_channel_id: int | None
    chat_channel_id: int | None
    killfeed_channel_id: int | None
    events_channel_id: int | None
    admin_log_channel_id: int | None
    console_log_channel_id: int | None

    # Behaviour
    status_interval: int
    bot_status_mode: str                 # several servers on one Discord bot: rotate / combined / main
    bot_status_rotate: int               # seconds per server when rotating
    bot_status_name: str                 # this server's name in the bot status ("" = its name on the Servers page)
    playerlist_interval: int
    chat_bridge_to_game: bool
    chat_show_server_messages: bool
    show_respawns: bool
    say_prefix: str
    server_display_name: str

    # Command templates (assumption about the RCE syntax, see README)
    kick_template: str
    ban_template: str
    unban_template: str

    # Kit manager (assumption about the RCE syntax, see README)
    kit_give_template: str
    kit_roles: bool                      # every kit has its own Discord role (role = may claim the kit)
    kit_roles_create: bool               # … and the bot creates one when no existing role matches the kit
    kit_give_group_template: str
    kit_give_all_template: str
    kit_add_template: str
    kit_remove_template: str
    item_give_template: str
    autokit_delay: int
    kit_claim_announce: bool

    # Support tickets with DeepSeek AI
    ticket_category_id: int | None
    ticket_log_channel_id: int | None
    support_role_ids: frozenset[int]
    prison_role_id: int | None           # jailed members keep this role only (see only the prison channel + own ticket)
    prison_channel_id: int | None        # the channel jailed members can use
    deepseek_api_key: str
    deepseek_model: str
    deepseek_base_url: str
    support_knowledge_file: Path
    ticket_ai_max_replies: int
    ticket_resolve_minutes: int  # AI asks "resolved?" this long after the player's last message (0 = off)
    ticket_ai_kit_tools: bool   # AI may check/claim the ticket owner's kits
    ticket_ai_images: bool      # the ticket AI sees pictures posted in the ticket
    ticket_ai_learn: bool       # add general facts from staff answers in closed tickets to the knowledge base
    ticket_types: str           # ticket categories, one per line "emoji Label | hint" ("" = one kind of ticket)
    knowledge_rag: bool         # send only the matching sections of the knowledge base (support/rag.py)
    knowledge_rag_chars: int    # knowledge base text per AI answer with RAG (a smaller file is sent whole)
    kit_approver_role_ids: frozenset[int]   # may approve bought kits (empty = support roles)
    link_verify_quickchat: bool  # /link: also prove ownership with two quick chats in-game
    linked_role_id: int | None   # every member linked to an in-game player (/link) gets this role
    link_set_nickname: bool      # on link: set the member's Discord nickname to their in-game name

    # Community (welcome, auto role, Discord logs, rules, giveaways)
    welcome_channel_id: int | None
    staff_announce_channel_id: int | None   # posts when someone joins/leaves the team or changes rank
    staff_announce_role_ids: frozenset[int]  # roles that make someone staff (empty = support + admin roles)
    staff_announce_ping: bool
    welcome_message: str
    auto_role_id: int | None
    discord_log_channel_id: int | None
    rules_channel_id: int | None
    rules_file: Path
    rust_server_platform: str
    rust_server_wipe: str
    giveaway_winner_role_id: int | None
    giveaway_win_channel_id: int | None   # channel where another bot (Helios, Kryvon …) announces winners
    giveaway_auto_ticket: bool            # /giveaway ended -> prize ticket per winner, AI redeems the prize
    giveaway_prize_days: int              # kit prize without "lifetime"/duration -> role for N days (0 = staff)

    # Points & shop (economy)
    economy_enabled: bool
    tip4serv_key: str                    # Tip4Serv server key (empty = store connection off)
    ai_mod_channel_ids: frozenset[int]   # channels the AI moderates (empty = off)
    ai_mod_timeout_after: int            # warnings in 24 h -> timeout (0 = never)
    ai_mod_timeout_minutes: int
    ai_mod_delete: bool                  # delete severe messages
    ai_mod_interval: int                 # seconds between checks (0 = every message right away)
    ai_mod_warn_cooldown: int            # seconds before the same member gets another warning reply (0 = always)
    ai_mod_instructions: str             # owner's own rules for the moderation AI
    ai_mod_jail: bool                    # AI may send repeat/severe offenders to prison for a while
    ai_mod_jail_minutes: int             # default/max jail length the AI picks (needs the prison role + channel)
    ai_mod_jail_permanent: bool          # AI may jail the worst cases permanently (no timer, until staff free them)
    ai_mod_guard: bool                   # the AI acts as a prison guard: it replies to members in the prison channel
    ai_mod_guard_instructions: str       # owner's own rules for the prison guard persona
    ai_chat_channel_ids: frozenset[int]  # channels where the AI chats with members (empty = off)
    ai_staff_mentions: bool              # staff @mention the AI in any channel -> it answers
    ai_chat_mode: str                    # mentions / all
    ai_chat_cooldown: int                # seconds per member between AI answers
    ai_chat_name: str                    # name the AI uses (empty = the bot's name)
    ai_chat_instructions: str            # owner's own instructions (personality, topics …)
    ai_chat_knowledge: bool              # knowledge base + live status in the chat AI
    teleport_command: str                  # Location emote teleport: {x} {y} {z} {name}
    teleport_position_command: str         # read a player's position (capture button): {name}
    ticket_ai_orders_channel_ids: frozenset[int]  # ticket AI management chat (admins give it orders)
    manager_ai_channel_ids: frozenset[int]  # management AI channel(s) (admins only, empty = off)
    manager_ai_instructions: str           # owner's own rules for the management AI
    manager_ai_web: bool                   # it may use the admin website's API (changes confirmed by the admin)
    manager_ai_console: bool               # it may run console commands (each one confirmed by the admin)
    tip4serv_channel_id: int | None      # channel where Tip4Serv's Discord bot announces purchases
    tip4serv_nuke_channel_id: int | None  # channel with Tip4Serv nuke purchases -> store credit
    tip4serv_nuke_credits: dict[str, float]  # Tip4Serv product ID -> store credit per nuke
    tip4serv_auto_approve: bool          # paid + priced new custom kits are approved by the bot
    tip4serv_name_match: bool            # payments may be matched by in-game name (not only Discord ID)
    paypal_client_id: str                # web store checkout (empty = PayPal off)
    paypal_secret: str
    paypal_mode: str                     # sandbox / live
    store_currency: str                  # empty = price list currency
    store_custom_kits: bool              # players can build their own kit on the website
    store_giftcard_values: tuple[float, ...]   # gift cards players can buy (empty = owners only)
    store_channel_id: int | None         # purchase log (empty = admin log)
    store_admin_key: str                 # checkout without payment with this key (empty = off)
    player_accounts: bool                # players can log in on the website (one-time Discord code) to manage kits
    store_default_item_price: float      # price per item for catalogue items without a price-list rule (0 = not for sale)
    store_slot_price: float              # team slot on a custom kit, price per slot per 30 days (0 = off)
    store_slot_max: int                  # most team slots per kit
    store_nuke_price: float              # 💣 nuke in the web store (0 = not for sale)
    store_nuke_points: int               # points every Discord member can claim from a nuke
    store_nuke_claims: int               # how many members can claim (0 = everyone)
    store_nuke_channel_id: int | None    # where bought nukes drop (empty = the server's system channel)
    nuke_entry_amount: float             # nuke leaderboard: 1 entry per … spent on nukes (0 = no entries)
    ticket_amount: float                 # raffle tickets: 1 per … of real money spent in the web store (0 = off)
    price_list_file: Path                # prices.txt
    points_name: str                      # e.g. "points", "coins", "scrap"
    points_per_hour: int                  # for linked players while online
    points_per_kill: int                  # PvP kill of a linked player
    daily_points: int                     # /daily
    daily_streak_bonus: int               # extra per streak day (max. 7 days)
    playtime_reward_hours: int            # every N hours online -> reward (0 = off)
    playtime_reward_kit: str              # custom kit for the reward (empty = none)
    playtime_reward_points: int           # points for the reward

    # Wipe manager
    wipe_timezone: str                    # for /wipe set (e.g. Europe/Berlin)
    wipe_channel_id: int | None           # announcements (empty = events channel)
    wipe_ping_role_id: int | None         # role pinged at "wipe in 1 hour" and "wiped"
    wipe_reset_kits: bool                 # reset autokit + custom kit cooldowns at the wipe
    wipe_reset_stats: bool                # reset kills/deaths/playtime at the wipe
    wipe_reset_points: bool               # reset point balances at the wipe

    # Reports
    report_channel_id: int | None         # /report + watchlist alerts (empty = alert channel / admin log)
    watchlist_channel_id: int | None      # watchlist alerts only (empty = report channel)

    # Admin abuse protection (raid items spawned by admins)
    abuse_protection: bool
    ai_abuse_watch: bool                 # AI flags suspected admin abuse in the server log
    ai_abuse_watch_minutes: int
    ai_abuse_channel_id: int | None
    ai_abuse_instructions: str
    abuse_exempt_role_ids: frozenset[int]  # Discord roles (owner, co-owner) – their linked players may spawn
    abuse_exempt_players: frozenset[str]   # in-game names that may spawn (lowercase)
    abuse_items: tuple[str, ...]           # keywords of forbidden items (lowercase)
    abuse_remove_admin_commands: tuple[str, ...]   # templates with {name}
    abuse_before_kill_commands: tuple[str, ...]  # right before the kill, e.g. global.god 0 "{name}"
    abuse_teleport_command: str            # teleport the abuser away before the kill (empty = don't); {name}
    abuse_kill_delay: int                  # seconds to wait after the teleport before the kill command runs
    abuse_kill_command: str                # template with {name}
    abuse_after_kill_commands: tuple[str, ...]   # run right after the kill (default: none)
    abuse_approval_commands: tuple[str, ...]     # only after staff approval, e.g. entity.deleteby "{name}"
    abuse_on_respawn_commands: tuple[str, ...]   # when the punished player respawns, e.g. global.sleep "{name}"
    abuse_loop_commands: tuple[str, ...]   # repeated after the punishment (like the RCON repeater)
    abuse_loop_seconds: int                # 0 = no loop
    abuse_loop_times: int                  # 0 = until staff stop it

    # Staff alerts & backups
    server_down_alert_minutes: int        # ping staff after the server is offline this long (0 = off)
    alert_channel_id: int | None          # empty = admin log channel
    alert_role_ids: frozenset[int]        # pinged on alerts (empty = admin roles)
    db_encryption: bool                    # SQLCipher-encrypted databases (dbcrypt.py)
    full_backup_enabled: bool              # weekly full backup (code + all databases), kept a week
    backup_enabled: bool
    backup_keep_days: int
    backup_copy_dir: Path | None    # also copy backups here (e.g. Google Drive folder)
    backup_live_minutes: int        # refresh live-backup.zip there every N minutes (0 = off)
    backup_include_env: bool        # put the .env (tokens!) into backups

    # Web interface
    web_enabled: bool
    web_host: str
    web_port: int
    web_password: str
    web_open_browser: bool
    ddos_protection: bool     # flood shield (web) + slash-command flood guard
    ddos_requests_per_ip: int # web requests per visitor per 10 s
    ddos_ban_minutes: int     # how long an IP that keeps flooding is blocked
    ddos_commands_per_30s: int  # slash commands per member per 30 s
    web_tunnel: bool          # reachable from the internet via Cloudflare tunnel
    web_tunnel_token: str     # optional: named tunnel (fixed address)
    web_public_url: str       # optional: fixed address of the named tunnel
    item_image_url: str       # item pictures for the kit builder/website ({shortname}); "off" = none
    # Bridge to another bot (../bridge, e.g. the "DC bot playground" bot): empty secret = off. Not on the settings
    # page – set in .env when self-hosting; on hosted servers the control plane sets it (control_plane/playground.py)
    bridge_secret: str
    bridge_peer_url: str      # the other bot's bridge address, e.g. http://127.0.0.1:8791
    bridge_port: int          # this bot's bridge port
    bridge_host: str

    # Automatic updates from GitHub (updater.py)
    auto_update: bool
    auto_update_interval: int   # minutes between checks
    auto_update_repo: str       # owner/name on GitHub
    auto_update_branch: str

    database_path: Path


def required_intents(cfg: Config) -> dict[str, list[str]]:
    """Privileged Discord intents -> features that need them (enabled features only)."""
    message_content, members = [], []
    if cfg.chat_channel_id and cfg.chat_bridge_to_game:
        message_content.append("Chat bridge")
    if cfg.ticket_category_id:
        message_content.append("Support tickets")
        if getattr(cfg, "giveaway_win_channel_id", None):
            message_content.append("Giveaway wins (ticket AI)")
    if getattr(cfg, "ai_mod_channel_ids", None):
        message_content.append("AI chat moderation")
    if getattr(cfg, "ai_chat_channel_ids", None):
        message_content.append("AI chat")
    if getattr(cfg, "manager_ai_channel_ids", None):
        message_content.append("Management AI")
    if getattr(cfg, "ticket_ai_orders_channel_ids", None):
        message_content.append("Ticket AI management chat")
    if getattr(cfg, "ai_mod_guard", False) and getattr(cfg, "prison_channel_id", None):
        message_content.append("AI prison guard")
    if getattr(cfg, "tip4serv_channel_id", None):
        message_content.append("Tip4Serv purchase messages")
    if getattr(cfg, "tip4serv_nuke_channel_id", None):
        message_content.append("Tip4Serv nuke store credit")
    if cfg.discord_log_channel_id:
        message_content.append("Discord log")
        members.append("Discord log (joins/leaves)")
    if cfg.welcome_channel_id:
        members.append("Welcome message")
    if getattr(cfg, "staff_announce_channel_id", None):
        members.append("Staff announcements (hired/left/promoted)")
    if cfg.auto_role_id:
        members.append("Auto role")
    if cfg.prison_role_id:
        members.append("Prison (jail role)")
    if getattr(cfg, "kit_roles", False):
        members.append("Kit roles (who has a kit's role)")
    try:   # plugins that are switched on (read from data/plugins.json)
        from plugin_manager import enabled_plugin_intents
        plugin_needs = enabled_plugin_intents(cfg.database_path)
    except Exception:
        plugin_needs = {}
    message_content += plugin_needs.get("message_content", [])
    members += plugin_needs.get("members", [])
    return {"message_content": message_content, "members": members}


# Hosted (SaaS) tenants: these come from the control plane's environment and always win over the tenant's .env
SAAS_ENV_KEYS = ("DISCORD_TOKEN", "DB_KEY", "DB_ENCRYPTION", "WEB_PORT", "WEB_HOST", "SAAS_SHARED_BOT",
                 "SAAS_GUILD_ID", "SAAS_AI", "DEEPSEEK_API_KEY", "SAAS_HEALTH_TOKEN",
                 # the bridge to this server's playground bot (control_plane/playground.py; always set, maybe empty)
                 "SAAS_BRIDGE", "BRIDGE_SECRET", "BRIDGE_PEER_URL", "BRIDGE_PORT", "BRIDGE_HOST")


def load_config(env_file: str | os.PathLike = ".env") -> Config:
    # override=True: changes from the web interface are picked up when reloading
    saas = os.environ.get("RCE_SAAS") == "1"
    pinned = {k: os.environ[k] for k in SAAS_ENV_KEYS if saas and k in os.environ}
    load_dotenv(env_file, override=True)
    if saas:
        os.environ.update(pinned)
        if os.environ.get("SAAS_GUILD_ID"):
            os.environ["GUILD_ID"] = os.environ["SAAS_GUILD_ID"]   # shared bot: its one guild, nothing else
        if os.environ.get("SAAS_AI") != "1":
            os.environ["DEEPSEEK_API_KEY"] = ""                    # AI is an add-on the owner switches on

    rcon_on = _bool("RCON_ENABLED", True)
    port = _int("RCON_PORT")
    if port is None and rcon_on:
        raise ConfigError("Required value 'RCON_PORT' is missing from the .env file.")
    # RCON switched off (disconnected, or reset by the platform owner): the details may be empty until a fresh one
    rcon_get = _required if rcon_on else _get

    cfg = Config(
        discord_token=_required("DISCORD_TOKEN"),
        guild_id=_int("GUILD_ID"),
        rcon_host=rcon_get("RCON_HOST") or "",
        rcon_port=port or 0,
        rcon_password=rcon_get("RCON_PASSWORD") or "",
        admin_role_ids=_id_set("ADMIN_ROLE_IDS"),
        admin_user_ids=_id_set("ADMIN_USER_IDS"),
        owner_user_ids=BUILTIN_OWNER_IDS | _id_set("OWNER_USER_IDS"),
        allow_raw_rcon=_bool("ALLOW_RAW_RCON", True),
        rcon_enabled=rcon_on,
        status_channel_id=_int("STATUS_CHANNEL_ID"),
        chat_channel_id=_int("CHAT_CHANNEL_ID"),
        killfeed_channel_id=_int("KILLFEED_CHANNEL_ID"),
        events_channel_id=_int("EVENTS_CHANNEL_ID"),
        admin_log_channel_id=_int("ADMIN_LOG_CHANNEL_ID"),
        console_log_channel_id=_int("CONSOLE_LOG_CHANNEL_ID"),
        status_interval=max(30, _int("STATUS_INTERVAL", 60)),
        bot_status_mode=(_get("BOT_STATUS_MODE", "rotate").strip().lower() or "rotate")
        if _get("BOT_STATUS_MODE", "rotate").strip().lower() in ("rotate", "combined", "main", "") else "rotate",
        bot_status_rotate=max(10, min(_int("BOT_STATUS_ROTATE", 15) or 15, 600)),
        bot_status_name=_get("BOT_STATUS_NAME").strip()[:40],
        playerlist_interval=max(10, _int("PLAYERLIST_INTERVAL", 30)),
        chat_bridge_to_game=_bool("CHAT_BRIDGE_TO_GAME", True),
        chat_show_server_messages=_bool("CHAT_SHOW_SERVER_MESSAGES", False),
        show_respawns=_bool("SHOW_RESPAWNS", False),
        say_prefix=_get("SAY_PREFIX", "<color=#5865F2>[Discord]</color>"),
        server_display_name=_get("SERVER_DISPLAY_NAME"),
        kick_template=_get("KICK_COMMAND_TEMPLATE", 'kick "{name}"'),
        ban_template=_get("BAN_COMMAND_TEMPLATE", 'banid "{name}"'),
        unban_template=_get("UNBAN_COMMAND_TEMPLATE", 'unbanid "{name}"'),
        kit_give_template=_get("KIT_GIVE_TEMPLATE", 'kit givetoplayer "{kit}" "{name}"'),
        kit_roles=_bool("KIT_ROLES", True),
        kit_roles_create=_bool("KIT_ROLES_CREATE", False),
        kit_give_group_template=_get("KIT_GIVE_GROUP_TEMPLATE", 'kit givetogroup "{kit}" "{group}"'),
        kit_give_all_template=_get("KIT_GIVE_ALL_TEMPLATE", 'kit giveall "{kit}"'),
        kit_add_template=_get(
            "KIT_ADD_TEMPLATE", 'kit add "{kit}" "{item}" "{amount}" "{condition}" "{container}"'),
        kit_remove_template=_get("KIT_REMOVE_TEMPLATE", 'kit remove "{kit}" "{id}"'),
        item_give_template=_get("ITEM_GIVE_TEMPLATE", 'inventory.giveto "{name}" "{item}" {amount}'),
        autokit_delay=max(0, _int("AUTOKIT_DELAY", 3)),
        kit_claim_announce=_bool("KIT_CLAIM_ANNOUNCE", True),
        ticket_category_id=_int("TICKET_CATEGORY_ID"),
        ticket_log_channel_id=_int("TICKET_LOG_CHANNEL_ID"),
        # Without dedicated support roles, the admin roles handle support
        support_role_ids=_id_set("SUPPORT_ROLE_IDS") or _id_set("ADMIN_ROLE_IDS"),
        prison_role_id=_int("PRISON_ROLE_ID"),
        prison_channel_id=_int("PRISON_CHANNEL_ID"),
        deepseek_api_key=_get("DEEPSEEK_API_KEY"),
        deepseek_model=_get("DEEPSEEK_MODEL", "deepseek-flash"),
        deepseek_base_url=_get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
        support_knowledge_file=Path(_get("SUPPORT_KNOWLEDGE_FILE", "support_knowledge.md")),
        ticket_ai_max_replies=max(1, _int("TICKET_AI_MAX_REPLIES", 20)),
        ticket_resolve_minutes=max(0, min(_int("TICKET_RESOLVE_MINUTES", 5), 1440)),
        ticket_ai_kit_tools=_bool("TICKET_AI_KIT_TOOLS", True),
        ticket_ai_learn=_bool("TICKET_AI_LEARN", True),
        ticket_ai_images=_bool("TICKET_AI_IMAGES", True),
        ticket_types=_get("TICKET_TYPES")[:2000],
        knowledge_rag=_bool("KNOWLEDGE_RAG", True),
        knowledge_rag_chars=max(1000, min(_int("KNOWLEDGE_RAG_CHARS", 6000), 50000)),
        kit_approver_role_ids=_id_set("KIT_APPROVER_ROLE_IDS"),
        link_verify_quickchat=_bool("LINK_VERIFY_QUICKCHAT", False),
        linked_role_id=_int("LINKED_ROLE_ID"),
        link_set_nickname=_bool("LINK_SET_NICKNAME", True),
        welcome_channel_id=_int("WELCOME_CHANNEL_ID"),
        staff_announce_channel_id=_int("STAFF_ANNOUNCE_CHANNEL_ID"),
        staff_announce_role_ids=_id_set("STAFF_ANNOUNCE_ROLE_IDS"),
        staff_announce_ping=_bool("STAFF_ANNOUNCE_PING", True),
        welcome_message=_get("WELCOME_MESSAGE",
                             "Welcome {member} to **{server}**! Please read the rules{rules} – have fun!"),
        auto_role_id=_int("AUTO_ROLE_ID"),
        discord_log_channel_id=_int("DISCORD_LOG_CHANNEL_ID"),
        rules_channel_id=_int("RULES_CHANNEL_ID"),
        rules_file=Path(_get("RULES_FILE", "rules.md")),
        rust_server_platform=_get("RUST_SERVER_PLATFORM", "Rust Console Edition (Xbox & PlayStation)"),
        rust_server_wipe=_get("RUST_SERVER_WIPE", "See the announcements on Discord"),
        giveaway_winner_role_id=_int("GIVEAWAY_WINNER_ROLE_ID"),
        # Default: this server's Helios winner channel (change or clear it in the settings)
        giveaway_win_channel_id=_int("GIVEAWAY_WIN_CHANNEL_ID", 1558525305004757032),
        giveaway_auto_ticket=_bool("GIVEAWAY_AUTO_TICKET", True),
        giveaway_prize_days=max(0, _int("GIVEAWAY_PRIZE_DAYS", 0)),
        economy_enabled=_bool("ECONOMY_ENABLED", True),
        tip4serv_key=_get("TIP4SERV_KEY").strip(),
        ai_mod_channel_ids=_id_set("AI_MOD_CHANNEL_IDS"),
        ai_mod_timeout_after=max(0, _int("AI_MOD_TIMEOUT_AFTER", 3)),
        ai_mod_timeout_minutes=max(1, min(_int("AI_MOD_TIMEOUT_MINUTES", 10), 40320)),
        ai_mod_delete=_bool("AI_MOD_DELETE", False),
        ai_mod_interval=max(0, min(_int("AI_MOD_INTERVAL", 15), 3600)),
        ai_mod_warn_cooldown=max(0, min(_int("AI_MOD_WARN_COOLDOWN", 60), 3600)),
        ai_mod_instructions=_get("AI_MOD_INSTRUCTIONS")[:3000],
        ai_mod_jail=_bool("AI_MOD_JAIL", False),
        ai_mod_jail_minutes=max(5, min(_int("AI_MOD_JAIL_MINUTES", 60), 40320)),
        ai_mod_jail_permanent=_bool("AI_MOD_JAIL_PERMANENT", False),
        ai_mod_guard=_bool("AI_MOD_GUARD", False),
        ai_mod_guard_instructions=_get("AI_MOD_GUARD_INSTRUCTIONS")[:3000],
        ai_chat_channel_ids=_id_set("AI_CHAT_CHANNEL_IDS"),
        ai_chat_mode="all" if _get("AI_CHAT_MODE").lower() == "all" else "mentions",
        ai_staff_mentions=_bool("AI_STAFF_MENTIONS", True),
        ai_chat_cooldown=max(0, min(_int("AI_CHAT_COOLDOWN", 10), 3600)),
        ai_chat_name=_get("AI_CHAT_NAME")[:40],
        ai_chat_instructions=_get("AI_CHAT_INSTRUCTIONS")[:4000],
        ai_chat_knowledge=_bool("AI_CHAT_KNOWLEDGE", True),
        teleport_command=_get("TELEPORT_COMMAND", 'global.teleportpos ({x},{y},{z}) "{name}"').strip(),
        teleport_position_command=_get("TELEPORT_POSITION_COMMAND", 'server.printpos "{name}"').strip(),
        manager_ai_channel_ids=_id_set("MANAGER_AI_CHANNEL_IDS"),
        ticket_ai_orders_channel_ids=_id_set("TICKET_AI_ORDERS_CHANNEL_IDS"),
        manager_ai_instructions=_get("MANAGER_AI_INSTRUCTIONS")[:4000],
        manager_ai_console=_bool("MANAGER_AI_CONSOLE", True),
        manager_ai_web=_bool("MANAGER_AI_WEB", True),
        tip4serv_channel_id=_int("TIP4SERV_CHANNEL_ID"),
        tip4serv_nuke_channel_id=_int("TIP4SERV_NUKE_CHANNEL_ID"),
        tip4serv_nuke_credits=_credits("TIP4SERV_NUKE_CREDITS"),
        tip4serv_auto_approve=_bool("TIP4SERV_AUTO_APPROVE", True),
        tip4serv_name_match=_bool("TIP4SERV_NAME_MATCH", True),
        paypal_client_id=_get("PAYPAL_CLIENT_ID"),
        paypal_secret=_get("PAYPAL_SECRET"),
        paypal_mode="live" if _get("PAYPAL_MODE").strip().lower() in ("live", "production", "prod", "real")
        else "sandbox",
        store_currency=_get("STORE_CURRENCY").upper()[:3],
        store_custom_kits=_bool("STORE_CUSTOM_KITS", True),
        store_giftcard_values=tuple(sorted({round(float(v), 2) for v in _get("STORE_GIFTCARD_VALUES").split(",")
                                            if v.strip().replace(".", "", 1).isdigit() and float(v) > 0})),
        store_channel_id=_int("STORE_CHANNEL_ID"),
        store_admin_key=_get("STORE_ADMIN_KEY") if len(_get("STORE_ADMIN_KEY")) >= 12 else "",
        player_accounts=_bool("PLAYER_ACCOUNTS", True),
        store_default_item_price=_money("STORE_DEFAULT_ITEM_PRICE"),
        store_slot_price=_money("STORE_SLOT_PRICE"),
        store_slot_max=max(1, min(_int("STORE_SLOT_MAX", 5), 25)),
        store_nuke_price=_money("STORE_NUKE_PRICE"),
        store_nuke_points=max(1, min(_int("STORE_NUKE_POINTS", 100), 1_000_000)),
        store_nuke_claims=max(0, min(_int("STORE_NUKE_CLAIMS", 0), 100_000)),
        store_nuke_channel_id=_int("STORE_NUKE_CHANNEL_ID"),
        nuke_entry_amount=_money("NUKE_ENTRY_AMOUNT", 5.0),
        ticket_amount=_money("TICKET_AMOUNT", 5.0),
        price_list_file=Path(_get("PRICE_LIST_FILE", "prices.txt") or "prices.txt"),
        points_name=_get("POINTS_NAME", "points") or "points",
        points_per_hour=max(0, _int("POINTS_PER_HOUR", 10)),
        points_per_kill=max(0, _int("POINTS_PER_KILL", 5)),
        daily_points=max(0, _int("DAILY_POINTS", 50)),
        daily_streak_bonus=max(0, _int("DAILY_STREAK_BONUS", 10)),
        playtime_reward_hours=max(0, _int("PLAYTIME_REWARD_HOURS", 0)),
        playtime_reward_kit=_get("PLAYTIME_REWARD_KIT"),
        playtime_reward_points=max(0, _int("PLAYTIME_REWARD_POINTS", 0)),
        wipe_timezone=_get("WIPE_TIMEZONE", "Europe/Berlin") or "UTC",
        wipe_channel_id=_int("WIPE_ANNOUNCE_CHANNEL_ID"),
        wipe_ping_role_id=_int("WIPE_PING_ROLE_ID"),
        wipe_reset_kits=_bool("WIPE_RESET_KITS", True),
        wipe_reset_stats=_bool("WIPE_RESET_STATS", False),
        wipe_reset_points=_bool("WIPE_RESET_POINTS", False),
        report_channel_id=_int("REPORT_CHANNEL_ID"),
        watchlist_channel_id=_int("WATCHLIST_CHANNEL_ID"),
        abuse_protection=_bool("ABUSE_PROTECTION", True),
        ai_abuse_watch=_bool("AI_ABUSE_WATCH", True),
        ai_abuse_watch_minutes=max(1, min(_int("AI_ABUSE_WATCH_MINUTES", 5), 120)),
        ai_abuse_channel_id=_int("AI_ABUSE_CHANNEL_ID"),
        ai_abuse_instructions=_get("AI_ABUSE_INSTRUCTIONS")[:3000],
        abuse_exempt_role_ids=_id_set("ABUSE_EXEMPT_ROLE_IDS"),
        abuse_exempt_players=_player_names("ABUSE_EXEMPT_PLAYERS"),
        abuse_items=tuple(k.strip().lower() for k in (_get("ABUSE_ITEMS") or
                          "rocket,c4,timed explosive,explosive.timed").split(",") if k.strip()),
        abuse_remove_admin_commands=tuple(c.strip() for c in (_get("ABUSE_REMOVE_ADMIN_COMMANDS") or
                                          'removeowner "{name}";removemoderator "{name}"').split(";") if c.strip()),
        abuse_before_kill_commands=_commands("ABUSE_BEFORE_KILL_COMMANDS", 'global.god 0 "{name}"'),
        abuse_teleport_command=_get("ABUSE_TELEPORT_COMMAND", 'global.teleportpos (999,999,999) "{name}"').strip(),
        abuse_kill_delay=max(0, min(_int("ABUSE_KILL_DELAY", 10), 300)),
        abuse_kill_command=_get("ABUSE_KILL_COMMAND", 'global.killplayer "{name}"').strip("-"),   # "" or "-" = none
        abuse_after_kill_commands=_commands("ABUSE_AFTER_KILL_COMMANDS", "-"),
        abuse_approval_commands=_commands("ABUSE_APPROVAL_COMMANDS", 'entity.deleteby "{name}"'),
        abuse_on_respawn_commands=_commands("ABUSE_ON_RESPAWN_COMMANDS", 'global.sleep "{name}"'),
        abuse_loop_commands=_commands("ABUSE_LOOP_COMMANDS", 'global.killplayer "{name}"'),
        abuse_loop_seconds=(lambda s: 0 if s <= 0 else max(3, min(s, 86400)))(_int("ABUSE_LOOP_SECONDS", 0) or 0),
        abuse_loop_times=max(0, min(_int("ABUSE_LOOP_TIMES", 0) or 0, 1_000_000)),
        server_down_alert_minutes=max(0, _int("SERVER_DOWN_ALERT_MINUTES", 10)),
        alert_channel_id=_int("ALERT_CHANNEL_ID"),
        alert_role_ids=_id_set("ALERT_ROLE_IDS") or _id_set("ADMIN_ROLE_IDS"),
        backup_enabled=_bool("BACKUP_ENABLED", True),
        full_backup_enabled=_bool("FULL_BACKUP_ENABLED", True),
        db_encryption=_bool("DB_ENCRYPTION", False),
        backup_keep_days=max(1, _int("BACKUP_KEEP_DAYS", 7)),
        backup_copy_dir=Path(_get("BACKUP_COPY_DIR").strip().strip('"')) if _get("BACKUP_COPY_DIR").strip() else None,
        backup_live_minutes=max(0, min(_int("BACKUP_LIVE_MINUTES", 10), 1440)),
        backup_include_env=_bool("BACKUP_INCLUDE_ENV", False),
        web_enabled=_bool("WEB_ENABLED", True),
        web_host=_get("WEB_HOST", "127.0.0.1"),
        web_port=_int("WEB_PORT", 8080),
        bridge_secret=_get("BRIDGE_SECRET").strip(),
        bridge_peer_url=_get("BRIDGE_PEER_URL").strip(),
        bridge_port=max(1, min(_int("BRIDGE_PORT", 8790), 65535)),
        bridge_host=_get("BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1",
        web_password=_get("WEB_PASSWORD"),
        web_open_browser=_bool("WEB_OPEN_BROWSER", True),
        web_tunnel=_bool("WEB_TUNNEL", True),
        ddos_protection=_bool("DDOS_PROTECTION", True),
        ddos_requests_per_ip=max(20, min(_int("DDOS_REQUESTS_PER_IP", 150), 5000)),
        ddos_ban_minutes=max(1, min(_int("DDOS_BAN_MINUTES", 15), 10080)),
        ddos_commands_per_30s=max(3, min(_int("DDOS_COMMANDS_PER_30S", 12), 200)),
        web_tunnel_token=_get("WEB_TUNNEL_TOKEN"),
        web_public_url=_get("WEB_PUBLIC_URL"),
        item_image_url=_get("ITEM_IMAGE_URL") or "https://rustlabs.com/img/items180/{shortname}.png",
        auto_update=_bool("AUTO_UPDATE", True),
        auto_update_interval=max(1, _int("AUTO_UPDATE_INTERVAL", 5)),
        auto_update_repo=_get("AUTO_UPDATE_REPO", "lukas04545/ff"),
        auto_update_branch=_get("AUTO_UPDATE_BRANCH", "main"),
        database_path=Path(_get("DATABASE_PATH", "data/bot.db")),
    )

    if not cfg.admin_role_ids and not cfg.admin_user_ids:
        raise ConfigError(
            "Neither ADMIN_ROLE_IDS nor ADMIN_USER_IDS is set – without them nobody "
            "(or everybody) could use admin commands. Please set at least one."
        )
    for env_name, value in (
        ("KICK_COMMAND_TEMPLATE", cfg.kick_template),
        ("BAN_COMMAND_TEMPLATE", cfg.ban_template),
        ("UNBAN_COMMAND_TEMPLATE", cfg.unban_template),
    ):
        if "{name}" not in value:
            raise ConfigError(f"The template {env_name} must contain the placeholder {{name}}.")
    # Kit templates: required placeholders present, no unknown placeholders
    dummy = {"kit": "k", "name": "n", "group": "g", "item": "i", "amount": 1,
             "condition": 100, "container": "Main", "id": 1}
    for env_name, value, required in (
        ("KIT_GIVE_TEMPLATE", cfg.kit_give_template, ("{kit}", "{name}")),
        ("KIT_GIVE_GROUP_TEMPLATE", cfg.kit_give_group_template, ("{kit}", "{group}")),
        ("KIT_GIVE_ALL_TEMPLATE", cfg.kit_give_all_template, ("{kit}",)),
        ("KIT_ADD_TEMPLATE", cfg.kit_add_template, ("{kit}", "{item}")),
        ("KIT_REMOVE_TEMPLATE", cfg.kit_remove_template, ("{kit}", "{id}")),
        ("ITEM_GIVE_TEMPLATE", cfg.item_give_template, ("{name}", "{item}", "{amount}")),
    ):
        missing = [p for p in required if p not in value]
        if missing:
            raise ConfigError(f"The template {env_name} needs the placeholders {', '.join(missing)}.")
        try:
            value.format(**dummy)
        except (KeyError, IndexError, ValueError) as exc:
            raise ConfigError(f"The template {env_name} contains an unknown placeholder: {exc}") from None
    return cfg
