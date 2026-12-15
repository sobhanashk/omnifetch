"""cPanel Phusion Passenger WSGI entry point."""

import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from app.web import app as application  # noqa: E402, F401
