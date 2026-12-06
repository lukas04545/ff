import json

import discord

from core.config import Config, load_env
from core.storage import Store
from core.util import SAFE_MENTIONS, fmt_duration, parse_duration, render, user_pings
from modules.core_admin import module_class, parse_value


def test_parse_duration():
    assert parse_duration("90s") == 90
    assert parse_duration("1d2h30m") == 86400 + 7200 + 1800
    assert parse_duration("2w") == 14 * 86400
    assert parse_duration("15") == 900                    # bare number = minutes
    assert parse_duration("soon") is None and parse_duration("5x") is None and parse_duration("") is None
    assert fmt_duration(3725) == "1h 2m" and fmt_duration(30) == "30s" and fmt_duration(90000) == "1d 1h"


def test_render_is_safe():
    assert render("Hi {user} from {server}", user="<@1>", server="Lab") == "Hi <@1> from Lab"
    assert render("{unknown} {user}", user="x") == "{unknown} x"
    assert render("{broken", user="x") == "{broken"
    assert "@everyone" not in render("@everyone {x}", x="@here").replace("@​everyone", "")
    assert "@here" not in render("{x}", x="@here").replace("@​here", "")


def test_mentions_never_everyone_or_roles():
    assert SAFE_MENTIONS.everyone is False and SAFE_MENTIONS.roles is False
    assert user_pings(range(1, 20)).count("<@") == 5
    assert user_pings([3, 3, 4]) == "<@3> <@4>"


def test_storage_namespaces(tmp_path):
    store = Store(tmp_path / "x.db")
    a, b = store.ns("a"), store.ns("b")
    a.set("k", {"n": 1})
    b.set("k", 2)
    assert a.get("k") == {"n": 1} and b.get("k") == 2 and a.get("missing", 7) == 7
    assert a.update("count", lambda v: (v or 0) + 1) == 1 and a.update("count", lambda v: v + 1) == 2
    assert set(a.items()) == {"k", "count"}
    assert a.delete("k") and not a.delete("k")
    a.clear()
    assert a.items() == {} and b.get("k") == 2


def test_config_merges_defaults_and_saves(tmp_path, monkeypatch):
    for key in ("DISCORD_TOKEN", "BRIDGE_SECRET", "BRIDGE_PORT", "GUILD_ID"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text('DISCORD_TOKEN="abc"\n# comment\nBRIDGE_PORT=9000\nGUILD_ID=nope\n')
    (tmp_path / "config.json").write_text(json.dumps({"modules": {"levels": {"xp_min": 1, "enabled": False}}}))
    cfg = Config(tmp_path / "config.json")
    assert cfg.token == "abc" and cfg.bridge_port == 9000 and cfg.guild_id is None
    assert not cfg.enabled("levels") and cfg.enabled("fun")
    merged = cfg.module("levels", {"xp_min": 15, "xp_max": 25})
    assert merged == {"xp_min": 1, "xp_max": 25}
    cfg.set("levels", "xp_max", 30)
    assert json.loads((tmp_path / "config.json").read_text())["modules"]["levels"]["xp_max"] == 30
    assert load_env(tmp_path / "missing.env").get("DISCORD_TOKEN") is None


def test_parse_value_and_module_lookup():
    assert parse_value("123") == 123 and parse_value("true") is True and parse_value("[1, 2]") == [1, 2]
    assert parse_value("<#555>") == 555 and parse_value("<@&777>") == 777 and parse_value("hello") == "hello"
    assert module_class("levels").NAME == "levels" and module_class("core_admin").NAME == "core"


def test_example_config_matches_modules():
    from pathlib import Path

    from bot import MODULES
    example = json.loads((Path(__file__).resolve().parents[1] / "config.example.json").read_text())
    for name in MODULES:
        cls = module_class(name)
        assert cls is not None, name
        if name == "core_admin":
            continue
        assert name in example["modules"], name
        unknown = set(example["modules"][name]) - set(cls.DEFAULTS) - {"enabled"}
        assert not unknown, (name, unknown)
    assert discord.__version__


def test_only_one_copy_at_a_time(tmp_path):
    import os

    from core.instance import claim
    first = claim(tmp_path / "data")
    assert first is not None and (tmp_path / "data" / "playground.pid").read_text() == str(os.getpid())
    if os.name != "nt":                         # flock: a second lock on the same file fails, even in-process
        assert claim(tmp_path / "data") is None
    first.close()
    again = claim(tmp_path / "data")
    assert again is not None
    again.close()
