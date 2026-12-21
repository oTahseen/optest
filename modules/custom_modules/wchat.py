import asyncio
import html
import logging
import mimetypes
import os
import random
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from PIL import Image
from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message, ReplyParameters

from modules.custom_modules.elevenlabs import generate_elevenlabs_audio
from utils import modules_help, prefix
from utils.config import gemini_key
from utils.db import db
from utils.scripts import import_library

genai = import_library("google.genai", "google-genai")
from google.genai import errors as genai_errors  # noqa: E402
from google.genai import types  # noqa: E402

logger = logging.getLogger(__name__)

SETTINGS_COLLECTION = "custom.wsettings"
HISTORY_COLLECTION = "custom.wchat"

ROLES_URL = "https://gist.githubusercontent.com/iTahseen/00890d65192ca3bd9b2a62eb034b96ab/raw/roles.json"
ROLES_CACHE_TTL = 300
ROLES_RETRY_DELAY = 30

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_MAX_OUTPUT_TOKENS = 2048
DEFAULT_HISTORY_HEAD = 50
DEFAULT_HISTORY_TAIL = 50
MAX_SERVER_RETRIES = 2
KEY_COOLDOWN_DAILY_QUOTA = 3600
KEY_COOLDOWN_RATE_LIMIT = 60
KEY_COOLDOWN_INVALID = 86400
NOTIFY_INTERVAL = 3600
UPLOAD_POLL_INTERVAL = 5
UPLOAD_TIMEOUT = 300

