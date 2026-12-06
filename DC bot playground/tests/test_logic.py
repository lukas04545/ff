import random
from datetime import date
from types import SimpleNamespace

from core.storage import Store
from modules.birthdays import next_birthday
from modules.economy import Wallets
from modules.faq import best_match
from modules.games import c4_drop, c4_winner, rps_result, ttt_winner
from modules.giveaways import pick_winners
from modules.invites import used_invite
from modules.levels import level_info, total_for_level, xp_for_level
from modules.moderation import RateTracker, escalation, find_violation
from modules.polls import tally
from modules.roles import nickname_with_prefix
from modules.uno import UnoGame, new_deck


def test_automod_rules():
    cfg = {"block_scam_links": True, "block_invites": True, "blocked_words": ["badword"], "max_mentions": 3,
           "blocked_domains": ["evil.com"]}
    assert find_violation("free nitro at https://discord-gift.ru/abc", cfg) == "scam link"
    assert find_violation("join discord.gg/abc", cfg) == "invite link"
    assert find_violation("see https://www.evil.com/x", cfg) == "blocked link"
    assert find_violation("you BADWORD", cfg) == "blocked word"
    assert find_violation("badwording is fine", cfg) is None
    assert find_violation("hi", cfg, mention_count=4) == "mass mention"
    assert find_violation("https://discord.com/channels/1/2", cfg) is None
    assert find_violation("join discord.gg/abc", {"block_invites": False}) is None


def test_warn_escalation_and_spam():
    actions = {"3": "timeout:1h", "5": "kick"}
    assert escalation(3, actions) == "timeout:1h" and escalation(4, actions) is None
    t = RateTracker()
    assert not any(t.hit("u", 3, 5, now=n) for n in (0, 1))
    assert t.hit("u", 3, 5, now=2)
    assert not t.hit("v", 3, 5, now=100) and not t.hit("u", 3, 5, now=100)


def test_levels():
    assert xp_for_level(0) == 100 and level_info(0) == (0, 0, 100)
    assert level_info(100) == (1, 0, 155) and level_info(254) == (1, 154, 155)
    assert level_info(total_for_level(10))[0] == 10


def test_wallets():
    w = Wallets(Store().ns("economy"))
    w.add(1, 10, 100)
    assert w.transfer(1, 10, 20, 40) and w.get(1, 10) == 60 and w.get(1, 20) == 40
    assert not w.transfer(1, 10, 20, 1000) and not w.transfer(1, 10, 10, 5) and not w.take(1, 10, 0)
    assert w.add(1, 30, -50) == 0
    assert w.top(1) == [(10, 60), (20, 40)]


def test_giveaway_and_poll():
    winners = pick_winners([1, 2, 2, 3, 4], 2, random.Random(1))
    assert len(winners) == 2 and len(set(winners)) == 2
    assert pick_winners([1, 2], 5) and len(pick_winners([1, 2], 5)) == 2
    assert pick_winners([1, 2], 1, exclude={1}) == [2]
    assert tally({"options": ["a", "b"], "votes": {"1": 0, "2": 1, "3": 1, "4": 9}}) == [1, 2]


def test_board_games():
    assert ttt_winner([1, 1, 1, 0, 2, 2, 0, 0, 0]) == 1
    assert ttt_winner([1, 2, 1, 1, 2, 2, 2, 1, 1]) == -1 and ttt_winner([0] * 9) == 0
    board = [[0] * 7 for _ in range(6)]
    for _ in range(3):
        c4_drop(board, 0, 1)
    assert c4_winner(board) == 0
    c4_drop(board, 0, 1)
    assert c4_winner(board) == 1
    full = [[0] * 7 for _ in range(6)]
    for _ in range(6):
        assert c4_drop(full, 3, 2) is not None
    assert c4_drop(full, 3, 2) is None
    assert rps_result("rock", "scissors") == 1 and rps_result("rock", "paper") == 2 and rps_result("rock", "rock") == 0


def test_uno_rules():
    assert len(new_deck(random.Random(0))) == 108
    game = UnoGame([1, 2, 3], rng=random.Random(5))
    assert all(len(h) == 7 for h in game.hands.values()) and not game.top.startswith("W")
    player = game.current
    playable = [c for c in game.hands[player] if game.playable(c) and not c.startswith("W")]
    if playable:
        game.play(player, playable[0])
    else:
        game.draw(player)
    assert game.current != player or len(game.players) == 1
    try:
        game.play(player, game.hands[player][0])
        raise AssertionError("played out of turn")
    except ValueError:
        pass
    # wild +4 makes the next player draw 4 and skips them
    g = UnoGame([1, 2], rng=random.Random(2))
    g.hands[1] = ["W+4", "R1"]
    before = len(g.hands[2])
    g.turn = 0
    g.play(1, "W+4", "G")
    assert g.color == "G" and len(g.hands[2]) == before + 4 and g.current == 1
    g.hands[1] = ["G5"]
    g.play(1, "G5")
    assert g.winner == 1


def test_invites_faq_birthdays_nicknames():
    assert used_invite({"a": 1, "b": 2}, {"a": 2, "b": 2}) == "a"
    assert used_invite({"a": 1, "b": 0}, {"a": 1}) == "b"
    assert used_invite({"a": 1}, {"a": 1}) is None
    entries = [{"question": "How do I join the server?", "answer": "IP…", "keywords": ["join", "server"]},
               {"question": "Is there a wipe?", "answer": "Fridays", "keywords": ["wipe"]}]
    assert best_match("when is the next wipe?", entries)["answer"] == "Fridays"
    assert best_match("how can I join your server?", entries)["answer"] == "IP…"
    assert best_match("I like pizza", entries) is None
    assert next_birthday(2, 29, date(2027, 1, 1)) == date(2027, 2, 28)
    assert next_birthday(1, 1, date(2026, 6, 1)) == date(2027, 1, 1)
    assert nickname_with_prefix("[Mod] Anna", "[Admin] ", ["[Mod] ", "[Admin] "]) == "[Admin] Anna"
    assert nickname_with_prefix("[Mod] Anna", "", ["[Mod] "]) == "Anna"
    assert SimpleNamespace
