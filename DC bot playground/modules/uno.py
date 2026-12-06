"""Uno for 2–6 players: a lobby (join / start), your hand in a private menu, skip / reverse / +2 / wild / wild +4."""
from __future__ import annotations

import random

import discord
from discord import app_commands

from core.module import Module
from core.util import NO_MENTIONS

COLORS = {"R": "🟥 Red", "G": "🟩 Green", "B": "🟦 Blue", "Y": "🟨 Yellow"}
ACTIONS = ("skip", "rev", "+2")


def new_deck(rng: random.Random) -> list[str]:
    deck = []
    for c in COLORS:
        deck.append(f"{c}0")
        for value in [str(n) for n in range(1, 10)] + list(ACTIONS):
            deck += [f"{c}{value}"] * 2
    deck += ["W"] * 4 + ["W+4"] * 4
    rng.shuffle(deck)
    return deck


def card_name(card: str) -> str:
    if card == "W":
        return "🌈 Wild"
    if card == "W+4":
        return "🌈 Wild +4"
    value = {"skip": "Skip", "rev": "Reverse"}.get(card[1:], card[1:])
    return f"{COLORS[card[0]].split()[0]} {value}"


class UnoGame:
    def __init__(self, players: list[int], rng: random.Random | None = None):
        if not 2 <= len(players) <= 6:
            raise ValueError("Uno needs 2–6 players.")
        self.rng = rng or random.Random()
        self.players = list(players)
        self.deck = new_deck(self.rng)
        self.hands = {p: [self.deck.pop() for _ in range(7)] for p in self.players}
        first = self.deck.pop()
        while first.startswith("W"):          # start with a coloured card
            self.deck.insert(0, first)
            first = self.deck.pop()
        self.discard = [first]
        self.color = first[0]
        self.turn, self.direction, self.winner = 0, 1, None

    @property
    def top(self) -> str:
        return self.discard[-1]

    @property
    def current(self) -> int:
        return self.players[self.turn]

    def _next(self, steps: int = 1) -> None:
        self.turn = (self.turn + self.direction * steps) % len(self.players)

    def _draw_cards(self, player: int, n: int) -> list[str]:
        cards = []
        for _ in range(n):
            if not self.deck:
                keep = self.discard.pop()
                self.deck = self.discard
                self.rng.shuffle(self.deck)
                self.discard = [keep]
            if self.deck:
                cards.append(self.deck.pop())
        self.hands[player] += cards
        return cards

    def playable(self, card: str) -> bool:
        if card.startswith("W"):
            return True
        top_value = self.top[1:] if not self.top.startswith("W") else None
        return card[0] == self.color or card[1:] == top_value

    def play(self, player: int, card: str, color: str | None = None) -> str:
        if self.winner is not None:
            raise ValueError("The game is over.")
        if player != self.current:
            raise ValueError("It's not your turn.")
        if card not in self.hands[player]:
            raise ValueError("You don't have that card.")
        if not self.playable(card):
            raise ValueError("You can't play that card now.")
        if card.startswith("W") and color not in COLORS:
            raise ValueError("Pick a colour for the wild card.")
        self.hands[player].remove(card)
        self.discard.append(card)
        self.color = color if card.startswith("W") else card[0]
        note = f"played {card_name(card)}" + (f" and chose {COLORS[color]}" if card.startswith("W") else "")
        if not self.hands[player]:
            self.winner = player
            return note
        value = card[1:]
        if value == "rev":
            self.direction *= -1
            if len(self.players) == 2:
                self._next()               # with two players reverse works like skip
        elif value == "skip":
            self._next()
        elif value in ("+2", "+4"):
            self._next()
            n = 2 if value == "+2" else 4
            self._draw_cards(self.current, n)
            note += f" – <@{self.current}> draws {n} and is skipped"
        self._next()
        return note

    def draw(self, player: int) -> str:
        if player != self.current or self.winner is not None:
            raise ValueError("It's not your turn.")
        card = self._draw_cards(player, 1)
        self._next()
        return f"drew a card ({card_name(card[0])} – only you see this)" if card else "could not draw"


class HandView(discord.ui.View):
    def __init__(self, cog: "Uno", channel_id: int, user_id: int):
        super().__init__(timeout=120)
        self.cog, self.channel_id, self.user_id = cog, channel_id, user_id
        game = cog.games[channel_id]["game"]
        options = []
        for card in sorted(set(game.hands[user_id])):
            if not game.playable(card):
                continue
            if card.startswith("W"):
                options += [discord.SelectOption(label=f"{card_name(card)} → {COLORS[c]}", value=f"{card}|{c}")
                            for c in COLORS]
            else:
                options.append(discord.SelectOption(label=card_name(card), value=card))
        if options and user_id == game.current:
            select = discord.ui.Select(placeholder="Play a card", options=options[:25])
            select.callback = self.on_play
            self.add_item(select)
            self.select = select

    async def on_play(self, interaction: discord.Interaction):
        card, _, color = self.select.values[0].partition("|")
        await self.cog.move(interaction, self.channel_id, lambda g: g.play(self.user_id, card, color or None))

    @discord.ui.button(label="Draw a card", emoji="🃏", style=discord.ButtonStyle.secondary)
    async def draw(self, interaction: discord.Interaction, button):
        await self.cog.move(interaction, self.channel_id, lambda g: g.draw(self.user_id))


