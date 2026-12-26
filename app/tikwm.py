"""Fallback TikTok downloader via the third-party TikWM API.

Used only when yt-dlp fails. The video link is sent to tikwm.com.
"""

import json
import logging
import subprocess
from pathlib import Path
from urllib.parse import urlencode, urljoin

import yt_dlp
from yt_dlp.networking import Request

logger = logging.getLogger(__name__)

API_URL = "https://www.tikwm.com/api/"
CHUNK_SIZE = 256 * 1024


class TikWMError(Exception):
    pass


class TooLargeError(TikWMError):
    pass


def _save(ydl: yt_dlp.YoutubeDL, url: str, path: Path, max_bytes: int) -> None:
    size = 0
    response = ydl.urlopen(Request(urljoin(API_URL, url)))
    try:
        with path.open("wb") as file:
            while chunk := response.read(CHUNK_SIZE):
                size += len(chunk)
                if size > max_bytes:
                    raise TooLargeError("file is larger than the upload limit")
                file.write(chunk)
    finally:
        response.close()
    if not size:
        raise TikWMError("downloaded file is empty")


def _to_mp3(source: Path, cover: Path | None, target: Path, quality: str, title: str, artist: str) -> None:
    command = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source)]
    if cover:
        command += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0", "-c:v", "mjpeg",
                    "-disposition:v", "attached_pic"]
    else:
        command += ["-map", "0:a:0"]
    command += ["-c:a", "libmp3lame", "-b:a", f"{quality}k", "-id3v2_version", "3",
                "-metadata", f"title={title}", "-metadata", f"artist={artist}", str(target)]
    subprocess.run(command, check=True, timeout=180)


def _download_photos(ydl, images: list, audio_url: str | None, folder: Path, max_bytes: int) -> list[Path]:
    """Download a photo post: JPEG images followed by the MP3 soundtrack, if available."""
    paths = []
    for index, image_url in enumerate(images):
        source = folder / f"photo-{index:02}.source"
        target = folder / f"photo-{index:02}.jpg"
        _save(ydl, image_url, source, max_bytes)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-frames:v", "1",
                        "-q:v", "2", str(target)], check=True, timeout=60)
        paths.append(target)
    if audio_url:
        try:
            source, target = folder / "sound.source", folder / "sound.mp3"
            _save(ydl, audio_url, source, max_bytes)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-map", "0:a:0",
                            "-c:a", "libmp3lame", "-b:a", "192k", str(target)], check=True, timeout=180)
            paths.append(target)
        except Exception:
            logger.warning("Could not download the sound of a photo post", exc_info=True)
    return paths


def download(url: str, kind: str, quality: str, folder: Path, max_bytes: int, proxy: str | None = None) -> tuple[Path | list[Path], str, str]:
    """Return (file path, title, artist). A photo post requested as video gives a list of paths."""
    opts = {"quiet": True, "no_warnings": True, "socket_timeout": 30}
    if proxy:
        opts["proxy"] = proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        response = ydl.urlopen(Request(f"{API_URL}?{urlencode({'url': url, 'hd': 1})}"))
        try:
            payload = json.loads(response.read())
        finally:
            response.close()

        data = payload.get("data")
        if payload.get("code") != 0 or not isinstance(data, dict):
            raise TikWMError(f"API error: {payload.get('msg')}")

        music_info = data.get("music_info") or {}
        title = data.get("title") or music_info.get("title") or "tiktok"
        artist = music_info.get("author") or (data.get("author") or {}).get("nickname") or "TikTok"
        stem = "tikwm-" + "".join(c for c in str(data.get("id", "")) if c.isdigit())

        logger.info("TikWM result: photos=%d, duration=%s, video link=%s",
                    len(data.get("images") or []), data.get("duration"), bool(data.get("play")))

        if kind == "video":
            if images := data.get("images"):
                audio_url = data.get("music") or music_info.get("play")
                return _download_photos(ydl, images, audio_url, folder, max_bytes), title, artist
            path = folder / f"{stem}.mp4"
            candidates = [data[key] for key in ("hdplay", "play") if data.get(key)]
            error: Exception = TikWMError("API returned no video link")
            for candidate in candidates:
                try:
                    _save(ydl, candidate, path, max_bytes)
                    return path, title, artist
                except Exception as exc:
                    error = exc
                    path.unlink(missing_ok=True)
            raise error

        audio_url = data.get("music") or music_info.get("play")
        if not audio_url:
            raise TikWMError("API returned no audio link")
        source = folder / f"{stem}.source"
        _save(ydl, audio_url, source, max_bytes)

        cover = None
        if cover_url := data.get("origin_cover") or data.get("cover"):
            try:
                cover = folder / f"{stem}.cover"
                _save(ydl, cover_url, cover, max_bytes)
            except Exception:
                logger.warning("Could not download TikTok cover", exc_info=True)
                cover = None

        target = folder / f"{stem}.mp3"
        track = music_info.get("title") or title
        try:
            _to_mp3(source, cover, target, quality, track, artist)
        except subprocess.CalledProcessError:
            if cover is None:
                raise
            _to_mp3(source, None, target, quality, track, artist)
        if target.stat().st_size > max_bytes:
            raise TooLargeError("file is larger than the upload limit")
        return target, track, artist
