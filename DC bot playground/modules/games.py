"""Games: Tic Tac Toe, Connect Four, Rock Paper Scissors, Duel, Guess the number, Quiz and a counting channel.
Winners of guess-the-number and quiz get coins when the economy module is on."""
from __future__ import annotations

import asyncio
import random

import discord
from discord import app_commands
from discord.ext import commands

from core.module import Module
from core.util import NO_MENTIONS

# ------------------------------------------------------------ pure game logic (tested)
LINES = [(0, 1, 2), (3, 4, 5), (6, 7, 8), (0, 3, 6), (1, 4, 7), (2, 5, 8), (0, 4, 8), (2, 4, 6)]


def ttt_winner(board: list[int]) -> int:
    """1 or 2 = that player won, -1 = draw, 0 = still running."""
    for a, b, c in LINES:
        if board[a] and board[a] == board[b] == board[c]:
            return board[a]
    return -1 if all(board) else 0


ROWS, COLS = 6, 7


def c4_drop(board: list[list[int]], col: int, player: int) -> int | None:
    """Drops a piece; returns the row it landed in (None = column full)."""
    for row in range(ROWS - 1, -1, -1):
        if board[row][col] == 0:
            board[row][col] = player
            return row
    return None


def c4_winner(board: list[list[int]]) -> int:
    for r in range(ROWS):
        for c in range(COLS):
            p = board[r][c]
            if not p:
                continue
            for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
                if all(0 <= r + dr * k < ROWS and 0 <= c + dc * k < COLS and board[r + dr * k][c + dc * k] == p
                       for k in range(4)):
                    return p
    return -1 if all(board[0]) else 0


RPS = {"rock": "🪨", "paper": "📄", "scissors": "✂️"}
BEATS = {"rock": "scissors", "paper": "rock", "scissors": "paper"}


def rps_result(a: str, b: str) -> int:
    """1 = a wins, 2 = b wins, 0 = draw."""
    return 0 if a == b else (1 if BEATS[a] == b else 2)


DEFAULT_QUIZ = [
    {"q": "What is the largest planet in our solar system?", "answers": ["Earth", "Jupiter", "Saturn", "Neptune"],
     "correct": 1},
    {"q": "How many continents are there?", "answers": ["5", "6", "7", "8"], "correct": 2},
    {"q": "Which element has the symbol O?", "answers": ["Gold", "Osmium", "Oxygen", "Iron"], "correct": 2},
    {"q": "What is 12 × 12?", "answers": ["124", "144", "132", "148"], "correct": 1},
    {"q": "Which ocean is the largest?", "answers": ["Atlantic", "Indian", "Arctic", "Pacific"], "correct": 3},
]


def reward(bot, guild_id: int, user_id: int, amount: int) -> str:
    eco = bot.get_cog("Economy")
    if eco is None or amount <= 0:
        return ""
    eco.wallets.add(guild_id, user_id, amount)
    return f" (+{amount} {eco.get('currency')})"


