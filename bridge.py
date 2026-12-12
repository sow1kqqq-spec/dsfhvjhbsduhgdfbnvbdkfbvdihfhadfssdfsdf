import argparse
import asyncio
import html
import json
import logging
import mimetypes
import re
import sqlite3
import sys
from contextlib import suppress
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
import qrcode
from qrcode.image.pure import PyPNGImage
from telethon import TelegramClient, events, types
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    RPCError,
    SessionPasswordNeededError,
)


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
ACCOUNTS = DATA / "accounts"
LOG = logging.getLogger("telegram-inbox")
TELEGRAM_SERVICE = 777000
DEVICE_NAME = "Telegram Inbox"
PYTHON_COMMAND = "python bridge.py"
MIB = 1024 * 1024
REPLY_BUTTON = {"inline_keyboard": [[{"text": "Ответить", "callback_data": "reply"}]]}


@dataclass(frozen=True)
class Settings:
    bot_token: str
    owner_id: int
    custom_emoji: bool = True

    @classmethod
    def load(cls):
        try:
            values = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
            values.pop("api_id", None)
            values.pop("api_hash", None)
            settings = cls(**values)
            if (
                type(settings.owner_id) is not int
                or settings.owner_id <= 0
                or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", settings.bot_token)
            ):
                raise ValueError("заполните owner_id и bot_token в config.json")
            return settings
        except (FileNotFoundError, json.JSONDecodeError, TypeError, AttributeError) as exc:
            raise ValueError("проверьте config.json по образцу config.example.json") from exc


@dataclass(frozen=True, repr=False)
class TelegramAPI:
    api_id: int
    api_hash: str


@dataclass
class LoginSession:
    step: str
    directory: TemporaryDirectory | None = None
    client: TelegramClient | None = None
    session_path: Path | None = None
    phone: str | None = None
    phone_code_hash: str | None = None
    code_buffer: str = ""
    keypad_message_id: int | None = None
    qr_task: asyncio.Task | None = None
    qr_message_id: int | None = None


def label(user):
    usernames = []
    if getattr(user, "username", None):
        usernames.append(f"@{user.username}")
    for item in getattr(user, "usernames", None) or ():
        uname = getattr(item, "username", None)
        if uname and getattr(item, "active", True):
            tag = f"@{uname}"
            if tag not in usernames:
                usernames.append(tag)
    if usernames:
        return ", ".join(usernames)
    name = " ".join(filter(None, (getattr(user, "first_name", None), getattr(user, "last_name", None))))
    return name if name else f"ID {user.id}"


def sender_label(user):
    usernames = []
    if getattr(user, "username", None):
        usernames.append(f"@{user.username}")
    for item in getattr(user, "usernames", None) or ():
        uname = getattr(item, "username", None)
        if uname and getattr(item, "active", True):
            tag = f"@{uname}"
            if tag not in usernames:
                usernames.append(tag)
    if usernames:
        return ", ".join(usernames)
    name = " ".join(filter(None, (getattr(user, "first_name", None), getattr(user, "last_name", None))))
    return name if name else f"ID {user.id}"


async def login_qr(client):
    qr = await client.qr_login()
    for attempt in range(3):
        waiter = asyncio.create_task(qr.wait())
        try:
            await asyncio.sleep(0)
            print("Telegram → Настройки → Устройства → Подключить устройство")
            image = qrcode.QRCode(border=4)
            image.add_data(qr.url)
            image.print_ascii(tty=False, invert=True)
            return await waiter
        except TimeoutError:
            print("Срок действия QR-кода истёк.")
            if attempt < 2:
                await qr.recreate()
        finally:
            if not waiter.done():
                waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await waiter
    raise ValueError("откройте команду add ещё раз, чтобы получить новый QR-код")


async def add_account(api, method):
    ACCOUNTS.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="enrollment-", dir=DATA) as directory:
        session = Path(directory) / "login.session"
        client = TelegramClient(str(session), api.api_id, api.api_hash, device_model=DEVICE_NAME)
        try:
            await client.connect()
            try:
                if method == "qr":
                    user = await login_qr(client)
                else:
                    phone = input("Номер вашего аккаунта в международном формате: ").strip()
                    if not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
                        raise ValueError("введите номер целиком, начиная с +")
                    sent = await client.send_code_request(phone)
                    code = getpass("Код от Telegram: ").strip().replace(" ", "")
                    user = await client.sign_in(phone, code, phone_code_hash=sent.phone_code_hash)
            except SessionPasswordNeededError:
                user = await client.sign_in(password=getpass("Облачный пароль Telegram: "))

            target = ACCOUNTS / f"{user.id}.session"
            if target.exists():
                await client.log_out()
                print(f"{label(user)} уже подключён. ID аккаунта: {user.id}")
                return
        finally:
            await client.disconnect()
        try:
            session.rename(target)
        except FileExistsError:
            await client.connect()
            try:
                await client.log_out()
            finally:
                await client.disconnect()
            print(f"{label(user)} уже подключён. ID аккаунта: {user.id}")
            return
        print(f"Сессия {label(user)} успешно добавлена. ID аккаунта: {user.id}")


class BotError(Exception):
    def __init__(self, code, retry_after=None):
        super().__init__(f"Bot API HTTP {code}")
        self.code = code
        self.retry_after = retry_after


