"""The control panel's 🧠 Management AI chat: the panel's owners talk to the management AI (cogs/manager_ai.py) in
the browser – the same tools and the same limits as an admin on Discord.

Each panel user has their own chats, like ChatGPT or Claude: start a new one, switch between them, rename or delete
them (up to MAX_CHATS, each with its last MAX_HISTORY messages, kept in the bot's database). A request runs in the
background; the page polls its state. Anything the AI would ask a Discord admin to confirm ("✅ Do it") shows up as a
card with ✅ Do it / ✖️ Cancel here and waits CONFIRM_SECONDS for the click – then it's cancelled.
Attachments (📎): text files (e.g. a list of "kit add" commands – the AI can import it in one go) and pictures (for a
model that can look at them). They're used for that one message only and never stored.
Hosted servers: only where the platform owner switched the management AI on for this server.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import time

MAX_HISTORY = 40                # messages kept per chat
MAX_CHATS = 30                  # chats kept per panel user (the oldest go first)
MAX_RUNNING = 3                 # chats of one user working at the same time
MAX_TEXT = 3000
CONFIRM_SECONDS = 120
MAX_FILES = 5                   # attachments per message
MAX_FILE_CHARS = 300_000        # one text file
MAX_PICTURES = 3
MAX_PICTURE_BYTES = 6 * 1024 * 1024


def clean_attachments(raw) -> tuple[list[dict], list[tuple[str, str]], str | None]:
    """The browser's attachments -> (text files, pictures as (label, data URL), error)."""
    from support import vision
    files, pictures = [], []
    if raw is None:
        return files, pictures, None
    if not isinstance(raw, list) or len(raw) > MAX_FILES:
        return [], [], f"At most {MAX_FILES} files per message."
    for a in raw:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "file").strip()[:100] or "file"
        if a.get("kind") == "picture":
            if len(pictures) >= MAX_PICTURES:
                return [], [], f"At most {MAX_PICTURES} pictures per message."
            data = str(a.get("data") or "")
            head, _, b64 = data.partition(",")
            if not head.startswith("data:image/") or "svg" in head:
                return [], [], f"{name}: not a picture."
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except ValueError:
                return [], [], f"{name}: the picture couldn't be read."
            url = vision.prepare(raw_bytes) if len(raw_bytes) <= MAX_PICTURE_BYTES else None
            if url is None:
                return [], [], f"{name}: the picture couldn't be read (or it's too big)."
            pictures.append((f"[Picture {len(pictures) + 1}: {name}]", url))
        else:
            text = str(a.get("text") or "")
            if len(text) > MAX_FILE_CHARS:
                return [], [], f"{name} is too big (at most {MAX_FILE_CHARS // 1000} KB of text)."
            if "\x00" in text:
                return [], [], f"{name}: only text files (and pictures) can be attached."
            if text.strip():
                files.append({"name": name, "text": text})
    return files, pictures, None


class ChatState:
    def __init__(self, chat_id: str = "", title: str = "", history=None, updated: float | None = None) -> None:
        self.id = chat_id
        self.title = title
        self.history: list[dict] = list(history or [])    # {"role", "content", "done": [...], "at"}
        self.updated = updated or time.time()
        self.running = False
        self.pending: dict | None = None     # {"id", "text", "future"}
        self.task: asyncio.Task | None = None

    def summary(self) -> dict:
        return {"id": self.id, "title": self.title or "New chat", "updated": int(self.updated),
                "running": self.running, "waiting": self.pending is not None}

    def saved(self) -> dict:
        return {"id": self.id, "title": self.title, "updated": self.updated,
                "history": [{k: h[k] for k in ("role", "content", "done", "at") if k in h} for h in self.history]}


def title_of(text: str) -> str:
    """A chat's name from its first message (like ChatGPT's sidebar)."""
    words = " ".join(str(text or "").split())
    return (words[:45].rsplit(" ", 1)[0] + " …") if len(words) > 48 else (words or "New chat")


