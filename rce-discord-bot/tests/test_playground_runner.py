"""Starting / stopping the second bot (DC bot playground) from this bot: clean environment for the child, its own
token, one copy at a time, the /playground switch and the panel endpoint."""
import asyncio
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import playground_runner as pr

REPO = Path(__file__).resolve().parents[2]
FAKE_BOT = '''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from core.instance import ALREADY_RUNNING, claim
lock = claim(Path(__file__).parent / "data")
if lock is None:
    sys.exit(ALREADY_RUNNING)
(Path(__file__).parent / "env.json").write_text(json.dumps(dict(os.environ)))
print("fake playground running", flush=True)
time.sleep(60)
'''


@pytest.fixture
def folder(tmp_path):
    d = tmp_path / "DC bot playground"
    (d / "core").mkdir(parents=True)
    shutil.copy(REPO / "DC bot playground" / "core" / "instance.py", d / "core" / "instance.py")
    (d / "core" / "__init__.py").write_text("")
    (d / "bot.py").write_text(FAKE_BOT)
    return d


def cfg(folder, **kw):
    base = dict(playground_dir=str(folder), playground_token="PLAY-TOKEN", discord_token="RCE-TOKEN",
                playground_autostart=True, bridge_secret="", bridge_peer_url="", bridge_port=8790)
    base.update(kw)
    return SimpleNamespace(**base)


async def wait_for(check, seconds=10):
    for _ in range(int(seconds * 20)):
        if check():
            return True
        await asyncio.sleep(0.05)
    return False


def test_problems(folder, tmp_path):
    def problem(c):
        return pr.PlaygroundRunner(c, tmp_path / "x.log").problem()
    assert problem(cfg(tmp_path / "nope")).startswith("The playground bot was not")
    assert "own bot token" in problem(cfg(folder, playground_token="RCE-TOKEN"))
    assert "No bot token" in pr.PlaygroundRunner(cfg(folder, playground_token=""), tmp_path / "x.log").problem()
    (folder / ".env").write_text("DISCORD_TOKEN=RCE-TOKEN\n")              # its .env with OUR token: refused
    assert "No bot token" in pr.PlaygroundRunner(cfg(folder, playground_token=""), tmp_path / "x.log").problem()
    (folder / ".env").write_text('DISCORD_TOKEN="other"\n')
    assert pr.PlaygroundRunner(cfg(folder, playground_token=""), tmp_path / "x.log").problem() == ""


def test_child_gets_a_clean_environment(monkeypatch):
    for k, v in dict(DISCORD_TOKEN="RCE-TOKEN", RCON_PASSWORD="pw", PAYPAL_SECRET="s", PATH="/bin").items():
        monkeypatch.setenv(k, v)
    env = pr.child_env(cfg(Path("."), bridge_secret="s" * 20, bridge_peer_url="http://127.0.0.1:9100",
                           bridge_port=8790))
    assert env["DISCORD_TOKEN"] == "PLAY-TOKEN" and "RCON_PASSWORD" not in env and "PAYPAL_SECRET" not in env
    assert env["PATH"] == "/bin"
    assert env["BRIDGE_SECRET"] == "s" * 20 and env["BRIDGE_PORT"] == "9100"
    assert env["BRIDGE_PEER_URL"] == "http://127.0.0.1:8790"
    assert "DISCORD_TOKEN" not in pr.child_env(cfg(Path("."), playground_token=""))   # then its own .env is used
    assert "BRIDGE_SECRET" not in pr.child_env(cfg(Path(".")))


def test_start_stop_and_only_one_copy(folder, tmp_path, monkeypatch):
    monkeypatch.setenv("RCON_PASSWORD", "secret-pw")

    async def run():
        runner = pr.PlaygroundRunner(cfg(folder), tmp_path / "playground.log")
        assert await runner.start() == "started"
        assert await wait_for(lambda: (folder / "env.json").exists())
        env = json.loads((folder / "env.json").read_text())
        assert env["DISCORD_TOKEN"] == "PLAY-TOKEN" and "RCON_PASSWORD" not in env
        assert runner.running and runner.status()["managed"] and await runner.start() == "already running"
        # a second runner (e.g. after this bot crashed and came back) sees the copy and can stop it
        other = pr.PlaygroundRunner(cfg(folder), tmp_path / "other.log")
        assert other.running and other.foreign_running()
        assert await other.start() == "already running (started outside this bot)"
        assert await other.stop() == "stopped"
        assert await wait_for(lambda: runner.proc.returncode is not None)
        assert not runner.running
        await runner.close()

    asyncio.run(run())


