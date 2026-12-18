"""The control panel's 🧠 Management AI chat: the panel's owners talk to the management AI (cogs/manager_ai.py) in
the browser – the same tools and the same limits as an admin on Discord.

Each panel user has their own conversation (in memory, the last MAX_HISTORY messages). A request runs in the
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

MAX_HISTORY = 40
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
    def __init__(self) -> None:
        self.history: list[dict] = []        # {"role", "content", "done": [...], "at"}
        self.running = False
        self.pending: dict | None = None     # {"id", "text", "future"}
        self.task: asyncio.Task | None = None


class PanelChat:
    def __init__(self, bot) -> None:
        self.bot = bot
        self.users: dict[str, ChatState] = {}
        self._ids = itertools.count(1)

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

    # ------------------------------------------------------------ state

    def state(self, user: str) -> dict:
        s = self.users.get(user)
        if s is None:
            return {"available": self.available(), "why_not": "" if self.available() else self.why_not(),
                    "history": [], "running": False, "pending": None}
        return {"available": self.available(), "why_not": "" if self.available() else self.why_not(),
                "history": [{k: h[k] for k in ("role", "content", "done") if k in h} for h in s.history],
                "running": s.running,
                "pending": {"id": s.pending["id"], "text": s.pending["text"]} if s.pending else None}

    def clear(self, user: str) -> None:
        s = self.users.get(user)
        if s is not None and not s.running:
            self.users.pop(user, None)

    # ------------------------------------------------------------ asking

    def send(self, user: str, text: str, attachments=None) -> str | None:
        """Starts a request. Returns an error text, or None when it runs."""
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
        s = self.users.setdefault(user, ChatState())
        if s.running:
            return "The AI is still working on your last message."
        history = [{"role": h["role"], "content": h["content"]} for h in s.history]
        names = [f["name"] for f in files] + [label.strip("[]").split(": ", 1)[-1] for label, _ in pictures]
        s.history.append({"role": "user", "content": text, "at": time.time(),
                          "done": [f"📎 {n}" for n in names]})
        s.running = True
        s.task = asyncio.get_running_loop().create_task(self._run(user, s, text, history, files, pictures))
        return None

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
        s.running = False

    def decide(self, user: str, pending_id, ok: bool) -> bool:
        """✅ / ✖️ on a waiting action. False if there's no such action (any more)."""
        s = self.users.get(user)
        if s is None or s.pending is None or str(s.pending["id"]) != str(pending_id):
            return False
        future = s.pending["future"]
        if not future.done():
            future.set_result(bool(ok))
        return True

    async def close(self) -> None:
        for s in self.users.values():
            if s.task is not None and not s.task.done():
                s.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await s.task
