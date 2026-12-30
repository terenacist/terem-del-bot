import asyncio
import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from aiogram import Bot
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest,
                                TelegramForbiddenError, TelegramRetryAfter,
                                TelegramUnauthorizedError, TelegramConflictError)
from aiogram.types import FSInputFile, MessageEntity

ROOT = Path(__file__).resolve().parent
TYPES = {"photo": ".jpg", "video": ".mp4", "voice": ".ogg",
         "video_note": ".mp4", "animation": ".mp4", "document": ".bin",
         "audio": ".mp3", "sticker": ".webp"}
UPDATES = ["message", "business_connection", "business_message",
           "edited_business_message", "deleted_business_messages"]


def setup(db, owner):
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS archive_owner(id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS processed(uid INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS versions(
            id INTEGER PRIMARY KEY, conn TEXT, chat INTEGER, mid INTEGER,
            sender TEXT, author INTEGER, kind TEXT, body TEXT, fid TEXT,
            path TEXT, spoiler INTEGER, stamp INTEGER, reply INTEGER, hidden INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS lookup ON versions(conn,chat,mid,id);
        CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY, action TEXT, body TEXT, version INTEGER,
            attempts INTEGER DEFAULT 0, due REAL DEFAULT 0);
    """)
    with db:
        old = db.execute("SELECT id FROM archive_owner").fetchone()
        if old and old[0] != owner:
            raise ValueError("OWNER_ID отличается от владельца архива")
        db.execute("INSERT OR IGNORE INTO archive_owner VALUES (?)", (owner,))
        cols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
        if cols and not old:
            path = "local_path" if "local_path" in cols else "NULL"
            flag = "is_ephemeral" if "is_ephemeral" in cols else "0"
            db.execute(f"""
                INSERT INTO versions(conn,chat,mid,sender,author,kind,body,fid,path,spoiler,stamp)
                SELECT business_connection_id,chat_id,message_id,sender_name,sender_id,
                       content_type,coalesce(text,caption,''),file_id,{path},{flag},date
                FROM messages
            """)


class Archive:
    def __init__(self, db, owner, media):
        setup(db, owner)
        self.db, self.owner, self.media = db, owner, media
        media.mkdir(parents=True, exist_ok=True)
        self.connections = {}

    def latest(self, conn, chat, mid):
        return self.db.execute(
            "SELECT * FROM versions WHERE conn=? AND chat=? AND mid=? ORDER BY id DESC LIMIT 1",
            (conn, chat, mid)).fetchone()

    def queue(self, action, body="", version=None):
        self.db.execute("INSERT INTO jobs(action,body,version) VALUES (?,?,?)",
                        (action, body, version))

    def notify(self, body, hidden=False):
        for start in range(0, len(body), 2000):
            self.queue("hidden" if hidden else "text", body[start:start+2000])

    def report(self, title, row):
        stamp = datetime.fromtimestamp(row["stamp"] or 0, timezone.utc)
        self.notify(f"{title}\nЧат {row['chat']} · №{row['mid']}\n"
                    f"От {row['sender']} ({row['author']})\n"
                    f"Отправлено {stamp:%d.%m.%Y %H:%M:%S} UTC · {row['kind']}\n"
                    f"{'' if row['hidden'] else row['body'] or ''}")
        if row["hidden"]:
            self.notify(row["body"], hidden=True)
        if row["fid"] or row["path"]:
            self.queue("send", f"{title} · №{row['mid']}", row["id"])

    def save(self, msg, edited):
        key = msg.business_connection_id, msg.chat.id, msg.message_id
        previous = self.latest(*key)
        kind = msg.content_type.value
        media = next((name for name in TYPES if getattr(msg, name, None)), None)
        item = msg.photo[-1] if msg.photo else getattr(msg, media or "_missing", None)
        fid = item.file_id if item else None
        sender = msg.from_user
        reply = msg.reply_to_message
        spoiler = bool(msg.has_media_spoiler)
        body = msg.text or msg.caption or ""
        hidden = any(e.type == "spoiler" for e in (msg.entities or msg.caption_entities or []))
        if msg.has_protected_content:
            body, fid, spoiler, hidden = "🔒 Пересылка запрещена", None, False, False
        kind = media or kind
        if edited and previous and (body, fid, kind, spoiler, hidden) == tuple(
                previous[k] for k in ("body", "fid", "kind", "spoiler", "hidden")):
            return
        path = None
        if fid:
            suffix = Path(getattr(item, "file_name", None) or "").suffix
            if not suffix[1:].isalnum() or len(suffix) > 12:
                suffix = TYPES[kind]
            path = str(self.media / (uuid4().hex + suffix))
        vid = self.db.execute("""
            INSERT INTO versions(conn,chat,mid,sender,author,kind,body,fid,path,spoiler,stamp,reply,hidden)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (*key, sender.full_name if sender else "Неизвестно",
             sender.id if sender else 0, kind, body, fid, path, spoiler,
             int(msg.date.timestamp()), reply.message_id if reply else None, hidden)).lastrowid
        if fid:
            self.queue("download", version=vid)
        if edited:
            if previous:
                self.report("✏️ До правки", previous)
            else:
                self.notify("✏️ Исходной версии нет в архиве")
            self.report("После правки", self.latest(*key))
        elif hidden:
            self.report("🙈 Спойлер", self.latest(*key))
        elif spoiler and fid:
            self.report("🙈 Медиа под спойлером", self.latest(*key))
        if not edited and reply and sender and sender.id == self.owner:
            target = self.latest(*key[:2], reply.message_id)
            if target and (target["spoiler"] or target["hidden"]) and not reply.has_protected_content:
                self.report("↩️ По вашему ответу", target)

    async def handle(self, bot, update):
        uid = update.update_id
        if self.db.execute("SELECT 1 FROM processed WHERE uid=?", (uid,)).fetchone():
            return
        connection = update.business_connection
        event = (update.business_message or update.edited_business_message
                 or update.deleted_business_messages)
        if connection:
            self.connections[connection.id] = connection
        elif event:
            cid = event.business_connection_id
            if not cid:
                return
            if cid not in self.connections:
                try:
                    self.connections[cid] = await bot.get_business_connection(cid)
                except (TelegramBadRequest, TelegramForbiddenError):
                    logging.warning("Нет доступа к подключению для события %s", uid)
                    return
            current = self.connections[cid]
            if current.user.id != self.owner or not current.is_enabled:
                return
        with self.db:
            self.db.execute("INSERT INTO processed VALUES (?)", (uid,))
            if connection and connection.user.id == self.owner:
                self.notify("✅ Подключено" if connection.is_enabled else "Подключение отключено")
            elif update.deleted_business_messages:
                for mid in dict.fromkeys(event.message_ids):
                    row = self.latest(cid, event.chat.id, mid)
                    if row:
                        self.report("🗑 Удалено", row)
                    else:
                        self.notify(f"🗑 Чат {event.chat.id} · №{mid} удалено. В архиве нет.")
            elif event:
                self.save(event, bool(update.edited_business_message))
            elif update.message and update.message.chat.id == self.owner:
                if update.message.text in ("/start", "/status"):
                    total = self.db.execute("SELECT count(*) FROM versions").fetchone()[0]
                    self.notify(f"Бот работает. Версий в архиве — {total}.")

    async def perform(self, bot, job):
        if job["action"] in ("text", "hidden"):
            entities = None
            if job["action"] == "hidden":
                length = len(job["body"].encode("utf-16-le")) // 2
                entities = [MessageEntity(type="spoiler", offset=0, length=length)]
            await bot.send_message(self.owner, job["body"], entities=entities,
                                   disable_web_page_preview=True)
            return
        row = self.db.execute("SELECT * FROM versions WHERE id=?", (job["version"],)).fetchone()
        path = Path(row["path"]).resolve() if row["path"] else None
        if path and not path.is_relative_to(self.media.resolve()):
            path = None
        if job["action"] == "download":
            temp = path.with_suffix(".part")
            try:
                await bot.download(row["fid"], destination=temp, timeout=90)
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
            return
        kind = row["kind"]
        if kind not in TYPES:
            raise ValueError("Неизвестный тип")
        send = getattr(bot, "send_" + kind)
        options = {} if kind in ("video_note", "sticker") else {"caption": job["body"]}
        if row["spoiler"] and kind in ("photo", "video", "animation"):
            options["has_spoiler"] = True
        if row["fid"]:
            try:
                await send(self.owner, row["fid"], **options)
                return
            except TelegramBadRequest:
                if not path or not path.is_file():
                    raise
        if not path or not path.is_file():
            raise FileNotFoundError
        await send(self.owner, FSInputFile(path), **options)

    async def worker(self, bot, download):
        while True:
            job = self.db.execute("""SELECT * FROM jobs
                WHERE (action='download')=? AND due<=? ORDER BY id LIMIT 1""",
                (download, time.time())).fetchone()
            if not job:
                await asyncio.sleep(.4)
                continue
            try:
                await self.perform(bot, job)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
                continue
            except TelegramUnauthorizedError:
                raise
            except Exception as exc:
                logging.warning("Задание %s, %s", job["id"], type(exc).__name__)
                if job["attempts"] < 4 and not (download and isinstance(exc, TelegramBadRequest)):
                    with self.db:
                        self.db.execute("UPDATE jobs SET attempts=attempts+1,due=? WHERE id=?",
                                        (time.time()+3**(job["attempts"]+1), job["id"]))
                    continue
                if job["action"] == "send":
                    self.notify(f"⚠️ Вложение недоступно. {job['body']}")
            with self.db:
                self.db.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
            if not download:
                await asyncio.sleep(1.05)

    async def poll(self, bot):
        offset = None
        while True:
            try:
                updates = await bot.get_updates(offset=offset, timeout=25, allowed_updates=UPDATES)
                for update in updates:
                    await self.handle(bot, update)
                    offset = update.update_id + 1
            except (TelegramUnauthorizedError, TelegramConflictError):
                raise
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except TelegramAPIError as exc:
                logging.warning("Ошибка Telegram %s", type(exc).__name__)
                await asyncio.sleep(5)


async def main():
    os.chdir(ROOT)
    os.umask(0o077)
    token = os.getenv("BOT_TOKEN", "").strip()
    owner = os.getenv("OWNER_ID", "").strip()
    if not token or not owner.isdecimal() or int(owner) <= 0:
        raise SystemExit("Задайте переменные окружения BOT_TOKEN и OWNER_ID (числовой ID)")
    with closing(sqlite3.connect("messages.db")) as db:
        archive = Archive(db, int(owner), Path("media"))
        async with Bot(token) as bot:
            if (await bot.get_webhook_info()).url:
                raise SystemExit("Для polling нужно отключить активный webhook")
            async with asyncio.TaskGroup() as group:
                group.create_task(archive.poll(bot))
                for download in (True, False):
                    group.create_task(archive.worker(bot, download))


if __name__ == "__main__":
    asyncio.run(main())
