import asyncio
import io
import os
import sqlite3
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, Router
from aiogram.types import Message, BusinessMessagesDeleted, BufferedInputFile
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID"))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

DB_PATH = "messages.db"
MEDIA_DIR = "media"
os.makedirs(MEDIA_DIR, exist_ok=True)


# ---------- БАЗА ----------

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            business_connection_id TEXT,
            chat_id INTEGER,
            message_id INTEGER,
            sender_name TEXT,
            sender_id INTEGER,
            content_type TEXT,
            text TEXT,
            caption TEXT,
            file_id TEXT,
            local_path TEXT,
            reply_to_message_id INTEGER,
            is_ephemeral INTEGER DEFAULT 0,
            date INTEGER,
            PRIMARY KEY (business_connection_id, chat_id, message_id)
        )
    """)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()]
    if "local_path" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN local_path TEXT")
    if "reply_to_message_id" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN reply_to_message_id INTEGER")
    if "is_ephemeral" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN is_ephemeral INTEGER DEFAULT 0")
    conn.commit()
    conn.close()


def save_message_db(
    business_connection_id, chat_id, message_id, sender_name, sender_id,
    content_type, text, caption, file_id, local_path, reply_to_message_id, is_ephemeral, date
):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        INSERT OR REPLACE INTO messages
        (business_connection_id, chat_id, message_id, sender_name, sender_id,
         content_type, text, caption, file_id, local_path, reply_to_message_id, is_ephemeral, date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        business_connection_id, chat_id, message_id, sender_name, sender_id,
        content_type, text, caption, file_id, local_path, reply_to_message_id, is_ephemeral, date
    ))
    conn.commit()
    conn.close()


def get_message_by_id(business_connection_id, chat_id, message_id):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT message_id, sender_name, sender_id, content_type, text, caption,
               file_id, local_path, is_ephemeral, date
        FROM messages
        WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?
    """, (business_connection_id, chat_id, message_id)).fetchone()
    conn.close()
    return row


def get_messages_batch(business_connection_id, chat_id, ids):
    conn = sqlite3.connect(DB_PATH)
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(f"""
        SELECT message_id, sender_name, sender_id, content_type, text, caption,
               file_id, local_path, is_ephemeral, date
        FROM messages
        WHERE business_connection_id = ? AND chat_id = ? AND message_id IN ({placeholders})
    """, [business_connection_id, chat_id] + ids).fetchall()
    conn.close()
    return rows


# ---------- МЕДИА ----------

def extract_media(msg: Message):
    if msg.photo:
        return msg.photo[-1].file_id, "photo"
    if msg.video:
        return msg.video.file_id, "video"
    if msg.voice:
        return msg.voice.file_id, "voice"
    if msg.video_note:
        return msg.video_note.file_id, "video_note"
    if msg.animation:
        return msg.animation.file_id, "animation"
    if msg.document:
        return msg.document.file_id, "document"
    if msg.audio:
        return msg.audio.file_id, "audio"
    return None, None


async def download_bytes(file_id) -> bytes | None:
    try:
        file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(file.file_path, buf)
        buf.seek(0)
        return buf.read()
    except Exception as e:
        print(f"[download_bytes] error: {e}")
        return None


async def send_bytes_to_owner(content_type, data: bytes, caption: str):
    try:
        if content_type == "photo":
            await bot.send_photo(OWNER_ID, BufferedInputFile(data, filename="photo.jpg"), caption=caption)
        elif content_type == "video":
            await bot.send_video(OWNER_ID, BufferedInputFile(data, filename="video.mp4"), caption=caption)
        elif content_type == "voice":
            await bot.send_voice(OWNER_ID, BufferedInputFile(data, filename="voice.ogg"), caption=caption)
        elif content_type == "video_note":
            await bot.send_video_note(OWNER_ID, BufferedInputFile(data, filename="video_note.mp4"))
        elif content_type == "animation":
            await bot.send_animation(OWNER_ID, BufferedInputFile(data, filename="animation.mp4"), caption=caption)
        elif content_type == "document":
            await bot.send_document(OWNER_ID, BufferedInputFile(data, filename="document.bin"), caption=caption)
        elif content_type == "audio":
            await bot.send_audio(OWNER_ID, BufferedInputFile(data, filename="audio.mp3"), caption=caption)
        else:
            await bot.send_message(OWNER_ID, caption)
        return True
    except Exception as e:
        print(f"[send_bytes_to_owner] error: {e}")
        return False


async def send_media_to_owner(content_type, file_id, local_path, caption):
    """Сначала пробует байты, потом локальный файл, потом file_id."""
    if file_id:
        data = await download_bytes(file_id)
        if data:
            return await send_bytes_to_owner(content_type, data, caption)

    if local_path and os.path.exists(local_path):
        try:
            with open(local_path, "rb") as f:
                data = f.read()
            return await send_bytes_to_owner(content_type, data, caption)
        except Exception as e:
            print(f"[send_media_to_owner] local error: {e}")

    if file_id:
        try:
            if content_type == "photo":
                await bot.send_photo(OWNER_ID, file_id, caption=caption)
            elif content_type == "video":
                await bot.send_video(OWNER_ID, file_id, caption=caption)
            elif content_type == "voice":
                await bot.send_voice(OWNER_ID, file_id, caption=caption)
            elif content_type == "video_note":
                await bot.send_video_note(OWNER_ID, file_id)
            elif content_type == "animation":
                await bot.send_animation(OWNER_ID, file_id, caption=caption)
            elif content_type == "document":
                await bot.send_document(OWNER_ID, file_id, caption=caption)
            elif content_type == "audio":
                await bot.send_audio(OWNER_ID, file_id, caption=caption)
            else:
                return False
            return True
        except Exception as e:
            print(f"[send_media_to_owner] file_id error: {e}")
            return False

    return False


