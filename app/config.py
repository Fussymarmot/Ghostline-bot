import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    bot_token: str
    owner_id: int
    data_dir: Path
    max_upload_mb: int
    video_max_height: int
    bot_api_base_url: str
    tiktok_fallback: bool
    tiktok_proxy: str | None


def load_settings() -> Settings:
    token = os.getenv("BOT_TOKEN", "").strip()
    owner_raw = os.getenv("OWNER_ID", "").strip()
    if not token:
        raise RuntimeError("Заполните BOT_TOKEN в .env")
    if not owner_raw.isdigit():
        raise RuntimeError("Заполните OWNER_ID числовым Telegram ID в .env")
    api_base = os.getenv("BOT_API_BASE_URL", "https://api.telegram.org").strip().rstrip("/")
    default_upload_limit = "300" if "api.telegram.org" not in api_base else "49"
    return Settings(
        bot_token=token,
        owner_id=int(owner_raw),
        data_dir=Path(os.getenv("DATA_DIR", "data")),
        max_upload_mb=max(1, int(os.getenv("MAX_UPLOAD_MB", default_upload_limit))),
        video_max_height=max(144, int(os.getenv("VIDEO_MAX_HEIGHT", "1440"))),
        bot_api_base_url=api_base,
        tiktok_fallback=os.getenv("TIKTOK_FALLBACK", "1").strip() != "0",
        tiktok_proxy=os.getenv("TIKTOK_PROXY", "").strip() or None,
    )


settings = load_settings()

