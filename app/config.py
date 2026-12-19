"""Application configuration loaded from environment variables and .env."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int) -> int:
    try:
        return int(value) if value is not None and value.strip() else default
    except ValueError:
        return default


def _parse_allowed_users(value: str | None) -> set[int]:
    if not value:
        return set()
    users: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            users.add(int(part))
    return users


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings."""

    base_dir: Path
    app_secret: str
    public_base_url: str
    host: str
    port: int
    debug: bool
    download_dir: Path
    file_ttl_seconds: int
    max_tg_file_mb: int
    request_timeout: int
    telegram_bot_token: str
    telegram_mode: str
    telegram_webhook_secret: str
    telegram_allowed_users: set[int]
    enable_playwright: str
    ffmpeg_path: str | None
    proxy_url: str | None
    remote_sniffer_url: str | None
    remote_sniffer_token: str

    @property
    def max_tg_file_bytes(self) -> int:
        return self.max_tg_file_mb * 1024 * 1024


def load_settings() -> Settings:
    """Load settings from environment."""
    raw_download_dir = os.getenv("DOWNLOAD_DIR", "downloads")
    download_dir = Path(raw_download_dir)
    if not download_dir.is_absolute():
        download_dir = BASE_DIR / download_dir
    download_dir.mkdir(parents=True, exist_ok=True)

    configured_ffmpeg = os.getenv("FFMPEG_PATH", "ffmpeg").strip() or "ffmpeg"
    ffmpeg_path = shutil.which(configured_ffmpeg)
    if not ffmpeg_path and Path(configured_ffmpeg).is_file():
        ffmpeg_path = configured_ffmpeg

    return Settings(
        base_dir=BASE_DIR,
        app_secret=os.getenv("APP_SECRET", "dev-insecure-change-me"),
        public_base_url=os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:5000").rstrip("/"),
        host=os.getenv("HOST", "0.0.0.0"),
        port=_parse_int(os.getenv("PORT"), 5000),
        debug=_parse_bool(os.getenv("DEBUG"), False),
        download_dir=download_dir,
        file_ttl_seconds=_parse_int(os.getenv("FILE_TTL_SECONDS"), 7200),
        max_tg_file_mb=_parse_int(os.getenv("MAX_TG_FILE_MB"), 49),
        request_timeout=_parse_int(os.getenv("REQUEST_TIMEOUT"), 25),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_mode=os.getenv("TELEGRAM_MODE", "polling").strip().lower(),
        telegram_webhook_secret=os.getenv("TELEGRAM_WEBHOOK_SECRET", "webhook-secret").strip(),
        telegram_allowed_users=_parse_allowed_users(os.getenv("TELEGRAM_ALLOWED_USERS")),
        enable_playwright=os.getenv("ENABLE_PLAYWRIGHT", "auto").strip().lower(),
        ffmpeg_path=ffmpeg_path,
        proxy_url=os.getenv("PROXY_URL", "").strip() or None,
        remote_sniffer_url=os.getenv("REMOTE_SNIFFER_URL", "").strip().rstrip("/") or None,
        remote_sniffer_token=os.getenv("REMOTE_SNIFFER_TOKEN", "").strip(),
    )


settings = load_settings()
