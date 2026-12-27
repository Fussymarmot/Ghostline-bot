import asyncio
import importlib.util
import logging
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget

from app import media, soundcloud, tikwm
from app.config import Settings

logger = logging.getLogger(__name__)


def _browser_impersonation_opts() -> dict[str, ImpersonateTarget]:
    # curl-cffi is an optional yt-dlp dependency. Keep the previous downloader
    # behavior if a deployment has not installed the updated requirements yet.
    if importlib.util.find_spec("curl_cffi") is None:
        logger.warning("curl-cffi is not installed; downloading without Chrome impersonation")
        return {}
    return {"impersonate": ImpersonateTarget(client="chrome")}

YOUTUBE_REPLACEMENT_DIR = "from-youtube"

ALLOWED_HOSTS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "tiktok.com",
    "soundcloud.com",
)


class DownloadError(Exception):
    pass


class _SizeWatcher:
    """yt-dlp only logs a message when it skips a file over max_filesize, so catch it."""

    too_large = False

    def debug(self, message: str) -> None:
        if "larger than max-filesize" in message:
            self.too_large = True

    def warning(self, message: str) -> None:
        logger.warning(message)

    def error(self, message: str) -> None:
        logger.error(message)


def validate_url(url: str) -> str:
    value = url.strip().strip("<>")
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not any(
        host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_HOSTS
    ):
        raise DownloadError("Поддерживаются ссылки YouTube, TikTok и SoundCloud.")
    return value


def _safe_title(title: str) -> str:
    cleaned = re.sub(r"[^\w .()-]+", "_", title, flags=re.UNICODE).strip(" ._")
    return (cleaned[:100] or "media")


