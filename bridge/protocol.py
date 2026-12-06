"""Wire format of the bridge: signing, checking and (un)packing messages. No network code here."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time

PROTOCOL_VERSION = 1
MAX_SKEW = 120                    # seconds a message may be old (or early) – clocks of the two PCs may differ a bit
MAX_BODY = 256 * 1024             # bytes
MIN_SECRET = 16                   # characters
NAME_RE = re.compile(r"^[a-z0-9_.:-]{1,48}$")
KINDS = ("request", "event")


class BridgeError(Exception):
    """The other bot is unreachable, refused the message or answered with an error."""


def check_secret(secret: str) -> str:
    secret = (secret or "").strip()
    if len(secret) < MIN_SECRET:
        raise ValueError(f"The bridge secret must be at least {MIN_SECRET} characters long.")
    return secret


def sign(secret: str, ts: str, body: bytes) -> str:
    return hmac.new(secret.encode(), ts.encode() + b"\n" + body, hashlib.sha256).hexdigest()


def verify(secret: str, ts: str, body: bytes, sig: str, *, now: float | None = None) -> bool:
    """Right signature and not too old / too far in the future."""
    try:
        when = int(ts)
    except (TypeError, ValueError):
        return False
    if abs((time.time() if now is None else now) - when) > MAX_SKEW or len(body) > MAX_BODY:
        return False
    return hmac.compare_digest(sign(secret, ts, body), str(sig or ""))


class NonceCache:
    """Remembers message ids for a while so a captured message can't be sent again."""

    def __init__(self, ttl: float = MAX_SKEW * 2, limit: int = 20000):
        self.ttl, self.limit = ttl, limit
        self._seen: dict[str, float] = {}

    def seen(self, nonce: str, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if len(self._seen) > self.limit or any(t < now - self.ttl for t in list(self._seen.values())[:50]):
            self._seen = {n: t for n, t in self._seen.items() if t >= now - self.ttl}
        if nonce in self._seen:
            return True
        self._seen[nonce] = now
        return False


def pack(kind: str, action: str, data: dict | None, sender: str) -> bytes:
    if kind not in KINDS:
        raise ValueError(f"unknown message kind {kind!r}")
    if not NAME_RE.match(action):
        raise ValueError(f"invalid action name {action!r}")
    body = json.dumps({"v": PROTOCOL_VERSION, "kind": kind, "action": action, "data": data or {},
                       "from": sender, "nonce": secrets.token_hex(12)}, separators=(",", ":"), default=str).encode()
    if len(body) > MAX_BODY:
        raise ValueError("message too large")
    return body


def unpack(body: bytes) -> dict:
    """Parse and check a message body. Raises ValueError for anything malformed."""
    msg = json.loads(body)
    if not isinstance(msg, dict) or msg.get("kind") not in KINDS:
        raise ValueError("bad message")
    if not isinstance(msg.get("action"), str) or not NAME_RE.match(msg["action"]):
        raise ValueError("bad action")
    if not isinstance(msg.get("data"), dict) or not isinstance(msg.get("nonce"), str) or len(msg["nonce"]) > 64:
        raise ValueError("bad message")
    msg["from"] = str(msg.get("from") or "?")[:48]
    return msg
