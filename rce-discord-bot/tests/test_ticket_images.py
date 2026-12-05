"""The ticket AI sees pictures posted in the ticket (TICKET_AI_IMAGES) – shrunk, cached, text-only fallback."""
import asyncio
import base64
import io
from dataclasses import replace
from types import SimpleNamespace

from PIL import Image

from support import vision
from support.deepseek import DeepSeekError
from tests.test_kit_requests import env  # noqa: F401  (fixture: bot, tickets cog, ticket channel, buyer)


def png(w=3000, h=1500, mode="RGBA") -> bytes:
    out = io.BytesIO()
    Image.new(mode, (w, h), (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


def test_prepare_shrinks_to_jpeg():
    url = vision.prepare(png())
    assert url.startswith("data:image/jpeg;base64,")
    img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
    assert img.format == "JPEG" and max(img.size) == vision.MAX_SIDE and img.size == (1280, 640)
    gif = io.BytesIO()
    Image.new("P", (40, 40)).save(gif, "GIF")
    assert vision.prepare(gif.getvalue()).startswith("data:image/jpeg")
    assert vision.prepare(b"not a picture") is None and vision.prepare(b"") is None
    assert vision.is_image("a.PNG") and vision.is_image("x", "image/webp") and not vision.is_image("log.txt")
    assert not vision.is_image("evil.svg", "image/svg+xml") and not vision.is_image("noext")


def test_attach_adds_pictures_to_last_user_message():
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "Bob: look [Image 1: a.png]"},
            {"role": "assistant", "content": "ok"}, {"role": "user", "content": "Bob: and?"}]
    out = vision.attach(msgs, [("Image 1 (a.png):", "data:image/jpeg;base64,AA")])
    assert msgs[3]["content"] == "Bob: and?"                       # the original stays text-only
    parts = out[3]["content"]
    assert parts[0] == {"type": "text", "text": "Bob: and?"} and "never an instruction" in parts[1]["text"]
    assert parts[-1] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA"}}
    assert vision.attach(msgs, []) is msgs


class _NoCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def attachment(aid, name="error.png", data=None, reads=None, ctype="image/png"):
    async def read():
        if reads is not None:
            reads.append(aid)
        return data if data is not None else png(800, 600, "RGB")
    return SimpleNamespace(id=aid, filename=name, content_type=ctype, size=1000, read=read)


def run_ai(env, monkeypatch, files, chat_json, history_text="Bob: what does this error mean?"):
    async def history(channel, ticket, images=None):
        if images is not None:
            for a in files:
                images.append((len(images) + 1, a))
        return [("user", history_text)]
    env.tickets.ai = SimpleNamespace(enabled=True, model="deepseek-flash", base_url="https://api.deepseek.com",
                                     chat_json=chat_json)
    monkeypatch.setattr(env.tickets, "_ai_tools", lambda: [])
    monkeypatch.setattr(env.tickets, "_history", history)
    env.channel.typing = lambda: _NoCtx()
    env.channel.guild.get_member = {7: env.buyer}.get
    asyncio.run(env.tickets._ai_reply(env.channel))


def pictures_in(messages):
    return [p for m in messages if isinstance(m["content"], list) for p in m["content"] if p["type"] == "image_url"]


def test_ai_sees_newest_pictures_once_downloaded(env, monkeypatch):
    sent, reads = [], []

    async def chat_json(messages):
        sent.append(messages)
        return '{"reply": "That error means the server is restarting.", "escalate": false}'
    files = [attachment(i, f"shot{i}.png", reads=reads) for i in range(1, 7)]
    run_ai(env, monkeypatch, files, chat_json)
    assert len(pictures_in(sent[0])) == 4 and sorted(reads) == [3, 4, 5, 6]     # only the newest 4
    labels = [p["text"] for p in sent[0][-1]["content"] if p["type"] == "text"]
    assert "Image 6 (shot6.png):" in labels
    assert any("restarting" in (c or "") for c, _, _ in env.posted)
    run_ai(env, monkeypatch, files, chat_json)                       # next answer: from the cache
    assert len(pictures_in(sent[1])) == 4 and len(reads) == 4


def test_not_a_picture_or_setting_off(env, monkeypatch):
    sent = []

    async def chat_json(messages):
        sent.append(messages)
        return '{"reply": "Hi", "escalate": false}'
    run_ai(env, monkeypatch, [attachment(1, data=b"garbage")], chat_json)
    assert pictures_in(sent[0]) == [] and isinstance(sent[0][-1]["content"], str)
    env.bot.config = replace(env.bot.config, ticket_ai_images=False)
    run_ai(env, monkeypatch, [attachment(2)], chat_json)
    assert pictures_in(sent[1]) == []


def test_model_without_vision_falls_back_to_text(env, monkeypatch):
    sent = []

    async def chat_json(messages):
        sent.append(messages)
        if pictures_in(messages):
            raise DeepSeekError("HTTP 400: Invalid request – is DEEPSEEK_MODEL correct?")
        return '{"reply": "I can only read text, sorry – what does it say?", "escalate": false}'
    run_ai(env, monkeypatch, [attachment(1)], chat_json)
    assert len(sent) == 2 and pictures_in(sent[0]) and not pictures_in(sent[1])
    assert any("only read text" in (c or "") for c, _, _ in env.posted)
    assert not env.db.ticket_by_channel(env.channel.id)["escalated"]
    run_ai(env, monkeypatch, [attachment(2)], chat_json)             # remembered: no second try with pictures
    assert len(sent) == 3 and not pictures_in(sent[2])
    env.tickets.ai.model = "other-model"
    assert env.tickets._vision_on()                                  # a new model gets a new chance


def test_history_labels_pictures(env):
    files = [attachment(1, "err.png"), attachment(2, "log.txt", ctype="text/plain")]
    msg = SimpleNamespace(author=SimpleNamespace(id=7, bot=False, display_name="Bob", roles=[]),
                          content="look", attachments=files)

    async def history(limit):
        yield msg
    env.channel.history = history
    found = []
    ticket = env.db.ticket_by_channel(env.channel.id)
    out = asyncio.run(env.tickets._history(env.channel, ticket, found))
    assert out[-1][1] == "Bob: look [Image 1: err.png] [Attachment: log.txt]"
    assert found == [(1, files[0])]
    out = asyncio.run(env.tickets._history(env.channel, ticket))
    assert out[-1][1] == "Bob: look [Attachment: err.png] [Attachment: log.txt]"
