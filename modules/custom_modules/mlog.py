import asyncio
import inspect
import os
from asyncio import sleep
from collections import defaultdict

from pyrogram import Client, filters, raw
from pyrogram.errors import (
    BadRequest,
    FileReferenceExpired,
    FileReferenceInvalid,
    TopicClosed,
    TopicDeleted,
)
from pyrogram.types import Message, ReplyParameters

from utils import modules_help, prefix
from utils.db import db

mlog_enabled = filters.create(lambda _, __, ___: db.get("custom.mlog", "status", False))

TOPIC_GONE_ERRORS = ("TOPIC_DELETED", "TOPIC_ID_INVALID", "TOP_MSG_ID_INVALID", "REPLY_TO_INVALID")

user_media_cache = defaultdict(list)
media_processing_tasks = {}


def _param_name(func, candidates):
    params = inspect.signature(func).parameters
    return next((name for name in candidates if name in params), candidates[0])


async def edit_topic_title(client: Client, chat_id, topic_id, title):
    func = client.edit_forum_topic
    kwargs = {
        _param_name(func, ("message_thread_id", "topic_id")): topic_id,
        _param_name(func, ("name", "title")): title,
    }
    return await func(chat_id=chat_id, **kwargs)


async def reopen_topic(client: Client, chat_id, topic_id):
    func = client.reopen_forum_topic
    kwargs = {_param_name(func, ("message_thread_id", "topic_id")): topic_id}
    return await func(chat_id=chat_id, **kwargs)


def get_group_data(group_id):
    return db.get(f"custom.mlog", str(group_id), {})


def update_group_data(group_id, data):
    db.set(f"custom.mlog", str(group_id), data)


@Client.on_message(filters.command(["mlog"], prefix) & filters.me, group=2)
async def mlog(_, message: Message):
    if len(message.command) < 2 or message.command[1].lower() not in ["on", "off"]:
        return await message.edit(f"<b>Usage:</b> <code>{prefix}mlog [on/off]</code>")
    status = message.command[1].lower() == "on"
    db.set("custom.mlog", "status", status)
    await message.edit(f"<b>Media logging is now {'enabled' if status else 'disabled'}</b>")


@Client.on_message(filters.command(["msetchat"], prefix) & filters.me, group=2)
async def set_chat(_, message: Message):
    if len(message.command) < 2:
        return await message.edit(f"<b>Usage:</b> <code>{prefix}msetchat [chat_id]</code>")
    try:
        chat_id = message.command[1]
        chat_id = int("-100" + chat_id if not chat_id.startswith("-100") else chat_id)
        db.set("custom.mlog", "chat", chat_id)
        await message.edit(f"<b>Chat ID set to {chat_id}</b>")
    except ValueError:
        await message.edit("<b>Invalid chat ID</b>")


@Client.on_message(filters.command(["mrename", "m"], prefix) & filters.me, group=2)
async def rename_topic(client: Client, message: Message):
    try:
        user_id = int(message.command[1]) if len(message.command) > 1 else message.chat.id
        chat_id = db.get("custom.mlog", "chat")
        if not chat_id:
            status_msg = await message.edit(
                f"<b>No Chat ID is set. Use {prefix}msetchat to set the Chat ID.</b>",
            )
            await sleep(1)
            return await status_msg.delete()

        group_data = get_group_data(chat_id)
        user_topics = group_data.get("user_topics", {})
        topic_id = user_topics.get(str(user_id))
        if not topic_id:
            status_msg = await message.edit(f"<b>No topic found for user ID {user_id}.</b>")
            await sleep(1)
            return await status_msg.delete()

        try:
            user = await client.get_users(user_id)
        except Exception as e:
            if "PEER_ID_INVALID" in str(e):
                await client.send_message(
                    chat_id=chat_id,
                    message_thread_id=topic_id,
                    text="This is topic for deleted account",
                )
                status_msg = await message.edit(
                    "<b>Account Deleted, Topic Found.</b>",
                )
                await sleep(1)
                return await status_msg.delete()
            raise

        try:
            await edit_topic_title(client, chat_id, topic_id, user.first_name)
            status_msg = await message.edit(
                f"<b>Topic renamed to '{user.first_name}'.</b>",
            )
        except Exception as e:
            if "TOPIC_NOT_MODIFIED" in str(e):
                status_msg = await message.edit(
                    f"<b>Topic name is already '{user.first_name}'.</b>",
                )
            else:
                raise e

        info_message = (
            f"<b>Chat Name:</b> {user.full_name}\n"
            f"<b>User ID:</b> {user.id}\n"
            f"<b>Username:</b> @{user.username or 'N/A'}\n"
            f"<b>Phone No:</b> +{user.phone_number or 'N/A'}"
        )
        info_msg = await client.send_message(
            chat_id=chat_id,
            message_thread_id=topic_id,
            text=info_message,
        )
        await info_msg.pin()
        await sleep(1)
        await status_msg.delete()
    except ValueError:
        status_msg = await message.edit("<b>Invalid user ID</b>")
        await sleep(1)
        return await status_msg.delete()
    except Exception as e:
        status_msg = await message.edit(f"<b>Error:</b> {str(e)}")
        await sleep(1)
        return await status_msg.delete()