def _is_tiktok(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def _download_tiktok_fallback(url: str, kind: str, quality: str, folder: Path, settings: Settings) -> tuple[str, str, str]:
    try:
        path, title, artist = tikwm.download(
            url, kind, quality, folder, settings.max_upload_mb * 1024 * 1024, settings.tiktok_proxy
        )
    except tikwm.TooLargeError as exc:
        raise DownloadError(f"Источник превышает лимит {settings.max_upload_mb} МБ.") from exc
    except Exception as exc:
        logger.exception("TikWM fallback failed")
        raise DownloadError("Не получилось скачать файл. Проверь ссылку и доступность видео.") from exc
    if isinstance(path, list):
        return [str(item) for item in path], _safe_title(title), str(artist)
    if kind == "video":
        path = _finalize_tiktok_video(path, settings)
        if path is None:
            raise DownloadError("TikTok отдал файл без видео. Возможно, это фото-пост или видео недоступно.")
    return str(path), _safe_title(title), str(artist)


def _finalize_tiktok_video(path: str | Path, settings: Settings) -> Path | None:
    """Return a file Telegram can play, or None if the download has no usable video."""
    try:
        result = media.make_telegram_compatible(path)
    except (subprocess.SubprocessError, OSError):
        logger.exception("Could not convert TikTok video")
        return None
    if result is None:
        logger.warning("No playable video in %s", Path(path).name)
    if result is not None and result.stat().st_size > settings.max_upload_mb * 1024 * 1024:
        raise DownloadError(f"Файл больше лимита {settings.max_upload_mb} МБ Telegram Bot API.")
    return result


def _is_soundcloud(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "soundcloud.com" or host.endswith(".soundcloud.com")


def _download_from_youtube(url: str, quality: str, folder: Path, settings: Settings) -> tuple[str, str, str]:
    unavailable = "SoundCloud не отдаёт этот трек целиком, а "
    try:
        found = soundcloud.find_on_youtube(url)
    except Exception as exc:
        logger.exception("YouTube replacement search failed")
        raise DownloadError(unavailable + "поиск замены на YouTube не сработал.") from exc
    if not found:
        raise DownloadError(unavailable + "на YouTube не нашлось подходящего.")
    youtube_url, title, artist = found
    # The folder name tells the handler that the track was replaced.
    target = folder / YOUTUBE_REPLACEMENT_DIR
    target.mkdir()
    path, _, _ = _download(youtube_url, "music", quality, str(target), settings)
    return path, _safe_title(title), artist


def _download(url: str, kind: str, quality: str, root: str, settings: Settings) -> tuple[str, str, str]:
    folder = Path(root)
    watcher = _SizeWatcher()
    opts = {
        "logger": watcher,
        "outtmpl": str(folder / "%(title).120B [%(id)s].%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
        "windowsfilenames": True,
        "overwrites": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "max_filesize": settings.max_upload_mb * 1024 * 1024,
        # Match a real Chrome TLS/HTTP fingerprint where yt-dlp supports it.
        **_browser_impersonation_opts(),
    }
    if kind == "video":
        height = settings.video_max_height if quality == "best" else min(int(quality), settings.video_max_height)
        if _is_tiktok(url):
            limit = settings.max_upload_mb * 1024 * 1024
            opts["format"] = (
                f"bv*[ext=mp4][filesize<{limit}]+ba[ext=m4a]/"
                f"b[ext=mp4][filesize<{limit}]/"
                "bv*+ba/b"
            )
            opts["merge_output_format"] = "mp4"
        else:
            opts.update(
                {
                    # Prefer streams under the requested height, then use any
                    # available single-file format as a fallback.
                    "format": f"bv*[height<={height}]+ba/b[height<={height}]/best",
                    "merge_output_format": "mp4",
                }
            )
    else:
        opts.update(
            {
                "format": "bestaudio/best",
                "writethumbnail": True,
                "embedthumbnail": True,
                "addmetadata": True,
                "convertthumbnails": "jpg",
                "postprocessors": [
                    {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": quality}
                ],
            }
        )
    if _is_tiktok(url):
        opts["outtmpl"] = str(folder / "%(id)s.%(ext)s")
        opts["restrictfilenames"] = True
        if settings.tiktok_proxy:
            opts["proxy"] = settings.tiktok_proxy
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            # Paid tracks often give only a 30-second preview instead of an error.
            if _is_soundcloud(url) and "preview" in str(info.get("format_id")):
                raise RuntimeError("SoundCloud offers only a preview of this track")
            # What is left in the folder is a cover or a lone audio stream, not the result.
            if watcher.too_large:
                raise DownloadError(f"Источник превышает лимит {settings.max_upload_mb} МБ.")
            downloads = info.get("requested_downloads") or []
            filename = (downloads[-1].get("filepath") if downloads else None) or ydl.prepare_filename(info)
            if kind == "music":
                filename = str(Path(filename).with_suffix(".mp3"))
            path = Path(filename)
            if not path.exists():
                candidates = [p for p in folder.iterdir() if p.is_file()]
                if not candidates:
                    raise DownloadError("Загрузчик не создал файл.")
                path = candidates[0]
            if kind == "video" and _is_tiktok(url):
                path = _finalize_tiktok_video(path, settings)
                if path is None:
                    # Handled below like any yt-dlp failure, so the fallback gets a chance.
                    raise RuntimeError("yt-dlp downloaded a file without playable video")
            if path.stat().st_size > settings.max_upload_mb * 1024 * 1024:
                raise DownloadError(
                    f"Файл больше лимита {settings.max_upload_mb} МБ Telegram Bot API."
                )
            artist = info.get("artist") or info.get("artists") or info.get("creator") or info.get("uploader") or "Неизвестный исполнитель"
            if isinstance(artist, (list, tuple)):
                artist = ", ".join(str(name) for name in artist if name)
            return str(path), _safe_title(info.get("track") or info.get("title") or "media"), str(artist)
    except DownloadError:
        raise
    except Exception as exc:
        logger.exception("yt-dlp download failed")
        if settings.tiktok_fallback and _is_tiktok(url):
            logger.info("Trying TikWM fallback for TikTok")
            return _download_tiktok_fallback(url, kind, quality, folder, settings)
        message = str(exc)
        if _is_soundcloud(url) and "/sets/" not in url and "ffmpeg" not in message.lower():
            logger.info("Looking for a YouTube replacement")
            return _download_from_youtube(url, quality, folder, settings)
        if "ffmpeg" in message.lower():
            raise DownloadError("Не найден FFmpeg. Установи ffmpeg и проверь, что он доступен в PATH.") from exc
        if "too large" in message.lower() or "filesize" in message.lower():
            raise DownloadError(f"Источник превышает лимит {settings.max_upload_mb} МБ.") from exc
        raise DownloadError("Не получилось скачать файл. Проверь ссылку и доступность видео.") from exc


async def download_media(url: str, kind: str, quality: str, settings: Settings) -> tuple[tempfile.TemporaryDirectory, str, str, str]:
    safe_url = validate_url(url)
    temp = tempfile.TemporaryDirectory(prefix="ghostline-")
    try:
        path, title, artist = await asyncio.to_thread(_download, safe_url, kind, quality, temp.name, settings)
        return temp, path, title, artist
    except Exception:
        temp.cleanup()
        raise


async def search_music(query: str, settings: Settings) -> list[dict[str, str]]:
    def run() -> list[dict[str, str]]:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "noplaylist": True,
            **_browser_impersonation_opts(),
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                result = ydl.extract_info(f"ytsearch5:{query}", download=False)
            entries = result.get("entries", []) if result else []
            return [
                {
                    "id": str(item.get("id", "")),
                    "title": _safe_title(item.get("title") or "Без названия"),
                    "url": f"https://www.youtube.com/watch?v={item.get('id', '')}",
                }
                for item in entries[:5]
                if item.get("id")
            ]
        except Exception as exc:
            logger.exception("yt-dlp music search failed")
            raise DownloadError("Поиск временно не сработал. Попробуй ещё раз.") from exc

    if not query.strip():
        raise DownloadError("Напиши название песни или исполнителя.")
    return await asyncio.to_thread(run)

