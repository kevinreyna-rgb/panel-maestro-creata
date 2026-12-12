# Despliegue de Panel Maestro CREATA en PythonAnywhere

Esta guía explica cómo publicar **Panel Maestro CREATA** en **PythonAnywhere** con Flask + SQLite persistente, 100% en solo lectura hacia sistemas externos, sin copias de fotos en disco y con URL fija HTTPS (`https://<TU_USUARIO>.pythonanywhere.com`).

> Sustituye `<TU_USUARIO>` por tu nombre de usuario exacto de PythonAnywhere en todos los comandos y rutas.

---

## 1. Clonar el repositorio y crear el entorno virtual (Python 3.12)

Abre una consola **Bash** en PythonAnywhere y ejecuta:

```bash
# Si el repositorio es privado, usa tu usuario y token personal (PAT) de solo lectura:
git clone https://github.com/kevinreyna-rgb/panel-maestro-creata.git ~/panel-maestro-creata
cd ~/panel-maestro-creata

# Crear entorno virtual en Python 3.12 e instalar dependencias
mkvirtualenv --python=/usr/bin/python3.12 panel-maestro
pip install --upgrade pip
pip install -r requirements.txt
```

> Si `git clone` te pide contraseña en un repositorio privado, pega tu **Personal Access Token (PAT)** de GitHub en lugar de la contraseña de tu cuenta.

---

## 2. Subir credenciales de Google y crear `.env` privado

1. En la pestaña **Files** de PythonAnywhere, entra a `/home/<TU_USUARIO>/panel-maestro-creata/` y sube tu archivo JSON de cuenta de servicio de Google con el nombre `service_account.json`.
2. En la consola **Bash**, protege el archivo y genera una clave secreta aleatoria para Flask:

```bash
cd ~/panel-maestro-creata
chmod 600 service_account.json
python -c "import secrets; print(secrets.token_hex(32))"
```

3. Crea el archivo privado `/home/<TU_USUARIO>/panel-maestro-creata/.env` (desde **Files → New file** o con `nano .env`) con estas variables (**sin compartirlo ni subirlo a Git**; ya está bloqueado por `.gitignore`):

```env
# Seguridad y base de datos SQLite persistente
PANEL_MAESTRO_SECRET_KEY=<PEGA_AQUI_LA_CLAVE_ALEATORIA_GENERADA>
PANEL_MAESTRO_DB_PATH=/home/<TU_USUARIO>/panel-maestro-creata/data/panel_maestro.db
PANEL_MAESTRO_AUTO_CLOUD_SYNC=0
PANEL_MAESTRO_COOKIE_SECURE=1

# Google (100% SOLO LECTURA: fotos Drive Cotizacipón, LPPT y LINCENCIAS ODOO)
# También puedes usar ~/panel-maestro-creata/service_account.json (se expande automáticamente)
GOOGLE_SERVICE_ACCOUNT_PATH=/home/<TU_USUARIO>/panel-maestro-creata/service_account.json
COTIZACION_DRIVE_FOLDER_ID=1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg
LPPT_SPREADSHEET_ID=1t78KDg_DMbGfauNWRrjUc3ULh-SzrxO9XwOHPrtJtWE
USERS_SHEET_ID=1x48d9K7fF5O9c2_M3InLhlZKU0EYmioutCyv0beLyWc

# SMueblería ERP (100% SOLO LECTURA — aplica en plan Hacker o superior)
SMUEBLERIA_URL=https://sistema.smuebleria.com/Login.aspx
SMUEBLERIA_USER=<TU_USUARIO_SMUEBLERIA>
SMUEBLERIA_PASS=<TU_CONTRASENA_SMUEBLERIA>
```

Protege los permisos del archivo `.env`:

```bash
chmod 600 ~/panel-maestro-creata/.env
```

---

## 3. Nota importante: Plan Gratuito (Beginner) vs Plan Hacker ($5 USD/mes)

En **PythonAnywhere** el acceso a internet saliente depende del plan:

