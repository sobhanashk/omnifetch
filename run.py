"""Local runner starting the web server and optional Telegram polling."""

from __future__ import annotations

import logging
import threading

from waitress import serve

from app.config import settings
from app.telegram_bot import bot_service
from app.web import app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omnifetch")


def main() -> None:
    stop_event = threading.Event()
    if bot_service.enabled and settings.telegram_mode == "polling":
        tg_thread = threading.Thread(
            target=bot_service.run_polling_forever,
            args=(stop_event,),
            daemon=True,
            name="telegram-polling",
        )
        tg_thread.start()
        logger.info("Telegram polling background thread started.")

    logger.info("Starting OmniFetch web server on http://%s:%s", settings.host, settings.port)
    try:
        serve(app, host=settings.host, port=settings.port, threads=8)
    finally:
        stop_event.set()


if __name__ == "__main__":
    main()
