import asyncio
import io
import mimetypes
import os

from PIL import Image
from pyrogram import Client, enums, filters
from pyrogram.types import Message

from utils import modules_help, prefix
from utils.config import gemini_key
from utils.scripts import format_exc, import_library

genai = import_library("google.genai", "google-genai")
from google.genai import types  # noqa: E402

MODEL_NAME = "gemini-3.1-flash-lite-preview"
MAX_IMAGE_SIDE = 2500
COOK_GEN_CONFIG = {
    "temperature": 0.7,
    "top_p": 0.95,
    "top_k": 50,
    "max_output_tokens": 2048,
}

_client = None


def get_aclient():
    """Lazily create the Gemini client so a missing key doesn't break module loading."""
    global _client
    if _client is None:
        if not gemini_key:
            raise ValueError("GEMINI_KEY is not set")
        _client = genai.Client(api_key=gemini_key)
    return _client.aio


def _valid_file(reply, file_type=None):
    if file_type == "image":
        return getattr(reply, "photo", None) is not None
    if file_type in {"audio", "video"}:
        return any(getattr(reply, attr, False) for attr in ("audio", "voice", "video", "video_note"))
    return (
        getattr(reply, "photo", None)
        or getattr(reply, "audio", None)
        or getattr(reply, "voice", None)
        or getattr(reply, "video", None)
        or getattr(reply, "video_note", None)
        or getattr(reply, "document", None)
    )


def _guess_mime_type(reply, file_path):
    for attr in ("voice", "audio", "video", "video_note", "document"):
        media = getattr(reply, attr, None)
        mime = getattr(media, "mime_type", None) if media else None
        if mime:
            return mime

    guessed, _ = mimetypes.guess_type(file_path)
    if guessed:
        return guessed

    if reply.voice or (reply.audio and file_path.endswith((".oga", ".ogg"))):
        return "audio/ogg"
    if reply.audio:
        return "audio/mpeg"
    if reply.video or reply.video_note:
        return "video/mp4"
    return "application/octet-stream"


async def _upload_file(file_path, file_type, mime_type=None, uploaded_names=None):
    aclient = get_aclient()
    config = types.UploadFileConfig(mime_type=mime_type) if mime_type else None
    uploaded_file = await aclient.files.upload(file=file_path, config=config)
    if uploaded_names is not None:
        uploaded_names.append(uploaded_file.name)
    while uploaded_file.state and uploaded_file.state.name == "PROCESSING":
        await asyncio.sleep(2)
        uploaded_file = await aclient.files.get(name=uploaded_file.name)
    if uploaded_file.state and uploaded_file.state.name == "FAILED":
        raise ValueError(f"{file_type.capitalize()} failed to process")
    return uploaded_file


def _prepare_image(file_path):
    """Validate the image and return it as an inline part, downscaled if it's huge."""
    with Image.open(file_path) as img:
        img.verify()  # verify() invalidates the object, so reopen below
    with Image.open(file_path) as img:
        mime_type = Image.MIME.get(img.format, "image/jpeg")
        if max(img.size) > MAX_IMAGE_SIDE:
            img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            buffer = io.BytesIO()
            img.convert("RGB").save(buffer, format="JPEG")
            return types.Part.from_bytes(data=buffer.getvalue(), mime_type="image/jpeg")
    with open(file_path, "rb") as f:
        return types.Part.from_bytes(data=f.read(), mime_type=mime_type)


async def prepare_input_data(reply, file_path, prompt, uploaded_names=None):
    if reply.photo:
        return [prompt, await asyncio.to_thread(_prepare_image, file_path)]

    if reply.video or reply.video_note:
        mime_type = _guess_mime_type(reply, file_path)
        return [prompt, await _upload_file(file_path, "video", mime_type, uploaded_names)]

    if reply.audio or reply.voice:
        mime_type = _guess_mime_type(reply, file_path)
        return [f"{prompt} (This is an audio/voice file.)", await _upload_file(file_path, "audio", mime_type, uploaded_names)]

    if reply.document and file_path.endswith(".pdf"):
        return [prompt, await _upload_file(file_path, "PDF", "application/pdf", uploaded_names)]

    if reply.document:
        mime_type = _guess_mime_type(reply, file_path)
        return [await _upload_file(file_path, "document", mime_type, uploaded_names), prompt]

    raise ValueError("Unsupported file type")


async def _delete_uploads(uploaded_names):
    if not uploaded_names:
        return
    try:
        aclient = get_aclient()
    except ValueError:
        return
    for name in uploaded_names:
        try:
            await aclient.files.delete(name=name)
        except Exception:
            pass


