"""Bridge – lets two Discord bots on the same PC (or network) exchange data.

Both bots run a small signed HTTP endpoint. A message is a JSON body signed with HMAC-SHA256 over a shared
secret; old or replayed messages are refused. Two kinds of messages exist:

* **request** – ask the other bot for data and get an answer (``await bridge.ask("status")``)
* **event**   – tell the other bot that something happened (``await bridge.emit("level_up", {...})``)

Used by the Rust Console Edition bot (``rce-discord-bot/``) and the playground bot (``DC bot playground/``).
See README.md in this folder.
"""
from .protocol import MAX_BODY, MAX_SKEW, PROTOCOL_VERSION, BridgeError, NonceCache, pack, sign, unpack, verify
from .server import Bridge

__all__ = ["Bridge", "BridgeError", "NonceCache", "MAX_BODY", "MAX_SKEW", "PROTOCOL_VERSION", "pack", "sign",
           "unpack", "verify"]
