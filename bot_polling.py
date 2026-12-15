"""Standalone Telegram bot polling runner (use when not using cPanel webhook)."""

from __future__ import annotations

import logging

from app.telegram_bot import bot_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

if __name__ == "__main__":
    bot_service.run_polling_forever()