@Client.on_message(filters.command(["mtopic", "mt"], prefix) & filters.me, group=2)
async def find_topic(client: Client, message: Message):
    if len(message.command) < 2:
        return await message.edit(f"<b>Usage:</b> <code>{prefix}mtopic [message_id]</code>")

    try:
        msg_id = int(message.command[1])
    except ValueError:
        status_msg = await message.edit("<b>Invalid message ID.</b>")
        await sleep(1)
        return await status_msg.delete()

    chat_id = db.get("custom.mlog", "chat")
    if not chat_id:
        status_msg = await message.edit(
            f"<b>No Chat ID is set. Use {prefix}msetchat to set the Chat ID.</b>",
        )
        await sleep(1)
        return await status_msg.delete()

    await message.edit("<b>Looking up message...</b>")

    try:
        target_msg = await client.get_messages(chat_id, msg_id)
    except Exception as e:
        status_msg = await message.edit(f"<b>Error fetching message:</b> {str(e)}")
        await sleep(1)
        return await status_msg.delete()

    if not target_msg or target_msg.empty:
        status_msg = await message.edit(f"<b>No message found with ID {msg_id}.</b>")
        await sleep(1)
        return await status_msg.delete()

    topic_id = target_msg.message_thread_id
    if not topic_id:
        status_msg = await message.edit("<b>That message isn't inside any topic (General chat).</b>")
        await sleep(2)
        return await status_msg.delete()

    group_data = get_group_data(chat_id)
    user_topics = group_data.get("user_topics", {})
    owner_user_id = next((uid for uid, tid in user_topics.items() if tid == topic_id), None)

    sender_name = None
    if target_msg.from_user:
        sender_name = target_msg.from_user.first_name
    elif target_msg.sender_chat:
        sender_name = target_msg.sender_chat.title

    info_lines = [f"<b>📌 Found message {msg_id}</b>", f"<b>Topic ID:</b> <code>{topic_id}</code>"]
    if owner_user_id:
        info_lines.append(f"<b>Logged User ID:</b> <code>{owner_user_id}</code>")
    if sender_name:
        info_lines.append(f"<b>Sender:</b> {sender_name}")

    try:
        await client.send_message(
            chat_id=chat_id,
            message_thread_id=topic_id,
            reply_parameters=ReplyParameters(message_id=msg_id),
            text="\n".join(info_lines),
        )
        status_msg = await message.edit(f"<b>✅ Replied inside topic {topic_id}.</b>")
    except Exception as e:
        err = str(e)
        if "TOPIC_CLOSED" in err:
            try:
                await reopen_topic(client, chat_id, topic_id)
                await client.send_message(
                    chat_id=chat_id,
                    message_thread_id=topic_id,
                    reply_parameters=ReplyParameters(message_id=msg_id),
                    text="\n".join(info_lines),
                )
                status_msg = await message.edit(f"<b>✅ Reopened & replied inside topic {topic_id}.</b>")
            except Exception as e2:
                status_msg = await message.edit(f"<b>Error:</b> {str(e2)}")
        else:
            status_msg = await message.edit(f"<b>Error:</b> {err}")

    await sleep(1)
    await status_msg.delete()


@Client.on_message(
    mlog_enabled
    & filters.incoming
    & filters.private
    & filters.media
    & ~filters.sticker
    & ~filters.me
    & ~filters.bot,
)
async def media_log(client: Client, message: Message):
    user_id = message.from_user.id
    user_media_cache[user_id].append(message)
    if user_id not in media_processing_tasks:
        media_processing_tasks[user_id] = asyncio.create_task(
            process_media(client, message.from_user),
        )


def topic_is_gone(error):
    if isinstance(error, TopicDeleted):
        return True
    text = str(getattr(error, "ID", "") or error).upper()
    return isinstance(error, BadRequest) and any(key in text for key in TOPIC_GONE_ERRORS)


def user_info_text(user):
    return (
        f"<b>Chat Name:</b> {user.full_name}\n"
        f"<b>User ID:</b> {user.id}\n"
        f"<b>Username:</b> @{user.username or 'N/A'}\n"
        f"<b>Phone No:</b> +{user.phone_number or 'N/A'}"
    )


async def create_user_topic(client: Client, chat_id, user, user_topics):
    topic = await client.create_forum_topic(chat_id, user.first_name)
    topic_id = topic.id
    user_topics[str(user.id)] = topic_id
    update_group_data(chat_id, {**get_group_data(chat_id), "user_topics": user_topics})
    info = await client.send_message(
        chat_id=chat_id,
        message_thread_id=topic_id,
        text=user_info_text(user),
    )
    try:
        await info.pin()
    except Exception:
        pass
    return topic_id


