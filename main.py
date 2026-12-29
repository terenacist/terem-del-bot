import asyncio
import os
import sqlite3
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
            date INTEGER,
            PRIMARY KEY (business_connection_id, chat_id, message_id)
        )
    """)
    conn.commit()
    conn.close()


def save_message(msg: Message, business_connection_id: str):
    conn = sqlite3.connect(DB_PATH)
    sender = msg.from_user
    sender_name = sender.full_name if sender else "Неизвестно"
    sender_id = sender.id if sender else 0

    file_id = None
    if msg.photo:
        file_id = msg.photo[-1].file_id
    elif msg.document:
        file_id = msg.document.file_id
    elif msg.video:
        file_id = msg.video.file_id
    elif msg.voice:
        file_id = msg.voice.file_id
    elif msg.audio:
        file_id = msg.audio.file_id

    conn.execute("""
        INSERT OR REPLACE INTO messages
        (business_connection_id, chat_id, message_id, sender_name, sender_id,
         content_type, text, caption, file_id, date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        business_connection_id,
        msg.chat.id,
        msg.message_id,
        sender_name,
        sender_id,
        msg.content_type.value if msg.content_type else None,
        msg.text,
        msg.caption,
        file_id,
        msg.date.timestamp() if msg.date else 0,
    ))
    conn.commit()
    conn.close()


def get_message(business_connection_id: str, chat_id: int, message_id: int):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT message_id, sender_name, sender_id, content_type, text, caption, file_id, date
        FROM messages
        WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?
    """, (business_connection_id, chat_id, message_id)).fetchone()
    conn.close()
    return row


# 1. Кэшировать все входящие сообщения
@router.business_message()
async def handle_business_message(msg: Message):
    if msg.business_connection_id:
        save_message(msg, msg.business_connection_id)


# 2. Ответ на сообщение → извлечь и отправить владельцу
@router.business_message(F.reply_to_message)
async def handle_reply(msg: Message):
    if not msg.business_connection_id:
        return

    replied = msg.reply_to_message
    if not replied:
        return

    row = get_message(
        msg.business_connection_id,
        replied.chat.id,
        replied.message_id
    )

    if not row:
        await bot.send_message(
            OWNER_ID,
            f"⚠️ Вы ответили на сообщение, но в базе его нет.\n"
            f"message_id: {replied.message_id}"
        )
        return

    msg_id, sender_name, sender_id, content_type, text, caption, file_id, date = row
    ts = datetime.fromtimestamp(date).strftime("%Y-%m-%d %H:%M:%S") if date else "неизвестно"

    report = (
        f"📌 *Сообщение, на которое вы ответили*\n"
        f"Отправитель: {sender_name} (ID: {sender_id})\n"
        f"Время: {ts}\n"
        f"Тип: {content_type}\n"
    )
    if text:
        report += f"\nТекст:\n{text}"
    if caption:
        report += f"\nПодпись: {caption}"

    await bot.send_message(OWNER_ID, report, parse_mode="Markdown")

    if file_id:
        try:
            if content_type == "photo":
                await bot.send_photo(OWNER_ID, file_id)
            elif content_type == "video":
                await bot.send_video(OWNER_ID, file_id)
            elif content_type == "voice":
                await bot.send_voice(OWNER_ID, file_id)
            elif content_type == "audio":
                await bot.send_audio(OWNER_ID, file_id)
            elif content_type == "document":
                await bot.send_document(OWNER_ID, file_id)
        except Exception as e:
            await bot.send_message(OWNER_ID, f"(не удалось переслать медиа: {e})")


# 3. Обработка удаления (как раньше)
@router.deleted_business_messages()
async def handle_deleted(event: BusinessMessagesDeleted):
    conn_id = event.business_connection_id
    chat_id = event.chat.id
    ids = event.message_ids

    conn = sqlite3.connect(DB_PATH)
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(f"""
        SELECT message_id, sender_name, sender_id, content_type, text, caption, file_id, date
        FROM messages
        WHERE business_connection_id = ? AND chat_id = ? AND message_id IN ({placeholders})
    """, [conn_id, chat_id] + ids).fetchall()
    conn.close()

    if not rows:
        await bot.send_message(
            OWNER_ID,
            f"⚠️ Событие удаления, но в базе записей нет.\nchat_id: {chat_id}\nmessage_ids: {ids}"
        )
        return

    for row in rows:
        msg_id, sender_name, sender_id, content_type, text, caption, file_id, date = row
        ts = datetime.fromtimestamp(date).strftime("%Y-%m-%d %H:%M:%S") if date else "неизвестно"
        report = f"🗑 *Удалённое сообщение*\nОт: {sender_name}\nВремя: {ts}\nТип: {content_type}\n"
        if text:
            report += f"\n{text}"
        if caption:
            report += f"\n{caption}"
        await bot.send_message(OWNER_ID, report, parse_mode="Markdown")
        if file_id:
            try:
                if content_type == "photo":
                    await bot.send_photo(OWNER_ID, file_id)
                elif content_type == "video":
                    await bot.send_video(OWNER_ID, file_id)
                elif content_type == "voice":
                    await bot.send_voice(OWNER_ID, file_id)
                elif content_type == "audio":
                    await bot.send_audio(OWNER_ID, file_id)
                elif content_type == "document":
                    await bot.send_document(OWNER_ID, file_id)
            except Exception as e:
                await bot.send_message(OWNER_ID, f"(ошибка: {e})")


async def main():
    init_db()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())