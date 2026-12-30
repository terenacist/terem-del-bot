import asyncio
import os
import sqlite3
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import Message, BusinessMessagesDeleted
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


# ---------- БАЗА ДАННЫХ ----------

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
            date INTEGER,
            PRIMARY KEY (business_connection_id, chat_id, message_id)
        )
    """)
    # Миграция: если таблица уже была создана старой версией, добавим новые колонки
    cols = [r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()]
    if "local_path" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN local_path TEXT")
    if "reply_to_message_id" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN reply_to_message_id INTEGER")
    conn.commit()
    conn.close()


def save_message_db(
    business_connection_id: str,
    chat_id: int,
    message_id: int,
    sender_name: str,
    sender_id: int,
    content_type: str | None,
    text: str | None,
    caption: str | None,
    file_id: str | None,
    local_path: str | None,
    reply_to_message_id: int | None,
    date: int,
):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        INSERT OR REPLACE INTO messages
        (business_connection_id, chat_id, message_id, sender_name, sender_id,
         content_type, text, caption, file_id, local_path, reply_to_message_id, date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        business_connection_id, chat_id, message_id, sender_name, sender_id,
        content_type, text, caption, file_id, local_path, reply_to_message_id, date
    ))
    conn.commit()
    conn.close()


def get_message_by_id(business_connection_id: str, chat_id: int, message_id: int):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT message_id, sender_name, sender_id, content_type, text, caption,
               file_id, local_path, date
        FROM messages
        WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?
    """, (business_connection_id, chat_id, message_id)).fetchone()
    conn.close()
    return row


def get_messages_batch(business_connection_id: str, chat_id: int, ids: list[int]):
    conn = sqlite3.connect(DB_PATH)
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(f"""
        SELECT message_id, sender_name, sender_id, content_type, text, caption,
               file_id, local_path, date
        FROM messages
        WHERE business_connection_id = ? AND chat_id = ? AND message_id IN ({placeholders})
    """, [business_connection_id, chat_id] + ids).fetchall()
    conn.close()
    return rows


# ---------- ХЕЛПЕРЫ ДЛЯ МЕДИА ----------

def extract_media(msg: Message):
    """Возвращает (file_id, content_type) или (None, None)."""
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


async def download_media(file_id: str, chat_id: int, message_id: int, content_type: str) -> str | None:
    """Скачивает медиа локально. Возвращает путь или None при ошибке."""
    try:
        ext = {
            "photo": "jpg",
            "video": "mp4",
            "voice": "ogg",
            "video_note": "mp4",
            "animation": "mp4",
            "document": "bin",
            "audio": "mp3",
        }.get(content_type, "bin")
        dest = os.path.join(MEDIA_DIR, f"{chat_id}_{message_id}.{ext}")
        await bot.download(file_id, destination=dest)
        return dest
    except Exception as e:
        print(f"[download_media] error: {e}")
        return None


async def send_media_to_owner(content_type: str, file_id: str | None, local_path: str | None, caption: str):
    """Отправляет медиа владельцу: сначала пробует локальный файл, потом file_id."""
    source = local_path if (local_path and os.path.exists(local_path)) else file_id
    if not source:
        return False
    try:
        if content_type == "photo":
            await bot.send_photo(OWNER_ID, source, caption=caption)
        elif content_type == "video":
            await bot.send_video(OWNER_ID, source, caption=caption)
        elif content_type == "voice":
            await bot.send_voice(OWNER_ID, source, caption=caption)
        elif content_type == "video_note":
            await bot.send_video_note(OWNER_ID, source)
        elif content_type == "animation":
            await bot.send_animation(OWNER_ID, source, caption=caption)
        elif content_type == "document":
            await bot.send_document(OWNER_ID, source, caption=caption)
        elif content_type == "audio":
            await bot.send_audio(OWNER_ID, source, caption=caption)
        else:
            return False
        return True
    except Exception as e:
        print(f"[send_media_to_owner] error: {e}")
        # Если локальный файл не сработал, пробуем file_id
        if local_path and os.path.exists(local_path) and file_id:
            try:
                return await send_media_to_owner(content_type, file_id, None, caption)
            except Exception:
                return False
        return False


# ---------- ОБРАБОТЧИКИ ----------

# 1. Кэшируем каждое входящее Business-сообщение (текст + медиа)
@router.business_message()
async def handle_business_message(msg: Message):
    if not msg.business_connection_id:
        return

    sender = msg.from_user
    sender_name = sender.full_name if sender else "Неизвестно"
    sender_id = sender.id if sender else 0

    file_id, content_type = extract_media(msg)

    local_path = None
    if file_id and content_type:
        local_path = await download_media(
            file_id, msg.chat.id, msg.message_id, content_type
        )

    reply_to_id = msg.reply_to_message.message_id if msg.reply_to_message else None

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
        date=int(msg.date.timestamp()) if msg.date else int(time.time()),
    )


# 2. Реплай: ищем сообщение, на которое ответили, в БД
# В Business-сообщениях Telegram часто НЕ отдаёт reply_to_message,
# поэтому используем reply_to_message, если он есть, а иначе — не сработаем,
# но дополнительно проверяем всю историю по reply_to_message_id.
@router.business_message(F.reply_to_message)
async def handle_reply_to_save(msg: Message):
    if not msg.business_connection_id:
        return

    replied = msg.reply_to_message
    if not replied:
        return

    target_id = replied.message_id

    row = get_message_by_id(msg.business_connection_id, msg.chat.id, target_id)

    if not row:
        await bot.send_message(
            OWNER_ID,
            f"⚠️ Вы ответили на сообщение (ID: {target_id}), но в базе его нет.\n"
            f"Возможно, оно было отправлено до запуска бота или уже удалено."
        )
        return

    message_id, sender_name, sender_id, content_type, text, caption, file_id, local_path, date = row
    ts = datetime.fromtimestamp(date).strftime("%Y-%m-%d %H:%M:%S") if date else "неизвестно"

    report = (
        f"📌 *Сохранено по реплаю*\n"
        f"От: {sender_name} (ID: {sender_id})\n"
        f"Время: {ts}\n"
        f"Тип: {content_type}\n"
    )
    if text:
        report += f"\n{text}"
    if caption:
        report += f"\n{caption}"

    await bot.send_message(OWNER_ID, report, parse_mode="Markdown")

    if content_type in ("photo", "video", "voice", "video_note", "animation", "document", "audio"):
        ok = await send_media_to_owner(content_type, file_id, local_path, caption=f"📎 ID: {message_id}")
        if not ok:
            await bot.send_message(OWNER_ID, "⚠️ Медиа не удалось скачать (возможно, уже сгорело).")


# 3. Удаление сообщений
@router.deleted_business_messages()
async def handle_deleted(event: BusinessMessagesDeleted):
    conn_id = event.business_connection_id
    chat_id = event.chat.id
    ids = event.message_ids

    rows = get_messages_batch(conn_id, chat_id, ids)

    if not rows:
        await bot.send_message(
            OWNER_ID,
            f"⚠️ Событие удаления, но в базе записей нет.\n"
            f"chat_id: {chat_id}\nmessage_ids: {ids}"
        )
        return

    for row in rows:
        message_id, sender_name, sender_id, content_type, text, caption, file_id, local_path, date = row
        ts = datetime.fromtimestamp(date).strftime("%Y-%m-%d %H:%M:%S") if date else "неизвестно"

        report = (
            f"🗑 *Удалённое сообщение*\n"
            f"От: {sender_name}\n"
            f"Время: {ts}\n"
            f"Тип: {content_type}\n"
        )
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
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
