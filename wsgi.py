"""Entrypoint WSGI para despliegue del Panel Maestro CREATA detrás de proxy HTTPS (Gunicorn/Render)."""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import create_app

app = create_app()
application = app