# ---------- ОБРАБОТЧИКИ ----------

@router.business_message()
async def handle_business_message(msg: Message):
    if not msg.business_connection_id:
        return

    sender = msg.from_user
    sender_name = sender.full_name if sender else "Неизвестно"
    sender_id = sender.id if sender else 0

    file_id, content_type = extract_media(msg)

    is_protected = bool(getattr(msg, "has_protected_content", False))
    is_spoiler = bool(getattr(msg, "has_media_spoiler", False))
    is_ephemeral = 1 if (is_protected or is_spoiler) else 0

    local_path = None
    if file_id and content_type:
        data = await download_bytes(file_id)
        if data:
            ext = {
                "photo": "jpg", "video": "mp4", "voice": "ogg",
                "video_note": "mp4", "animation": "mp4",
                "document": "bin", "audio": "mp3",
            }.get(content_type, "bin")
            local_path = os.path.join(MEDIA_DIR, f"{msg.chat.id}_{msg.message_id}.{ext}")
            with open(local_path, "wb") as f:
                f.write(data)

    reply_to_id = msg.reply_to_message.message_id if msg.reply_to_message else None

    print(f"[business_message] id={msg.message_id} type={content_type} protected={is_protected} "
          f"spoiler={is_spoiler} saved={'yes' if local_path else 'no'} reply_to={reply_to_id}")

    save_message_db(
        business_connection_id=msg.business_connection_id,
        chat_id=msg.chat.id,
        message_id=msg.message_id,
        sender_name=sender_name,
        sender_id=sender_id,
        content_type=content_type or (msg.content_type.value if msg.content_type else "text"),
        text=msg.text,
        caption=msg.caption,
        file_id=file_id,
        local_path=local_path,
        reply_to_message_id=reply_to_id,
        is_ephemeral=is_ephemeral,
        date=int(msg.date.timestamp()) if msg.date else int(time.time()),
    )

    # Защищённое/скрытое медиа — сразу перезаливаем в ЛС владельцу
    if is_ephemeral and (local_path or file_id) and content_type in (
        "photo", "video", "voice", "video_note", "animation", "document", "audio"
    ):
        caption = f"🔒 Защищённое медиа (ID: {msg.message_id})"
        if msg.caption:
            caption += f"\n{msg.caption}"
        ok = await send_media_to_owner(content_type, file_id, local_path, caption)
        if not ok:
            await bot.send_message(OWNER_ID, f"⚠️ Не удалось перезалить (ID: {msg.message_id})")

    if msg.reply_to_message:
        await process_reply(msg)


async def process_reply(msg: Message):
    replied = msg.reply_to_message
    if not replied:
        return

    target_id = replied.message_id
    row = get_message_by_id(msg.business_connection_id, msg.chat.id, target_id)

    if not row:
        print(f"[reply] row not found for {target_id}, skip")
        return

    _, _, _, db_type, text, caption, db_file_id, db_local_path, is_ephemeral, _ = row

    if not is_ephemeral:
        print(f"[reply] id={target_id} не временное, пропускаем")
        return

    ok = await send_media_to_owner(db_type, db_file_id, db_local_path, f"📸 По реплаю (ID: {target_id})")
    if not ok:
        await bot.send_message(OWNER_ID, f"⚠️ Не удалось отправить (ID: {target_id})")


@router.deleted_business_messages()
async def handle_deleted(event: BusinessMessagesDeleted):
    conn_id = event.business_connection_id
    chat_id = event.chat.id
    ids = event.message_ids

    rows = get_messages_batch(conn_id, chat_id, ids)

    if not rows:
        await bot.send_message(
            OWNER_ID,
            f"⚠️ Удаление, но в базе нет.\nchat_id: {chat_id}\nids: {ids}"
        )
        return

    for row in rows:
        message_id, sender_name, sender_id, content_type, text, caption, file_id, local_path, is_ephemeral, date = row
        ts = datetime.fromtimestamp(date).strftime("%Y-%m-%d %H:%M:%S") if date else "неизвестно"
        report = f"🗑 *Удалено*\nОт: {sender_name}\nВремя: {ts}\nТип: {content_type}\n"
        if text:
            report += f"\n{text}"
        if caption:
            report += f"\n{caption}"
        await bot.send_message(OWNER_ID, report, parse_mode="Markdown")
        if content_type in ("photo", "video", "voice", "video_note", "animation", "document", "audio"):
            await send_media_to_owner(content_type, file_id, local_path, caption=f"📎 ID: {message_id}")


# ---------- ЗАПУСК ----------

async def main():
    init_db()
    await dp.start_polling(
        bot,
        allowed_updates=[
            "message",
            "business_connection",
            "business_message",
            "edited_business_message",
            "deleted_business_messages",
        ],
    )


if __name__ == "__main__":
    asyncio.run(main())