async def topic_exists(client: Client, chat_id, topic_id):
    func = getattr(raw.functions.messages, "GetForumTopicsByID", None)
    if func is None:
        return None
    try:
        peer = await client.resolve_peer(chat_id)
        result = await client.invoke(func(peer=peer, topics=[topic_id]))
    except Exception:
        return None
    topics = list(getattr(result, "topics", []) or [])
    return any(
        type(t).__name__ == "ForumTopic" and getattr(t, "id", None) == topic_id for t in topics
    )


async def copy_to_topic(client: Client, media_message: Message, chat_id, topic_id, state):
    group_id = media_message.media_group_id
    if group_id:
        try:
            sent = await client.copy_media_group(
                chat_id=chat_id,
                from_chat_id=media_message.chat.id,
                message_id=media_message.id,
                message_thread_id=topic_id,
            )
            state["albums"].add(group_id)
            return list(sent or [])
        except (TopicClosed, FileReferenceExpired, FileReferenceInvalid):
            raise
        except Exception as e:
            if topic_is_gone(e):
                raise
    sent = await media_message.copy(chat_id=chat_id, message_thread_id=topic_id)
    return [sent] if sent is not None else []


async def send_media(client: Client, media_message: Message, user, chat_id, topic_id, user_topics, state):
    for attempt in range(1, 4):
        if not state["recreated"] and await topic_exists(client, chat_id, topic_id) is False:
            state["recreated"] = True
            topic_id = await create_user_topic(client, chat_id, user, user_topics)
        try:
            sent = await copy_to_topic(client, media_message, chat_id, topic_id, state)
        except (FileReferenceExpired, FileReferenceInvalid):
            await handle_self_destruct_media(client, media_message, chat_id, topic_id)
            return topic_id
        except TopicClosed:
            await reopen_topic(client, chat_id, topic_id)
            continue
        except Exception as e:
            if topic_is_gone(e) and not state["recreated"]:
                state["recreated"] = True
                topic_id = await create_user_topic(client, chat_id, user, user_topics)
                continue
            raise
        first = sent[0] if sent else None
        landed = getattr(first, "message_thread_id", None)
        if first is None or landed == topic_id:
            return topic_id
        if state["recreated"]:
            return topic_id
        for stray in sent:
            try:
                await stray.delete()
            except Exception:
                pass
        state["recreated"] = True
        topic_id = await create_user_topic(client, chat_id, user, user_topics)
    return topic_id


async def process_media(client: Client, user):
    user_id = user.id
    try:
        await asyncio.sleep(5)
        me = await client.get_me()
        if user_id == me.id:
            return
        chat_id = db.get("custom.mlog", "chat")
        if not chat_id:
            return await client.send_message(
                "me",
                f"Media Logger is on, but no Chat ID is set. Use {prefix}msetchat to set it.",
            )
        user_topics = get_group_data(chat_id).get("user_topics", {})
        topic_id = user_topics.get(str(user_id))
        state = {"recreated": False, "albums": set()}
        if not topic_id:
            topic_id = await create_user_topic(client, chat_id, user, user_topics)
        while user_media_cache.get(user_id):
            for media_message in user_media_cache.pop(user_id, []):
                if media_message.media_group_id in state["albums"]:
                    continue
                try:
                    topic_id = await send_media(
                        client, media_message, user, chat_id, topic_id, user_topics, state,
                    )
                except Exception as e:
                    print(f"Error logging media message {media_message.id}: {e}")
                await asyncio.sleep(1)
    except Exception as e:
        print(f"Error in media logger: {e}")
    finally:
        media_processing_tasks.pop(user_id, None)


async def handle_self_destruct_media(client: Client, message: Message, chat_id: int, topic_id: int):
    file_path = None
    try:
        file_path = await message.download()
        if not file_path:
            return
        if message.photo:
            await client.send_photo(chat_id, file_path, message_thread_id=topic_id)
        elif message.video_note:
            await client.send_video(chat_id, file_path, message_thread_id=topic_id)
        elif message.video:
            await client.send_video(chat_id, file_path, message_thread_id=topic_id)
        elif message.voice:
            await client.send_voice(chat_id, file_path, message_thread_id=topic_id)
        elif message.audio:
            await client.send_audio(chat_id, file_path, message_thread_id=topic_id)
        elif message.animation:
            await client.send_animation(chat_id, file_path, message_thread_id=topic_id)
        else:
            await client.send_document(chat_id, file_path, message_thread_id=topic_id)
    except Exception as e:
        print(f"Error handling self-destructing media: {e}")
    finally:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)


modules_help["mlog"] = {
    "mlog [on/off]": "Enable or disable media logging",
    "msetchat [chat_id]": "Set the chat ID for media logging",
    "mrename [user_id]": "Rename a user's topic",
    "mtopic [message_id]": "Reply inside the topic a given message belongs to (uses saved mlog chat)",
    "mt [message_id]": "Alias for mtopic",
}
