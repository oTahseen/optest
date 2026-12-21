import os

import aiohttp
from pyrogram import Client, filters
from pyrogram.types import Message

from utils import modules_help, prefix

OCR_SPACE_API_KEY = "K83738930788957"
OCR_SPACE_URL = "https://api.ocr.space/parse/image"


@Client.on_message(filters.command(["ocr"], prefix) & filters.me)
async def ocr_space(_, message: Message):
    if not message.reply_to_message or not message.reply_to_message.photo:
        await message.edit("Reply to an image with `ocr` command to extract text.")
        return

    await message.edit("Processing image...")

    photo = await message.reply_to_message.download()
    try:
        with open(photo, "rb") as image_file:
            form = aiohttp.FormData()
            form.add_field("apikey", OCR_SPACE_API_KEY)
            form.add_field("file", image_file, filename=os.path.basename(photo))
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(OCR_SPACE_URL, data=form) as response:
                    status = response.status
                    result = await response.json(content_type=None) if status == 200 else None

        if status == 200:
            if result["IsErroredOnProcessing"]:
                await message.edit("Error occurred during OCR processing. Please try again.")
            else:
                parsed_text = result["ParsedResults"][0]["ParsedText"]
                await message.edit(f"<b>Extracted Text:</b>\n{parsed_text}")
        else:
            await message.edit("An error occurred, please try again later.")
    except Exception as e:
        await message.edit("An unexpected error occurred.")
        print(f"Error: {e}")
    finally:
        os.remove(photo)


modules_help["ocr"] = {
    "ocr": "Reply to an image with this command to extract text from it using OCR.Space API.",
}
