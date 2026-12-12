"""Entrypoint WSGI para despliegue del Panel Maestro CREATA en PythonAnywhere.

Uso en la pestaña Web -> WSGI configuration file de PythonAnywhere:
    import sys
    from pathlib import Path
    PROJECT_DIR = Path("/home/<TU_USUARIO>/panel-maestro-creata")
    if str(PROJECT_DIR) not in sys.path:
        sys.path.insert(0, str(PROJECT_DIR))
    from pythonanywhere_wsgi import application  # noqa: F401

Características:
- Carga `PROJECT_DIR/.env` con `override=False` (sin sobreescribir variables del entorno).
- Usa SQLite persistente en `PROJECT_DIR/data/panel_maestro.db` por defecto.
- Fija `PANEL_MAESTRO_AUTO_CLOUD_SYNC=0` y `sync_photos_async=False` para arranque
  instantáneo (<1 s) en workers uWSGI de PythonAnywhere sin hilos pesados al importar.
- La sincronización externa (100% solo lectura) se ejecuta por consola o Scheduled Tasks
  vía `sync_cli.py`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app import create_app, load_project_dotenv

# Cargar variables privadas desde PROJECT_DIR/.env sin sobreescribir las del entorno
load_project_dotenv(PROJECT_DIR / ".env")

# Defaults seguros para disco persistente y workers uWSGI en PythonAnywhere
os.environ.setdefault("PANEL_MAESTRO_DB_PATH", str(PROJECT_DIR / "data" / "panel_maestro.db"))
os.environ.setdefault("PANEL_MAESTRO_AUTO_CLOUD_SYNC", "0")

# Arranque instantáneo (<1 s), sin datos demo ficticios y sin hilos de fondo en uWSGI
app = create_app(
    seed=False,
    run_initial_pipeline=False,
    sync_photos_async=False,
)
application = app