async def ai_process_handler(message, prompt, show_prompt=False, cook_mode=False, expect_type=None, status_msg="Processing..."):
    reply = message.reply_to_message
    if not reply:
        usage_hint = f"<b>Usage:</b> <code>{prefix}{message.command[0]} [prompt]</code> [Reply to a file]" if expect_type is None else \
            f"<b>Usage:</b> <code>{prefix}{message.command[0]} [custom prompt]</code> [Reply to a {expect_type}]"
        return await message.edit_text(usage_hint)

    if not _valid_file(reply, file_type=expect_type):
        type_text = expect_type if expect_type else "supported"
        return await message.edit_text(f"<code>Invalid {type_text} file. Please try again.</code>")

    await message.edit_text(f"<code>{status_msg}</code>")
    reply = await message._client.get_messages(message.chat.id, reply.id)
    file_path = await reply.download()

    if not file_path or not os.path.exists(file_path):
        return await message.edit_text("<code>Failed to process the file. Try again.</code>")

    uploaded_names = []
    try:
        input_data = await prepare_input_data(reply, file_path, prompt, uploaded_names)
        config = types.GenerateContentConfig(**COOK_GEN_CONFIG) if cook_mode else None
        aclient = get_aclient()
        last_err = None

        for _ in range(3):
            try:
                response = await aclient.models.generate_content(
                    model=MODEL_NAME, contents=input_data, config=config
                )
                if not getattr(response, "candidates", []):
                    return await message.edit_text("<code>Empty response, try again.</code>")
                break
            except Exception as e:
                last_err = e
                msg = str(e).lower()
                if "mime" in msg and ("not supported" in msg or "unsupported" in msg):
                    if expect_type is None:
                        return await message.edit_text("<code>Invalid file type. Please try again.</code>")
                    else:
                        raise
                if getattr(e, "code", None) in (403, 429) or any(
                    x in msg for x in ("403", "429", "permission", "quota")
                ):
                    await asyncio.sleep(2)
                else:
                    raise
        else:
            raise last_err

        result_text = ""
        if show_prompt:
            result_text += f"**Prompt:** {prompt}\n"
        result_text += f"**Answer:**\n{response.text or '<code>No content generated.</code>'}"

        if len(result_text) > 4000:
            for i in range(0, len(result_text), 4000):
                await message.reply_text(result_text[i:i+4000], parse_mode=enums.ParseMode.MARKDOWN)
            await message.delete()
        else:
            await message.edit_text(result_text, parse_mode=enums.ParseMode.MARKDOWN)
    except ValueError as e:
        await message.edit_text(f"<code>{str(e)}</code>")
    except Exception as e:
        await message.edit_text(f"<code>Error:</code> {format_exc(e)}")
    finally:
        await _delete_uploads(uploaded_names)
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass


@Client.on_message(filters.command("getai", prefix) & filters.me)
async def getai(_, message: Message):
    prompt = message.text.split(maxsplit=1)[1] if len(message.command) > 1 else \
        "Get details of the image, be accurate as much possible, write short response."
    await ai_process_handler(message, prompt, show_prompt=len(message.command) > 1, expect_type="image", status_msg="Scanning...")


@Client.on_message(filters.command("aicook", prefix) & filters.me)
async def aicook(_, message: Message):
    await ai_process_handler(message, "Identify the baked good in the image and provide an accurate recipe.",
                             cook_mode=True, expect_type="image", status_msg="Cooking...")


@Client.on_message(filters.command("aiseller", prefix) & filters.me)
async def aiseller(_, message: Message):
    if len(message.command) > 1:
        target_audience = message.text.split(maxsplit=1)[1]
        prompt = f"Generate a marketing description for the product.\nTarget Audience: {target_audience}"
        await ai_process_handler(message, prompt, expect_type="image", status_msg="Generating description...")
    else:
        await message.edit_text(f"<b>Usage:</b> <code>{prefix}aiseller [target audience]</code> [Reply to a product image]")


@Client.on_message(filters.command(["transcribe", "ts"], prefix) & filters.me)
async def transcribe(_, message: Message):
    prompt = message.text.split(maxsplit=1)[1] if len(message.command) > 1 else \
        "Transcribe it. write only transcription text."
    await ai_process_handler(message, prompt, show_prompt=len(message.command) > 1, expect_type="audio", status_msg="Transcribing...")


@Client.on_message(filters.command(["process", "pr"], prefix) & filters.me)
async def pr_command(_, message: Message):
    args = message.text.split(maxsplit=1)
    show_prompt = len(args) > 1
    prompt = args[1] if show_prompt else "Shortly summarize the content of the file."
    await ai_process_handler(message, prompt, show_prompt=show_prompt, expect_type=None, status_msg="Processing...")


modules_help["generative"] = {
    "getai [custom prompt] [reply to image]*": "Analyze an image using AI.",
    "aicook [reply to image]*": "Identify food and generate cooking instructions.",
    "aiseller [target audience] [reply to image]*": "Generate marketing descriptions for products.",
    "transcribe [custom prompt] [reply to audio/video]*": "Transcribe or summarize an audio or video file.",
    "process [prompt] [reply to any file]*": "Process any file (image, audio, video, video note, PDF, document, code, etc).",
}
