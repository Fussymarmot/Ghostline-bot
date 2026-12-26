"""Checks and fixes downloaded video files before they are sent to Telegram."""

import json
import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def probe(path: str | Path) -> dict | None:
    """Return codec, pixel format, size and duration, or None if there is no playable video."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            check=True, capture_output=True, timeout=60,
        )
        data = json.loads(result.stdout)
        stream = next(
            s for s in data["streams"]
            if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
        )
        duration = float(stream.get("duration") or data["format"].get("duration") or 0)
        width, height = int(stream["width"]), int(stream["height"])
        rotation = next((int(d["rotation"]) for d in stream.get("side_data_list", []) if "rotation" in d), 0)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, StopIteration):
        logger.warning("No playable video in %s", path, exc_info=True)
        return None
    if duration <= 0 or width <= 0 or height <= 0:
        return None
    if abs(rotation) % 180 == 90:
        width, height = height, width
    return {
        "codec": stream.get("codec_name"),
        "pix_fmt": stream.get("pix_fmt"),
        "width": width,
        "height": height,
        "duration": duration,
    }


def make_telegram_compatible(path: str | Path) -> Path | None:
    """Rewrite a video as H.264 MP4 with the index at the start. None if the file is broken."""
    source = Path(path)
    info = probe(source)
    if info is None:
        return None
    if info["codec"] == "h264" and info["pix_fmt"] in ("yuv420p", "yuvj420p"):
        video = ["-c:v", "copy"]
    else:
        logger.info("Re-encoding %s video to H.264", info["codec"])
        video = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                 "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    target = source.with_name(source.stem + ".tg.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
         *video, "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(target)],
        check=True, timeout=600,
    )
    return target


VIDEO_NOTE_SIZE = 640
VIDEO_NOTE_MAX_SECONDS = 60


def make_video_note(source: Path, target: Path) -> None:
    """Center-crop a video to a square and encode it as a Telegram video note."""
    size = VIDEO_NOTE_SIZE
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-t", str(VIDEO_NOTE_MAX_SECONDS),
         "-map", "0:v:0", "-map", "0:a:0?",
         "-vf", f"scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size},setsar=1",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-maxrate", "1M", "-bufsize", "2M",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(target)],
        check=True, timeout=600,
    )
