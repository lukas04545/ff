import asyncio
import json
import socket
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bridge import Bridge, BridgeError, NonceCache, pack, sign, unpack, verify  # noqa: E402

SECRET = "0123456789abcdef-test-secret"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_sign_and_verify():
    body = pack("request", "status", {"a": 1}, "rce")
    ts = str(int(time.time()))
    sig = sign(SECRET, ts, body)
    assert verify(SECRET, ts, body, sig)
    assert not verify("another-secret-0123456", ts, body, sig)
    assert not verify(SECRET, ts, body + b" ", sig)
    assert not verify(SECRET, str(int(time.time()) - 3600), body, sign(SECRET, str(int(time.time()) - 3600), body))
    assert not verify(SECRET, "nope", body, sig)


def test_pack_unpack_and_validation():
    msg = unpack(pack("event", "level_up", {"user": 5}, "playground"))
    assert msg["kind"] == "event" and msg["action"] == "level_up" and msg["data"] == {"user": 5}
    assert msg["from"] == "playground" and len(msg["nonce"]) == 24
    with pytest.raises(ValueError):
        pack("request", "Bad Name!", {}, "x")
    with pytest.raises(ValueError):
        pack("shout", "x", {}, "x")
    with pytest.raises(ValueError):
        unpack(json.dumps({"kind": "request", "action": "x", "data": [], "nonce": "n"}).encode())


def test_short_secret_refused():
    with pytest.raises(ValueError):
        Bridge("short", "rce")


def test_nonce_cache():
    cache = NonceCache(ttl=10)
    assert not cache.seen("a", now=100)
    assert cache.seen("a", now=105)
    assert not cache.seen("b", now=105)


def test_roundtrip_requests_and_events():
    async def run():
        pa, pb = free_port(), free_port()
        rce = Bridge(SECRET, "rce", peer_url=f"http://127.0.0.1:{pb}")
        play = Bridge(SECRET, "playground", peer_url=f"http://127.0.0.1:{pa}")
        got: list = []
        everything: list = []

        @rce.on_request("status")
        async def status(data, sender):
            return {"players": 7, "asked_by": sender, "echo": data.get("x")}

        @rce.on_request("fails")
        async def fails(data, sender):
            raise ValueError("no such player")

        @play.on_event("player_join")
        async def joined(data, sender):
            got.append((data, sender))

        @play.on_event()
        async def anything(event, data, sender):
            everything.append(event)

        await rce.start(port=pa)
        await play.start(port=pb)
        try:
            assert await play.ask("status", {"x": 3}) == {"players": 7, "asked_by": "playground", "echo": 3}
            info = await play.check()
            assert info["name"] == "rce" and "status" in info["actions"] and play.peer_name == "rce"
            with pytest.raises(BridgeError, match="no such player"):
                await play.ask("fails")
            with pytest.raises(BridgeError, match="unknown request"):
                await play.ask("nothing")
            assert await rce.emit("player_join", {"player": "Bob"})
            await asyncio.sleep(0.05)
            assert got == [({"player": "Bob"}, "rce")] and everything == ["player_join"]
            # wrong secret -> refused, looks like 404
            bad = Bridge("wrong-secret-0123456789", "evil", peer_url=f"http://127.0.0.1:{pa}")
            with pytest.raises(BridgeError):
                await bad.ask("status")
            assert not await bad.emit("player_join", {})
            await bad.close()
        finally:
            await rce.close()
            await play.close()

    asyncio.run(run())


def test_replay_refused():
    async def run():
        import aiohttp
        port = free_port()
        side = Bridge(SECRET, "rce")
        await side.start(port=port)
        try:
            body = pack("request", "ping", {}, "x")
            ts = str(int(time.time()))
            headers = {"X-Bridge-Time": ts, "X-Bridge-Sig": sign(SECRET, ts, body)}
            async with aiohttp.ClientSession() as s:
                async with s.post(f"http://127.0.0.1:{port}/bridge", data=body, headers=headers) as r:
                    assert r.status == 200
                async with s.post(f"http://127.0.0.1:{port}/bridge", data=body, headers=headers) as r:
                    assert r.status == 409
        finally:
            await side.close()

    asyncio.run(run())


def test_unreachable_peer():
    async def run():
        side = Bridge(SECRET, "rce", peer_url=f"http://127.0.0.1:{free_port()}", timeout=2)
        with pytest.raises(BridgeError, match="not reachable"):
            await side.ask("ping")
        assert not await side.emit("x")
        no_peer = Bridge(SECRET, "rce")
        with pytest.raises(BridgeError):
            await no_peer.ask("ping")
        await side.close()

    asyncio.run(run())