# ------------------------------------------------------------ Tic Tac Toe
class TTTButton(discord.ui.Button):
    def __init__(self, index: int):
        super().__init__(label="​", style=discord.ButtonStyle.secondary, row=index // 3)
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        await self.view.play(interaction, self)


class TicTacToe(discord.ui.View):
    def __init__(self, p1: discord.Member, p2: discord.Member):
        super().__init__(timeout=300)
        self.players, self.turn, self.board = [p1, p2], 0, [0] * 9
        for i in range(9):
            self.add_item(TTTButton(i))

    def text(self, note: str = "") -> str:
        return (f"❌ {self.players[0].mention} vs ⭕ {self.players[1].mention}\n"
                + (note or f"Turn: {self.players[self.turn].mention}"))

    async def play(self, interaction: discord.Interaction, button: TTTButton):
        if interaction.user.id != self.players[self.turn].id:
            return await interaction.response.send_message("Not your turn.", ephemeral=True)
        if self.board[button.index]:
            return await interaction.response.send_message("Taken.", ephemeral=True)
        self.board[button.index] = self.turn + 1
        button.label, button.disabled = ("❌", True) if self.turn == 0 else ("⭕", True)
        button.style = discord.ButtonStyle.danger if self.turn == 0 else discord.ButtonStyle.primary
        result = ttt_winner(self.board)
        if result:
            for child in self.children:
                child.disabled = True
            self.stop()
            note = "🤝 Draw!" if result == -1 else f"🏆 {self.players[result - 1].mention} wins!"
            return await interaction.response.edit_message(content=self.text(note), view=self,
                                                           allowed_mentions=NO_MENTIONS)
        self.turn = 1 - self.turn
        await interaction.response.edit_message(content=self.text(), view=self, allowed_mentions=NO_MENTIONS)


# ------------------------------------------------------------ Connect Four
class C4Button(discord.ui.Button):
    def __init__(self, col: int):
        super().__init__(label=str(col + 1), style=discord.ButtonStyle.secondary, row=0 if col < 4 else 1)
        self.col = col

    async def callback(self, interaction: discord.Interaction):
        await self.view.play(interaction, self.col)


class ConnectFour(discord.ui.View):
    PIECES = ["⚫", "🔴", "🟡"]

    def __init__(self, p1: discord.Member, p2: discord.Member):
        super().__init__(timeout=600)
        self.players, self.turn = [p1, p2], 0
        self.board = [[0] * COLS for _ in range(ROWS)]
        for c in range(COLS):
            self.add_item(C4Button(c))

    def text(self, note: str = "") -> str:
        grid = "\n".join("".join(self.PIECES[v] for v in row) for row in self.board)
        return (f"🔴 {self.players[0].mention} vs 🟡 {self.players[1].mention}\n{grid}\n"
                + "".join(f"{i}⃣" for i in range(1, 8)) + "\n"
                + (note or f"Turn: {self.PIECES[self.turn + 1]} {self.players[self.turn].mention}"))

    async def play(self, interaction: discord.Interaction, col: int):
        if interaction.user.id != self.players[self.turn].id:
            return await interaction.response.send_message("Not your turn.", ephemeral=True)
        if c4_drop(self.board, col, self.turn + 1) is None:
            return await interaction.response.send_message("That column is full.", ephemeral=True)
        result = c4_winner(self.board)
        if result:
            for child in self.children:
                child.disabled = True
            self.stop()
            note = "🤝 Draw!" if result == -1 else f"🏆 {self.players[result - 1].mention} wins!"
            return await interaction.response.edit_message(content=self.text(note), view=self,
                                                           allowed_mentions=NO_MENTIONS)
        self.turn = 1 - self.turn
        await interaction.response.edit_message(content=self.text(), view=self, allowed_mentions=NO_MENTIONS)


# ------------------------------------------------------------ Rock Paper Scissors
class RPSView(discord.ui.View):
    def __init__(self, p1: discord.Member, p2: discord.Member | None):
        super().__init__(timeout=120)
        self.p1, self.p2, self.picks = p1, p2, {}
        for name, emoji in RPS.items():
            button = discord.ui.Button(emoji=emoji, label=name.title(), style=discord.ButtonStyle.secondary)
            button.callback = self._make(name)
            self.add_item(button)

    def _make(self, choice: str):
        async def cb(interaction: discord.Interaction):
            allowed = {self.p1.id} | ({self.p2.id} if self.p2 else set())
            if interaction.user.id not in allowed:
                return await interaction.response.send_message("This is not your game.", ephemeral=True)
            if interaction.user.id in self.picks:
                return await interaction.response.send_message("You already picked.", ephemeral=True)
            self.picks[interaction.user.id] = choice
            if self.p2 is None:
                self.picks[0] = random.choice(list(RPS))
            second = self.p2.id if self.p2 else 0
            if self.p1.id in self.picks and second in self.picks:
                a, b = self.picks[self.p1.id], self.picks[second]
                r = rps_result(a, b)
                name2 = self.p2.mention if self.p2 else "the bot"
                outcome = "🤝 Draw!" if r == 0 else f"🏆 {self.p1.mention if r == 1 else name2} wins!"
                self.stop()
                return await interaction.response.edit_message(
                    content=f"{self.p1.mention} {RPS[a]} vs {RPS[b]} {name2}\n{outcome}", view=None,
                    allowed_mentions=NO_MENTIONS)
            await interaction.response.send_message(f"You picked {RPS[choice]} – waiting for the other player.",
                                                    ephemeral=True)
        return cb


# ------------------------------------------------------------ Duel
class DuelView(discord.ui.View):
    def __init__(self, p1: discord.Member, p2: discord.Member):
        super().__init__(timeout=300)
        self.players, self.hp, self.guard, self.turn = [p1, p2], [100, 100], [False, False], 0
        self.log = "The duel begins!"

    def text(self) -> str:
        bars = "\n".join(f"{p.mention}: {'❤️' * (hp // 20)}{'🖤' * (5 - hp // 20)} {hp} HP"
                         for p, hp in zip(self.players, self.hp, strict=True))
        return f"⚔️ **Duel**\n{bars}\n> {self.log}\nTurn: {self.players[self.turn].mention}"

    async def _act(self, interaction: discord.Interaction, action: str):
        me = self.turn
        if interaction.user.id != self.players[me].id:
            return await interaction.response.send_message("Not your turn.", ephemeral=True)
        foe = 1 - me
        name = self.players[me].display_name
        if action == "attack":
            dmg = random.randint(10, 25) if random.random() > 0.1 else 0
            if self.guard[foe]:
                dmg //= 2
            self.hp[foe] = max(0, self.hp[foe] - dmg)
            self.log = f"{name} attacks for {dmg} damage!" if dmg else f"{name} misses!"
        elif action == "heal":
            heal = random.randint(10, 20)
            self.hp[me] = min(100, self.hp[me] + heal)
            self.log = f"{name} heals {heal} HP."
        else:
            self.log = f"{name} raises their guard."
        self.guard[me] = action == "guard"
        self.guard[foe] = False if action == "attack" else self.guard[foe]
        if self.hp[foe] == 0:
            self.stop()
            return await interaction.response.edit_message(
                content=self.text().rsplit("\nTurn:", 1)[0] + f"\n🏆 {self.players[me].mention} wins the duel!",
                view=None, allowed_mentions=NO_MENTIONS)
        self.turn = foe
        await interaction.response.edit_message(content=self.text(), view=self, allowed_mentions=NO_MENTIONS)

    @discord.ui.button(label="Attack", emoji="🗡️", style=discord.ButtonStyle.danger)
    async def attack(self, interaction, button):
        await self._act(interaction, "attack")

    @discord.ui.button(label="Guard", emoji="🛡️", style=discord.ButtonStyle.secondary)
    async def guard_btn(self, interaction, button):
        await self._act(interaction, "guard")

    @discord.ui.button(label="Heal", emoji="🧪", style=discord.ButtonStyle.success)
    async def heal(self, interaction, button):
        await self._act(interaction, "heal")


# ------------------------------------------------------------ Quiz
class QuizView(discord.ui.View):
    def __init__(self, question: dict):
        super().__init__(timeout=None)
        self.q, self.answers = question, {}
        for i, text in enumerate(question["answers"][:5]):
            button = discord.ui.Button(label=str(text)[:80], style=discord.ButtonStyle.primary)
            button.callback = self._make(i)
            self.add_item(button)

    def _make(self, index: int):
        async def cb(interaction: discord.Interaction):
            if interaction.user.id in self.answers:
                return await interaction.response.send_message("You already answered.", ephemeral=True)
            self.answers[interaction.user.id] = index
            await interaction.response.send_message("Answer saved!", ephemeral=True)
        return cb


class Games(Module):
    NAME = "games"
    DESCRIPTION = "Tic Tac Toe, Connect Four, RPS, Duel, Guess the number, Quiz, counting."
    DEFAULTS = {
        "counting_channel": 0,
        "guess_reward": 50,
        "quiz_reward": 25,
        "quiz_seconds": 20,
        "quiz_questions": [],          # [{"q": "...", "answers": ["a", "b", "c"], "correct": 0}] (empty = built-in)
    }

    def __init__(self, bot):
        super().__init__(bot)
        self.guess: dict[int, dict] = {}      # channel id -> {"number", "max", "tries"}

    async def _opponent(self, interaction, member: discord.Member) -> bool:
        if member.bot or member.id == interaction.user.id:
            await interaction.response.send_message("Pick another member (not yourself or a bot).", ephemeral=True)
            return False
        return True

    play = app_commands.Group(name="play", description="Games", guild_only=True)

    @play.command(name="tictactoe", description="Tic Tac Toe against a member")
    async def tictactoe(self, interaction: discord.Interaction, opponent: discord.Member):
        if await self._opponent(interaction, opponent):
            view = TicTacToe(interaction.user, opponent)
            await interaction.response.send_message(view.text(), view=view,
                                                    allowed_mentions=discord.AllowedMentions(users=[opponent]))

    @play.command(name="connect4", description="Connect Four against a member")
    async def connect4(self, interaction: discord.Interaction, opponent: discord.Member):
        if await self._opponent(interaction, opponent):
            view = ConnectFour(interaction.user, opponent)
            await interaction.response.send_message(view.text(), view=view,
                                                    allowed_mentions=discord.AllowedMentions(users=[opponent]))

    @play.command(name="rps", description="Rock Paper Scissors against a member or the bot")
    async def rps(self, interaction: discord.Interaction, opponent: discord.Member | None = None):
        if opponent is not None and not await self._opponent(interaction, opponent):
            return
        await interaction.response.send_message(
            f"✊ {interaction.user.mention} vs {opponent.mention if opponent else 'the bot'} – pick!",
            view=RPSView(interaction.user, opponent),
            allowed_mentions=discord.AllowedMentions(users=[opponent] if opponent else []))

    @play.command(name="duel", description="A turn-based duel against a member")
    async def duel(self, interaction: discord.Interaction, opponent: discord.Member):
        if await self._opponent(interaction, opponent):
            view = DuelView(interaction.user, opponent)
            await interaction.response.send_message(view.text(), view=view,
                                                    allowed_mentions=discord.AllowedMentions(users=[opponent]))

    @play.command(name="guess", description="Start guess-the-number in this channel")
    async def guess_start(self, interaction: discord.Interaction, maximum: app_commands.Range[int, 10, 100000] = 100):
        if interaction.channel_id in self.guess:
            return await interaction.response.send_message("A game is already running here.", ephemeral=True)
        self.guess[interaction.channel_id] = {"number": random.randint(1, maximum), "max": maximum, "tries": 0}
        await interaction.response.send_message(f"🔢 I'm thinking of a number between 1 and {maximum}. "
                                                f"Type your guesses in the chat!")

    @play.command(name="quiz", description="A quiz question for everyone")
    async def quiz(self, interaction: discord.Interaction):
        questions = self.get("quiz_questions") or DEFAULT_QUIZ
        q = random.choice(questions)
        seconds = int(self.get("quiz_seconds"))
        view = QuizView(q)
        await interaction.response.send_message(f"❓ **{q['q']}**\nYou have {seconds} seconds!", view=view)
        await asyncio.sleep(seconds)
        view.stop()
        right = [uid for uid, a in view.answers.items() if a == int(q["correct"])]
        bonus = "".join(reward(self.bot, interaction.guild_id, uid, int(self.get("quiz_reward"))) for uid in right)
        text = (f"✅ The answer was **{q['answers'][int(q['correct'])]}**. "
                + (f"Right: {', '.join(f'<@{u}>' for u in right[:20])}" if right else "Nobody got it."))
        await interaction.edit_original_response(content=f"❓ **{q['q']}**\n{text}"
                                                 + (" · winners got coins" if bonus else ""), view=None,
                                                 allowed_mentions=NO_MENTIONS)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        content = message.content.strip()
        game = self.guess.get(message.channel.id)
        if game and content.isdigit():
            n = int(content)
            game["tries"] += 1
            if n == game["number"]:
                del self.guess[message.channel.id]
                bonus = reward(self.bot, message.guild.id, message.author.id, int(self.get("guess_reward")))
                await message.reply(f"🎉 Correct! It was **{n}** – found after {game['tries']} guesses{bonus}.",
                                    allowed_mentions=NO_MENTIONS)
            else:
                await message.add_reaction("⬆️" if n < game["number"] else "⬇️")
            return
        if message.channel.id == int(self.get("counting_channel") or 0):
            await self.count(message, content)

    async def count(self, message: discord.Message, content: str) -> None:
        state = self.data.get(f"count:{message.channel.id}", {"n": 0, "last": 0, "best": 0})
        if not content.isdigit():
            return
        if int(content) == state["n"] + 1 and message.author.id != state["last"]:
            state.update(n=state["n"] + 1, last=message.author.id, best=max(state["best"], state["n"] + 1))
            self.data.set(f"count:{message.channel.id}", state)
            await message.add_reaction("✅")
        else:
            why = "You can't count twice in a row" if message.author.id == state["last"] else \
                f"The next number was **{state['n'] + 1}**"
            self.data.set(f"count:{message.channel.id}", {"n": 0, "last": 0, "best": state["best"]})
            await message.add_reaction("❌")
            await message.reply(f"{why}. Back to **1**! (Record: {state['best']})", allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Games(bot))