SAFETY_SETTINGS = [
    types.SafetySetting(category=cat, threshold="BLOCK_NONE")
    for cat in [
        "HARM_CATEGORY_DANGEROUS_CONTENT",
        "HARM_CATEGORY_HARASSMENT",
        "HARM_CATEGORY_HATE_SPEECH",
        "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    ]
]

FIXED_MIME_TYPES = {
    "voice": "audio/ogg",
    "pdf": "application/pdf",
    "text": "text/plain",
}
FALLBACK_MIME_TYPES = {
    "video": "video/mp4",
    "audio": "audio/mpeg",
}

MB = 1024 * 1024
MAX_FILE_SIZES = {
    "pdf": 50 * MB,
    "text": 2 * MB,
    "image": 20 * MB,
    "voice": 20 * MB,
    "audio": 50 * MB,
    "video": 100 * MB,
}
SUPPORTED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp"}
SUPPORTED_AUDIO_MIMES = {
    "audio/aac", "audio/flac", "audio/mp3", "audio/mpeg", "audio/mpga", "audio/m4a",
    "audio/mp4", "audio/ogg", "audio/opus", "audio/wav", "audio/x-wav", "audio/webm",
}
SUPPORTED_VIDEO_MIMES = {
    "video/mp4", "video/mpeg", "video/mpg", "video/quicktime", "video/webm",
    "video/x-flv", "video/wmv", "video/x-ms-wmv", "video/3gpp",
}
TEXT_DOCUMENT_MIMES = {"application/json", "application/xml"}
REACT_TO_UNREADABLE_FILES = True

MAX_TEXT_LEN = 4000
TEXT_BATCH_WINDOW = 8
IMAGE_BATCH_WINDOW = 10
REPLY_INTERVAL = 1
CONFIRM_DELETE_DELAY = 3
SMILEYS = ["-.-", "):", ":)", "*.*", ")*"]
LA_TIMEZONE = ZoneInfo("America/Los_Angeles")

WCHAT_USAGE = f"<b>Usage: </b><code>{prefix}wchat [on|off|del|all|r] [topic_id]</code>"
WROLE_USAGE = f"<b>Usage: </b><code>{prefix}wrole [group|topic] [topic_id] [role]</code>"
SETWCHAT_USAGE = f"<b>Usage: </b><code>{prefix}setwchat [model|tokens|voice|add|set|del|role|history]</code>"

enabled_topics = db.get(SETTINGS_COLLECTION, "enabled_topics") or []
disabled_topics = db.get(SETTINGS_COLLECTION, "disabled_topics") or []
wchat_for_all_groups = db.get(SETTINGS_COLLECTION, "wchat_for_all_groups") or {}
group_roles = db.get(SETTINGS_COLLECTION, "group_roles") or {}

GEMINI_SEMAPHORE = asyncio.Semaphore(4)
UPLOAD_SEMAPHORE = asyncio.Semaphore(2)
_reply_queue = asyncio.Queue()
_reply_worker_task = None

_gemini_clients = {}
_key_cooldowns = {}
_last_notified = {}
_roles_cache = None
_roles_cache_time = 0.0

_topic_buffer = defaultdict(list)
_topic_last_message = {}
_topic_timers = {}
_sticker_gif_buffer = defaultdict(list)
_sticker_gif_timers = {}
_image_batches = {}

_background_tasks = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def restart_timer(timers, key, coro):
    timer = timers.get(key)
    if timer:
        timer.cancel()
    timers[key] = spawn(coro)


def get_int_setting(key, default, minimum=1):
    try:
        value = int(db.get(SETTINGS_COLLECTION, key))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def get_max_output_tokens():
    return get_int_setting("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)


def get_history_limits():
    head = get_int_setting("history_head", DEFAULT_HISTORY_HEAD, minimum=0)
    tail = get_int_setting("history_tail", DEFAULT_HISTORY_TAIL, minimum=1)
    return head, tail


def get_voice_generation_enabled():
    enabled = db.get(SETTINGS_COLLECTION, "voice_generation_enabled")
    return True if enabled is None else bool(enabled)


def set_voice_generation_enabled(enabled):
    db.set(SETTINGS_COLLECTION, "voice_generation_enabled", enabled)


def get_gemini_keys():
    return [k for k in (db.get(SETTINGS_COLLECTION, "gemini_keys") or [gemini_key]) if k]


def get_gemini_model():
    return db.get(SETTINGS_COLLECTION, "gemini_model") or DEFAULT_GEMINI_MODEL


def topic_id_of(message):
    return f"{message.chat.id}:{message.message_thread_id}"


def is_topic_enabled(group_id, topic_id):
    return topic_id not in disabled_topics and (
        wchat_for_all_groups.get(group_id, False) or topic_id in enabled_topics
    )


def _update_topic_list(topics, key, topic_id, present):
    if present and topic_id not in topics:
        topics.append(topic_id)
    elif not present and topic_id in topics:
        topics.remove(topic_id)
    else:
        return False
    db.set(SETTINGS_COLLECTION, key, topics)
    return True


def set_topic_state(topic_id, state):
    added = _update_topic_list(enabled_topics, "enabled_topics", topic_id, state == "on")
    blocked = _update_topic_list(disabled_topics, "disabled_topics", topic_id, state == "off")
    return added or blocked


def get_gemini_client(api_key):
    client = _gemini_clients.get(api_key)
    if client is None:
        client = genai.Client(api_key=api_key)
        _gemini_clients[api_key] = client
    return client


def forget_key(api_key):
    _gemini_clients.pop(api_key, None)
    _key_cooldowns.pop(api_key, None)


class AllKeysUnavailable(Exception):
    pass


def _key_cooldown_seconds(error):
    if getattr(error, "code", None) == 429:
        text = str(error).lower().replace(" ", "")
        return KEY_COOLDOWN_DAILY_QUOTA if "perday" in text else KEY_COOLDOWN_RATE_LIMIT
    return KEY_COOLDOWN_INVALID


def mark_key_failed(api_key, error):
    _key_cooldowns[api_key] = time.time() + _key_cooldown_seconds(error)


def pick_available_key(keys, start):
    now = time.time()
    for offset in range(len(keys)):
        index = (start + offset) % len(keys)
        if _key_cooldowns.get(keys[index], 0) <= now:
            if index != start:
                db.set(SETTINGS_COLLECTION, "current_key_index", index)
            return index
    return None


def build_thinking_config(model):
    name = model.lower().removeprefix("models/")
    match = re.match(r"gemini-(\d+)(?:\.(\d+))?(?:-(.*))?$", name)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    rest = match.group(3) or ""
    if major >= 4:
        return types.ThinkingConfig(thinking_level="LOW")
    if major == 3:
        if "pro" in rest or minor >= 7:
            return types.ThinkingConfig(thinking_level="LOW")
        return types.ThinkingConfig(thinking_level="MINIMAL")
    if name.startswith("gemini-2.5-flash-lite"):
        return types.ThinkingConfig(thinking_budget=0)
    return None


def build_generation_config(system_instruction=None):
    return types.GenerateContentConfig(
        system_instruction=system_instruction,
        max_output_tokens=get_max_output_tokens(),
        safety_settings=SAFETY_SETTINGS,
        thinking_config=build_thinking_config(get_gemini_model()),
    )


def _remove_file(path):
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Could not remove %s", path, exc_info=True)


def field(label, value):
    return f"<b>{label}: </b><code>{html.escape(str(value))}</code>"


def status(label, value):
    return f"<b>{label}: </b>{html.escape(str(value))}"


def error_text(text):
    return f"<b>Error: </b>{html.escape(text)}"


def error_report(title, detail):
    return f"{error_text(title)}\n<code>{html.escape(str(detail))}</code>"


def role_list(roles):
    return "<b>Available roles:</b>\n" + "\n".join(f"- <code>{html.escape(r)}</code>" for r in roles)


async def _safe_send_me(client, text):
    try:
        await client.send_message("me", text)
    except Exception:
        logger.warning("Could not notify Saved Messages: %s", text, exc_info=True)


async def _run_reply(reply_func, args, kwargs, client, error_title):
    kwargs = dict(kwargs)
    cleanup_file = kwargs.pop("cleanup_file", None)
    try:
        try:
            await reply_func(*args, **kwargs)
        except FloodWait as e:
            await _safe_send_me(client, field("FloodWait", f"waiting {e.value}s"))
            await asyncio.sleep(e.value + 1)
            await reply_func(*args, **kwargs)
    except Exception as e:
        logger.exception(error_title)
        await _safe_send_me(client, error_report(error_title, e))
    finally:
        _remove_file(cleanup_file)


async def reply_worker(client):
    while True:
        reply_func, args, kwargs = await _reply_queue.get()
        await _run_reply(reply_func, args, kwargs, client, "Reply queue error")
        await asyncio.sleep(REPLY_INTERVAL)


def ensure_reply_worker(client):
    global _reply_worker_task
    if _reply_worker_task is None or _reply_worker_task.done():
        _reply_worker_task = asyncio.create_task(reply_worker(client))


async def send_reply(reply_func, args, kwargs, client):
    ensure_reply_worker(client)
    await _reply_queue.put((reply_func, args, kwargs))


async def instant_reply(reply_func, args, kwargs, client):
    await _run_reply(reply_func, args, kwargs, client, "Reply error")


async def notify_me(client, text, *, instant=False):
    sender = instant_reply if instant else send_reply
    await sender(client.send_message, ["me", text], {}, client)


async def notify_throttled(client, key, text):
    now = time.time()
    if now - _last_notified.get(key, 0.0) < NOTIFY_INTERVAL:
        return
    _last_notified[key] = now
    await notify_me(client, text)


def chat_label(message):
    chat = message.chat
    label = f"@{chat.username}" if chat.username else str(chat.id)
    thread_id = getattr(message, "message_thread_id", None)
    return f"{label}:{thread_id}" if thread_id else label


async def report_error(client, title, error=None, message=None, *, instant=False):
    logger.error(title, exc_info=error)
    lines = [error_text(title)]
    if message is not None:
        lines.append(html.escape(chat_label(message)))
    if error is not None:
        lines.append(f"<code>{html.escape(str(error))}</code>")
    await notify_me(client, "\n".join(lines), instant=instant)


async def send_text_file(client, chat_id, text, *, name, caption, reply_to=None, thread_id=None, instant=False):
    path = f"wchat_{name}_{chat_id}_{time.time_ns()}.txt"
    await asyncio.to_thread(Path(path).write_text, text, encoding="utf-8")
    kwargs = {"caption": caption, "cleanup_file": path}
    if reply_to:
        kwargs["reply_parameters"] = ReplyParameters(message_id=reply_to)
    if thread_id:
        kwargs["message_thread_id"] = thread_id
    sender = instant_reply if instant else send_reply
    await sender(client.send_document, [chat_id, path], kwargs, client)


async def edit_message(client, message, text):
    await instant_reply(message.edit_text, [text], {}, client)


async def delete_later(client, message):
    await asyncio.sleep(CONFIRM_DELETE_DELAY)
    await instant_reply(message.delete, [], {}, client)


async def confirm_and_delete(client, message, text):
    await edit_message(client, message, f"<spoiler>{text}</spoiler>")
    spawn(delete_later(client, message))


async def _download_roles():
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        async with session.get(ROLES_URL) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
    if not isinstance(data, dict):
        raise ValueError("roles.json is not an object")
    return data


async def fetch_roles():
    global _roles_cache, _roles_cache_time
    now = time.time()
    if now - _roles_cache_time >= ROLES_CACHE_TTL:
        try:
            _roles_cache = await _download_roles()
            _roles_cache_time = now
        except Exception:
            logger.warning("Could not fetch roles", exc_info=True)
            _roles_cache_time = now - ROLES_CACHE_TTL + ROLES_RETRY_DELAY
    roles = dict(_roles_cache or {})
    default_name = db.get(SETTINGS_COLLECTION, "default_role") or "default"
    if default_name in roles:
        roles["default"] = roles[default_name]
    return roles


async def resolve_bot_role(client, group_id, topic_id):
    custom_role = db.get(SETTINGS_COLLECTION, f"custom_roles.{topic_id}") or group_roles.get(group_id)
    if custom_role:
        return custom_role
    default_role = (await fetch_roles()).get("default")
    if not default_role:
        await notify_throttled(client, "default_role_missing", error_text("'default' role is missing."))
        return None
    return default_role


def build_system_instruction(bot_role):
    if isinstance(bot_role, list):
        return "\n".join(bot_role)
    return str(bot_role)


def history_key(topic_id):
    return f"chat_history.{topic_id}"


def load_history(topic_id):
    return db.get(HISTORY_COLLECTION, history_key(topic_id)) or []


def append_history(topic_id, entry):
    history = load_history(topic_id)
    history.append(entry)
    db.set(HISTORY_COLLECTION, history_key(topic_id), history)
    return history


def clear_history(topic_id):
    db.remove(HISTORY_COLLECTION, history_key(topic_id))


def get_chat_history(topic_id, user_message, user_name):
    max_head, max_tail = get_history_limits()
    history = append_history(topic_id, f"{user_name}: {user_message}")
    if len(history) > max_head + max_tail:
        return history[:max_head] + ["..."] + history[-max_tail:]
    return history


def get_user_name(message):
    return (message.from_user.first_name if message.from_user else None) or "User"


def media_note(user_name, subject, caption, reaction):
    return f"{user_name} sent {subject}." + (f" Caption: {caption}" if caption else f" {reaction}")


def build_prompt(chat_history, note=None):
    timestamp = datetime.now(LA_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
    prompt = f"Current Time: {timestamp}\nChat History:\n" + "\n".join(chat_history)
    if note:
        prompt += f"\n\n{note}"
    return prompt


@dataclass
class GeminiUpload:
    path: str
    file_type: str


async def upload_file_to_gemini(aclient, file_path, file_type, uploaded_names):
    mime_type = (
        FIXED_MIME_TYPES.get(file_type)
        or mimetypes.guess_type(file_path)[0]
        or FALLBACK_MIME_TYPES.get(file_type)
    )
    config = types.UploadFileConfig(mime_type=mime_type) if mime_type else None
    uploaded_file = await aclient.files.upload(file=file_path, config=config)
    uploaded_names.append(uploaded_file.name)
    waited = 0
    while uploaded_file.state and uploaded_file.state.name == "PROCESSING":
        if waited >= UPLOAD_TIMEOUT:
            raise TimeoutError(f"{file_type.capitalize()} processing timed out.")
        await asyncio.sleep(UPLOAD_POLL_INTERVAL)
        waited += UPLOAD_POLL_INTERVAL
        uploaded_file = await aclient.files.get(name=uploaded_file.name)
    if uploaded_file.state and uploaded_file.state.name == "FAILED":
        raise ValueError(f"{file_type.capitalize()} failed to process.")
    return uploaded_file


def describe_empty_response(response):
    candidates = getattr(response, "candidates", None) or []
    finish_reason = candidates[0].finish_reason if candidates else None
    block_reason = getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
    return f"finish_reason={finish_reason}, block_reason={block_reason}"


def _is_key_error(e):
    if not isinstance(e, genai_errors.APIError):
        return False
    code = getattr(e, "code", None)
    if code in (401, 403, 429):
        return True
    text = str(e).lower()
    return code == 400 and ("api key" in text or "api_key" in text)


def _is_transient_error(e):
    return isinstance(e, genai_errors.ServerError)


async def delete_gemini_uploads(gemini_keys, uploaded_names):
    for key_index, names in uploaded_names.items():
        aclient = get_gemini_client(gemini_keys[key_index]).aio
        for name in names:
            try:
                await aclient.files.delete(name=name)
            except Exception:
                logger.warning("Could not delete Gemini upload %s", name, exc_info=True)


async def generate_gemini_response(input_data, topic_id, bot_role=None):
    gemini_keys = get_gemini_keys()
    if not gemini_keys:
        raise ValueError("No Gemini API key configured.")
    key_count = len(gemini_keys)
    key_index = (db.get(SETTINGS_COLLECTION, "current_key_index") or 0) % key_count
    system_instruction = build_system_instruction(bot_role) if bot_role else None
    contents = list(input_data) if isinstance(input_data, (list, tuple)) else [input_data]
    uploaded = {}
    uploaded_names = defaultdict(list)
    server_retries = 0
    try:
        while True:
            key_index = pick_available_key(gemini_keys, key_index)
            if key_index is None:
                raise AllKeysUnavailable("All Gemini API keys are unavailable.")
            aclient = get_gemini_client(gemini_keys[key_index]).aio
            try:
                resolved = []
                for position, item in enumerate(contents):
                    if not isinstance(item, GeminiUpload):
                        resolved.append(item)
                        continue
                    slot = (key_index, position)
                    if slot not in uploaded:
                        async with UPLOAD_SEMAPHORE:
                            uploaded[slot] = await upload_file_to_gemini(
                                aclient, item.path, item.file_type, uploaded_names[key_index],
                            )
                    resolved.append(uploaded[slot])
                async with GEMINI_SEMAPHORE:
                    response = await aclient.models.generate_content(
                        model=get_gemini_model(),
                        contents=resolved,
                        config=build_generation_config(system_instruction),
                    )
                text = response.text
                bot_response = text.strip() if isinstance(text, str) else ""
                if bot_response:
                    append_history(topic_id, bot_response)
                else:
                    logger.warning("Empty Gemini response (%s)", describe_empty_response(response))
                return bot_response
            except Exception as e:
                if _is_key_error(e):
                    mark_key_failed(gemini_keys[key_index], e)
                elif _is_transient_error(e) and server_retries < MAX_SERVER_RETRIES:
                    server_retries += 1
                    await asyncio.sleep(2 * server_retries)
                else:
                    raise
    finally:
        await delete_gemini_uploads(gemini_keys, uploaded_names)


def parse_directive(response, directive):
    parts = response.split(maxsplit=1)
    if not parts or parts[0] != directive:
        return None
    return parts[1].strip() if len(parts) > 1 else ""


async def handle_voice_message(client, chat_id, bot_response, thread_id=None):
    text = parse_directive(bot_response, ".el")
    if text is None:
        return False
    if not text:
        return True
    thread_kwargs = {"message_thread_id": thread_id} if thread_id else {}
    if get_voice_generation_enabled():
        audio_path = None
        try:
            audio_path = await generate_elevenlabs_audio(text=text)
        except Exception as e:
            await notify_me(client, error_report("Voice error", e))
        if audio_path and os.path.exists(audio_path):
            kwargs = {"voice": audio_path, "cleanup_file": audio_path, **thread_kwargs}
            await send_reply(client.send_voice, [chat_id], kwargs, client)
            return True
    await send_reply(client.send_message, [chat_id, text], thread_kwargs, client)
    return True


def topic_send_kwargs(message, *, quote):
    kwargs = {}
    if message.message_thread_id:
        kwargs["message_thread_id"] = message.message_thread_id
    if quote:
        kwargs["reply_parameters"] = ReplyParameters(message_id=message.id)
    return kwargs


async def send_to_topic(client, message, text, *, quote=False):
    await send_reply(client.send_message, [message.chat.id, text], topic_send_kwargs(message, quote=quote), client)


async def deliver_response(client, message, response, *, quote=False, tag="resp"):
    chat_id = message.chat.id
    thread_id = message.message_thread_id
    if await handle_voice_message(client, chat_id, response, thread_id=thread_id):
        return
    if len(response) > MAX_TEXT_LEN:
        await send_text_file(
            client, chat_id, response, name=tag, caption="Response", reply_to=message.id, thread_id=thread_id,
        )
    else:
        await send_to_topic(client, message, response, quote=quote)


async def generate_and_deliver(client, message, contents, bot_role, *, topic_id, error_title,
                               quote=False, warn_empty=True, tag="resp"):
    try:
        response = await generate_gemini_response(contents, topic_id, bot_role=bot_role)
        if response:
            await deliver_response(client, message, response, quote=quote, tag=tag)
        elif warn_empty:
            await report_error(client, "Empty Gemini response", message=message)
        return True
    except AllKeysUnavailable:
        await notify_throttled(
            client, "all_keys_down", error_text("All Gemini API keys are unavailable. Check with wtest."),
        )
        return False
    except Exception as e:
        if _is_key_error(e):
            return False
        await report_error(client, error_title, e, message)
        return False


async def process_sticker_gif_buffer(client, topic_id):
    try:
        await asyncio.sleep(TEXT_BATCH_WINDOW)
        msgs = _sticker_gif_buffer.pop(topic_id, [])
        _sticker_gif_timers.pop(topic_id, None)
        if not msgs:
            return
        await asyncio.sleep(random.uniform(5, 10))
        await send_to_topic(client, msgs[-1], random.choice(SMILEYS), quote=True)
    except Exception as e:
        await report_error(client, "Sticker reply error", e)


# Bot messages are deliberately NOT excluded here: wchat is meant to reply to them too.
@Client.on_message((filters.sticker | filters.animation) & filters.group & ~filters.me, group=1)
async def handle_sticker_gif(client: Client, message: Message):
    topic_id = topic_id_of(message)
    if not is_topic_enabled(str(message.chat.id), topic_id):
        return
    _sticker_gif_buffer[topic_id].append(message)
    restart_timer(_sticker_gif_timers, topic_id, process_sticker_gif_buffer(client, topic_id))


async def process_topic_buffer(client, topic_id):
    try:
        await asyncio.sleep(TEXT_BATCH_WINDOW)
        buffered = _topic_buffer.pop(topic_id, [])
        last_message = _topic_last_message.pop(topic_id, None)
        _topic_timers.pop(topic_id, None)
        if not buffered or last_message is None:
            return
        bot_role = await resolve_bot_role(client, str(last_message.chat.id), topic_id)
        if not bot_role:
            return
        chat_history = None
        for user_name, user_message in buffered:
            chat_history = get_chat_history(topic_id, user_message, user_name)
        await asyncio.sleep(random.choice([6, 8, 10]))
        await generate_and_deliver(
            client, last_message, build_prompt(chat_history), bot_role,
            topic_id=topic_id, error_title="Text reply error", warn_empty=False,
        )
    except Exception as e:
        await report_error(client, "Text reply error", e)


@Client.on_message(filters.text & filters.group & ~filters.me, group=1)
async def handle_text(client: Client, message: Message):
    try:
        topic_id = topic_id_of(message)
        if not is_topic_enabled(str(message.chat.id), topic_id):
            return
        user_message = message.text.strip()
        if not user_message:
            return
        _topic_buffer[topic_id].append((get_user_name(message), user_message))
        _topic_last_message[topic_id] = message
        restart_timer(_topic_timers, topic_id, process_topic_buffer(client, topic_id))
    except Exception as e:
        await report_error(client, "Text reply error", e, message)


def _image_part(image_path):
    """Validate an image file and return it as an inline Gemini part."""
    with Image.open(image_path) as img:
        img.verify()
        mime_type = Image.MIME.get(img.format, "image/jpeg")
    with open(image_path, "rb") as f:
        return types.Part.from_bytes(data=f.read(), mime_type=mime_type)


async def process_image_batch(client, message, topic_id, user_name, bot_role, batch_key):
    image_paths = []
    try:
        await asyncio.sleep(IMAGE_BATCH_WINDOW)
        batch = _image_batches.pop(batch_key, [])
        image_paths = [path for path, _ in batch]
        parts = []
        for path in image_paths:
            try:
                parts.append(await asyncio.to_thread(_image_part, path))
            except Exception:
                logger.warning("Could not open image %s", path, exc_info=True)
        if not parts:
            await notify_me(client, error_text("No valid images to process."))
            return
        caption = " ".join(c for _, c in batch if c)
        history_text = caption or ("[image]" if len(parts) == 1 else f"[{len(parts)} images]")
        chat_history = get_chat_history(topic_id, history_text, user_name)
        note = media_note(user_name, "image(s)", caption, "React to the image(s) naturally, in character.")
        await generate_and_deliver(
            client, message, [build_prompt(chat_history, note)] + parts, bot_role,
            topic_id=topic_id, error_title="Image reply error", quote=True, tag="img_resp",
        )
    except Exception as e:
        await report_error(client, "Image reply error", e, message)
    finally:
        for path in image_paths:
            _remove_file(path)


def _media_mime(media):
    mime = (getattr(media, "mime_type", None) or "").lower()
    if not mime or mime == "application/octet-stream":
        mime = (mimetypes.guess_type(getattr(media, "file_name", None) or "")[0] or "").lower()
    return mime


def classify_media(message):
    if message.video or message.video_note:
        return "video", message.video or message.video_note
    if message.voice:
        return "voice", message.voice
    if message.audio:
        audio = message.audio
        return ("audio" if _media_mime(audio) in SUPPORTED_AUDIO_MIMES else None), audio
    doc = message.document
    if not doc:
        return None, None
    mime = _media_mime(doc)
    if mime == "application/pdf" or (doc.file_name or "").lower().endswith(".pdf"):
        return "pdf", doc
    if mime in SUPPORTED_IMAGE_MIMES:
        return "image", doc
    if mime.startswith("text/") or mime in TEXT_DOCUMENT_MIMES:
        return "text", doc
    if mime in SUPPORTED_VIDEO_MIMES:
        return "video", doc
    if mime in SUPPORTED_AUDIO_MIMES:
        return "audio", doc
    return None, doc


def unusable_reason(file_type, media):
    if file_type is None:
        return "unsupported file type"
    if (getattr(media, "file_size", None) or 0) > MAX_FILE_SIZES[file_type]:
        return "file too large"
    return None


async def react_to_unreadable_file(client, message, topic_id, user_name, bot_role, media, caption, reason):
    name = " ".join((getattr(media, "file_name", None) or "").split())[:80]
    label = f"a file named '{name}'" if name else "a file"
    chat_history = get_chat_history(topic_id, caption or (f"[file: {name}]" if name else "[file]"), user_name)
    note = (
        f"{user_name} sent {label} that you can't open ({reason})."
        + (f" Caption: {caption}." if caption else "")
        + " Respond naturally, in character."
    )
    await generate_and_deliver(
        client, message, build_prompt(chat_history, note), bot_role,
        topic_id=topic_id, error_title="File reply error", quote=True, tag="file_resp",
    )


@Client.on_message(
    (filters.photo | filters.video | filters.video_note | filters.audio | filters.voice | filters.document)
    & filters.group & ~filters.me,
    group=1,
)
async def handle_media(client: Client, message: Message):
    topic_id = topic_id_of(message)
    group_id = str(message.chat.id)
    if not is_topic_enabled(group_id, topic_id):
        return
    file_path = None
    try:
        bot_role = await resolve_bot_role(client, group_id, topic_id)
        if not bot_role:
            return
        user_name = get_user_name(message)
        caption = message.caption.strip() if message.caption else ""

        if message.photo:
            image_path = await client.download_media(message.photo)
            if not image_path:
                return
            batch_key = (topic_id, message.from_user.id if message.from_user else 0)
            batch = _image_batches.get(batch_key)
            if batch is not None:
                batch.append((image_path, caption))
            else:
                _image_batches[batch_key] = [(image_path, caption)]
                spawn(process_image_batch(client, message, topic_id, user_name, bot_role, batch_key))
            return

        file_type, media = classify_media(message)
        if media is None:
            return
        reason = unusable_reason(file_type, media)
        if reason:
            if REACT_TO_UNREADABLE_FILES:
                await react_to_unreadable_file(client, message, topic_id, user_name, bot_role, media, caption, reason)
            return
        file_path = await client.download_media(media)
        if not file_path:
            return
        chat_history = get_chat_history(topic_id, caption or f"[{file_type}]", user_name)
        note = media_note(user_name, f"a {file_type}", caption, "React to it naturally, in character.")
        await generate_and_deliver(
            client, message, [build_prompt(chat_history, note), GeminiUpload(file_path, file_type)], bot_role,
            topic_id=topic_id, error_title="File reply error", quote=True, tag="file_resp",
        )
    except Exception as e:
        await report_error(client, "File reply error", e, message)
    finally:
        _remove_file(file_path)


@Client.on_message(filters.command("wchat", prefix) & filters.me)
async def wchat_command(client: Client, message: Message):
    reply = partial(edit_message, client, message)

    try:
        parts = message.text.strip().split()
        group_id = str(message.chat.id)
        if len(parts) < 2:
            await reply(WCHAT_USAGE)
            return
        if len(parts) == 2:
            topic_id = f"{group_id}:{message.message_thread_id}"
            command = parts[1].lower()
        else:
            topic_id = f"{group_id}:{parts[1]}"
            command = parts[2].lower()

        if command == "on":
            set_topic_state(topic_id, "on")
            text = status("ON", topic_id)
        elif command == "off":
            set_topic_state(topic_id, "off")
            text = status("OFF", topic_id)
        elif command == "del":
            clear_history(topic_id)
            text = status("DELETED", topic_id)
        elif command == "all":
            wchat_for_all_groups[group_id] = not wchat_for_all_groups.get(group_id, False)
            db.set(SETTINGS_COLLECTION, "wchat_for_all_groups", wchat_for_all_groups)
            text = status("ALL", "ON" if wchat_for_all_groups[group_id] else "OFF")
        elif command == "r":
            found = set_topic_state(topic_id, None)
            text = status("REMOVED", topic_id) if found else error_text(f"No setting found for {topic_id}.")
        else:
            await reply(WCHAT_USAGE)
            return
        await confirm_and_delete(client, message, text)
    except Exception as e:
        await report_error(client, "Wchat command error", e, message, instant=True)


@Client.on_message(filters.command("wrole", prefix) & filters.me)
async def wrole_command(client: Client, message: Message):
    reply = partial(edit_message, client, message)

    try:
        parts = message.text.strip().split()
        if len(parts) < 2:
            await reply(WROLE_USAGE)
            return
        scope = parts[1].lower()
        group_id = str(message.chat.id)

        if scope == "group":
            if len(parts) == 2:
                group_roles.pop(group_id, None)
                db.set(SETTINGS_COLLECTION, "group_roles", group_roles)
                text = status("ROLE RESET", group_id)
            else:
                custom_role = " ".join(parts[2:]).strip()
                group_roles[group_id] = custom_role
                db.set(SETTINGS_COLLECTION, "group_roles", group_roles)
                text = f"{status('ROLE SET', group_id)}\n{html.escape(custom_role)}"
        elif scope == "topic":
            if len(parts) > 2 and parts[2].isdigit():
                topic_id = f"{group_id}:{parts[2]}"
                custom_role = " ".join(parts[3:]).strip()
            else:
                topic_id = f"{group_id}:{message.message_thread_id}"
                custom_role = " ".join(parts[2:]).strip()
            clear_history(topic_id)
            if custom_role:
                db.set(SETTINGS_COLLECTION, f"custom_roles.{topic_id}", custom_role)
                text = f"{status('ROLE SET', topic_id)}\n{html.escape(custom_role)}"
            else:
                db.remove(SETTINGS_COLLECTION, f"custom_roles.{topic_id}")
                text = status("ROLE RESET", topic_id)
        else:
            await reply(error_text("Invalid scope. Use 'group' or 'topic'."))
            return
        await confirm_and_delete(client, message, text)
    except Exception as e:
        await report_error(client, "Wrole command error", e, message, instant=True)


@Client.on_message(filters.command("wswitch", prefix) & filters.me)
async def wswitch_command(client: Client, message: Message):
    reply = partial(edit_message, client, message)

    try:
        roles = await fetch_roles()
        if not roles:
            await reply(error_text("Failed to fetch roles."))
            return
        parts = message.text.strip().split()
        group_id = str(message.chat.id)
        if len(parts) == 1:
            await reply(role_list(roles))
            return
        if len(parts) == 2:
            topic_id = f"{group_id}:{message.message_thread_id}"
            role_name = parts[1].lower()
        else:
            topic_id = f"{group_id}:{parts[1]}"
            role_name = parts[2].lower()
        if role_name not in roles:
            await reply(error_text(f"Role {role_name} not found."))
            return
        db.set(SETTINGS_COLLECTION, f"custom_roles.{topic_id}", roles[role_name])
        await confirm_and_delete(client, message, status("SWITCHED", f"{topic_id} → {role_name}"))
    except Exception as e:
        await report_error(client, "Wswitch command error", e, message, instant=True)


@Client.on_message(filters.command(["setwchat", "setwc"], prefix) & filters.me)
async def setwchat_command(client: Client, message: Message):
    reply = partial(edit_message, client, message)

    try:
        args = message.text.strip().split()
        subcommand = args[1].lower() if len(args) > 1 else None
        value = args[2] if len(args) > 2 else None
        keys = db.get(SETTINGS_COLLECTION, "gemini_keys") or []
        current_index = db.get(SETTINGS_COLLECTION, "current_key_index") or 0

        if subcommand == "model":
            if not value:
                await reply(field("Model", get_gemini_model()))
            else:
                db.set(SETTINGS_COLLECTION, "gemini_model", value)
                await reply(field("Model", value))
            return

        if subcommand == "tokens":
            if value and value.isdigit() and int(value) > 0:
                db.set(SETTINGS_COLLECTION, "max_output_tokens", int(value))
                await reply(field("Max output tokens", int(value)))
            elif value:
                await reply(error_text(f"Invalid token limit: {value}."))
            else:
                await reply(field("Max output tokens", get_max_output_tokens()))
            return

        if subcommand == "voice":
            enabled = not get_voice_generation_enabled()
            set_voice_generation_enabled(enabled)
            await reply(field("Voice", "ON" if enabled else "OFF"))
            return

        if subcommand == "add" and value:
            if value in keys:
                await reply(error_text("Key already added."))
            else:
                keys.append(value)
                db.set(SETTINGS_COLLECTION, "gemini_keys", keys)
                await reply("<b>Key added!</b>")
            return

        if subcommand in ("set", "del") and value:
            if not value.isdigit() or not 0 < int(value) <= len(keys):
                await reply(error_text(f"Invalid key number: {value}."))
                return
            index = int(value) - 1
            if subcommand == "set":
                _key_cooldowns.pop(keys[index], None)
                db.set(SETTINGS_COLLECTION, "current_key_index", index)
                await reply(field("Current key", value))
            else:
                forget_key(keys.pop(index))
                db.set(SETTINGS_COLLECTION, "gemini_keys", keys)
                if index < current_index:
                    current_index -= 1
                db.set(SETTINGS_COLLECTION, "current_key_index", max(0, min(current_index, len(keys) - 1)))
                await reply(field("Key deleted", value))
            return

        if subcommand == "role":
            roles = await fetch_roles()
            if not value:
                await reply(role_list(roles) if roles else error_text("No roles found."))
            elif value.lower() in roles:
                db.set(SETTINGS_COLLECTION, "default_role", value.lower())
                await reply(field("Default role", value.lower()))
            else:
                await reply(error_text(f"Role {value.lower()} not found."))
            return

        if subcommand == "history":
            numbers = args[2:4]
            if numbers and all(n.isdigit() for n in numbers):
                head, tail = int(numbers[0]), int(numbers[-1])
                if tail < 1:
                    await reply(error_text("History tail must be at least 1."))
                    return
                db.set(SETTINGS_COLLECTION, "history_head", head)
                db.set(SETTINGS_COLLECTION, "history_tail", tail)
                await reply(f"{field('History head', head)}\n{field('History tail', tail)}")
                return

        if subcommand and not (subcommand == "history" and not value):
            await reply(SETWCHAT_USAGE)
            return

        active_keys = get_gemini_keys()
        if keys:
            keys_list = "\n".join(f"{i + 1}. <code>{html.escape(k)}</code>" for i, k in enumerate(keys))
        else:
            keys_list = "(using config key)" if active_keys else "None"
        current_key = active_keys[current_index % len(active_keys)] if active_keys else "None"
        head, tail = get_history_limits()
        menu_text = "\n".join([
            f"<b>Keys:</b>\n{keys_list}\n",
            field("Current key", current_key),
            field("Model", get_gemini_model()),
            field("Voice", "ON" if get_voice_generation_enabled() else "OFF"),
            field("Default role", db.get(SETTINGS_COLLECTION, "default_role") or "default"),
            field("Max output tokens", get_max_output_tokens()),
            field("History head", head),
            field("History tail", tail),
        ])
        if len(menu_text) > MAX_TEXT_LEN:
            plain = html.unescape(re.sub(r"</?(?:b|code)>", "", menu_text))
            await send_text_file(client, message.chat.id, plain, name="menu", caption="Wchat settings", instant=True)
        else:
            await reply(menu_text)
    except Exception as e:
        await report_error(client, "Setwchat command error", e, instant=True)


@Client.on_message(filters.command("wtest", prefix) & filters.me)
async def wtest_command(client: Client, message: Message):
    reply = partial(edit_message, client, message)

    try:
        await reply("<b>Testing Gemini keys...</b>")
        gemini_keys = get_gemini_keys()
        if not gemini_keys:
            await reply(error_text("No Gemini keys configured."))
            return
        model = get_gemini_model()
        lines = ["Gemini API key test results (wchat)\n", f"Model: {model}\n", "-" * 40]
        for idx, key in enumerate(gemini_keys):
            try:
                async with GEMINI_SEMAPHORE:
                    response = await get_gemini_client(key).aio.models.generate_content(
                        model=model,
                        contents="ping",
                        config=build_generation_config(),
                    )
                result = "OK" if response.text else "No response"
                _key_cooldowns.pop(key, None)
            except Exception as e:
                if _is_key_error(e):
                    mark_key_failed(key, e)
                result = f"ERROR: {e.__class__.__name__}: {str(e)[:80]}"
            lines.append(f"{idx + 1}. {key[:10]}... → {result}")
        await send_text_file(
            client, message.chat.id, "\n".join(lines),
            name="wtest", caption="Gemini API key test results (wchat)", instant=True,
        )
        await instant_reply(message.delete, [], {}, client)
    except Exception as e:
        await report_error(client, "Wtest command error", e, instant=True)


modules_help["wchat"] = {
    "wchat on/off/del/all/r [topic_id]": "Enable, disable or reset wchat for a topic and delete history",
    "wrole [group|topic] [topic_id] [role]": "Set or reset the group/topic custom role",
    "wswitch [topic_id] [role]": "Show roles or switch the role for a topic",
    "setwchat add/set/del [key|number]": "Add, select or delete a Gemini API key",
    "setwchat": "Show Gemini settings (alias: setwc)",
    "setwchat model [name]": "Show or set the Gemini model",
    "setwchat voice": "Turn voice replies on or off",
    "setwchat role [role]": "Show roles or set the default role",
    "setwchat history [head] [tail]": "Set chat history limits",
    "setwchat tokens [n]": "Show or set the maximum output tokens per reply",
    "wtest": "Test Gemini API keys",
}