- **Plan Gratuito (Beginner)**:
  - **SÍ permite** conectarse a **Google** (`googleapis.com` → fotos de Google Drive `Cotizacipón`, órdenes de compra `LPPT PROVEDORES` y usuarios `LINCENCIAS ODOO`) y a **GitHub** (`github.com` / `raw.githubusercontent.com` → catálogo y 2ª foto de `MCP-REPOCITORIO`).
  - **Bloquea por proxy** las conexiones salientes a `sistema.smuebleria.com`.
  - **Cómo operar sin costo**: primero crea la carpeta `data/` en consola Bash (`mkdir -p ~/panel-maestro-creata/data`), luego sube una copia de tu archivo local `data/panel_maestro.db` desde tu PC (pestaña **Files** → `/home/<TU_USUARIO>/panel-maestro-creata/data/panel_maestro.db`) y ejecuta sincronización de usuarios + enriquecimiento `MCP-REPOCITORIO` + fotos Drive:
    ```bash
    workon panel-maestro
    cd ~/panel-maestro-creata
    python sync_cli.py --users --mcp-only --recompute
    ```
- **Plan Hacker ($5 USD/mes)**:
  - Elimina el proxy restrictivo y permite consultar **`sistema.smuebleria.com` directamente** desde PythonAnywhere junto con Google Drive, LPPT, `LINCENCIAS ODOO` y `MCP-REPOCITORIO` en un solo comando:
    ```bash
    workon panel-maestro
    cd ~/panel-maestro-creata
    python sync_cli.py --all
    ```

> Gracias al blindaje anti-pérdida, si `sistema.smuebleria.com` llega a estar bloqueado por proxy o fuera de línea temporalmente, `sync_cli.py` **nunca borra** el catálogo existente en `data/panel_maestro.db`.

---

## 4. Sincronización inicial y tarea diaria programada (Pestaña Tasks)

1. Ejecuta la carga inicial en consola **Bash**:
   - **Plan Hacker**: `python sync_cli.py --all`
   - **Plan Gratuito** (después de subir `data/panel_maestro.db`): `python sync_cli.py --users --mcp-only --recompute`
2. Para mantener los datos al día automáticamente, abre la pestaña **Tasks → Scheduled tasks**, elige una hora diaria (por ejemplo `06:00` UTC) y pega el comando según tu plan:
   - **Plan Hacker**:
     ```bash
     /home/<TU_USUARIO>/.virtualenvs/panel-maestro/bin/python /home/<TU_USUARIO>/panel-maestro-creata/sync_cli.py --all
     ```
   - **Plan Gratuito**:
     ```bash
     /home/<TU_USUARIO>/.virtualenvs/panel-maestro/bin/python /home/<TU_USUARIO>/panel-maestro-creata/sync_cli.py --users --mcp-only --recompute
     ```

---

## 5. Configurar la pestaña Web y pulsar Reload

1. Entra a la pestaña **Web → Add a new web app → Manual configuration → Python 3.12**.
2. Configura las rutas:
   - **Source code**: `/home/<TU_USUARIO>/panel-maestro-creata`
   - **Working directory**: `/home/<TU_USUARIO>/panel-maestro-creata`
   - **Virtualenv**: `/home/<TU_USUARIO>/.virtualenvs/panel-maestro`
3. Abre el enlace de **WSGI configuration file**, borra el contenido de ejemplo y pega únicamente:

```python
import sys
from pathlib import Path

PROJECT_DIR = Path("/home/<TU_USUARIO>/panel-maestro-creata")
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from pythonanywhere_wsgi import application  # noqa: F401
```

4. En la sección **Static files** (para que nginx sirva CSS, JS y el logotipo a máxima velocidad):
   - **URL**: `/static/`
   - **Directory**: `/home/<TU_USUARIO>/panel-maestro-creata/static`
5. En **Security**, activa **Force HTTPS**.
6. Pulsa el botón verde **Reload `<TU_USUARIO>.pythonanywhere.com`**.

---

## 6. Verificación rápida

1. Abre `https://<TU_USUARIO>.pythonanywhere.com/api/health` y confirma respuesta JSON con `"ok": true`.
2. Abre `https://<TU_USUARIO>.pythonanywhere.com/` e inicia sesión con tu correo corporativo (en el primer acceso el sistema pedirá cambiar la contraseña temporal).

---

## 7. Cómo actualizar cuando subas cambios nuevos a GitHub

En la consola **Bash**:

```bash
cd ~/panel-maestro-creata
git pull origin main
workon panel-maestro
pip install -r requirements.txt
```

Después pulsa **Reload** en la pestaña **Web**. Tu base `data/panel_maestro.db`, tu `.env` y `service_account.json` permanecen intactos porque están ignorados en `.gitignore`.