class TableView(discord.ui.View):
    def __init__(self, cog: "Uno", channel_id: int):
        super().__init__(timeout=None)
        self.cog, self.channel_id = cog, channel_id

    @discord.ui.button(label="Join", emoji="➕", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, button):
        await self.cog.join(interaction, self.channel_id)

    @discord.ui.button(label="Start", emoji="▶️", style=discord.ButtonStyle.primary)
    async def start(self, interaction: discord.Interaction, button):
        await self.cog.begin(interaction, self.channel_id)

    @discord.ui.button(label="My hand", emoji="🂠", style=discord.ButtonStyle.secondary)
    async def hand(self, interaction: discord.Interaction, button):
        await self.cog.show_hand(interaction, self.channel_id)


class Uno(Module):
    NAME = "uno"
    DESCRIPTION = "Uno for 2–6 players."
    DEFAULTS = {}

    def __init__(self, bot):
        super().__init__(bot)
        self.games: dict[int, dict] = {}       # channel -> {"host", "players", "game", "message"}

    def table(self, channel_id: int, note: str = "") -> str:
        state = self.games[channel_id]
        game: UnoGame | None = state["game"]
        if game is None:
            return (f"🃏 **Uno** – lobby ({len(state['players'])}/6)\n"
                    + ", ".join(f"<@{p}>" for p in state["players"])
                    + "\nPress **Join**, then the host presses **Start**.")
        lines = [f"{'➡️' if p == game.current and game.winner is None else '▫️'} <@{p}> – {len(game.hands[p])} cards"
                 for p in game.players]
        top = f"Top card: **{card_name(game.top)}**" + (f" (colour: {COLORS[game.color]})"
                                                        if game.top.startswith("W") else "")
        head = f"🏆 <@{game.winner}> wins!" if game.winner is not None else top
        return f"🃏 **Uno**\n{head}\n" + "\n".join(lines) + (f"\n> {note}" if note else "")

    @app_commands.command(description="Open an Uno table in this channel")
    @app_commands.guild_only()
    async def uno(self, interaction: discord.Interaction):
        if interaction.channel_id in self.games and (self.games[interaction.channel_id]["game"] is None
                                                     or self.games[interaction.channel_id]["game"].winner is None):
            return await interaction.response.send_message("A game is already running here.", ephemeral=True)
        self.games[interaction.channel_id] = {"host": interaction.user.id, "players": [interaction.user.id],
                                              "game": None}
        await interaction.response.send_message(self.table(interaction.channel_id),
                                                view=TableView(self, interaction.channel_id),
                                                allowed_mentions=NO_MENTIONS)
        self.games[interaction.channel_id]["message"] = await interaction.original_response()

    async def join(self, interaction, channel_id):
        state = self.games.get(channel_id)
        if state is None or state["game"] is not None:
            return await interaction.response.send_message("The game already started.", ephemeral=True)
        if interaction.user.id in state["players"]:
            state["players"].remove(interaction.user.id)
        elif len(state["players"]) >= 6:
            return await interaction.response.send_message("The table is full.", ephemeral=True)
        else:
            state["players"].append(interaction.user.id)
        await interaction.response.edit_message(content=self.table(channel_id), allowed_mentions=NO_MENTIONS)

    async def begin(self, interaction, channel_id):
        state = self.games.get(channel_id)
        if state is None or state["game"] is not None:
            return await interaction.response.send_message("Already started.", ephemeral=True)
        if interaction.user.id != state["host"]:
            return await interaction.response.send_message("Only the host can start.", ephemeral=True)
        try:
            state["game"] = UnoGame(state["players"])
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        await interaction.response.edit_message(content=self.table(channel_id, "The game started – press "
                                                                               "**My hand** to see your cards."),
                                                allowed_mentions=NO_MENTIONS)

    async def show_hand(self, interaction, channel_id):
        state = self.games.get(channel_id)
        game = state and state["game"]
        if not game or interaction.user.id not in game.players:
            return await interaction.response.send_message("You are not playing.", ephemeral=True)
        hand = ", ".join(card_name(c) for c in sorted(game.hands[interaction.user.id]))
        turn = "**Your turn!**" if game.current == interaction.user.id else "Wait for your turn."
        await interaction.response.send_message(f"Your cards: {hand}\n{turn}", ephemeral=True,
                                                view=HandView(self, channel_id, interaction.user.id))

    async def move(self, interaction, channel_id, action):
        state = self.games.get(channel_id)
        if not state or not state["game"]:
            return await interaction.response.send_message("No game here.", ephemeral=True)
        game: UnoGame = state["game"]
        try:
            note = action(game)
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        public = note if not note.startswith("drew a card") else "drew a card"
        await interaction.response.edit_message(content=f"✅ You {note}.", view=None)
        try:
            await state["message"].edit(content=self.table(channel_id, f"{interaction.user.display_name} {public}"),
                                        view=None if game.winner is not None else TableView(self, channel_id),
                                        allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            pass
        if game.winner is not None:
            del self.games[channel_id]


async def setup(bot):
    await bot.add_cog(Uno(bot))