def test_second_copy_exits_and_is_reported(folder, tmp_path):
    async def run():
        first = pr.PlaygroundRunner(cfg(folder), tmp_path / "a.log")
        await first.start()
        assert await wait_for(lambda: (folder / "env.json").exists())
        second = pr.PlaygroundRunner(cfg(folder), tmp_path / "b.log")
        await second._spawn()                                     # forced: the copy must refuse to run
        assert await wait_for(lambda: second.proc.returncode is not None)
        await asyncio.sleep(0.1)
        assert second.last_exit == pr.ALREADY_RUNNING and "already running" in second.last_error
        assert await first.stop() == "stopped" and not first.running

    asyncio.run(run())


@pytest.fixture
def cog(folder, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k, v in dict(DISCORD_TOKEN="RCE-TOKEN", RCON_HOST="127.0.0.1", RCON_PORT="1", RCON_PASSWORD="pw",
                     ADMIN_ROLE_IDS="1",
                     DATABASE_PATH=str(tmp_path / "bot.db"), PLAYGROUND_DIR=str(folder),
                     PLAYGROUND_TOKEN="PLAY-TOKEN", BRIDGE_SECRET="", BRIDGE_PEER_URL="",
                     PLAYGROUND_AUTOSTART="false").items():
        monkeypatch.setenv(k, v)
    from cogs.bridge_link import BridgeLink
    from cogs.playground import Playground
    from config import load_config
    config = load_config("/nonexistent")
    bot = SimpleNamespace(config=config, web=None, bridge=None, playground=None, dispatch=lambda *a: None,
                          server_info={}, rcon=SimpleNamespace(connected=False), online_players={}, db=None)
    link = BridgeLink(bot)
    bot.get_cog = lambda name: {"BridgeLink": link}.get(name)
    return SimpleNamespace(bot=bot, cog=Playground(bot), link=link, env=tmp_path / ".env")


def test_switch_on_connects_bridge_and_saves(cog, folder, monkeypatch):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cog.bot.config = __import__("dataclasses").replace(cog.bot.config, bridge_port=port)

    async def run():
        await cog.cog.cog_load()
        assert cog.bot.playground is cog.cog.runner and not cog.cog.runner.running      # switch is off
        result = await cog.cog.switch(True, by="test")
        assert result.startswith("started") and "bridge connected" in result
        env_file = cog.env.read_text()
        assert "PLAYGROUND_AUTOSTART=true" in env_file and "BRIDGE_SECRET=" in env_file
        assert cog.bot.config.playground_autostart and len(cog.bot.config.bridge_secret) >= 16
        assert cog.bot.bridge is not None and cog.bot.bridge.peer_url == "http://127.0.0.1:8791"
        assert await wait_for(lambda: (folder / "env.json").exists())
        child = json.loads((folder / "env.json").read_text())
        assert child["BRIDGE_SECRET"] == cog.bot.config.bridge_secret
        assert child["BRIDGE_PEER_URL"] == f"http://127.0.0.1:{port}" and child["BRIDGE_PORT"] == "8791"
        assert await cog.cog.switch(False) == "stopped"
        assert "PLAYGROUND_AUTOSTART=false" in cog.env.read_text() and not cog.cog.runner.running
        await cog.cog.cog_unload()
        await cog.link.cog_unload()

    asyncio.run(run())


def test_switch_refuses_without_token(cog):
    cog.bot.config = __import__("dataclasses").replace(cog.bot.config, playground_token="")

    async def run():
        await cog.cog.cog_load()
        with pytest.raises(RuntimeError, match="No bot token"):
            await cog.cog.switch(True)
        await cog.cog.cog_unload()

    asyncio.run(run())


def test_not_on_hosted_servers(cog, monkeypatch):
    import saas_mode
    monkeypatch.setattr(saas_mode, "enabled", lambda: True)
    asyncio.run(cog.cog.cog_load())
    assert cog.cog.runner is None
    with pytest.raises(RuntimeError, match="hosted"):
        asyncio.run(cog.cog.switch(True))
    assert {"PLAYGROUND_AUTOSTART", "PLAYGROUND_TOKEN", "PLAYGROUND_DIR"} <= saas_mode.LOCKED_SETTINGS


def test_ai_cannot_use_the_switch():
    from web import server
    assert any("/api/settings/playground".startswith(p) for p in server.AI_BLOCKED_WRITES)
    assert "/api/settings/playground".startswith(server.OWNER_ONLY_PREFIXES)
    assert sys.executable
