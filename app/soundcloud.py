"""Find a YouTube replacement for a SoundCloud track that cannot be downloaded in full."""

import json
import logging
import re
from urllib.parse import urlencode

import yt_dlp
from yt_dlp.networking import Request

logger = logging.getLogger(__name__)

# Versions that are only acceptable if the original title asks for them.
ALTERED = ("remix", "cover", "live", "sped up", "speed up", "slowed", "reverb", "nightcore",
           "karaoke", "instrumental", "8d", "mashup", "reaction", "минус", "кавер", "ремикс")


def track_info(url: str) -> dict:
    """Title, artist and duration of a track, even if its audio is blocked."""
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "ignore_no_formats_error": True, "socket_timeout": 30}
    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(url, download=False, process=False)
            if info.get("title"):
                artists = info.get("artists")
                return {
                    "title": info.get("track") or info["title"],
                    "artist": ", ".join(artists) if artists else info.get("uploader") or "",
                    "duration": info.get("duration"),
                }
        except Exception:
            logger.warning("Could not read SoundCloud metadata, trying oEmbed", exc_info=True)

        query = urlencode({"format": "json", "url": url})
        response = ydl.urlopen(Request(f"https://soundcloud.com/oembed?{query}"))
        try:
            data = json.loads(response.read())
        finally:
            response.close()
    artist = data.get("author_name") or ""
    title = (data.get("title") or "").removesuffix(f" by {artist}")
    return {"title": title, "artist": artist, "duration": None}


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


def _has(text: str, phrase: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text.lower()) is not None


def pick_match(track: dict, entries: list[dict]) -> dict | None:
    """Best search result that looks like the same recording, or None."""
    # Drop "(feat. ...)", "[prod. ...]" and the like before comparing titles.
    wanted = _words(re.sub(r"[\(\[].*?[\)\]]", " ", track["title"])) or _words(track["title"])
    artist = _words(track["artist"])
    best, best_score = None, 0.0
    for entry in entries:
        title = entry.get("title") or ""
        if any(_has(title, word) and not _has(track["title"], word) for word in ALTERED):
            continue
        found = _words(f"{title} {entry.get('channel') or entry.get('uploader') or ''}")
        overlap = len(wanted & found) / len(wanted) if wanted else 0
        if overlap < 0.6:
            continue
        score = overlap + (len(artist & found) / len(artist) if artist else 0)
        if expected := track.get("duration"):
            actual = entry.get("duration")
            if not actual or abs(actual - expected) > max(10, expected * 0.07):
                continue
            score += 1 - abs(actual - expected) / expected
        elif artist and not artist & found:
            continue
        if score > best_score:
            best, best_score = entry, score
    return best


def find_on_youtube(url: str) -> tuple[str, str, str] | None:
    """Return (YouTube URL, SoundCloud title, artist), or None if nothing matches."""
    track = track_info(url)
    if not track["title"]:
        return None
    query = track["title"]
    if not _words(track["artist"]) <= _words(query):
        query = f"{track['artist']} - {query}"
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "socket_timeout": 30}
    with yt_dlp.YoutubeDL(opts) as ydl:
        result = ydl.extract_info(f"ytsearch10:{query}", download=False)
    match = pick_match(track, list((result or {}).get("entries") or []))
    if not match:
        logger.info("No YouTube match for %r", query)
        return None
    logger.info("Using YouTube video %s for %r", match["id"], query)
    return f"https://www.youtube.com/watch?v={match['id']}", track["title"], track["artist"] or "SoundCloud"
