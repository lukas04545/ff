# 🧪 DC bot playground

A second, general-purpose Discord bot with community modules – welcome messages, moderation, levels, economy,
tickets, giveaways, games and more. It runs on its own (own bot token) and can exchange data with the
**Rust Console Edition bot** through [`../bridge`](../bridge/README.md).

The module list follows the features of hosted custom-bot services like SCNX; everything here is written from
scratch for this project.

## Start

1. Create a bot at <https://discord.com/developers/applications> → **Bot** → copy the token. Under
   *Privileged Gateway Intents* switch on **Server Members** and **Message Content** (and **Presence** only if you
   use status roles).
2. Invite it: *OAuth2 → URL Generator* → scopes `bot` + `applications.commands`. It needs Manage Roles, Manage
   Channels, Manage Messages, Moderate/Kick/Ban Members, Manage Nicknames and Manage Expressions for every module
   to work.
3. Copy `.env.example` to `.env` and put the token in (optional: `GUILD_ID` = your server ID, so slash commands
   show up instantly).
4. Start: `start.bat` (Windows) or `./start.sh` (Linux/macOS) – or `pip install -r requirements.txt` and
   `python bot.py`.

**Hosted servers:** the platform owner can add this bot to any hosted Rust server as a free extra (owner panel →
🧪 Playground → set the bot's token → *Switch on*). It then runs next to that server, with its own folder and
data, and is connected to the server's RCE bot over the bridge automatically. Only one copy runs per folder.

**Website:** connected to an RCE bot, this bot gets a website in the RCE bot's panel: `<panel address>/playground`
(menu: *🧪 Playground bot ↗*). Sign in with the panel login, switch modules on/off and change every setting – the
same checks as `/modules set`.

On the first start `config.example.json` is copied to `config.json`. Every setting can be changed there or in
Discord with `/modules`.

## Configure in Discord

| Command | |
| --- | --- |
| `/modules list` | every module and whether it runs |
| `/modules enable` / `disable <module>` | switch a module on/off (no restart) |
| `/modules show <module>` | its settings |
| `/modules set <module> <key> <value>` | change one: numbers/IDs, `true`/`false`, a channel/role mention, or JSON (`["a","b"]`, `{"5": 123}`) |
| `/help` | all commands |

Example: `/modules set welcomer welcome_channel #welcome`, `/modules set levels level_roles {"5": 1234567890}`.
`core.staff_role_ids` lists roles that count as staff everywhere (besides Manage Server).

## Modules

| Module | What it does | Commands |
| --- | --- | --- |
| `welcomer` | welcome / goodbye messages, auto roles (members and bots), boost thanks, optional welcome DM | – |
| `moderation` | warn with automatic escalation (timeout / kick / ban), timeout, kick, ban (also timed), unban, purge, slowmode, lock; **automod** (scam links, invites, blocked links/words, mass mentions, spam); **anti-raid** alerts (optionally kicks new accounts during a raid); **server log** (deleted/edited messages, joins/leaves, role changes) | `/warn` `/warnings` `/unwarn` `/timeout` `/untimeout` `/kick` `/ban` `/unban` `/purge` `/slowmode` `/lock` |
| `levels` | XP for chatting with cooldown, level-up messages, level roles, no-XP channels/roles | `/rank` `/levels top/set/reset` |
| `economy` | coins for chatting, daily, work, pay, role shop, coin drops in chat | `/balance` `/daily` `/work` `/pay` `/shop` `/buy` `/eco top/give` |
| `tickets` | ticket panel, private ticket channels, claim / close, transcript to a log channel | `/tickets panel/add` |
| `reaction_roles` | button role menus and emoji reaction roles (never roles with mod/admin permissions) | `/rolemenu create/reaction` |
| `polls` | button polls with up to 10 options, end time, anonymous mode | `/poll` `/endpoll` |
| `giveaways` | button giveaways, required role, automatic draw, reroll | `/giveaway start/end/reroll` |
| `suggestions` | suggestion channel with voting buttons, discussion threads, staff answers | `/suggest` `/suggestion` |
| `starboard` | copies messages with enough ⭐ to a starboard | – |
| `voice` | join-to-create temporary voice channels, join notes for watched channels, role while in voice | `/voice rename/limit/lock/transfer` |
| `reminders` | reminders by DM or in the channel | `/remind me/list/delete` |
| `automation` | timed messages (min. every 5 min), auto-publish in announcement channels, auto-threads, auto-delete, sticky messages | `/sticky set/remove` |
| `channel_stats` | channel names with live numbers (members, humans, bots, online, boosts, …) | – |
| `afk` | AFK status with a note for people who mention you | `/afk` |
| `ping_guard` | anti-ghostping, ping protection for chosen members/roles | – |
| `fun` | hug, pat, high five, 8-ball, dice, coin flip, random, choose, rate | `/act` `/8ball` `/roll` `/coinflip` `/random` `/choose` `/rate` |
| `info` | user, server, role, channel, avatar and bot info; message links are shown as quotes | `/info …` |
| `games` | Tic Tac Toe, Connect Four, Rock Paper Scissors, Duel, Guess the number, Quiz, counting channel (wins pay coins) | `/play …` |
| `uno` | Uno for 2–6 players with private hands | `/uno` |
| `status` | rotating bot status with live numbers, status roles (role for a text in the custom status) | – |
| `roles` | Color-me roles for boosters, role-based nickname prefixes, mass roles, temporary roles | `/colorme` `/roles mass/temp` |
| `staff` | auto-updated team list, duty clock in/out with time tracking | `/duty on/off/stats` |
| `admin_tools` | move / clone channels, copy emojis, role bans | `/tools …` |
| `birthdays` | birthday calendar, wishes, birthday role | `/birthday set/remove/list` |
| `modmail` | DM the bot → private thread for the team; answers are forwarded | `/modmail close` |
| `invites` | who invited whom, invite counts, join log | `/invites show/top/who` |
| `faq` | FAQ list and automatic answers to matching questions (no AI service needed) | `/faq` |
| `twitch` | live notifications (needs `TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET`) | – |
| `rce_link` | data from the RCE bot via the bridge + a live join/leave/kill feed | `/rce status/online/stats/top/bridge` |

## Safety rules built in

* The bot **never pings @everyone, @here or roles** (blocked for every message). Only specific users are mentioned
  – e.g. giveaway winners or up to 5 people you chose for voice join notes.
* Roles the bot creates (Color-me) never get permissions; role menus, mass roles and temp roles refuse roles with
  moderator/admin permissions or above the bot's own role.
* No mass DMs: the bot only DMs a member about their own warning, reminder, modmail conversation or (if you set
  one) a welcome DM.
* Message quotes only show messages from channels the person who posted the link can read.

## Bridge to the RCE bot

Set the same `BRIDGE_SECRET` in both bots and point `BRIDGE_PEER_URL` at each other – see
[`../bridge/README.md`](../bridge/README.md). Then `/rce status`, `/rce online`, `/rce stats @member`,
`/rce top kills` work here, `rce_link.feed_channel` gets a live feed, and the RCE bot can ask this bot for a
member's level and coins.

## Tests

```
cd "DC bot playground"
python -m pytest -q
```
