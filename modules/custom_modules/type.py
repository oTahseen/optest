import asyncio

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from utils import modules_help, prefix

BIRD_ANIMATION_FRAMES = [
    "𓅰",
    "𓅬",
    "𓅭",
    "𓅮",
    "𓅯",
]

FISH_ANIMATION_FRAMES = [
    "𓆝",
    "𓆟",
    "𓆞",
    "𓆝",
    "𓆟",
]

GOAT_ANIMATION_FRAMES = [
    "𓃖",
    "𓃗",
    "𓃘",
    "𓃙",
    "𓃚",
    "𓃛",
    "𓃜",
]


@Client.on_message(filters.command(["type", "typewriter"], prefix) & filters.me)
async def type_cmd(_, message: Message):
    text = message.text.split(maxsplit=1)[1]
    typed = ""
    typing_symbol = "▒"

    for char in text:
        await message.edit(typed + typing_symbol)
        await asyncio.sleep(0.1)
        typed += char
        await message.edit(typed)
        await asyncio.sleep(0.1)


@Client.on_message(filters.command(["bird"], prefix) & filters.me)
async def bird_cmd(client: Client, message: Message):
    try:
        for client in range(5):
            for frame in BIRD_ANIMATION_FRAMES:
                await message.edit(frame)
                await asyncio.sleep(0.5)
    except FloodWait as e:
        await asyncio.sleep(e.x)


@Client.on_message(filters.command(["fish"], prefix) & filters.me)
async def fish_cmd(client: Client, message: Message):
    try:
        for client in range(5):
            for frame in FISH_ANIMATION_FRAMES:
                await message.edit(frame)
                await asyncio.sleep(0.5)
    except FloodWait as e:
        await asyncio.sleep(e.x)


@Client.on_message(filters.command(["goat"], prefix) & filters.me)
async def goat_cmd(client: Client, message: Message):
    try:
        for client in range(5):
            for frame in GOAT_ANIMATION_FRAMES:
                await message.edit(frame)
                await asyncio.sleep(0.5)
    except FloodWait as e:
        await asyncio.sleep(e.x)


modules_help["type"] = {
    "type [text]": "Typing emulation. Don't use a lot of characters, you can receive a lot of floodwaits!",
    "bird": "Displays a bird hieroglyphic animation.",
    "fish": "Displays a fish animation using emojis.",
    "goat": "Displays a goat animation using emojis.",
}
