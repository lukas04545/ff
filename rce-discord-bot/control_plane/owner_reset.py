"""Resetting owner-panel logins from the server (python -m control_plane reset-login / reset-all-logins) and from the
owner panel: a new password, a new 2FA key, passkeys removed, every browser login and app token ended.

Whoever can run these commands is root on the server, so they need no password or 2FA code."""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from control_plane.db import DB

RESET_LINK_TTL = 48 * 3600


def owners(db: DB) -> list[dict]:
    return [dict(r) for r in db.q("SELECT username, role FROM owners ORDER BY rowid")]


def end_logins(db: DB, name: str) -> int:
    """Browser sessions issued before this moment (owners.pw_changed_at) and every app token of this person stop
    working. Returns the stamp; a login that should stay is issued later than it."""
    from control_plane import app_api
    stamp = int(time.time())
    db.run("UPDATE owners SET pw_changed_at = ? WHERE username = ?", (stamp, name))
    app_api.revoke_subject(db, "o", name)
    return stamp


def remove_passkeys(db: DB, name: str) -> int:
    row = db.one("SELECT value FROM settings_kv WHERE key = 'owner_passkeys'")
    data = json.loads(row["value"]) if row else {}
    gone = data.pop(name.lower(), None)
    if gone is None:
        return 0
    db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('owner_passkeys', ?)", (json.dumps(data),))
    return len(gone.get("keys") or []) if isinstance(gone, dict) else 1


def reset(db: DB, name: str, *, password: str | None = None, new_2fa: bool = True, passkeys: bool = True,
          actor: str = "cli") -> str | None:
    """New password (None = a random one nobody knows – the login is locked until a reset link is used), a new 2FA
    key (returned) or the old one kept, passkeys removed, every login ended."""
    from web.totp import new_secret
    from web.users import hash_password
    row = db.one("SELECT totp_secret FROM owners WHERE username = ?", (name,))
    if row is None:
        raise KeyError(name)
    totp = new_secret() if new_2fa else row["totp_secret"]
    db.run("UPDATE owners SET password_hash = ?, totp_secret = ? WHERE username = ?",
           (hash_password(password or secrets.token_urlsafe(48)), totp, name))
    if passkeys:
        remove_passkeys(db, name)
    end_logins(db, name)
    db.audit(actor, "owner.reset", detail=f"{name}: {'new password' if password else 'locked'}"
                                          f"{', new 2FA key' if new_2fa else ''}{', passkeys removed' if passkeys else ''}")
    return totp if new_2fa else None


def reset_link(db: DB, name: str, *, by: str = "server (command line)") -> str:
    """A one-time link (48 h): they choose a new password and get a new 2FA key (the owner panel's /invite page).
    Returns the token."""
    row = db.one("SELECT role FROM owners WHERE username = ?", (name,))
    if row is None:
        raise KeyError(name)
    got = db.one("SELECT value FROM settings_kv WHERE key = 'owner_invites'")
    invites = json.loads(got["value"]) if got else {}
    now = time.time()
    invites = {k: v for k, v in invites.items() if v.get("until", 0) >= now and not (v.get("reset")
                                                                                     and v.get("username") == name)}
    token = secrets.token_urlsafe(32)
    invites[hashlib.sha256(token.encode()).hexdigest()] = {"username": name, "by": by, "reset": True,
                                                           "role": row["role"] or "owner",
                                                           "until": int(now) + RESET_LINK_TTL}
    db.run("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('owner_invites', ?)", (json.dumps(invites),))
    return token