class BotAPI:
    def __init__(self, token, http):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.http = http

    async def call(self, method, data=None, upload=None):
        while True:
            try:
                return await self._request(method, data or {}, upload)
            except BotError as exc:
                if exc.retry_after is None:
                    raise
                await asyncio.sleep(exc.retry_after)

    async def _request(self, method, data, upload):
        if upload is None:
            async with self.http.post(self.base + method, json=data) as response:
                return await self._result(response)
        field, path, filename = upload
        form = aiohttp.FormData()
        for key, value in data.items():
            form.add_field(key, value if isinstance(value, str) else json.dumps(value))
        with path.open("rb") as file:
            mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            form.add_field(field, file, filename=filename, content_type=mime_type)
            async with self.http.post(self.base + method, data=form) as response:
                return await self._result(response)

    @staticmethod
    async def _result(response):
        if response.status >= 500:
            raise BotError(response.status)
        payload = await response.json()
        if not payload["ok"]:
            raise BotError(payload["error_code"], payload.get("parameters", {}).get("retry_after"))
        return payload["result"]


def open_db():
    db = sqlite3.connect(DATA / "inbox.sqlite3")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS routes (
            bot_id INTEGER,
            owner_id INTEGER,
            bot_message INTEGER,
            account_id INTEGER NOT NULL,
            peer_id INTEGER NOT NULL,
            access_hash INTEGER NOT NULL,
            original_message INTEGER NOT NULL,
            PRIMARY KEY (bot_id, owner_id, bot_message)
        );
        CREATE TABLE IF NOT EXISTS announcements (
            bot_id INTEGER,
            owner_id INTEGER,
            account_id INTEGER,
            PRIMARY KEY (bot_id, owner_id, account_id)
        );
        CREATE TABLE IF NOT EXISTS account_labels (
            account_id INTEGER PRIMARY KEY,
            label TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS polling (
            bot_id INTEGER PRIMARY KEY,
            next_offset INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS telegram_api (
            owner_id INTEGER PRIMARY KEY,
            api_id INTEGER NOT NULL,
            api_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS api_setup (
            bot_id INTEGER,
            owner_id INTEGER,
            api_id INTEGER,
            PRIMARY KEY (bot_id, owner_id)
        );
    """)
    return db


def load_api(db, owner):
    row = db.execute("SELECT api_id, api_hash FROM telegram_api WHERE owner_id = ?", (owner,)).fetchone()
    return TelegramAPI(*row) if row else None


def text_chunks(text, limit):
    start = size = 0
    for index, char in enumerate(text):
        units = 2 if ord(char) > 0xFFFF else 1
        if size + units > limit:
            yield text[start:index]
            start, size = index, 0
        size += units
    if start < len(text):
        yield text[start:]


def media_kind(message):
    if message.photo:
        return "Photo", "photo", 10
    if message.sticker:
        return "Sticker", "sticker", 50
    if message.gif:
        return "Animation", "animation", 50
    if message.video_note:
        return "VideoNote", "video_note", 50
    if message.video:
        return "Video", "video", 50
    if message.voice:
        return "Voice", "voice", 50
    if message.audio:
        return "Audio", "audio", 50
    if message.document:
        return "Document", "document", 50
    return None


def text_media(message):
    media = message.media
    if media is None or isinstance(media, types.MessageMediaWebPage):
        return ""
    if isinstance(media, types.MessageMediaContact):
        return f"Контакт: {media.first_name} {media.last_name or ''} · {media.phone_number}"
    if isinstance(media, types.MessageMediaVenue):
        return f"{media.title}\n{media.address}"
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        if isinstance(media.geo, types.GeoPoint):
            return f"Координаты: {media.geo.lat}, {media.geo.long}"
        return "Геопозиция недоступна."
    if isinstance(media, types.MessageMediaPoll):
        answers = "\n".join(f"• {item.text.text}" for item in media.poll.answers)
        return f"Опрос: {media.poll.question.text}\n{answers}"
    if isinstance(media, types.MessageMediaDice):
        return f"{media.emoticon} {media.value}"
    return "Этот тип вложения можно открыть в исходном чате."


def build_code_keypad(buffer: str):
    display = " ".join(buffer) if buffer else "• • • • •"
    text = (
        f"Код подтверждения: [ {display} ]\n\n"
        "Набирайте цифры на терминале ниже и нажмите «Готово»."
    )
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "1", "callback_data": "code_d:1"},
                {"text": "2", "callback_data": "code_d:2"},
                {"text": "3", "callback_data": "code_d:3"},
            ],
            [
                {"text": "4", "callback_data": "code_d:4"},
                {"text": "5", "callback_data": "code_d:5"},
                {"text": "6", "callback_data": "code_d:6"},
            ],
            [
                {"text": "7", "callback_data": "code_d:7"},
                {"text": "8", "callback_data": "code_d:8"},
                {"text": "9", "callback_data": "code_d:9"},
            ],
            [
                {"text": "Очистить", "callback_data": "code_clear"},
                {"text": "0", "callback_data": "code_d:0"},
                {"text": "⌫", "callback_data": "code_bs"},
            ],
            [
                {"text": "✅ Готово", "callback_data": "code_ok"},
                {"text": "Отмена", "callback_data": "login_cancel"},
            ],
        ]
    }
    return text, keyboard


class Inbox:
    def __init__(self, settings, bot, db, bot_id):
        self.settings, self.bot, self.db = settings, bot, db
        self.bot_id = bot_id
        self.owner = settings.owner_id
        self.accounts = {}
        self.delivery_lock = asyncio.Lock()
        self.login_session: LoginSession | None = None

    async def send(self, method, upload=None, **fields):
        return await self.bot.call(method, {"chat_id": self.owner, **fields}, upload)

    async def text(self, text, **fields):
        return await self.send("sendMessage", text=text, link_preview_options={"is_disabled": True}, **fields)

    async def try_delete_message(self, message_id):
        try:
            await self.send("deleteMessage", message_id=message_id)
        except (BotError, aiohttp.ClientError, TimeoutError):
            await self.text("Удалите это сообщение из чата вручную. Telegram не подтвердил удаление.")

    async def clear_login_session(self):
        session = self.login_session
        self.login_session = None
        if session is None:
            return
        if session.qr_task is not None and not session.qr_task.done():
            session.qr_task.cancel()
            with suppress(asyncio.CancelledError):
                await session.qr_task
        if session.qr_message_id is not None:
            with suppress(Exception):
                await self.send("deleteMessage", message_id=session.qr_message_id)
        if session.keypad_message_id is not None:
            with suppress(Exception):
                await self.send("editMessageReplyMarkup", message_id=session.keypad_message_id, reply_markup={"inline_keyboard": []})
        if session.client is not None:
            with suppress(Exception):
                await session.client.disconnect()
        if session.directory is not None:
            with suppress(Exception):
                session.directory.cleanup()

    async def emoji_text(self, emoji_id: str, fallback: str, body_html: str, **fields):
        if self.settings.custom_emoji:
            try:
                return await self.text(
                    f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji> {body_html}',
                    parse_mode="HTML",
                    **fields,
                )
            except BotError as exc:
                if exc.code != 400:
                    raise
        plain = re.sub(r"<[^>]+>", "", body_html)
        return await self.text(f"{fallback} {html.unescape(plain)}", **fields)

    async def menu(self):
        buttons = [
            {"text": "Добавить сессию", "style": "success", "callback_data": "add"},
            {"text": "Список аккаунтов", "style": "primary", "callback_data": "accounts"},
        ]
        if self.settings.custom_emoji:
            buttons[0]["icon_custom_emoji_id"] = "5778455936410588193"
            buttons[1]["icon_custom_emoji_id"] = "5956561916573782596"
        try:
            await self.text("Меню:", reply_markup={"inline_keyboard": [[item] for item in buttons]})
        except BotError as exc:
            if exc.code != 400 or not self.settings.custom_emoji:
                raise
            for button in buttons:
                button.pop("icon_custom_emoji_id")
            await self.text("Меню:", reply_markup={"inline_keyboard": [[item] for item in buttons]})

    async def list_accounts(self):
        entries = []
        for session in account_files():
            account_id = int(session.stem)
            active = self.accounts.get(account_id)
            if active and active[0].is_connected():
                entries.append(label(active[1]))
                continue
            saved = self.db.execute(
                "SELECT label FROM account_labels WHERE account_id = ?", (account_id,),
            ).fetchone()
            entries.append(f"{saved[0] if saved else f'ID {account_id}'} · отключён")
        if entries:
            text = "\n".join(entries)
            for part in text_chunks(text, 4096):
                await self.text(part)
            return
        empty = 'тут пусто, добавьте аккаунт при помощи «Добавить сессию».'
        if self.settings.custom_emoji:
            try:
                await self.text(f'<tg-emoji emoji-id="5893163582194978381">📭</tg-emoji> {empty}', parse_mode="HTML")
                return
            except BotError as exc:
                if exc.code != 400:
                    raise
        await self.text(f"📭 {empty}")

    def save_route(self, sent, route):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO routes VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.bot_id, self.owner, sent["message_id"], *route),
            )

    def find_route(self, notification):
        return self.db.execute(
            "SELECT account_id, peer_id, access_hash, original_message "
            "FROM routes WHERE bot_id = ? AND owner_id = ? AND bot_message = ?",
            (self.bot_id, self.owner, notification),
        ).fetchone()

    async def relay_text(self, text, route, caption_reply=None):
        for part in text_chunks(text, 4096):
            extra = {"reply_markup": REPLY_BUTTON}
            if caption_reply:
                extra["reply_parameters"] = {"message_id": caption_reply}
            self.save_route(await self.text(part, **extra), route)

    async def relay_incoming_text(self, heading, body, route, caption_reply=None):
        plain_full = f"📩 {heading}\n\n{body}" if body else f"📩 {heading}"
        parts = list(text_chunks(plain_full, 4096))
        for idx, part in enumerate(parts):
            extra = {"reply_markup": REPLY_BUTTON}
            if caption_reply:
                extra["reply_parameters"] = {"message_id": caption_reply}
            if idx == 0 and self.settings.custom_emoji:
                first_body = part[len(f"📩 {heading}"):]
                html_part = f'<tg-emoji emoji-id="5258382581375723416">📩</tg-emoji> {html.escape(heading)}{html.escape(first_body)}'
                try:
                    sent = await self.text(html_part, parse_mode="HTML", **extra)
                    self.save_route(sent, route)
                    continue
                except BotError as exc:
                    if exc.code != 400:
                        raise
            self.save_route(await self.text(part, **extra), route)

    async def relay_file(self, client, message, kind, heading, route):
        method, field, limit = kind
        file = message.file
        if file and file.size and file.size > limit * MIB:
            return False
        with TemporaryDirectory(prefix="media-", dir=DATA) as directory:
            suffix = file.ext if file else ""
            if not suffix or not re.fullmatch(r"\.[a-zA-Z0-9]{1,12}", suffix):
                suffix = ".jpg" if method == "Photo" else ".bin"
            path = Path(directory) / f"{field}{suffix}"
            filename = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (file.name if file else "") or path.name)
            try:
                with path.open("wb") as stream:
                    await client.download_media(message, file=stream)
            except (OSError, RPCError, TimeoutError) as exc:
                LOG.warning("Не удалось загрузить вложение: %s", type(exc).__name__)
                return False
            if not 0 < path.stat().st_size <= limit * MIB:
                return False
            fields = {"reply_markup": REPLY_BUTTON}
            body_text = message.raw_text or ""
            html_heading = (
                f'<tg-emoji emoji-id="5258382581375723416">📩</tg-emoji> {html.escape(heading)}'
                if self.settings.custom_emoji
                else f"📩 {heading}"
            )
            plain_heading = f"📩 {heading}"
            full_caption_plain = f"{plain_heading}\n\n{body_text}" if body_text else plain_heading
            full_caption_html = f"{html_heading}\n\n{html.escape(body_text)}" if body_text else html_heading
            overflow = ""
            use_html_caption = False
            if method not in {"Sticker", "VideoNote"}:
                if self.settings.custom_emoji and len(full_caption_html) <= 1024:
                    fields["caption"] = full_caption_html
                    fields["parse_mode"] = "HTML"
                    use_html_caption = True
                else:
                    caption_parts = list(text_chunks(full_caption_plain, 1024))
                    fields["caption"] = caption_parts[0]
                    overflow = "".join(caption_parts[1:])
            if method == "Photo":
                fields["show_caption_above_media"] = True
            if method in {"Photo", "Video", "Animation"} and getattr(message.media, "spoiler", False):
                fields["has_spoiler"] = True
            try:
                sent = await self.send("send" + method, (field, path, filename), **fields)
            except BotError as exc:
                if exc.code == 400 and use_html_caption:
                    fields.pop("parse_mode", None)
                    caption_parts = list(text_chunks(full_caption_plain, 1024))
                    fields["caption"] = caption_parts[0]
                    overflow = "".join(caption_parts[1:])
                    try:
                        sent = await self.send("send" + method, (field, path, filename), **fields)
                    except BotError as exc2:
                        if exc2.code in (400, 413):
                            return False
                        raise
                elif exc.code in (400, 413):
                    return False
                else:
                    raise
            self.save_route(sent, route)
            if method in {"Sticker", "VideoNote"}:
                await self.relay_incoming_text(heading, body_text, route, sent["message_id"])
            elif overflow:
                await self.relay_text(overflow, route, sent["message_id"])
            return True

    async def incoming(self, client, account, event):
        if not event.is_private or event.sender_id in (None, account.id, TELEGRAM_SERVICE):
            return
        message = event.message
        if message.noforwards or message.ttl_period or getattr(message.media, "ttl_seconds", None):
            return
        sender = await event.get_sender()
        if not isinstance(sender, types.User) or sender.bot or sender.deleted:
            return
        peer = await event.get_input_sender()
        if not isinstance(peer, types.InputPeerUser):
            return
        route = (account.id, peer.user_id, peer.access_hash, message.id)
        heading = f"на аккаунте {label(account)} новое сообщение от пользователя {sender_label(sender)}"
        async with self.delivery_lock:
            kind = media_kind(message)
            if kind and await self.relay_file(client, message, kind, heading, route):
                return
            detail = "Вложение доступно в исходном чате." if kind else text_media(message)
            body = "\n\n".join(filter(None, (message.raw_text, detail)))
            await self.relay_incoming_text(heading, body, route)

    def handler(self, client, user):
        async def on_message(event):
            try:
                await self.incoming(client, user, event)
            except Exception as exc:
                LOG.warning("Доставка сообщения аккаунта %d: %s", user.id, type(exc).__name__)
        return on_message

    async def attach(self, session, api):
        account_id = int(session.stem)
        client = TelegramClient(
            str(session), api.api_id, api.api_hash,
            device_model=DEVICE_NAME, sequential_updates=True,
        )
        try:
            await client.connect()
            user = await client.get_me()
            if not user or user.bot or user.id != account_id:
                raise ValueError("сессия не соответствует аккаунту")
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO account_labels VALUES (?, ?)", (user.id, label(user)))
            client.add_event_handler(self.handler(client, user), events.NewMessage(incoming=True))
            self.accounts[account_id] = (client, user)
        except (Exception, asyncio.CancelledError):
            await client.disconnect()
            raise

    async def watch_accounts(self):
        while True:
            api = load_api(self.db, self.owner)
            for session in account_files():
                account_id = int(session.stem)
                try:
                    existing = self.accounts.get(account_id)
                    if existing and not existing[0].is_connected():
                        disconnected, _ = self.accounts.pop(account_id)
                        await disconnected.disconnect()
                    if account_id not in self.accounts:
                        if api is None:
                            continue
                        await self.attach(session, api)
                    key = (self.bot_id, self.owner, account_id)
                    announced = self.db.execute(
                        "SELECT 1 FROM announcements WHERE bot_id = ? AND owner_id = ? AND account_id = ?",
                        key,
                    ).fetchone()
                    if not announced:
                        async with self.delivery_lock:
                            await self.text(f"Сессия {label(self.accounts[account_id][1])} успешно добавлена.")
                        with self.db:
                            self.db.execute("INSERT OR IGNORE INTO announcements VALUES (?, ?, ?)", key)
                except BotError as exc:
                    if exc.code not in (400, 403):
                        LOG.warning("Уведомление об аккаунте %d: %s", account_id, exc)
                except Exception as exc:
                    LOG.warning("Подключение аккаунта %d: %s", account_id, type(exc).__name__)
            await asyncio.sleep(5)

    async def reply(self, route, text):
        account_id, peer_id, access_hash, original_message = route
        account = self.accounts.get(account_id)
        if account is None or not account[0].is_connected():
            await self.text("Этот аккаунт сейчас отключён.")
            return
        client, user = account
        try:
            await client.send_message(
                types.InputPeerUser(peer_id, access_hash),
                text,
                reply_to=original_message,
                parse_mode=None,
                link_preview=False,
            )
        except Exception as exc:
            LOG.warning("Ответ аккаунта %d: %s", account_id, type(exc).__name__)
            await self.text("Telegram не подтвердил отправку. Проверьте исходный чат перед повтором.")
            return
        await self.text(f"Ответ отправлен с аккаунта {label(user)}.")

    def from_owner(self, message, sender):
        chat = message.get("chat", {})
        return chat.get("type") == "private" and chat.get("id") == sender.get("id") == self.owner

    async def api_prompt(self):
        await self.clear_login_session()
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO api_setup VALUES (?, ?, NULL)", (self.bot_id, self.owner),
            )
        await self.emoji_text("5922693616953725714", "🔑", "напиши api_id")

    async def choose_login_method(self):
        await self.clear_login_session()
        self.login_session = LoginSession(step="method")
        qr_btn = {"text": "По QR-коду", "style": "primary", "callback_data": "login_qr"}
        phone_btn = {"text": "По номеру телефона", "style": "danger", "callback_data": "login_phone"}
        cancel_btn = {"text": "Отмена", "callback_data": "login_cancel"}
        if self.settings.custom_emoji:
            qr_btn["icon_custom_emoji_id"] = "5422814644093868925"
            phone_btn["icon_custom_emoji_id"] = "6039605143601680423"
        markup = {"inline_keyboard": [[qr_btn], [phone_btn], [cancel_btn]]}
        try:
            await self.text("Выберите способ входа в аккаунт:", reply_markup=markup)
        except BotError as exc:
            if exc.code != 400 or not self.settings.custom_emoji:
                raise
            qr_btn.pop("icon_custom_emoji_id", None)
            phone_btn.pop("icon_custom_emoji_id", None)
            await self.text("Выберите способ входа в аккаунт:", reply_markup=markup)

    async def start_phone_login(self):
        await self.clear_login_session()
        self.login_session = LoginSession(step="phone")
        await self.text(
            "Поделитесь контактом кнопкой ниже или введите номер телефона вручную в международном формате (например, +79991234567):",
            reply_markup={
                "keyboard": [
                    [{"text": "📱 Поделиться номером", "request_contact": True}],
                    [{"text": "Отмена"}],
                ],
                "resize_keyboard": True,
                "one_time_keyboard": True,
            },
        )

    async def start_qr_login(self):
        api = load_api(self.db, self.owner)
        if api is None:
            await self.api_prompt()
            return
        await self.clear_login_session()
        ACCOUNTS.mkdir(parents=True, exist_ok=True)
        directory = TemporaryDirectory(prefix="enrollment-", dir=DATA)
        session_path = Path(directory.name) / "login.session"
        client = TelegramClient(str(session_path), api.api_id, api.api_hash, device_model=DEVICE_NAME)
        session = LoginSession(
            step="qr",
            directory=directory,
            client=client,
            session_path=session_path,
        )
        self.login_session = session
        session.qr_task = asyncio.create_task(self._run_qr_login(session))

    async def _send_qr_image(self, session: LoginSession, qr_url: str):
        with TemporaryDirectory(prefix="qr-", dir=DATA) as tmp:
            qr_file = Path(tmp) / "qr.png"
            img = qrcode.make(qr_url, image_factory=PyPNGImage)
            with qr_file.open("wb") as qr_stream:
                img.save(qr_stream)
            if session.qr_message_id is not None:
                with suppress(Exception):
                    await self.send("deleteMessage", message_id=session.qr_message_id)
                session.qr_message_id = None
            sent = await self.send(
                "sendPhoto",
                ("photo", qr_file, "qr.png"),
                caption=(
                    "Отсканируйте QR-код с нужного аккаунта:\n"
                    "Telegram → Настройки → Устройства → Подключить устройство"
                ),
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "🔄 Обновить QR-код", "callback_data": "login_qr"}],
                        [{"text": "Отмена", "callback_data": "login_cancel"}],
                    ]
                },
            )
            session.qr_message_id = sent["message_id"]

    async def _run_qr_login(self, session: LoginSession):
        assert session.client is not None
        try:
            await session.client.connect()
            qr = await session.client.qr_login()
            for attempt in range(3):
                if self.login_session is not session:
                    return
                await self._send_qr_image(session, qr.url)
                waiter = asyncio.create_task(qr.wait())
                try:
                    user = await waiter
                    if self.login_session is not session:
                        return
                    await self.finalize_bot_login(user)
                    return
                except TimeoutError:
                    if self.login_session is not session:
                        return
                    if attempt < 2:
                        await qr.recreate()
                finally:
                    if not waiter.done():
                        waiter.cancel()
                        with suppress(asyncio.CancelledError):
                            await waiter
            if self.login_session is session:
                await self.clear_login_session()
                await self.text("Срок действия QR-кода истёк. Нажмите «Добавить сессию», чтобы попробовать снова.")
        except SessionPasswordNeededError:
            if self.login_session is not session:
                return
            if session.qr_message_id is not None:
                with suppress(Exception):
                    await self.send("deleteMessage", message_id=session.qr_message_id)
                session.qr_message_id = None
            session.step = "password"
            await self.emoji_text(
                "5377670702407132853",
                "🔐",
                "Включена двухэтапная аутентификация. Напишите облачный пароль Telegram в чат:",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("Ошибка QR-входа: %s: %s", type(exc).__name__, exc)
            if self.login_session is session:
                await self.clear_login_session()
                await self.text(f"Не удалось выполнить вход по QR-коду ({type(exc).__name__}: {exc}). Попробуйте снова.")

    async def finalize_bot_login(self, user):
        session = self.login_session
        assert session is not None and session.client is not None and session.session_path is not None
        target = ACCOUNTS / f"{user.id}.session"
        if target.exists():
            with suppress(Exception):
                await session.client.log_out()
            await self.clear_login_session()
            await self.text(f"{label(user)} уже подключён. ID аккаунта: {user.id}")
            return
        with suppress(Exception):
            await session.client.disconnect()
        try:
            session.session_path.rename(target)
        except FileExistsError:
            with suppress(Exception):
                await session.client.connect()
                await session.client.log_out()
            await self.clear_login_session()
            await self.text(f"{label(user)} уже подключён. ID аккаунта: {user.id}")
            return
        await self.clear_login_session()
        key = (self.bot_id, self.owner, user.id)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO account_labels VALUES (?, ?)", (user.id, label(user)))
            self.db.execute("INSERT OR IGNORE INTO announcements VALUES (?, ?, ?)", key)
        await self.text(f"Сессия {label(user)} успешно добавлена. ID аккаунта: {user.id}")

    async def _submit_code(self, code: str):
        session = self.login_session
        if session is None or session.step != "code":
            return
        if not re.fullmatch(r"[0-9]{4,8}", code):
            await self.text("Код должен содержать от 4 до 8 цифр.")
            return
        assert session.client is not None and session.phone is not None and session.phone_code_hash is not None
        try:
            user = await session.client.sign_in(
                session.phone, code, phone_code_hash=session.phone_code_hash
            )
        except SessionPasswordNeededError:
            if session.keypad_message_id is not None:
                with suppress(Exception):
                    await self.send(
                        "editMessageText",
                        message_id=session.keypad_message_id,
                        text="Код принят. Требуется облачный пароль.",
                        reply_markup={"inline_keyboard": []},
                    )
                session.keypad_message_id = None
            session.step = "password"
            await self.emoji_text(
                "5377670702407132853",
                "🔐",
                "Включена двухэтапная аутентификация. Напишите облачный пароль Telegram в чат:",
            )
            return
        except PhoneCodeInvalidError:
            session.code_buffer = ""
            if session.keypad_message_id is not None:
                text, markup = build_code_keypad(session.code_buffer)
                with suppress(Exception):
                    await self.send(
                        "editMessageText",
                        message_id=session.keypad_message_id,
                        text="❌ Неверный код. Попробуйте снова.\n\n" + text,
                        reply_markup=markup,
                    )
            else:
                await self.text("Неверный код. Наберите код заново.")
            return
        except PhoneCodeExpiredError:
            await self.clear_login_session()
            await self.text("Срок действия кода истёк. Нажмите «Добавить сессию», чтобы начать заново.")
            return
        except FloodWaitError as exc:
            await self.clear_login_session()
            await self.text(f"Слишком много попыток. Повторите через {exc.seconds} сек.")
            return
        except Exception as exc:
            LOG.warning("Ошибка входа по коду: %s", type(exc).__name__)
            await self.clear_login_session()
            await self.text(f"Ошибка при входе ({type(exc).__name__}). Нажмите «Добавить сессию», чтобы попробовать снова.")
            return

        if session.keypad_message_id is not None:
            with suppress(Exception):
                await self.send(
                    "editMessageText",
                    message_id=session.keypad_message_id,
                    text="Код подтверждён.",
                    reply_markup={"inline_keyboard": []},
                )
            session.keypad_message_id = None
        await self.finalize_bot_login(user)

    async def handle_login_step(self, message):
        session = self.login_session
        if session is None:
            return
        api = load_api(self.db, self.owner)
        if api is None:
            await self.clear_login_session()
            await self.api_prompt()
            return

        raw_text = (message.get("text") or "").strip()
        msg_id = message.get("message_id")

        if session.step == "method":
            await self.text("Выберите способ входа с помощью кнопок выше или отправьте /cancel.")
            return

        if session.step == "qr":
            await self.text("Ожидается сканирование QR-кода. Нажмите «Отмена» или отправьте /cancel для выхода.")
            return

        if session.step == "phone":
            if raw_text.lower() == "отмена":
                await self.clear_login_session()
                await self.text("Вход отменён.", reply_markup={"remove_keyboard": True})
                await self.menu()
                return

            contact = message.get("contact")
            if contact and contact.get("phone_number"):
                raw_phone = contact["phone_number"]
                if not raw_phone.startswith("+"):
                    raw_phone = "+" + raw_phone
            else:
                raw_phone = raw_text

            phone = re.sub(r"[\s\-()]", "", raw_phone)
            if not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
                await self.text(
                    "Введите номер целиком в международном формате, начиная с + (например, +79991234567), "
                    "или нажмите «Поделиться номером»."
                )
                return

            ACCOUNTS.mkdir(parents=True, exist_ok=True)
            directory = TemporaryDirectory(prefix="enrollment-", dir=DATA)
            session_path = Path(directory.name) / "login.session"
            client = TelegramClient(str(session_path), api.api_id, api.api_hash, device_model=DEVICE_NAME)
            try:
                await client.connect()
                sent = await client.send_code_request(phone)
            except PhoneNumberInvalidError:
                with suppress(Exception):
                    await client.disconnect()
                with suppress(Exception):
                    directory.cleanup()
                await self.text("Некорректный номер телефона. Проверьте формат и введите номер ещё раз.")
                return
            except PhoneNumberBannedError:
                with suppress(Exception):
                    await client.disconnect()
                with suppress(Exception):
                    directory.cleanup()
                await self.clear_login_session()
                await self.text("Этот номер заблокирован в Telegram.", reply_markup={"remove_keyboard": True})
                return
            except FloodWaitError as exc:
                with suppress(Exception):
                    await client.disconnect()
                with suppress(Exception):
                    directory.cleanup()
                await self.clear_login_session()
                await self.text(
                    f"Слишком много попыток входа. Повторите через {exc.seconds} сек.",
                    reply_markup={"remove_keyboard": True},
                )
                return
            except Exception as exc:
                with suppress(Exception):
                    await client.disconnect()
                with suppress(Exception):
                    directory.cleanup()
                LOG.warning("Ошибка отправки кода: %s", type(exc).__name__)
                await self.clear_login_session()
                await self.text(
                    f"Не удалось отправить код ({type(exc).__name__}). Попробуйте позже.",
                    reply_markup={"remove_keyboard": True},
                )
                return

            session.directory = directory
            session.client = client
            session.session_path = session_path
            session.phone = phone
            session.phone_code_hash = sent.phone_code_hash
            session.code_buffer = ""
            session.step = "code"

            await self.text(f"Код отправлен на {phone}.", reply_markup={"remove_keyboard": True})
            kp_text, kp_markup = build_code_keypad(session.code_buffer)
            sent_kp = await self.text(kp_text, reply_markup=kp_markup)
            session.keypad_message_id = sent_kp["message_id"]
            return

        if session.step == "code":
            if msg_id:
                await self.try_delete_message(msg_id)
            code = re.sub(r"\s+", "", raw_text)
            if not re.fullmatch(r"[0-9]{4,8}", code):
                await self.text("Наберите код на кнопках терминала выше или отправьте /cancel для отмены.")
                return
            await self._submit_code(code)
            return

        if session.step == "password":
            if msg_id:
                await self.try_delete_message(msg_id)
            password = message.get("text") or ""
            if not password:
                await self.emoji_text(
                    "5377670702407132853",
                    "🔐",
                    "Напишите облачный пароль Telegram в чат (или /cancel для отмены).",
                )
                return
            assert session.client is not None
            try:
                user = await session.client.sign_in(password=password)
            except PasswordHashInvalidError:
                await self.emoji_text(
                    "5377670702407132853",
                    "🔐",
                    "Неверный облачный пароль. Попробуйте ещё раз (или /cancel для отмены).",
                )
                return
            except FloodWaitError as exc:
                await self.clear_login_session()
                await self.text(f"Слишком много попыток. Повторите через {exc.seconds} сек.")
                return
            except Exception as exc:
                LOG.warning("Ошибка проверки 2FA: %s", type(exc).__name__)
                await self.clear_login_session()
                await self.text(f"Ошибка при проверке пароля ({type(exc).__name__}). Нажмите «Добавить сессию», чтобы попробовать снова.")
                return

            await self.finalize_bot_login(user)

    async def save_api_answer(self, message, pending_id):
        value = (message.get("text") or "").strip()
        if pending_id is None:
            if not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) > 2**31 - 1:
                await self.emoji_text("5922693616953725714", "🔑", "напиши api_id")
                return
            with self.db:
                self.db.execute(
                    "UPDATE api_setup SET api_id = ? WHERE bot_id = ? AND owner_id = ?",
                    (int(value), self.bot_id, self.owner),
                )
            await self.emoji_text("5922693616953725714", "🔑", "напиши api_hash")
            return
        await self.try_delete_message(message["message_id"])
        if not re.fullmatch(r"[a-fA-F0-9]{32}", value):
            await self.emoji_text("5922693616953725714", "🔑", "напиши api_hash")
            return
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO telegram_api VALUES (?, ?, ?)",
                (self.owner, pending_id, value.lower()),
            )
            self.db.execute(
                "DELETE FROM api_setup WHERE bot_id = ? AND owner_id = ?", (self.bot_id, self.owner),
            )
        await self.choose_login_method()

    async def callback(self, query):
        message = query.get("message", {})
        if not self.from_owner(message, query["from"]):
            await self.bot.call("answerCallbackQuery", {"callback_query_id": query["id"]})
            return
        action = query.get("data") or ""

        if action.startswith("code_") or action in {"login_phone", "login_qr", "login_cancel"}:
            await self.bot.call("answerCallbackQuery", {"callback_query_id": query["id"]})
            if action == "login_cancel":
                await self.clear_login_session()
                await self.text("Вход отменён.", reply_markup={"remove_keyboard": True})
                await self.menu()
                return
            if action == "login_phone":
                await self.start_phone_login()
                return
            if action == "login_qr":
                await self.start_qr_login()
                return

            session = self.login_session
            if session is None or session.step != "code":
                return

            if action.startswith("code_d:"):
                digit = action.split(":", 1)[1]
                if len(session.code_buffer) < 8 and digit in "0123456789":
                    session.code_buffer += digit
            elif action == "code_bs":
                session.code_buffer = session.code_buffer[:-1]
            elif action == "code_clear":
                session.code_buffer = ""
            elif action == "code_ok":
                await self._submit_code(session.code_buffer)
                return

            text, markup = build_code_keypad(session.code_buffer)
            with suppress(BotError):
                await self.send(
                    "editMessageText",
                    message_id=message["message_id"],
                    text=text,
                    reply_markup=markup,
                )
            return

        await self.bot.call("answerCallbackQuery", {"callback_query_id": query["id"]})
        if action == "add":
            if load_api(self.db, self.owner) is None:
                await self.api_prompt()
            else:
                await self.choose_login_method()
        elif action == "accounts":
            await self.list_accounts()
        elif action == "reply":
            route = self.find_route(message["message_id"])
            if route:
                prompt = await self.text(
                    "Введите текст ответа.",
                    reply_markup={"force_reply": True, "input_field_placeholder": "Текст ответа"},
                    reply_parameters={"message_id": message["message_id"]},
                )
                self.save_route(prompt, route)

    async def update(self, update):
        if "callback_query" in update:
            await self.callback(update["callback_query"])
            return
        message = update.get("message", {})
        if not self.from_owner(message, message.get("from", {})):
            return
        original = message.get("reply_to_message", {})
        text = message.get("text")
        pending = self.db.execute(
            "SELECT api_id FROM api_setup WHERE bot_id = ? AND owner_id = ?",
            (self.bot_id, self.owner),
        ).fetchone()
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text and text.strip() else ""

        if pending is not None:
            if command in {"/start", "/menu", "/cancel"}:
                with self.db:
                    self.db.execute(
                        "DELETE FROM api_setup WHERE bot_id = ? AND owner_id = ?", (self.bot_id, self.owner),
                    )
                await self.menu()
            elif command == "/api":
                await self.api_prompt()
            else:
                await self.save_api_answer(message, pending[0])
            return

        if self.login_session is not None:
            if command in {"/start", "/menu", "/cancel"}:
                await self.clear_login_session()
                await self.text("Вход отменён.", reply_markup={"remove_keyboard": True})
                await self.menu()
            elif command == "/api":
                await self.api_prompt()
            else:
                await self.handle_login_step(message)
            return

        route = self.find_route(original.get("message_id"))
        if route:
            if text:
                await self.reply(route, text)
            else:
                await self.text("Введите текстовый ответ на уведомление.")
        elif command in {"/start", "/menu"}:
            await self.menu()
        elif command == "/api":
            await self.api_prompt()

    async def poll(self):
        saved = self.db.execute("SELECT next_offset FROM polling WHERE bot_id = ?", (self.bot_id,)).fetchone()
        offset = saved[0] if saved else 0
        while True:
            try:
                updates = await self.bot.call("getUpdates", {
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                })
            except BotError as exc:
                if exc.code in (401, 404, 409):
                    raise
                LOG.warning("Получение обновлений: %s", exc)
                await asyncio.sleep(3)
                continue
            except (aiohttp.ClientError, TimeoutError) as exc:
                LOG.warning("Получение обновлений: %s", type(exc).__name__)
                await asyncio.sleep(3)
                continue
            for update in updates:
                try:
                    await self.update(update)
                except Exception as exc:
                    LOG.warning("Обработка команды: %s", type(exc).__name__)
                offset = update["update_id"] + 1
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO polling VALUES (?, ?)", (self.bot_id, offset))


def account_files():
    return [
        path for path in sorted(ACCOUNTS.glob("*.session"))
        if re.fullmatch(r"[1-9][0-9]*", path.stem)
    ]


async def run(settings):
    ACCOUNTS.mkdir(parents=True, exist_ok=True)
    lock = sqlite3.connect(DATA / "instance.sqlite3", timeout=0)
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise ValueError("бот уже запущен или каталог data недоступен") from exc
        db = open_db()
        try:
            timeout = aiohttp.ClientTimeout(total=180, connect=10, sock_read=35)
            async with aiohttp.ClientSession(timeout=timeout) as http:
                bot = BotAPI(settings.bot_token, http)
                identity = await bot.call("getMe")
                inbox = Inbox(settings, bot, db, identity["id"])
                print(f"Бот @{identity['username']} запущен. Откройте его и отправьте /start.", flush=True)
                watcher = asyncio.create_task(inbox.watch_accounts())
                try:
                    await inbox.poll()
                finally:
                    watcher.cancel()
                    with suppress(asyncio.CancelledError):
                        await watcher
                    await inbox.clear_login_session()
                    for client, _ in inbox.accounts.values():
                        await client.disconnect()
        finally:
            db.close()
    finally:
        lock.close()


def main():
    parser = argparse.ArgumentParser(description="Личные сообщения Telegram в одном боте")
    commands = parser.add_subparsers(dest="command")
    add = commands.add_parser("add", help="Подключить свой аккаунт на этом компьютере")
    add.add_argument("--method", choices=("phone", "qr"), default="phone")
    commands.add_parser("run", help="Запустить бота (по умолчанию)")
    args = parser.parse_args()
    if args.command == "add" and args.method == "qr" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("telethon").setLevel(logging.ERROR)
    try:
        settings = Settings.load()
        if args.command == "add":
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise ValueError("запустите add в интерактивном окне PowerShell")
            DATA.mkdir(parents=True, exist_ok=True)
            db = open_db()
            try:
                api = load_api(db, settings.owner_id)
            finally:
                db.close()
            if api is None:
                raise ValueError("запустите бота и отправьте api_id и api_hash через кнопку «Добавить сессию»")
            asyncio.run(add_account(api, args.method))
        else:
            asyncio.run(run(settings))
    except KeyboardInterrupt:
        return 130
    except ValueError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except BotError as exc:
        message = "Проверьте токен бота и завершите другие подключения к его Bot API."
        print(f"{exc}. {message}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Ошибка Telegram: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
