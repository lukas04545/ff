# 🌉 Bridge

Lets the **Rust Console Edition bot** (`../rce-discord-bot`) and the **playground bot** (`../DC bot playground`)
exchange data. Each bot runs a small HTTP endpoint (`POST /bridge`) on its own port; the other bot calls it.

## Setup

Self-hosted bots only. On hosted servers the control plane sets all of this for the owner's free
playground bot (owner panel → 🧪 Playground).

1. Pick a long random secret (16+ characters) – the same in both bots.
2. RCE bot – in its `.env`:
   ```
   BRIDGE_SECRET=your-long-secret
   BRIDGE_PEER_URL=http://127.0.0.1:8791
   BRIDGE_PORT=8790
   ```
3. Playground bot – in its `.env`:
   ```
   BRIDGE_SECRET=your-long-secret
   BRIDGE_PEER_URL=http://127.0.0.1:8790
   BRIDGE_PORT=8791
   ```
4. Restart both. In Discord, `/rce bridge` (playground bot) shows whether they are connected.

Both bots on one PC is the normal case – keep `BRIDGE_HOST=127.0.0.1`. On different PCs in your home network,
set `BRIDGE_HOST=0.0.0.0` and use the other PC's LAN address in `BRIDGE_PEER_URL`. Never forward the port to the
internet.

## What is exchanged

| Direction | Name | What |
| --- | --- | --- |
| playground → RCE | `status` | Rust server online, players, max players, queue, hostname |
| playground → RCE | `online` | names of the players online |
| playground → RCE | `linked_player` | gamertag linked to a Discord ID |
| playground → RCE | `player_stats` | kills, deaths, playtime of a player (by name or Discord ID) |
| playground → RCE | `leaderboard` | top 1–25 by kills / deaths / kd / playtime |
| RCE → playground | `member` | level, XP and coins of a Discord member in the playground bot's servers |
| RCE → playground | `guilds` | servers the playground bot is in |
| either | `ping` | name, protocol version and the requests the other side answers |
| RCE → playground (event) | `player_join`, `player_leave`, `kill` | live feed (`rce_link.feed_channel`) |
| playground → RCE (event) | `level_up` | arrives in the RCE bot as `on_bridge_event(event, data, sender)` for cogs/plugins |

Everything is **read-only**: no request can run console commands, change data, give items or ping anyone.

## Security

* Every message is signed with HMAC-SHA256 over the shared secret; a wrong signature gets a plain 404.
* Messages older than 2 minutes and messages seen before (nonce) are refused – a captured message can't be replayed.
* Bodies are limited to 256 KB; unknown requests are refused.

## Using it in code

```python
from bridge import Bridge, BridgeError

bridge = Bridge(secret, "mybot", peer_url="http://127.0.0.1:8790")

@bridge.on_request("hello")
async def hello(data: dict, sender: str) -> dict:
    return {"hi": data.get("name")}

@bridge.on_event("something_happened")
async def happened(data: dict, sender: str) -> None:
    ...

await bridge.start("127.0.0.1", 8791)          # serve
answer = await bridge.ask("status")            # raises BridgeError if the other bot can't answer
await bridge.emit("level_up", {"user_id": 1})  # never raises, returns True/False
```

ZIP installs of the RCE bot get this folder through the automatic updater (it is installed next to the bot as
`rce-discord-bot/bridge/`); git checkouts use it from the repository root.

Tests: `python -m pytest -q bridge/tests` (from the repository root).
