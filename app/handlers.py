import asyncio
import html
import logging
import re
import secrets
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BusinessConnection,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from aiogram.types.input_file import FSInputFile

from app import media
from app.config import Settings
from app.downloader import (
    YOUTUBE_REPLACEMENT_DIR,
    DownloadError,
    download_media,
    search_music,
    validate_url,
)
from app.storage import Storage

router = Router()
log = logging.getLogger(__name__)
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


@dataclass
class DownloadJob:
    url: str
    title: str | None = None
    source: str = "youtube"


jobs: dict[str, DownloadJob] = {}


def is_owner(user_id: int | None, settings: Settings) -> bool:
    return user_id == settings.owner_id


def token() -> str:
    return secrets.token_urlsafe(6)


def find_supported_url(text: str) -> str | None:
    for candidate in URL_RE.findall(text):
        candidate = candidate.rstrip(".,!?)]}")
        try:
            return validate_url(candidate)
        except DownloadError:
            continue
    return None


def source_name(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "soundcloud.com" in host:
        return "soundcloud"
    if "tiktok.com" in host:
        return "tiktok"
    return "youtube"


def format_keyboard(job_id: str, source: str) -> InlineKeyboardMarkup:
    rows = []
    if source != "soundcloud":
        rows.append([InlineKeyboardButton(text="🎬 Видео", callback_data=f"fmt:{job_id}:v")])
        rows.append([InlineKeyboardButton(text="⭕ Кружок", callback_data=f"fmt:{job_id}:n")])
    rows.append([InlineKeyboardButton(text="🎵 Только звук", callback_data=f"fmt:{job_id}:a")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def quality_keyboard(job_id: str, kind: str) -> InlineKeyboardMarkup:
    if kind == "video":
        qualities = [("360p", "360"), ("480p", "480"), ("720p", "720"), ("1080p", "1080"), ("Лучшее", "best")]
        prefix = "v"
    else:
        qualities = [("128 кбит/с", "128"), ("192 кбит/с", "192"), ("320 кбит/с", "320")]
        prefix = "a"
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"qual:{job_id}:{prefix}:{value}")]
        for label, value in qualities
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def songs_keyboard(job_id: str, songs: list[dict[str, str]]) -> InlineKeyboardMarkup:
    rows = []
    for index, song in enumerate(songs):
        job_key = f"{job_id}.{index}"
        jobs[job_key] = DownloadJob(song["url"], song["title"], "youtube")
        rows.append([
            InlineKeyboardButton(
                text=f"🎵 {song['title'][:55]}", callback_data=f"song:{job_id}:{index}"
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def attribution(message: Message) -> str:
    sender = message.from_user
    if sender is None:
        return "Источник: участник чата"
    name = sender.full_name or "участник чата"
    if sender.username:
        label = f"@{html.escape(sender.username)}"
        href = f"https://t.me/{sender.username}"
    else:
        label = html.escape(name)
        href = f"tg://user?id={sender.id}"
    return f'Отправил(а): <a href="{href}">{label}</a>'


async def send_photo_post(bot, chat_id: int, paths: list[str], title: str, artist: str,
                          caption: str | None, kwargs: dict) -> None:
    photos = [path for path in paths if path.endswith(".jpg")]
    # Telegram albums hold at most 10 items.
    for start in range(0, len(photos), 10):
        chunk = photos[start:start + 10]
        first_caption = caption if start == 0 else None
        if len(chunk) == 1:
            await bot.send_photo(chat_id=chat_id, photo=FSInputFile(chunk[0]), caption=first_caption, **kwargs)
            continue
        album = [
            InputMediaPhoto(media=FSInputFile(path), caption=first_caption if index == 0 else None)
            for index, path in enumerate(chunk)
        ]
        await bot.send_media_group(chat_id=chat_id, media=album, **kwargs)
    for path in paths:
        if path.endswith(".mp3"):
            await bot.send_audio(
                chat_id=chat_id,
                audio=FSInputFile(path, filename=f"{title}.mp3"),
                title=title[:64],
                performer=artist[:64],
                **kwargs,
            )


async def send_as_video_note(bot, chat_id: int, source: Path, kwargs: dict) -> None:
    target = source.with_name("note.mp4")
    await asyncio.to_thread(media.make_video_note, source, target)
    info = await asyncio.to_thread(media.probe, target)
    if info is None:
        raise DownloadError("Не получилось сделать кружок из этого видео.")
    await bot.send_video_note(
        chat_id=chat_id,
        video_note=FSInputFile(target),
        duration=max(1, round(info["duration"])),
        length=media.VIDEO_NOTE_SIZE,
        **kwargs,
    )
    original = await asyncio.to_thread(media.probe, source)
    if original and original["duration"] > media.VIDEO_NOTE_MAX_SECONDS + 1:
        await bot.send_message(chat_id, "Кружок ограничен 60 секундами, поэтому взял первую минуту.", **kwargs)


async def start_download(
    bot,
    settings: Settings,
    url: str,
    kind: str,
    quality: str,
    chat_id: int,
    *,
    caption: str | None = None,
    business_connection_id: str | None = None,
    error_reply_to: int | None = None,
) -> bool:
    temp = None
    try:
        validate_url(url)
        # A video note is made from an ordinary video download.
        download_kind = "video" if kind == "note" else kind
        temp, path, title, artist = await download_media(url, download_kind, quality, settings)
        kwargs = {"business_connection_id": business_connection_id} if business_connection_id else {}
        if kind == "note":
            if isinstance(path, list):
                raise DownloadError("Это фото-пост, кружок из него сделать нельзя.")
            await send_as_video_note(bot, chat_id, Path(path), kwargs)
            return True
        if isinstance(path, list):
            await send_photo_post(bot, chat_id, path, title, artist, caption, kwargs)
            return True
        upload = FSInputFile(path, filename=f"{title}.{'mp4' if kind == 'video' else 'mp3'}")
        if kind == "video":
            info = await asyncio.to_thread(media.probe, path)
            if info:
                kwargs.update(
                    duration=max(1, round(info["duration"])),
                    width=info["width"],
                    height=info["height"],
                )
            await bot.send_video(
                chat_id=chat_id, video=upload, caption=caption, supports_streaming=True, **kwargs
            )
        else:
            if f"/{YOUTUBE_REPLACEMENT_DIR}/" in path.replace("\\", "/"):
                note = "Трек взят с YouTube: на SoundCloud он недоступен."
                caption = f"{caption}\n{note}" if caption else note
            await bot.send_audio(
                chat_id=chat_id,
                audio=upload,
                title=title[:64],
                performer=artist[:64],
                caption=caption,
                **kwargs,
            )
        return True
    except DownloadError as exc:
        await bot.send_message(
            chat_id,
            str(exc),
            reply_to_message_id=error_reply_to,
            business_connection_id=business_connection_id,
        )
        return False
    except Exception:
        log.exception("Media delivery failed for chat %s", chat_id)
        with suppress(Exception):
            await bot.send_message(
                chat_id,
                "Не удалось отправить файл. Проверь лимит Bot API и разрешения бота в этом чате.",
                reply_to_message_id=error_reply_to,
                business_connection_id=business_connection_id,
            )
        return False
    finally:
        if temp is not None:
            temp.cleanup()


async def handle_group_link(message: Message, bot, settings: Settings, url: str) -> None:
    raw_text = (message.text or message.caption or "").lower().strip()
    kind = "music" if source_name(url) == "soundcloud" or raw_text.startswith((".music", "/music")) else "video"
    caption = attribution(message)
    sent = await start_download(
        bot,
        settings,
        url,
        kind,
        "best" if kind == "video" else "320",
        message.chat.id,
        caption=caption,
        error_reply_to=message.message_id,
    )
    if not sent:
        return
    try:
        await bot.delete_message(message.chat.id, message.message_id)
    except Exception:
        log.exception("Could not delete source message %s in chat %s", message.message_id, message.chat.id)
        with suppress(Exception):
            await message.reply("Медиа отправлено, но ссылку удалить не получилось. Дай боту право удалять сообщения.")


async def handle_business_link(message: Message, bot, settings: Settings, url: str) -> None:
    connection_id = message.business_connection_id
    if not connection_id:
        return
    raw_text = (message.text or message.caption or "").lower().strip()
    kind = "music" if source_name(url) == "soundcloud" or raw_text.startswith((".music", "/music")) else "video"
    sent = await start_download(
        bot,
        settings,
        url,
        kind,
        "best" if kind == "video" else "320",
        message.chat.id,
        # Business messages are sent in the owner's name, so don't credit the owner.
        caption=None if message.from_user and is_owner(message.from_user.id, settings) else attribution(message),
        business_connection_id=connection_id,
    )
    if not sent:
        return
    try:
        await bot.delete_business_messages(
            business_connection_id=connection_id,
            message_ids=[message.message_id],
        )
    except Exception:
        log.exception("Could not delete source business message %s", message.message_id)


@router.message(CommandStart())
async def cmd_start(message: Message, settings: Settings) -> None:
    if not is_owner(message.from_user.id if message.from_user else None, settings):
        return
    await message.answer(
        "Пришли ссылку на YouTube, TikTok или SoundCloud — предложу формат и качество.\n"
        "Напиши название или исполнителя — найду песни.\n"
        "Отправь видео — сделаю из него кружок.\n\n"
        "В разрешённой группе включи обработку командой /chat_enable."
    )


@router.message(Command("help"))
async def help_command(message: Message, settings: Settings) -> None:
    if not is_owner(message.from_user.id if message.from_user else None, settings):
        return
    await message.answer(
        "Пришли ссылку, чтобы выбрать видео или аудио и качество. Текстом можно искать песню.\n"
        "В группах админ включает бота командой /chat_enable и выключает /chat_disable.\n"
        "Список разрешённых групп: /chats"
    )


@router.message(Command("chat_enable"))
async def enable_group(message: Message, settings: Settings, storage: Storage) -> None:
    if not is_owner(message.from_user.id if message.from_user else None, settings):
        return
    if message.chat.type not in {"group", "supergroup"}:
        await message.answer("Эту команду нужно отправить в группе, которую разрешаешь.")
        return
    await storage.set_chat(message.chat.id, message.chat.title or str(message.chat.id), True)
    await message.answer("Группа включена. Теперь ссылки будут скачиваться автоматически.")


@router.message(Command("chat_disable"))
async def disable_group(message: Message, settings: Settings, storage: Storage) -> None:
    if not is_owner(message.from_user.id if message.from_user else None, settings):
        return
    if message.chat.type not in {"group", "supergroup"}:
        await message.answer("Эту команду нужно отправить в группе.")
        return
    await storage.set_chat(message.chat.id, message.chat.title or str(message.chat.id), False)
    await message.answer("Группа выключена.")


@router.message(Command("chats"))
async def list_allowed_chats(message: Message, settings: Settings, storage: Storage) -> None:
    if not is_owner(message.from_user.id if message.from_user else None, settings):
        return
    chats = await storage.list_chats()
    if not chats:
        await message.answer("Пока нет включённых групп. Добавь бота в группу и отправь там /chat_enable.")
        return
    await message.answer("Включённые группы:\n" + "\n".join(f"• {html.escape(title)} — <code>{chat_id}</code>" for chat_id, title in chats))


@router.callback_query(F.data.startswith("fmt:"))
async def choose_format(query: CallbackQuery, bot, settings: Settings) -> None:
    if not is_owner(query.from_user.id, settings):
        await query.answer("Нет доступа", show_alert=True)
        return
    _, job_id, kind_code = query.data.split(":")
    if job_id not in jobs or query.message is None:
        await query.answer("Запрос устарел. Пришли ссылку заново.", show_alert=True)
        return
    if kind_code == "n":
        # No quality menu: a video note is always a 640x640 square.
        job = jobs.pop(job_id)
        await query.message.edit_text("Делаю кружок…")
        await query.answer()
        await start_download(bot, settings, job.url, "note", "720", query.message.chat.id)
        return
    kind = "video" if kind_code == "v" else "music"
    await query.message.edit_text(
        "Выбери качество видео:" if kind == "video" else "Выбери качество звука:",
        reply_markup=quality_keyboard(job_id, kind),
    )
    await query.answer()


@router.callback_query(F.data.startswith("song:"))
async def choose_song(query: CallbackQuery, settings: Settings) -> None:
    if not is_owner(query.from_user.id, settings):
        await query.answer("Нет доступа", show_alert=True)
        return
    _, job_id, index_text = query.data.split(":")
    song = jobs.get(f"{job_id}.{index_text}")
    if song is None or query.message is None:
        await query.answer("Результат устарел. Напиши запрос ещё раз.", show_alert=True)
        return
    jobs[job_id] = song
    await query.message.edit_text(
        f"Выбрано: {html.escape(song.title or 'песня')}\nЧто скачать?",
        reply_markup=format_keyboard(job_id, song.source),
    )
    await query.answer()


@router.callback_query(F.data.startswith("qual:"))
async def choose_quality(query: CallbackQuery, bot, settings: Settings) -> None:
    if not is_owner(query.from_user.id, settings):
        await query.answer("Нет доступа", show_alert=True)
        return
    _, job_id, kind_code, quality = query.data.split(":")
    job = jobs.pop(job_id, None)
    if job is None or query.message is None:
        await query.answer("Запрос устарел. Пришли ссылку заново.", show_alert=True)
        return
    kind = "video" if kind_code == "v" else "music"
    await query.message.edit_text("Скачиваю и отправляю…")
    await query.answer()
    await start_download(bot, settings, job.url, kind, quality, query.message.chat.id)
    for key in [key for key in jobs if key.startswith(job_id + ".")]:
        jobs.pop(key, None)


@router.message(F.chat.type == "private", F.video | F.animation | F.document.mime_type.startswith("video/"))
async def private_video(message: Message, bot, settings: Settings) -> None:
    """Turn a video sent by the owner into a round video note."""
    if not is_owner(message.from_user.id if message.from_user else None, settings):
        return
    source = message.video or message.animation or message.document
    # The cloud Bot API does not let bots download files above 20 MB.
    if "api.telegram.org" in settings.bot_api_base_url and (source.file_size or 0) > 20 * 1024 * 1024:
        await message.answer("Видео больше 20 МБ: Telegram не даёт боту его скачать. Обрежь или сожми.")
        return
    status = await message.answer("Делаю кружок…")
    try:
        with tempfile.TemporaryDirectory(prefix="ghostline-note-") as folder:
            input_path = Path(folder) / "input"
            output_path = Path(folder) / "note.mp4"
            await bot.download(source, destination=input_path, timeout=300)
            await asyncio.to_thread(media.make_video_note, input_path, output_path)
            info = await asyncio.to_thread(media.probe, output_path)
            if info is None:
                raise RuntimeError("ffmpeg produced no video")
            await message.answer_video_note(
                FSInputFile(output_path),
                duration=max(1, round(info["duration"])),
                length=media.VIDEO_NOTE_SIZE,
            )
        if (getattr(source, "duration", None) or 0) > media.VIDEO_NOTE_MAX_SECONDS:
            await message.answer("Кружок ограничен 60 секундами, поэтому взял первую минуту.")
    except Exception:
        log.exception("Could not make a video note")
        await message.answer("Не получилось сделать кружок из этого видео.")
    finally:
        with suppress(Exception):
            await status.delete()


@router.message(F.chat.type == "private", F.text)
async def private_text(message: Message, bot, settings: Settings) -> None:
    if not is_owner(message.from_user.id if message.from_user else None, settings):
        return
    text = (message.text or "").strip()
    url = find_supported_url(text)
    if url:
        job_id = token()
        source = source_name(url)
        jobs[job_id] = DownloadJob(url, source=source)
        await message.answer(
            "Выбери видео, кружок или только звук:",
            reply_markup=format_keyboard(job_id, source),
        )
        return
    if text.startswith("/"):
        return
    await message.answer("Ищу музыку…")
    try:
        results = await search_music(text, settings)
    except DownloadError as exc:
        await message.answer(str(exc))
        return
    if not results:
        await message.answer("Не нашёл песен по этому запросу. Попробуй написать название и исполнителя.")
        return
    job_id = token()
    await message.answer("Выбери песню:", reply_markup=songs_keyboard(job_id, results))


@router.message(F.chat.type.in_({"group", "supergroup"}), F.text | F.caption)
async def group_link(message: Message, bot, settings: Settings, storage: Storage) -> None:
    if not await storage.is_chat_allowed(message.chat.id):
        return
    text = message.text or message.caption or ""
    url = find_supported_url(text)
    if url:
        await handle_group_link(message, bot, settings, url)


@router.business_connection()
async def business_connection_update(event: BusinessConnection, settings: Settings, storage: Storage) -> None:
    owner_id = event.user.id
    if owner_id != settings.owner_id:
        log.warning("Ignoring Business connection for non-owner Telegram ID %s", owner_id)
        await storage.save_connection(event.id, owner_id, False)
        return
    await storage.save_connection(event.id, owner_id, event.is_enabled)
    log.info("Business connection %s enabled=%s", event.id, event.is_enabled)


async def ensure_business_connection(bot, connection_id: str, settings: Settings, storage: Storage) -> bool:
    """Check the connection, asking Telegram about it if the database has never seen it.

    The business_connection update arrives only when the bot is connected or its rights
    change, so it is missing after a database reset or a move to another server.
    """
    if not await storage.is_known(connection_id):
        try:
            connection = await bot.get_business_connection(connection_id)
        except Exception:
            log.exception("Could not get Business connection %s", connection_id)
            return False
        await business_connection_update(connection, settings, storage)
    return await storage.is_enabled(connection_id, settings.owner_id)


@router.business_message(F.text | F.caption)
async def business_message(message: Message, bot, settings: Settings, storage: Storage) -> None:
    connection_id = message.business_connection_id
    url = find_supported_url(message.text or message.caption or "")
    if not connection_id or not url:
        return
    if not await ensure_business_connection(bot, connection_id, settings, storage):
        log.warning("Link ignored: Business connection %s is disabled or belongs to another user", connection_id)
        return
    await handle_business_link(message, bot, settings, url)

