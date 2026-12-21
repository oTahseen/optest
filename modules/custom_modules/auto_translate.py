import json
from urllib.parse import quote

import aiohttp
from pyrogram import Client, filters
from pyrogram.filters import create
from pyrogram.types import Message

from utils import modules_help, prefix
from utils.db import db


async def google_translate(query, source_lang="auto", target_lang="en"):
    url = "https://translate-pa.googleapis.com/v1/translateHtml"
    payload = json.dumps([[[query], source_lang, target_lang], "te_lib"])
    headers = {
        "Content-Type": "application/json+protobuf",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
        "Referer": "https://translate.google.com/",
        "x-goog-api-key": "AIzaSyATBXajvzQLTDHEQbcpq0Ihe0vWDHmO520",
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(url, data=payload, headers=headers) as response:
            if response.status == 200:
                data = json.loads(await response.text(encoding="utf-8"))
                return "".join(data[0])
            else:
                raise Exception(f"Failed to fetch translation ({response.status}): {(await response.text())[:200]}")


def auto_translate_filter(_, __, message: Message):
    lang_code = db.get("custom.translate", str(message.chat.id), None)
    text = message.text or message.caption
    return bool(lang_code) and bool(text) and not text.startswith(prefix)


auto_translate_filter = create(auto_translate_filter)


@Client.on_message(filters.command(["setlang"], prefix))
async def set_language(_, message: Message):
    if len(message.command) < 2:
        await message.edit(
            f"<b>Usage:</b> <code>{prefix}setlang [language_code]</code>\n\n",
        )
        return

    lang_code = message.text.split(maxsplit=1)[1].lower()
    db.set("custom.translate", str(message.chat.id), lang_code)
    await message.edit(f"<b>Language has been set to</b> <code>[{lang_code}]</code>.")


@Client.on_message(filters.command(["lang"], prefix))
async def language_status(_, message: Message):
    chat_id = str(message.chat.id)
    command_text = message.text.strip().lower()

    if command_text == f"{prefix}lang":
        lang_code = db.get("custom.translate", chat_id, None)
        if lang_code:
            await message.edit(f"<b>Current language</b> <code>[{lang_code}]</code>.")
        else:
            await message.edit(f"<code>No language set.</code>")
    elif command_text == f"{prefix}lang off":
        result = db.remove("custom.translate", chat_id)
        if result:
            await message.edit("Auto-translation has been turned off for this chat.")
        else:
            await message.edit("<b>Auto-translation is disabled.</b>")
    else:
        await message.edit(f"<b>Usage:</b> \n<code>{prefix}lang</code> [check language] \n<code>{prefix}lang off</code> [turn off auto-translation].")


@Client.on_message((filters.text | filters.caption) & auto_translate_filter, group=-100)
async def auto_translate(_, message: Message):
    if message.from_user and not message.from_user.is_self:
        message.continue_propagation()

    lang_code = db.get("custom.translate", str(message.chat.id), None)
    if not lang_code:
        message.continue_propagation()

    text = message.text or message.caption
    try:
        translated_text = await google_translate(text, target_lang=lang_code)
        if translated_text.strip() and translated_text != text:
            if message.text:
                await message.edit(translated_text)
            else:
                await message.edit_caption(translated_text)
    except Exception as e:
        await message.reply(f"Translation failed: {e}")

    message.continue_propagation()


modules_help["auto_translate"] = {
    "setlang <language_code>": "Set the preferred language for this chat.",
    "lang": "Show the chat's language or use `lang off` to turn off auto-translation.",
    "Auto-translation": "Automatically translates and edits your messages in the chat to the set language.",
}
