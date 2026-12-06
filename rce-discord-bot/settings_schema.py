"""Description of every setting for the settings page in the web interface.

Values are still stored in .env (see envfile.py) – the web interface is just a more
convenient front end for it. Defaults live in config.py.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Field kinds: text, secret, int, bool, textarea, id (one Discord ID), ids (several IDs)
# pick: choose from Discord when the bot is connected: guild, text_channel, category, role


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    group: str
    kind: str = "text"
    help: str = ""
    required: bool = False
    pick: str | None = None
    advanced: bool = False
    placeholder: str = ""
    choices: tuple[str, ...] = field(default_factory=tuple)


GROUPS = [
    ("discord", "🤖 Discord"),
    ("rcon", "🛢️ Rust server (RCON)"),
    ("rights", "🛡️ Permissions"),
    ("channels", "📺 Channels"),
    ("behaviour", "⚙️ Behaviour"),
    ("kits", "🎒 Kits"),
    ("tickets", "🎫 Tickets & AI"),
    ("community", "🎉 Community"),
    ("economy", "🪙 Points & shop"),
    ("store", "💳 Store: PayPal, gift cards & Tip4Serv"),
    ("wipe", "🧹 Wipe"),
    ("alerts", "🚨 Alerts & backups"),
    ("abuse", "🛡️ Admin abuse protection"),
    ("web", "🌐 Web interface"),
    ("bridge", "🌉 Bridge & playground bot"),
    ("updates", "🔄 Updates"),
    ("templates", "🧩 Command templates (experts)"),
]

FIELDS: list[Field] = [
    # Discord
    Field("DISCORD_TOKEN", "Bot token", "discord", "secret", required=True,
          help="Developer Portal → your application → Bot → Reset Token. Never share it!"),
    Field("GUILD_ID", "Discord server", "discord", "id", pick="guild",
          help="With a server set, slash commands show up instantly."),
    # RCON
    Field("RCON_HOST", "Server IP", "rcon", required=True, placeholder="e.g. 147.93.162.77",
          help="Just the IP, no port. G-Portal panel → Status/Network."),
    Field("RCON_PORT", "RCON port", "rcon", "int", required=True,
          help="The RCON port from the G-Portal panel – NOT the game port."),
    Field("RCON_PASSWORD", "RCON password", "rcon", "secret", required=True,
          help="G-Portal → Settings → Basic settings. Letters and numbers only; restart the server afterwards."),
    Field("RCON_ENABLED", "Connected to the game server (RCON)", "rcon", "bool",
          help="Switch off to disconnect the bot from your Rust server (e.g. while you move servers). The RCON "
               "details stay saved – switch it on again to reconnect."),
    # Permissions
    Field("ADMIN_ROLE_IDS", "Admin roles", "rights", "ids", pick="role",
          help="These roles may use server commands (RCON, kits, in-game kick/ban)."),
    Field("ADMIN_USER_IDS", "Admin users (IDs)", "rights", "ids",
          help="Additional individual users by ID (right-click a user → Copy User ID)."),
    Field("OWNER_USER_IDS", "Owner users (IDs) – always admin", "rights", "ids",
          help="These Discord IDs are ALWAYS admins, no matter their roles or the admin list above, and the "
               "management AI follows their orders directly. For the server owner. (One built-in owner ID is always "
               "included.)"),
    Field("ALLOW_RAW_RCON", "Allow arbitrary RCON commands (/rcon, console)", "rights", "bool"),
    # Channels
    Field("STATUS_CHANNEL_ID", "Status channel", "channels", "id", pick="text_channel",
          help="Live server status message."),
    Field("CHAT_CHANNEL_ID", "Chat bridge", "channels", "id", pick="text_channel",
          help="Quick chat in-game ↔ Discord."),
    Field("KILLFEED_CHANNEL_ID", "Killfeed", "channels", "id", pick="text_channel"),
    Field("EVENTS_CHANNEL_ID", "Events (joins, heli, cargo …)", "channels", "id", pick="text_channel"),
    Field("ADMIN_LOG_CHANNEL_ID", "Admin log", "channels", "id", pick="text_channel",
          help="Bans, kits, bot actions. Keep it private!"),
    Field("CONSOLE_LOG_CHANNEL_ID", "Server console", "channels", "id", pick="text_channel",
          help="Lots of messages – use a separate private channel."),
    # Behaviour
    Field("SERVER_DISPLAY_NAME", "Server display name", "behaviour",
          help="Empty = use the name from the server."),
    Field("STATUS_INTERVAL", "Update status every … seconds", "behaviour", "int", placeholder="60"),
    Field("BOT_STATUS_MODE", "Bot status with several servers", "behaviour", choices=("rotate", "combined", "main"),
          help="Only when extra servers use this Discord bot (Servers page). rotate (default) = the bot's status "
               "line shows one server after the other (\"2x Monthly: 30/50 players\"); combined = all in one "
               "line (\"Main 12/100 · 2x Monthly 30/50\"); main = only the main server. Set on the main server."),
    Field("BOT_STATUS_ROTATE", "Bot status: show each server for … seconds", "behaviour", "int", placeholder="15",
          help="When rotating (10–600). Set on the main server."),
    Field("BOT_STATUS_NAME", "This server's name in the bot status", "behaviour", placeholder="e.g. 2x Monthly",
          help="Short name shown in the bot's status line when several servers share the Discord bot. Empty = "
               "\"Main\" for the main server, the name from the Servers page for the others."),
    Field("PLAYERLIST_INTERVAL", "Poll player list every … seconds", "behaviour", "int", placeholder="30"),
    Field("CHAT_BRIDGE_TO_GAME", "Send Discord messages into the game", "behaviour", "bool"),
    Field("CHAT_SHOW_SERVER_MESSAGES", "Show [CHAT SERVER] lines in Discord", "behaviour", "bool"),
    Field("SHOW_RESPAWNS", "Show respawns in the events channel", "behaviour", "bool"),
    Field("SAY_PREFIX", "Prefix for Discord messages in-game", "behaviour",
          placeholder="<color=#5865F2>[Discord]</color>"),
    # Kits
    Field("AUTOKIT_DELAY", "Autokit delay after respawn (seconds)", "kits", "int", placeholder="3"),
    Field("KIT_CLAIM_ANNOUNCE", "Confirm quick chat kits in-game", "kits", "bool"),
    Field("TELEPORT_COMMAND", "Location teleports: teleport command", "kits", advanced=True,
          placeholder='global.teleportpos ({x},{y},{z}) "{name}"',
          help="Sent when a player uses a Location emote (North … Northwest) that has a teleport (Kits → 📍 "
               "Teleports). {x} {y} {z} = the coordinates, {name} = the player."),
    Field("TELEPORT_POSITION_COMMAND", "Location teleports: read a player's position", "kits", advanced=True,
          placeholder='server.printpos "{name}"',
          help="Used by the 📍 Capture position button and /teleport here – the server answers with the player's "
               "position. {name} = the player."),
    Field("KIT_ROLES", "Every kit has its own Discord role", "kits", "bool",
          help="On (default): every kit – the bot's custom kits and the server's in-game kits – is connected to your "
               "existing Discord role for it (names compared loosely, typos too; checked every 10 minutes – the AI "
               "matches the rest: Kits → Kit roles). Having the role = "
               "may claim the kit with /customkit claim (cooldown per kit: /customkit cooldown), and buying a kit "
               "gives its role. The bot needs \"Manage Roles\"."),
    Field("KIT_ROLES_CREATE", "Create a new role for kits without a matching role", "kits", "bool",
          help="Off (default): kits without a matching role stay without one (match them in Kits → Kit roles). On: "
               "the bot creates a role named like the kit for them."),
    Field("LINKED_ROLE_ID", "Role for linked players", "kits", "id", pick="role",
          help="Every member who linked their in-game player (/link) gets this role; unlinking takes it away. "
               "Empty = no role (hosted servers get a \"🔗 Linked\" role made by the bot)."),
    Field("LINK_VERIFY_QUICKCHAT", "Linking: also verify with quick chat in-game", "kits", "bool",
          help="Off (default): members pick their online player from a dropdown in Discord and are linked right "
               "away – nothing proves the player is theirs. On: after picking, they must send two quick chat "
               "phrases in-game (emote wheel) to prove it."),
    Field("LINK_SET_NICKNAME", "Linking: set the Discord nickname to the in-game name", "kits", "bool",
          help="On (default): when a member links (on any server), the bot sets their Discord nickname to their "
               "in-game name. The bot needs \"Manage Nicknames\" and a role above the member; the server owner's "
               "nickname can't be changed. Use the button in Kits → Linked players to apply it to everyone already "
               "linked."),
    # Tickets
    Field("TICKET_CATEGORY_ID", "Ticket category", "tickets", "id", pick="category",
          help="Empty = tickets off."),
    Field("TICKET_LOG_CHANNEL_ID", "Ticket log (transcripts)", "tickets", "id", pick="text_channel"),
    Field("SUPPORT_ROLE_IDS", "Support roles", "tickets", "ids", pick="role",
          help="Can see tickets and get pinged. Empty = admin roles."),
    Field("DEEPSEEK_API_KEY", "DeepSeek API key", "tickets", "secret",
          help="platform.deepseek.com → API Keys. Empty = tickets without AI."),
    Field("DEEPSEEK_MODEL", "DeepSeek model", "tickets", placeholder="deepseek-flash"),
    Field("TICKET_TYPES", "Ticket categories", "tickets", "textarea",
          placeholder="🛠️ Support | problems in game\n💳 Purchase | store, kits you bought\n💸 Refund | money back\n"
                      "🚨 Admin abuse | report a staff member\n🧰 Custom kit | build or change your kit",
          help="One per line: emoji, name and (after |) a hint for the AI. Players pick one when they open a ticket; "
               "\"❓ Not sure\" lets the AI choose. The channel is named after it (e.g. refund-0042-alex). Empty = "
               "one kind of ticket."),
    Field("TICKET_AI_MAX_REPLIES", "Max. AI replies per ticket", "tickets", "int", placeholder="20"),
    Field("TICKET_RESOLVE_MINUTES", "Ask \"Is it resolved?\" after (minutes)", "tickets", "int", placeholder="5",
          help="After the AI answered and the player hasn't written for this long, the AI asks if the issue is "
               "resolved (Yes/No buttons; typing \"yes\" works too). Yes = the ticket is closed. Not asked when "
               "staff took over, staff was called or a kit purchase waits for approval. 0 = off."),
    Field("TICKET_AI_KIT_TOOLS", "AI may check and claim kits for the ticket owner", "tickets", "bool",
          help="On (default): the AI can look up which custom kits the ticket owner's Discord roles allow, "
               "when they last claimed them, and claim one for them – same rules as /customkit claim "
               "(role, cooldown, linked player). Never for anyone else."),
    Field("TICKET_AI_IMAGES", "AI sees pictures in tickets", "tickets", "bool",
          help="On (default): screenshots players post in a ticket are shown to the AI (the last 4, shrunk), so it "
               "can read error messages and in-game screens. Needs a model that accepts pictures (deepseek-flash "
               "does) – if it doesn't, the AI answers from the text as before. A picture is never proof of a "
               "purchase or a staff decision for the AI."),
    Field("TICKET_AI_ORDERS_CHANNEL_IDS", "Ticket AI management chat", "tickets", "ids", pick="text_channel",
          help="A private staff channel where admins give the ticket AI extra orders in plain words: instructions "
               "it follows in every ticket (\"tell players the wipe is on Thursday\"), or store credit offers "
               "(\"give everyone who bought a kit on another server 15 bucks store credit\") – switched on with a "
               "✅ click; the ticket AI checks the real purchases of every server and the bot posts a gift card "
               "code in the player's ticket, once per Discord account. Only admins are answered; pictures are "
               "shown to the AI. Orders are listed under Tickets in the control panel."),
    Field("TICKET_AI_LEARN", "AI learns from staff answers", "tickets", "bool",
          help="On (default): when a ticket is closed, general information staff gave in it (rules, how things "
               "work, prices, times …) is added to the knowledge base under \"Learned from tickets\" – nothing "
               "personal or case-specific, and never what players said. Each entry is posted in the admin log; "
               "edit or delete it on the Knowledge base page."),
    Field("KNOWLEDGE_RAG", "Knowledge base: send only the matching sections (RAG)", "tickets", "bool",
          help="On (default): the knowledge base is split into sections (by its # headings and paragraphs) and every "
               "AI answer gets only the sections that match the conversation, plus a tool to search the rest – a big "
               "knowledge base no longer gets cut off, answers stay focused. A knowledge base smaller than the "
               "budget below is sent whole. Off: the whole file (first 12,000 characters) goes into every answer."),
    Field("KNOWLEDGE_RAG_CHARS", "Knowledge base text per AI answer (characters)", "tickets", "int",
          help="How much of the knowledge base one AI answer gets with RAG (1,000–50,000, default 6,000). More = "
               "more context but slower and more expensive answers."),
    Field("KIT_APPROVER_ROLE_IDS", "Roles that approve kit purchases", "tickets", "ids", pick="role",
          help="When a player says they bought a kit, the approve request in the ticket pings these roles and only "
               "they (and bot admins) can press Approve / Reject. They also get access to that ticket. "
               "Empty = support roles."),
    Field("DEEPSEEK_BASE_URL", "DeepSeek API URL", "tickets", advanced=True,
          placeholder="https://api.deepseek.com"),
    Field("SUPPORT_KNOWLEDGE_FILE", "Knowledge base file", "tickets", advanced=True,
          placeholder="support_knowledge.md"),
    # Community
    Field("PRISON_ROLE_ID", "Prison role (jail)", "community", "id", pick="role",
          help="Staff can jail a member with /prison jail. A jailed member keeps only this role and can see just the "
               "prison channel and their own ticket. /prison free lets them out and restores their roles. Empty = off."),
    Field("PRISON_CHANNEL_ID", "Prison channel", "community", "id", pick="text_channel",
          help="The one channel jailed members can see and write in."),
    Field("AI_CHAT_CHANNEL_IDS", "AI chat: channels", "community", "ids", pick="text_channel",
          help="The AI (DeepSeek, needs the API key) chats with members in these channels – answers questions, "
               "talks with the community. It only talks: it never gives anything or pings anyone. Messages there "
               "are sent to DeepSeek. Empty = off."),
    Field("AI_STAFF_MENTIONS", "Staff can @mention the AI anywhere", "community", "bool",
          help="On (default): when staff (support roles or admins) @mention the bot in ANY channel, the AI answers. "
               "Admins get the management AI there (it can do things – risky ones still need their ✅ click), "
               "other staff the chat AI (talk only). In a ticket the ticket AI answers, even after staff took "
               "over. Players' mentions are only answered in the AI chat channels."),
    Field("AI_CHAT_MODE", "AI chat: when to answer", "community", choices=("mentions", "all"),
          help="mentions (default) = when someone @mentions the bot or replies to it. all = every message in the "
               "channel (use a cooldown below)."),
    Field("AI_CHAT_COOLDOWN", "AI chat: seconds per member between answers", "community", "int", placeholder="10",
          help="Stops one person from spamming the AI. 0 = no limit."),
    Field("AI_CHAT_NAME", "AI chat: name", "community", placeholder="e.g. Kryvon AI",
          help="How the AI calls itself. Empty = the bot's name."),
    Field("AI_CHAT_INSTRUCTIONS", "AI chat: your own instructions", "community", "textarea",
          placeholder="e.g. You are Rusty, a sarcastic but helpful survivor.\nAlways answer in English.\n"
                      "Promote our Saturday events.\nDon't talk about other servers.",
          help="Personality, tone, topics and rules for the chat AI – they take priority over its defaults."),
    Field("AI_CHAT_KNOWLEDGE", "AI chat: use the knowledge base and server status", "community", "bool",
          help="On (default): it answers server questions (rules, wipes, kits …) from the knowledge base and the "
               "live status. Off: just chatting."),
    Field("MANAGER_AI_CHANNEL_IDS", "Management AI: channel", "community", "ids", pick="text_channel",
          help="A private staff channel where the management AI (DeepSeek, needs the API key) works for admins: "
               "write what you want in plain words and it does it – create in-game kits, bind kits to emotes, "
               "respawn kits, cooldowns, custom kits, give kits … Only admins (ADMIN_ROLE_IDS) are answered. Risky "
               "things (a kit for everyone, deleting, a console command) need a ✅ click first. Messages there are "
               "sent to DeepSeek. Empty = off."),
    Field("MANAGER_AI_INSTRUCTIONS", "Management AI: your own instructions", "community", "textarea",
          placeholder="e.g. Kits always get a 60 minute cooldown unless I say otherwise.\nAnswer in English.",
          help="Rules and defaults for the management AI – they take priority over its own."),
    Field("MANAGER_AI_WEB", "Management AI: may use the admin website", "community", "bool",
          help="On (default): it can do everything the control panel can (shop, wipe, schedules, rules, tickets, "
               "plugins, settings …) through the panel's own API – reading freely, every change only after the admin "
               "clicks ✅. Never: logins, accounts, 2FA, restart, updates, backups, secrets and access settings. Every "
               "change shows up in the admin log as \"Web interface (Management AI)\"."),
    Field("MANAGER_AI_CONSOLE", "Management AI: may run console commands", "community", "bool",
          help="On (default): for things its other tools can't do it may run a Rust console command – only after "
               "the admin clicks ✅ (server stop/kill/delete commands are always blocked). It can also repeat "
               "commands in a loop (\"do it 15 times every 2 seconds\") – one ✅ for the whole loop, with a ⏹ "
               "Stop button. Off: kit tools only."),
    Field("AI_MOD_CHANNEL_IDS", "AI moderation: channels", "community", "ids", pick="text_channel",
          help="The AI (DeepSeek, needs the API key) reads these channels, e.g. #general, and warns members who are "
               "clearly offensive (insults at someone, slurs, hate, threats, harassment) – swearing, banter and "
               "game trash talk are fine. Staff is never checked. Every warning goes to the admin log. Messages "
               "there are sent to DeepSeek. Empty = off."),
    Field("AI_MOD_INTERVAL", "AI moderation: check every … seconds", "community", "int", placeholder="15",
          help="How often the AI checks new messages (0–3600). 0 = every new message is read right away (fastest "
               "reaction, most AI calls). Higher = new messages are collected and checked together (fewer DeepSeek calls, "
               "cheaper, but warnings come later). After 30 waiting messages it checks at once anyway."),
    Field("AI_MOD_WARN_COOLDOWN", "AI moderation: wait before warning the same member again (seconds)",
          "community", "int", placeholder="60",
          help="0 = warn the same person again right away for every offensive message. Default 60: at most one "
               "warning reply per member per minute (stops spam). Every offensive message still counts towards the "
               "timeout and goes to the admin log."),
    Field("AI_MOD_TIMEOUT_AFTER", "AI moderation: timeout after … warnings (24 h)", "community", "int",
          placeholder="3", help="0 = only warn, never time out."),
    Field("AI_MOD_TIMEOUT_MINUTES", "AI moderation: timeout length if the AI gives none (minutes)", "community",
          "int", placeholder="10",
          help="The AI picks the length itself (5 minutes – 2 hours, by how bad the message is and earlier "
               "warnings today); this is only the fallback."),
    Field("AI_MOD_DELETE", "AI moderation: delete severe messages", "community", "bool",
          help="Off (default): only warn. On: slurs, threats etc. are also deleted (the bot needs Manage Messages)."),
    Field("AI_MOD_JAIL", "AI moderation: send serious offenders to prison", "community", "bool",
          help="Off (default): the AI only warns/times out. On: for serious or repeated offences the AI can put the "
               "member in the prison channel for a while (needs the Prison role and Prison channel set above)."),
    Field("AI_MOD_JAIL_MINUTES", "AI moderation: longest jail (minutes)", "community", "int", placeholder="60",
          help="The AI picks the jail length itself for each case; this is the most it may give (up to 40320 = "
               "28 days). The member is released automatically when the time is up."),
    Field("AI_MOD_JAIL_PERMANENT", "AI moderation: allow permanent jail", "community", "bool",
          help="Off (default): every AI jail has a timer and auto-releases. On: for the very worst cases the AI may "
               "jail with no timer, until a staff member frees the member by hand with /prison free."),
    Field("AI_MOD_GUARD", "AI prison guard: chat with jailed members", "community", "bool",
          help="On: the AI acts as a prison guard and replies to messages in the prison channel – it explains why "
               "they're jailed and how long is left, stays calm, and points appeals to staff. Needs the DeepSeek "
               "API key and the Prison channel set above."),
    Field("AI_MOD_GUARD_INSTRUCTIONS", "AI prison guard: your own rules", "community", "textarea",
          placeholder="e.g. Stay strict and short.\nNever promise an early release.\nYou may joke a little.\n"
                      "Tell them the rules are in #rules.",
          help="Extra instructions just for the prison guard – personality, how strict or chatty it is, what to say "
               "or avoid. They take priority over its defaults. Empty = use your AI moderation rules. Plain "
               "language, one rule per line."),
    Field("AI_MOD_INSTRUCTIONS", "AI moderation: your own rules", "community", "textarea",
          placeholder="e.g. Be strict: also warn for 'stfu' and 'kys'.\nSwearing in German is fine.\n"
                      "Never warn for the word 'noob'.\nWarnings should sound friendly and mention #rules.",
          help="Extra instructions for the moderation AI – they take priority over its defaults: make it stricter "
               "or more relaxed, add or allow words/topics, change how the warnings sound, how long mutes should "
               "be. Plain language, one rule per line. Applies right away."),
    Field("WELCOME_CHANNEL_ID", "Welcome channel", "community", "id", pick="text_channel"),
    Field("WELCOME_MESSAGE", "Welcome message", "community", "textarea",
          help="Placeholders: {member} {server} {count} {rules}"),
    Field("AUTO_ROLE_ID", "Auto role for new members", "community", "id", pick="role"),
    Field("STAFF_ANNOUNCE_CHANNEL_ID", "Staff announcements: channel", "community", "id", pick="text_channel",
          help="The bot posts here when someone joins the team (gets a staff role), leaves it (loses every staff "
               "role or leaves the Discord), or is promoted/demoted (by role order). Needs the Server Members "
               "intent. Empty = off."),
    Field("STAFF_ANNOUNCE_ROLE_IDS", "Staff announcements: staff roles", "community", "ids", pick="role",
          help="The roles that make someone staff. Empty = the support roles and admin roles."),
    Field("STAFF_ANNOUNCE_PING", "Staff announcements: ping the new/promoted member", "community", "bool",
          help="On (default): a new or promoted team member is mentioned with a ping (only them – never a role or "
               "@everyone)."),
    Field("DISCORD_LOG_CHANNEL_ID", "Discord log (joins, messages, moderation)", "community", "id",
          pick="text_channel"),
    Field("RULES_CHANNEL_ID", "Rules channel", "community", "id", pick="text_channel"),
    Field("GIVEAWAY_WINNER_ROLE_ID", "Role for giveaway winners", "community", "id", pick="role"),
    Field("GIVEAWAY_WIN_CHANNEL_ID", "Channel with giveaway winners (Helios, Kryvon …)", "tickets", "id",
          pick="text_channel",
          help="The ticket AI looks up a player's wins here. Lifetime kit prizes: it gives the kit's role "
               "(once per win). Other prizes go to staff. 0 = off."),
    Field("GIVEAWAY_AUTO_TICKET", "Prize ticket for /giveaway winners", "tickets", "bool",
          help="On (default): when a /giveaway ends, every winner automatically gets a ticket in which the AI "
               "redeems the prize (lifetime kit -> kit role) or calls staff. Needs tickets to be set up."),
    Field("GIVEAWAY_PRIZE_DAYS", "Days for kit prizes without a duration", "tickets", "int", placeholder="0",
          help="A kit prize that is neither lifetime nor names a duration (e.g. \"Vip Standard\"): the AI gives the "
               "kit role for this many days. 0 = staff decides. Prizes like \"VIP 7 days\" always use their own "
               "duration."),
    Field("RUST_SERVER_PLATFORM", "Platform (for /rust)", "community",
          placeholder="Rust Console Edition (Xbox & PlayStation)"),
    Field("RUST_SERVER_WIPE", "Wipe schedule (for /rust)", "community", placeholder="e.g. Thursdays 6 pm"),
    Field("RULES_FILE", "Rules file", "community", advanced=True, placeholder="rules.md"),
    # Points & shop
    Field("ECONOMY_ENABLED", "Points & shop", "economy", "bool",
          help="On (default): members with a linked player (/link) earn points for playtime, kills and "
               "/daily and spend them in /shop. Shop items are set up in the web interface → 🪙 Shop."),
    Field("POINTS_NAME", "Name of the points", "economy", placeholder="points",
          help="Shown everywhere, e.g. coins, scrap, RP."),
    Field("POINTS_PER_HOUR", "Points per hour online", "economy", "int", placeholder="10"),
    Field("POINTS_PER_KILL", "Points per PvP kill", "economy", "int", placeholder="5",
          help="The same killer/victim pair counts at most once every 10 minutes (no farming)."),
    Field("DAILY_POINTS", "Points for /daily", "economy", "int", placeholder="50"),
    # Web store (PayPal checkout on the player website) + gift cards
    Field("PAYPAL_CLIENT_ID", "PayPal Client ID", "store",
          help="Web store checkout. developer.paypal.com → Apps & Credentials → Create App → Client ID. Empty = "
               "PayPal off (gift cards still work)."),
    Field("PAYPAL_SECRET", "PayPal Secret", "store", "secret", help="The app's Secret (next to the Client ID)."),
    Field("PAYPAL_MODE", "PayPal mode", "store", choices=("sandbox", "live"),
          help="sandbox = test payments with PayPal test accounts (default), live = real money. Sandbox and live "
               "have different Client IDs/Secrets."),
    Field("STORE_CURRENCY", "Store currency", "store", placeholder="EUR",
          help="3 letters, e.g. EUR, USD, GBP. Empty = the price list's currency (prices.txt). Kit prices and gift "
               "cards use it."),
    Field("STORE_CUSTOM_KITS", "Players can build and buy their own custom kit", "store", "bool",
          help="On (default): the website store has a kit builder priced by the price list (prices.txt)."),
    Field("STORE_GIFTCARD_VALUES", "Gift cards players can buy", "store", placeholder="10, 25, 50",
          help="Values players can buy on the website (comma-separated). Empty = gift cards are only made by "
               "owners (web interface → Store)."),
    Field("STORE_ADMIN_KEY", "Admin key (free checkout)", "store", "secret",
          help="Lets staff take any store item without paying: open the store with ?admin=1 at the end of the address "
               "(e.g. …/store?admin=1) and enter this key at checkout. At least 12 characters – share it only "
               "with staff. Every use is posted in the purchase log with a ping. Empty = off."),
    Field("STORE_DEFAULT_ITEM_PRICE", "Price for every other item (per item)", "store", placeholder="0",
          help="The custom-kit builder on the website shows every item of the staff kit builder. Items with a rule in "
               "the price list (prices.txt) use it. For all other items, set a price per single item here, e.g. 0.05. "
               "0 = those items are shown greyed out as \"no price yet\" and can't be bought."),
    Field("PLAYER_ACCOUNTS", "Players can log in to manage their kits", "store", "bool",
          help="On (default): the website has a My account page. Players log in with a one-time code the bot DMs to "
               "their linked Discord account (link with /link), then manage their own custom kits – add "
               "items, and buy/assign team slots. Needs a linked Discord account; nothing extra to set up."),
    Field("STORE_SLOT_PRICE", "Team slot price (per slot per month)", "store", placeholder="0",
          help="Players can buy team slots on their own custom kit on My account: each slot lets one more player "
               "(e.g. a teammate) claim the kit, for 30 days per month bought. 0 = team slots off."),
    Field("STORE_SLOT_MAX", "Most team slots per kit", "store", "int", placeholder="5"),
    # 💣 Nukes – not on the Settings page: edited on the Store tab (group not in GROUPS)
    Field("STORE_NUKE_PRICE", "💣 Nuke price", "nukes", placeholder="0",
          help="0 = not for sale."),
    Field("STORE_NUKE_POINTS", "💣 Nuke: points every member gets", "nukes", "int", placeholder="100"),
    Field("STORE_NUKE_CLAIMS", "💣 Nuke: members who can claim", "nukes", "int", placeholder="0",
          help="The first … members to press Claim. 0 = everyone on the Discord."),
    Field("STORE_NUKE_CHANNEL_ID", "💣 Nuke channel", "nukes", "id", pick="text_channel",
          help="Where bought nukes drop. Empty = the Discord server's system channel."),
    Field("NUKE_ENTRY_AMOUNT", "💣 Nuke leaderboard: 1 entry per … spent", "nukes", placeholder="5",
          help="/nukes top shows who dropped the most nukes this month and their entries: one per this much "
               "spent on nukes in the web store (admin key nukes don't count). 0 = no entries column."),
    Field("TICKET_AMOUNT", "🎟️ 1 raffle ticket per … spent", "store", placeholder="5",
          help="Buyers get 1 raffle ticket per this much real money (PayPal) spent in the web store – leftovers "
               "carry over. Not for gift card or admin key payments. Tickets are used in the daily/weekly raffles "
               "and the ticket slot machine (plugin 🎟️ Raffles & slots). 0 = no tickets."),
    Field("STORE_CHANNEL_ID", "Store purchase log channel", "store", "id", pick="text_channel",
          help="Every web store purchase and problem is posted here. Empty = admin log."),
    # Tip4Serv store (custom kit purchases)
    Field("TIP4SERV_KEY", "Tip4Serv server key", "store", "secret",
          help="tip4serv.com → Servers → add a server for the bot with the PLUGIN connection (game Rust/Oxide – "
               "not \"Connect with RCON\", and not the store API key from Dashboard → API keys) → copy its key "
               "(3 parts with dots, the first is the server number). Give your custom kit "
               "product this command on that server: rcebot {discord_id} {total_paid} {currency} {PlayerName} – "
               "the bot then sees every purchase. Empty = off."),
    Field("TIP4SERV_CHANNEL_ID", "Channel with Tip4Serv purchase messages", "store", "id", pick="text_channel",
          help="Where Tip4Serv's Discord bot posts purchases, e.g. \"Thank you <@{discord_id}> for your {total_paid} "
               "{currency} donation !\". The bot reads the buyer (mention), amount and currency from every bot "
               "message there – no key or webhook needed. Empty = off."),
    Field("TIP4SERV_NUKE_CHANNEL_ID", "💣 Tip4Serv nuke channel (store credit)", "store", "id",
          pick="text_channel",
          help="Where Tip4Serv posts nuke purchases as \"<@{discord_id}>Paid {total_paid} {currency} "
               "{transaction_id} {product_id}\" (set this as the product's Discord message). The buyer gets store "
               "credit for the website (a gift card that belongs to their account – they see the code with "
               "/storecredit and on My account). Every transaction ID is saved and credited once. Only messages "
               "from bots/webhooks count – members can't fake one. Empty = off."),
    Field("TIP4SERV_NUKE_CREDITS", "💣 Store credit per Tip4Serv nuke (product ID = amount)", "store", "textarea",
          placeholder="12345 = 10\n67890 = 25",
          help="One line per Tip4Serv product ID: how much store credit (store currency) the buyer gets for it, "
               "e.g. 12345 = 10. Use a dot for decimals (7.50). A product not listed here gives no credit – the "
               "transaction is still saved, and credited once you add the product (/tip4serv nukes credit)."),
    Field("TIP4SERV_AUTO_APPROVE", "Approve paid custom kits automatically", "store", "bool",
          help="On (default): a NEW custom kit request is approved by itself when the buyer's Tip4Serv payment "
               "covers the price from the price list (web → Shop → Price list) and every item has a price. Each "
               "payment confirms only one request. Off: staff still approves, the request just shows the payment. "
               "Giveaway prizes are always approved by staff."),
    Field("TIP4SERV_NAME_MATCH", "Match payments by in-game name", "store", "bool",
          help="On (default): a payment without Discord ID counts for the member whose linked player (or the name "
               "they say they used at checkout) matches. Off: only payments carrying the buyer's Discord ID "
               "({discord_id}) count – safer, because linking and names are not verified."),
    Field("PRICE_LIST_FILE", "Price list file", "store", advanced=True, placeholder="prices.txt"),
    Field("DAILY_STREAK_BONUS", "Extra points per day in a row", "economy", "int", placeholder="10",
          help="/daily on consecutive days (max. 48 h apart) adds this per day, up to 7 days."),
    Field("PLAYTIME_REWARD_HOURS", "Playtime reward every … hours", "economy", "int", placeholder="0",
          help="Every N hours online (linked players) the player gets the kit and/or points below. 0 = off."),
    Field("PLAYTIME_REWARD_KIT", "Playtime reward: custom kit", "economy", placeholder="e.g. Starter",
          help="Name of a custom kit, sent in-game. Empty = no kit."),
    Field("PLAYTIME_REWARD_POINTS", "Playtime reward: points", "economy", "int", placeholder="0"),
    # Wipe
    Field("WIPE_TIMEZONE", "Time zone of the wipe time", "wipe", placeholder="Europe/Berlin",
          help="Time zone for /wipe set and the web interface, e.g. Europe/Berlin, Europe/London, America/New_York."),
    Field("WIPE_ANNOUNCE_CHANNEL_ID", "Wipe announcement channel", "wipe", "id", pick="text_channel",
          help="Countdown posts 24 h and 1 h before and \"Server wiped!\". Empty = events channel."),
    Field("WIPE_PING_ROLE_ID", "Role to ping for the wipe", "wipe", "id", pick="role",
          help="Pinged 1 h before and at the wipe. Empty = no ping."),
    Field("WIPE_RESET_KITS", "Reset kit cooldowns at the wipe", "wipe", "bool",
          help="On (default): autokit claims and custom kit cooldowns start fresh."),
    Field("WIPE_RESET_STATS", "Reset leaderboard at the wipe", "wipe", "bool",
          help="Kills, deaths and playtime back to 0 (a backup is made first). Default off."),
    Field("WIPE_RESET_POINTS", "Reset points at the wipe", "wipe", "bool", help="Default off."),
    Field("REPORT_CHANNEL_ID", "Channel for /report and watchlist alerts", "alerts", "id", pick="text_channel",
          help="Empty = alert channel (or admin log). Support roles are pinged."),
    Field("WATCHLIST_CHANNEL_ID", "Channel for watchlist alerts", "alerts", "id", pick="text_channel",
          help="Where \"Watched player joined\" is posted. Empty = the report channel above."),
    # Admin abuse protection
    Field("ABUSE_PROTECTION", "Punish admins who spawn raid items", "abuse", "bool",
          help="On (default): when someone who is NOT allowed spawns rockets or C4 with the in-game admin panel, the "
               "bot removes their admin and "
               "kills them in-game, and pings staff. Only active once you set who IS allowed (the next two fields) – "
               "so the owner can never be hit by accident."),
    Field("ABUSE_OWN_SETTINGS", "This server has its own abuse protection settings", "abuse", "bool",
          help="Extra servers only (Servers page). Off (default) = this server uses the main server's abuse "
               "protection settings. On = its own: forbidden items, who is allowed, the commands and the loop below "
               "are set here, for this server only. A punishment on any server still removes the abuser's admin on "
               "every server."),
    Field("ABUSE_EXEMPT_ROLE_IDS", "Allowed Discord roles (owner, co-owner)", "abuse", "ids", pick="role",
          help="Members with one of these roles may spawn – the bot knows their in-game name from /link."),
    Field("ABUSE_EXEMPT_PLAYERS", "Allowed in-game names", "abuse", placeholder="e.g. MyGamertag, CoOwnerPSN",
          help="Comma-separated, upper/lower case doesn't matter. Works without linking – put the owner's name here."),
    Field("ABUSE_ITEMS", "Forbidden items", "abuse", placeholder="rocket,c4,timed explosive,explosive.timed",
          help="What may NOT be spawned with the admin panel – everything else is allowed. Comma-separated words "
               "matched in the spawned item's name, e.g. rocket,c4,explosive.timed,satchel,ak47,m249 (rocket "
               "launchers don't count as rockets)."),
    Field("ABUSE_REMOVE_ADMIN_COMMANDS", "Commands to remove admin", "abuse",
          placeholder='removeowner "{name}";removemoderator "{name}"',
          help="Separated by ; – {name} = player. Test them first with /rcon on a test account; the server's reply is "
               "shown in the alert."),
    Field("ABUSE_BEFORE_KILL_COMMANDS", "Commands before the kill", "abuse",
          placeholder='global.god 0 "{name}"',
          help="Run right before the kill (default: switch god mode off so the kill works). Separated by ; – "
               "{name} = player, - = nothing."),
    Field("ABUSE_TELEPORT_COMMAND", "Teleport the abuser away before the kill", "abuse",
          placeholder='global.teleportpos (999,999,999) "{name}"',
          help="Run before the kill to teleport the abuser far away (default: to (999,999,999)). {name} = player, "
               "empty = don't teleport."),
    Field("ABUSE_KILL_DELAY", "Wait before the kill (seconds)", "abuse", "int", placeholder="10",
          help="Seconds to wait after the teleport before the kill command runs (0 = kill right away). Max 300."),
    Field("ABUSE_KILL_COMMAND", "Kill command", "abuse", placeholder='global.killplayer "{name}"'),
    Field("ABUSE_AFTER_KILL_COMMANDS", "Commands right after the kill", "abuse", placeholder="-",
          help="Run automatically right after the kill, separated by ; – {name} = player. Default: nothing."),
    Field("ABUSE_APPROVAL_COMMANDS", "Commands only after staff approval", "abuse",
          placeholder='entity.deleteby "{name}"',
          help="NOT run automatically: staff approves or rejects them with the buttons on the Discord alert or here in "
               "the web interface. Default entity.deleteby deletes everything the player owns (bases, deployables). "
               "Separated by ; – {name} = player, - = nothing."),
    Field("ABUSE_ON_RESPAWN_COMMANDS", "Commands when they respawn", "abuse",
          placeholder='global.sleep "{name}"',
          help="Run once the punished player respawns (\"has entered the game\" in the log, within 1 hour). "
               "Separated by ; – {name} = player, - = nothing."),
    Field("ABUSE_LOOP_COMMANDS", "Loop: commands to repeat", "abuse", placeholder='global.killplayer "{name}"',
          help="Repeated after the punishment, like the RCON repeater – e.g. kill them again and again. Separated "
               "by ; – {name} = player. Only runs when \"Loop: every … seconds\" is set."),
    Field("ABUSE_LOOP_SECONDS", "Loop: every … seconds", "abuse", "int", placeholder="0",
          help="0 (default) = no loop. Otherwise the loop commands run every this many seconds (at least 3) – "
               "staff stop it with ⏹ Stop loop on the Discord alert or here in the web interface. Keeps running "
               "after a bot restart."),
    Field("ABUSE_LOOP_TIMES", "Loop: how many times", "abuse", "int", placeholder="0",
          help="0 (default) = forever, until staff press Stop. Otherwise it stops by itself after this many runs."),
    Field("AI_ABUSE_WATCH", "AI watches the server log for admin abuse", "abuse", "bool",
          help="On (default, needs the DeepSeek key): the AI checks admin actions in the server log (admin-panel "
               "spawns, kit gives, bans, role changes, the kills of those admins) and flags suspicious patterns – "
               "loot for themselves or friends, spawning before raids, banning someone they fought … Only an alert "
               "with the evidence; nothing is done automatically. Trusted owners (allowed names/roles above) and "
               "the bot's own gives are never flagged."),
    Field("AI_ABUSE_WATCH_MINUTES", "AI abuse watch: check every … minutes", "abuse", "int", placeholder="5"),
    Field("AI_ABUSE_CHANNEL_ID", "AI abuse watch: alert channel", "abuse", "id", pick="text_channel",
          help="Empty = alert channel, else admin log. Severe suspicions ping the alert roles."),
    Field("AI_ABUSE_INSTRUCTIONS", "AI abuse watch: your own rules", "abuse", "textarea",
          placeholder="e.g. Admins may spawn building materials during build events.\nAnyone giving themselves "
                      "AKs is suspicious.\nModerators must never ban without a ticket.",
          help="Plain-language rules for the watcher, one per line – they take priority over its defaults."),
    # Alerts & backups
    Field("SERVER_DOWN_ALERT_MINUTES", "Server-down alert after … minutes", "alerts", "int", placeholder="10",
          help="Pings staff once when there has been no RCON connection for this long, and again when the server is "
               "back. 0 = off."),
    Field("ALERT_CHANNEL_ID", "Alert channel", "alerts", "id", pick="text_channel",
          help="Empty = admin log channel."),
    Field("ALERT_ROLE_IDS", "Roles to ping on alerts", "alerts", "ids", pick="role",
          help="Empty = admin roles."),
    Field("BACKUP_ENABLED", "Daily backup", "alerts", "bool",
          help="On (default): once a day and before every automatic update the bot saves the database, web "
               "logins, rules and knowledge base to data/backups/ (your .env with the tokens is not included)."),
    Field("BACKUP_KEEP_DAYS", "Keep backups for … days", "alerts", "int", placeholder="7"),
    Field("DB_ENCRYPTION", "Encrypt the databases", "alerts", "bool",
          help="On: every database of the bot (all servers, the shared links) is encrypted on disk with SQLCipher "
               "(AES-256) – a copied bot folder, backup ZIP, Google Drive copy or stolen disk is unreadable without "
               "the key. The key is kept outside the bot folder (Windows: locked to your Windows account). SAVE THE "
               "RECOVERY KEY (button below) – without it a new PC or reinstalled Windows can't open the data or the "
               "backups. Takes effect after a restart (converts the files; turning it off converts them back). It "
               "can't protect against someone who controls the PC while the bot runs."),
    Field("FULL_BACKUP_ENABLED", "Weekly full backup (code + everything)", "alerts", "bool",
          help="On (default): every week the WHOLE bot folder – code, every database (also the extra servers'), "
               "settings (.env), plugins and uploads – is saved to data/full_backups/; each is deleted after a week "
               "(the newest always stays). 🚨 Emergency restore (below, or /emergency-restore) saves the current state "
               "first, then puts everything back to the chosen one and restarts. Bot won't start? Run "
               "python full_backup.py restore in the bot folder."),
    Field("BACKUP_COPY_DIR", "Also copy backups to folder (e.g. Google Drive)", "alerts",
          placeholder=r"G:\My Drive\RCE bot backups",
          help="Install Google Drive for desktop, then enter a folder inside it. Every backup ZIP is copied there "
               "(old copies are removed after the days above) and a live-backup.zip is kept up to date – Google "
               "uploads them by itself and keeps older versions. Empty = off."),
    Field("BACKUP_LIVE_MINUTES", "Live backup every … minutes", "alerts", "int", placeholder="10",
          help="Refreshes live-backup.zip in the copy folder when something changed. 0 = off."),
    Field("BACKUP_INCLUDE_ENV", "Include the .env (tokens, passwords) in backups", "alerts", "bool",
          help="Off (default): a backup doesn't contain your Discord token, RCON and API passwords – safer if the "
               "file is shared or the Drive account is compromised, but on a new PC you enter them again. On: "
               "a full copy – keep that Drive folder private."),
    # Web
    Field("WEB_PASSWORD", "Password for this web interface", "web", "secret",
          help="Empty = a login link in the bot window on every start."),
    Field("WEB_HOST", "Reachable from", "web", choices=("127.0.0.1", "0.0.0.0"),
          help="127.0.0.1 = this PC only, 0.0.0.0 = also phone/laptop on your home network. "
               "Never expose it to the internet!"),
    Field("WEB_PORT", "Port", "web", "int", placeholder="8080"),
    # Bridge
    Field("BRIDGE_SECRET", "Bridge secret (shared with the other bot)", "bridge", "secret",
          help="Lets this bot exchange data with a second bot of yours (e.g. the “DC bot playground” bot): it can "
               "ask for the server status, who is online, linked players and stats, and gets join/leave events. "
               "Use the same secret (16+ characters) in both bots. Empty = bridge off. Restart after changing."),
    Field("BRIDGE_PEER_URL", "Address of the other bot's bridge", "bridge", placeholder="http://127.0.0.1:8791",
          help="Where the other bot listens (its BRIDGE_PORT). Empty = this bot only answers."),
    Field("BRIDGE_PORT", "Bridge port of this bot", "bridge", "int", placeholder="8790", advanced=True),
    Field("BRIDGE_HOST", "Bridge reachable from", "bridge", choices=("127.0.0.1", "0.0.0.0"), advanced=True,
          help="127.0.0.1 = both bots on this PC (recommended). 0.0.0.0 = also from your home network."),
    Field("PLAYGROUND_AUTOSTART", "Run the playground bot", "bridge", "bool",
          help="On = this bot starts the second bot (“DC bot playground”: welcome, moderation, levels, games …) on "
               "this PC whenever it runs, restarts it if it crashes and connects the bridge automatically. Also the "
               "switch at the top of this page and /playground in Discord."),
    Field("PLAYGROUND_TOKEN", "Playground bot token", "bridge", "secret",
          help="The playground bot is a separate Discord bot: create a second application in the Developer Portal "
               "and paste its token here (or put it into the playground's own .env). Never this bot's token."),
    Field("PLAYGROUND_DIR", "Playground bot folder", "bridge", advanced=True, placeholder="../DC bot playground",
          help="Only if you moved it. Empty = the “DC bot playground” folder next to this bot's folder."),
    Field("DDOS_PROTECTION", "Flood (DDoS) protection", "web", "bool",
          help="On (default): every web request first passes a shield – a limit per visitor, automatic temporary "
               "bans for IPs that keep flooding, a cap on requests handled at once and an automatic “under attack” "
               "mode when traffic spikes (logged-in admins and this PC are never limited). Discord: members who spam "
               "slash commands are slowed down/paused (admins exempt). Big floods are stopped by the Cloudflare "
               "tunnel in front of the bot – keep WEB_HOST on 127.0.0.1 so the tunnel is the only way in. Changes "
               "apply after a restart."),
    Field("DDOS_REQUESTS_PER_IP", "Flood protection: web requests per visitor per 10 s", "web", "int",
          advanced=True, placeholder="150", help="Pictures and site files get 8× this. Under attack: a fifth."),
    Field("DDOS_BAN_MINUTES", "Flood protection: block flooding IPs for … minutes", "web", "int", advanced=True,
          placeholder="15"),
    Field("DDOS_COMMANDS_PER_30S", "Flood protection: slash commands per member per 30 s", "web", "int",
          advanced=True, placeholder="12"),
    Field("WEB_TUNNEL", "Reachable from the internet (Cloudflare tunnel)", "web", "bool",
          help="On (default) = free, encrypted https:// address that works from anywhere – no router settings "
               "needed. The link is shown in the bot window, in PUBLIC_LINK.txt, on the Overview and in the admin "
               "log channel. Without a WEB_PASSWORD the bot generates one and saves it."),
    Field("WEB_TUNNEL_TOKEN", "Cloudflare tunnel token (fixed address)", "web", "secret", advanced=True,
          help="Optional. Empty = random address (changes when the bot window is closed). For your own domain use "
               "\"Use your own domain (Cloudflare)\" below – it fills this in for you."),
    Field("WEB_PUBLIC_URL", "Fixed public address", "web", advanced=True, placeholder="https://panel.example.com",
          help="Only with a tunnel token: the address you configured for it in Cloudflare."),
    Field("WEB_PANEL_PATH", "Secret address of the control panel", "web", placeholder="panel-…",
          help="The panel is at https://<your address>/<this> – from anywhere else than the bot's PC only there "
               "(/admin works on this PC only). Without it, the panel, its login and its API don't exist for "
               "visitors. Made randomly at the first start; 8–64 letters, digits, - or _. Changing it: the new "
               "address works right away, tell your admins."),
    Field("WEB_PANEL_KNOCK", "Secret phrase to the panel from the website", "web", "secret",
          placeholder="off",
          help="The secret way in for admins: type this phrase into the Players search of the player website and "
               "you land on the control panel (you still log in as usual). Nothing on the website shows it exists; "
               "any other search is a normal player search. At least 8 characters – pick something nobody would "
               "search for. Not set or \"off\" = off."),
    Field("WEB_HONEYPOT", "Honeypot at /admin", "web", "bool",
          help="On (default): from outside, /admin shows a fake login page that never lets anyone in. Every visit "
               "and login try is logged with IP, location (country/city from Cloudflare), browser and system – "
               "see Users → Honeypot – and noted in the admin log channel (once per IP every 6 hours). Passwords "
               "typed there are never stored. Off: /admin just answers \"not found\"."),
    Field("WEB_OPEN_BROWSER", "Open browser on start", "web", "bool"),
    Field("ITEM_IMAGE_URL", "Item pictures from", "web", advanced=True,
          placeholder="https://rustlabs.com/img/items180/{shortname}.png",
          help="Where the kit builder and the player website get item pictures ({shortname} is replaced). The bot "
               "downloads pictures the bot doesn't ship with once and keeps them in data/item_images/. off = no downloads "
               "(the bundled pictures stay)."),
    Field("WEB_ENABLED", "Web interface enabled", "web", "bool",
          help="Careful: turning this off locks you out of the web interface (then only via .env)."),
    # Updates
    Field("AUTO_UPDATE", "Update automatically", "updates", "bool",
          help="On (default): the bot checks GitHub regularly, installs a new version by itself and restarts "
               "(about 10 seconds offline). Your .env, data/, logs/ and edited rules/knowledge base are never "
               "touched."),
    Field("AUTO_UPDATE_INTERVAL", "Check every … minutes", "updates", "int", placeholder="5"),
    Field("AUTO_UPDATE_REPO", "GitHub repository", "updates", advanced=True, placeholder="lukas04545/ff",
          help="owner/name of the public repository the bot updates from."),
    Field("AUTO_UPDATE_BRANCH", "Branch", "updates", advanced=True, placeholder="main"),
    # Templates
    Field("KICK_COMMAND_TEMPLATE", "Kick command", "templates", placeholder='kick "{name}"'),
    Field("BAN_COMMAND_TEMPLATE", "Ban command", "templates", placeholder='banid "{name}"'),
    Field("UNBAN_COMMAND_TEMPLATE", "Unban command", "templates", placeholder='unbanid "{name}"'),
    Field("KIT_GIVE_TEMPLATE", "Kit to player", "templates", placeholder='kit givetoplayer "{kit}" "{name}"'),
    Field("KIT_GIVE_GROUP_TEMPLATE", "Kit to group", "templates", placeholder='kit givetogroup "{kit}" "{group}"'),
    Field("KIT_GIVE_ALL_TEMPLATE", "Kit to everyone", "templates", placeholder='kit giveall "{kit}"'),
    Field("KIT_ADD_TEMPLATE", "Add item to kit", "templates",
          placeholder='kit add "{kit}" "{item}" "{amount}" "{condition}" "{container}"'),
    Field("KIT_REMOVE_TEMPLATE", "Remove item from kit", "templates", placeholder='kit remove "{kit}" "{id}"'),
    Field("ITEM_GIVE_TEMPLATE", "Item to player (custom kits)", "templates",
          placeholder='inventory.giveto "{name}" "{item}" {amount}'),
    Field("DATABASE_PATH", "Database file", "templates", placeholder="data/bot.db"),
]

FIELDS_BY_KEY = {f.key: f for f in FIELDS}
SECRET_KEYS = {f.key for f in FIELDS if f.kind == "secret"}


def validate(key: str, value: str) -> str | None:
    """Error message for a value, or None if it is valid."""
    f = FIELDS_BY_KEY.get(key)
    if f is None:
        return "Unknown setting."
    value = value.strip()
    if not value:
        return f'"{f.label}" is required.' if f.required else None
    if f.kind in ("int",) and not value.isdigit():
        return f'"{f.label}" must be a number.'
    if f.kind == "id" and not value.isdigit():
        return f'"{f.label}" must be a Discord ID (digits only).'
    if f.kind == "ids" and not all(p.strip().isdigit() for p in value.split(",") if p.strip()):
        return f'"{f.label}" must be a comma-separated list of IDs.'
    if f.kind == "bool" and value.lower() not in ("true", "false"):
        return f'"{f.label}" must be true or false.'
    if f.choices and value not in f.choices:
        return f'"{f.label}": allowed values are {", ".join(f.choices)}.'
    if key == "RCON_HOST" and (":" in value or "/" in value):
        return 'Enter the server IP without a port and without "/".'
    if key == "STORE_ADMIN_KEY" and len(value) < 12:
        return f'"{f.label}" needs at least 12 characters (so nobody can guess it).'
    if key == "STORE_CURRENCY" and not re.fullmatch(r"[A-Za-z]{3}", value):
        return f'"{f.label}" must be a 3-letter currency code like EUR.'
    if key == "STORE_GIFTCARD_VALUES" and not all(re.fullmatch(r"\d+(\.\d{1,2})?", v.strip())
                                                  for v in value.split(",") if v.strip()):
        return f'"{f.label}" must be numbers separated by commas, e.g. 10, 25, 50.'
    if key == "AUTO_UPDATE_REPO" and not re.fullmatch(r"[\w.-]+/[\w.-]+", value):
        return f'"{f.label}" must look like owner/repository.'
    if key == "AUTO_UPDATE_BRANCH" and not re.fullmatch(r"[\w./-]+", value):
        return f'"{f.label}" is not a valid branch name.'
    if key == "ITEM_IMAGE_URL" and value.lower() != "off" and (
            not value.startswith("https://") or "{shortname}" not in value):
        return f'"{f.label}" must start with https:// and contain {{shortname}} (or be "off").'
    if key == "WEB_PANEL_PATH" and (not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", value.strip("/"))
                                    or value.strip("/").lower() in ("admin", "api", "static", "store", "casino",
                                                                    "account", "battlepass", "streams")):
        return f'"{f.label}" must be 8–64 letters, digits, - or _ (and not a page of the website).'
    if key == "WEB_PANEL_KNOCK" and len(value) < 8 and value.lower() != "off":
        return f'"{f.label}" must be at least 8 characters (or "off").'
    if key == "WEB_PUBLIC_URL" and not value.startswith(("https://", "http://")):
        return f'"{f.label}" must start with https://'
    if "\n" in value and f.kind != "textarea":
        return f'"{f.label}" must not contain line breaks.'
    return None
