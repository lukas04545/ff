"""The Bridge object: serves the signed endpoint and talks to the other bot."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

import aiohttp
from aiohttp import web

from .protocol import MAX_BODY, PROTOCOL_VERSION, BridgeError, NonceCache, check_secret, pack, sign, unpack, verify

log = logging.getLogger("bridge")

RequestHandler = Callable[[dict, str], Awaitable[Any]]
EventHandler = Callable[[dict, str], Awaitable[None]]
PATH = "/bridge"


class Bridge:
    """One side of the bridge.

    ``name`` identifies this bot ("rce", "playground"); ``peer_url`` is the other bot's address
    (e.g. ``http://127.0.0.1:8791``). Without a peer URL this side only answers.
    """

    def __init__(self, secret: str, name: str, *, peer_url: str = "", timeout: float = 8.0):
        self.secret = check_secret(secret)
        self.name = name
        self.peer_url = (peer_url or "").rstrip("/")
        self.timeout = timeout
        self._requests: dict[str, RequestHandler] = {}
        self._events: dict[str, list[EventHandler]] = {}
        self._any_event: list[EventHandler] = []
        self._nonces = NonceCache()
        self._runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None
        self._tasks: set[asyncio.Task] = set()
        self.last_ok: float | None = None          # last successful call to the peer
        self.last_error: str = ""
        self.peer_name: str = ""
        self.on_request("ping")(self._ping)

    # ---------- registering handlers ----------
    def on_request(self, action: str):
        """Decorator: ``@bridge.on_request("status")`` – async fn(data, sender) -> JSON-able answer."""
        def deco(fn: RequestHandler) -> RequestHandler:
            self._requests[action] = fn
            return fn
        return deco

    def on_event(self, name: str | None = None):
        """Decorator: ``@bridge.on_event("level_up")`` – async fn(data, sender).
        Without a name the handler gets every event: async fn(event, data, sender)."""
        def deco(fn: EventHandler) -> EventHandler:
            (self._any_event if name is None else self._events.setdefault(name, [])).append(fn)
            return fn
        return deco

    def remove_handlers(self, owner: object) -> None:
        """Forget every handler that is a bound method of ``owner`` (when a cog/module unloads)."""
        def keep(fn) -> bool:
            return getattr(fn, "__self__", None) is not owner
        self._requests = {k: f for k, f in self._requests.items() if keep(f)}
        self._events = {k: [f for f in fs if keep(f)] for k, fs in self._events.items()}
        self._any_event = [f for f in self._any_event if keep(f)]

    @property
    def actions(self) -> list[str]:
        return sorted(self._requests)

    async def _ping(self, data: dict, sender: str) -> dict:
        return {"name": self.name, "version": PROTOCOL_VERSION, "actions": self.actions}

    # ---------- serving ----------
    async def handle(self, request: web.Request) -> web.Response:
        if request.content_length and request.content_length > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=request.content_length)
        body = await request.content.read(MAX_BODY + 1)
        if not verify(self.secret, request.headers.get("X-Bridge-Time", ""), body,
                      request.headers.get("X-Bridge-Sig", "")):
            raise web.HTTPNotFound(text="Not found.")       # look like nothing is here
        try:
            msg = unpack(body)
        except ValueError:
            return web.json_response({"ok": False, "error": "bad message"}, status=400)
        if self._nonces.seen(msg["nonce"]):
            return web.json_response({"ok": False, "error": "replayed"}, status=409)
        if msg["kind"] == "event":
            calls = [(fn, (msg["data"], msg["from"])) for fn in self._events.get(msg["action"], [])]
            calls += [(fn, (msg["action"], msg["data"], msg["from"])) for fn in self._any_event]
            for fn, args in calls:
                task = asyncio.create_task(self._run_event(fn, msg["action"], args))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return web.json_response({"ok": True, "handled": len(calls)})
        fn = self._requests.get(msg["action"])
        if fn is None:
            return web.json_response({"ok": False, "error": f"unknown request {msg['action']}"}, status=404)
        try:
            result = await asyncio.wait_for(fn(msg["data"], msg["from"]), self.timeout)
        except (ValueError, KeyError, TypeError, LookupError) as e:
            return web.json_response({"ok": False, "error": str(e)[:300] or "bad request"}, status=400)
        except Exception:
            log.exception("bridge request %s failed", msg["action"])
            return web.json_response({"ok": False, "error": "internal error"}, status=500)
        return web.json_response({"ok": True, "data": result}, dumps=_dumps)

    async def _run_event(self, fn, action: str, args: tuple) -> None:
        try:
            await fn(*args)
        except Exception:
            log.exception("bridge event handler for %s failed", action)

    def attach(self, app: web.Application, path: str = PATH) -> None:
        """Add the endpoint to an existing aiohttp app (before it starts)."""
        app.router.add_post(path, self.handle)

    async def start(self, host: str = "127.0.0.1", port: int = 8790) -> None:
        """Serve the endpoint on its own port."""
        app = web.Application(client_max_size=MAX_BODY)
        self.attach(app)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port).start()
        log.info("bridge '%s' listening on %s:%s", self.name, host, port)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    # ---------- talking to the peer ----------
    async def _post(self, kind: str, action: str, data: dict | None) -> dict:
        if not self.peer_url:
            raise BridgeError("No address of the other bot is set.")
        body = pack(kind, action, data, self.name)
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "X-Bridge-Time": ts,
                   "X-Bridge-Sig": sign(self.secret, ts, body)}
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout))
        try:
            async with self._session.post(self.peer_url + PATH, data=body, headers=headers) as resp:
                if resp.status == 404 and resp.content_type != "application/json":
                    raise BridgeError("The other bot refused the message (wrong secret or clock?).")
                try:
                    answer = await resp.json(content_type=None)
                except ValueError:
                    raise BridgeError(f"Unexpected answer (HTTP {resp.status}).") from None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.last_error = f"unreachable: {type(e).__name__}"
            raise BridgeError("The other bot is not reachable.") from e
        if not isinstance(answer, dict) or not answer.get("ok"):
            err = str((answer or {}).get("error") if isinstance(answer, dict) else "") or f"HTTP {resp.status}"
            self.last_error = err
            raise BridgeError(err)
        self.last_ok, self.last_error = time.time(), ""
        return answer

    async def ask(self, action: str, data: dict | None = None) -> Any:
        """Ask the other bot; returns its answer or raises BridgeError."""
        return (await self._post("request", action, data)).get("data")

    async def emit(self, event: str, data: dict | None = None) -> bool:
        """Tell the other bot something happened. Never raises – returns False if it could not be delivered."""
        try:
            await self._post("event", event, data)
            return True
        except (BridgeError, ValueError) as e:
            log.debug("bridge event %s not delivered: %s", event, e)
            return False

    async def check(self) -> dict:
        """Ping the other bot (for status pages). Raises BridgeError."""
        info = await self.ask("ping")
        self.peer_name = str((info or {}).get("name") or "")
        return info

    def status(self) -> dict:
        return {"name": self.name, "peer_url": self.peer_url, "peer_name": self.peer_name,
                "last_ok": self.last_ok, "last_error": self.last_error, "actions": self.actions}


def _dumps(obj) -> str:
    return json.dumps(obj, default=str)