class PanelChat:
    def __init__(self, bot) -> None:
        self.bot = bot
        self.users: dict[str, dict[str, ChatState]] = {}       # panel user -> chat id -> chat
        self._ids = itertools.count(1)
        self._store = None
        db = getattr(bot, "db", None) if bot is not None else None
        if db is not None:
            with contextlib.suppress(Exception):
                from plugin_api import PluginData
                self._store = PluginData(db, "panel_ai_chat")     # kept in the bot's (encrypted) database

    # ------------------------------------------------------------ availability

    def cog(self):
        return self.bot.get_cog("ManagerAI") if self.bot is not None else None

    def available(self) -> bool:
        """The management AI can answer here: it's switched on for this server (hosted) and has an AI key."""
        import saas_mode
        if not saas_mode.manager_ai_in_discord():
            return False
        cog = self.cog()
        return cog is not None and cog.ai is not None

    def why_not(self) -> str:
        import saas_mode
        if not saas_mode.manager_ai_in_discord():
            return "The management AI isn't switched on for this server – ask your host."
        if self.cog() is None:
            return "The bot isn't fully started yet."
        return ("No AI key – hosted: ask your host; own install: set the DeepSeek API key in Settings → AI."
                if saas_mode.enabled() else "No AI key – set the DeepSeek API key in Settings → AI.")

    # ------------------------------------------------------------ the user's chats

    def chats(self, user: str) -> dict[str, ChatState]:
        chats = self.users.get(user)
        if chats is None:
            chats = {}
            saved = []
            if self._store is not None:
                with contextlib.suppress(Exception):
                    saved = self._store.get(f"chats:{user}", []) or []
            for c in saved if isinstance(saved, list) else []:
                if isinstance(c, dict) and c.get("id"):
                    chats[str(c["id"])] = ChatState(str(c["id"]), str(c.get("title") or ""),
                                                    c.get("history") or [], float(c.get("updated") or 0))
            self.users[user] = chats
        return chats

    def save(self, user: str) -> None:
        if self._store is None:
            return
        chats = sorted(self.chats(user).values(), key=lambda c: -c.updated)
        with contextlib.suppress(Exception):
            if chats:
                self._store.set(f"chats:{user}", [c.saved() for c in chats if c.history][:MAX_CHATS])
            else:
                self._store.delete(f"chats:{user}")

    def rename_user(self, old: str, new: str) -> None:
        """The chats move along – nobody who gets the old name later sees them."""
        chats = self.chats(old)
        self.users.pop(old, None)
        if self._store is not None:
            with contextlib.suppress(Exception):
                self._store.delete(f"chats:{old}")
        self.users[new] = chats
        self.save(new)

    def _chat(self, user: str, chat_id) -> ChatState | None:
        return self.chats(user).get(str(chat_id or ""))

    # ------------------------------------------------------------ state

    def state(self, user: str, chat_id=None) -> dict:
        chats = self.chats(user)
        s = chats.get(str(chat_id or ""))
        out = {"available": self.available(), "why_not": "" if self.available() else self.why_not(),
               "chats": [c.summary() for c in sorted(chats.values(), key=lambda c: -c.updated)],
               "chat": None, "title": "New chat", "history": [], "running": False, "pending": None}
        if s is not None:
            out.update({"chat": s.id, "title": s.title or "New chat",
                        "history": [{k: h[k] for k in ("role", "content", "done") if k in h} for h in s.history],
                        "running": s.running,
                        "pending": {"id": s.pending["id"], "text": s.pending["text"]} if s.pending else None})
        return out

    def clear(self, user: str, chat_id=None) -> bool:
        """Deletes a chat (not while the AI is still working in it). No chat named: every finished one."""
        chats = self.chats(user)
        if chat_id is None:
            for key in [k for k, c in chats.items() if not c.running]:
                chats.pop(key)
        else:
            s = chats.get(str(chat_id))
            if s is None or s.running:
                return False
            chats.pop(s.id)
        self.save(user)
        return True

    def rename(self, user: str, chat_id, title: str) -> bool:
        s = self._chat(user, chat_id)
        title = " ".join(str(title or "").split())[:60]
        if s is None or not title:
            return False
        s.title = title
        self.save(user)
        return True

    # ------------------------------------------------------------ asking

    def send(self, user: str, text: str, attachments=None, chat_id=None) -> str | ChatState:
        """Starts a request in a chat (a new one without chat_id). Returns an error text, or the chat."""
        text = str(text or "").strip()[:MAX_TEXT]
        files, pictures, error = clean_attachments(attachments)
        if error:
            return error
        if not text and (files or pictures):
            text = "Have a look at the attached file(s)."
        if not text:
            return "Write something first."
        if not self.available():
            return self.why_not()
        chats = self.chats(user)
        s = chats.get(str(chat_id or ""))
        if chat_id and s is None:
            return "This chat doesn't exist any more."
        if s is not None and s.running:
            return "The AI is still working on your last message in this chat."
        if sum(c.running for c in chats.values()) >= MAX_RUNNING:
            return f"At most {MAX_RUNNING} chats can work at the same time – wait for one to finish."
        if s is None:
            s = ChatState(f"c{int(time.time() * 1000):x}{next(self._ids)}", title_of(text))
            chats[s.id] = s
            for old in sorted(chats.values(), key=lambda c: c.updated)[:max(0, len(chats) - MAX_CHATS)]:
                if not old.running and old is not s:
                    chats.pop(old.id)
        history = [{"role": h["role"], "content": h["content"]} for h in s.history]
        names = [f["name"] for f in files] + [label.strip("[]").split(": ", 1)[-1] for label, _ in pictures]
        s.history.append({"role": "user", "content": text, "at": time.time(),
                          "done": [f"📎 {n}" for n in names]})
        s.updated = time.time()
        s.running = True
        s.task = asyncio.get_running_loop().create_task(self._run(user, s, text, history, files, pictures))
        return s

    async def _run(self, user: str, s: ChatState, text: str, history: list[dict], files=(), pictures=()) -> None:
        async def confirm(what: str) -> bool:
            future = asyncio.get_running_loop().create_future()
            s.pending = {"id": next(self._ids), "text": what, "future": future}
            try:
                return bool(await asyncio.wait_for(future, CONFIRM_SECONDS))
            except asyncio.TimeoutError:
                return False
            finally:
                s.pending = None

        try:
            out = await self.cog().run_for_panel(user, text, history, confirm, files=list(files),
                                                 images=list(pictures))
        except Exception as exc:                      # never leave the chat stuck on "working"
            out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        answer = out.get("answer") if out.get("ok") else f"⚠️ {out.get('error') or 'No answer.'}"
        s.history.append({"role": "assistant", "content": str(answer or "Done.")[:6000],
                          "done": list(out.get("done") or [])[:30], "at": time.time()})
        del s.history[:-MAX_HISTORY]
        s.updated = time.time()
        s.running = False
        self.save(user)

    def decide(self, user: str, pending_id, ok: bool, chat_id=None) -> bool:
        """✅ / ✖️ on a waiting action. False if there's no such action (any more)."""
        chats = self.chats(user)
        for s in ([chats.get(str(chat_id))] if chat_id else list(chats.values())):
            if s is None or s.pending is None or str(s.pending["id"]) != str(pending_id):
                continue
            future = s.pending["future"]
            if not future.done():
                future.set_result(bool(ok))
            return True
        return False

    async def close(self) -> None:
        for chats in self.users.values():
            for s in chats.values():
                if s.task is not None and not s.task.done():
                    s.task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await s.task
