"""Pruebas E2E de API, flujos sandbox Odoo (D1/D4), fotos GitHub solo lectura (D6) y smoke HTTP/JS."""

from __future__ import annotations

import inspect
import io
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

import openpyxl
from werkzeug.serving import make_server

PANEL_ROOT = Path(__file__).resolve().parent.parent
PROJECT_ROOT = PANEL_ROOT.parent
if str(PANEL_ROOT) not in sys.path:
    sys.path.insert(0, str(PANEL_ROOT))

from app import create_app
from db import get_connection
from seed_data import DEMO_USERS_CREDENTIALS
from services.github_photos import GitHubPhotoIndex, get_photo_index

CREDS = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}
# Único activo de imagen permitido dentro de panel_maestro/: el logotipo oficial de marca CREATA (#49)
ALLOWED_BRAND_IMAGES = {"static/img/logo-creata.png"}


def _find_copied_product_images() -> list[Path]:
    return [
        p
        for p in PANEL_ROOT.rglob("*")
        if p.is_file()
        and p.suffix.lower() in {".webp", ".jpg", ".jpeg", ".png"}
        and p.relative_to(PANEL_ROOT).as_posix() not in ALLOWED_BRAND_IMAGES
    ]


class TestApiEndToEndAndCompliance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="creata_e2e_test_")
        self.db_path = os.path.join(self.tmp_dir, "test_e2e.db")
        self.app = create_app(
            db_path=self.db_path,
            seed=True,
            run_initial_pipeline=True,
            sync_photos_async=False,
            testing=True,
        )
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _login(self, username: str, password: str | None = None):
        self.client.post("/api/auth/logout")
        resp = self.client.post(
            "/api/auth/login",
            json={"username": username, "password": password if password is not None else CREDS[username]},
        )
        self.assertEqual(resp.status_code, 200, f"Login falló para {username}: {resp.get_data(as_text=True)}")
        return resp

    def _ensure_kevin_owner(self, pwd: str = "KevinOwner#2026") -> int:
        """Inserta la cuenta del propietario técnico (Kevin Reyna) en la BD temporal de pruebas."""
        from db import now_iso
        from security import hash_password

        conn = get_connection(self.db_path)
        try:
            row = conn.execute(
                "SELECT id FROM users WHERE LOWER(username) = 'kevin.reyna@creatamuebles.com'"
            ).fetchone()
            if row:
                return int(row[0])
            cur = conn.execute(
                """
                INSERT INTO users (
                    username, full_name, email, alt_email, role, store_id,
                    password_hash, active, must_change_password, custom_permissions_json, created_at
                ) VALUES (?, ?, ?, ?, 'administrador', NULL, ?, 1, 0, '{}', ?)
                """,
                (
                    "kevin.reyna@creatamuebles.com",
                    "Kevin Reyna",
                    "kevin.reyna@creatamuebles.com",
                    "kevin.reyna@grupoanipa.com",
                    hash_password(pwd),
                    now_iso(),
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    def test_d1_d4_legacy_isolation_and_readonly_connectors(self) -> None:
        """D1 y D4: Archivos legados intactos, conectores 100% SOLO LECTURA y cero copias de fotos."""
        legacy_files = [
            PROJECT_ROOT / "app.py",
            PROJECT_ROOT / "render.yaml",
            PROJECT_ROOT / "Procfile",
            PROJECT_ROOT / "requirements.txt",
            PROJECT_ROOT / "services" / "smuebleria.py",
            PROJECT_ROOT / "services" / "lppt.py",
            PROJECT_ROOT / "services" / "photos.py",
            PROJECT_ROOT / "templates" / "index.html",
            PROJECT_ROOT / "static" / "styles.css",
        ]
        for lf in legacy_files:
            self.assertTrue(lf.exists(), f"Archivo legado faltante: {lf}")

        # Verificar cero archivos modificados/eliminados en la raíz de PROMOCION (vía git si aplica)
        if (PROJECT_ROOT / ".git").exists() and shutil.which("git"):
            git_proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(git_proc.returncode, 0, f"git status falló: {git_proc.stderr}")
            for line in git_proc.stdout.splitlines():
                if not line.strip():
                    continue
                status_code = line[:2]
                rel_item = line[3:].strip().replace("\\", "/")
                # Permitir únicamente archivos untracked bajo panel_maestro/ o Referencias/
                if not rel_item.startswith(("panel_maestro/", "Referencias/")):
                    self.fail(f"Archivo modificado o agregado fuera de panel_maestro/: [{status_code}] {rel_item}")

        # Prohibido cualquier método HTTP de mutación o copia de archivos en todo panel_maestro/
        global_forbidden = (
            r"requests\.(put|delete|patch)",
            r"session\.(put|delete|patch)",
            r"shutil\.copy",
            r"spreadsheets\(\)\.values\(\)\.(update|append|batchUpdate|clear)",
            r"spreadsheets\(\)\.batchUpdate",
        )
        # `requests.post` / `session.post` SOLO permitido en conectores readonly específicos (SOAP consulta / JSON-RPC search_read)
        allowed_post_files = {"smuebleria_readonly.py", "odoo_readonly.py"}
        for py_file in PANEL_ROOT.rglob("*.py"):
            if "tests" in py_file.parts:
                continue
            text = py_file.read_text(encoding="utf-8")
            for pat in global_forbidden:
                self.assertIsNone(
                    re.search(pat, text, re.IGNORECASE),
                    f"Patrón prohibido '{pat}' encontrado en {py_file.relative_to(PANEL_ROOT)}",
                )
            if py_file.name not in allowed_post_files:
                self.assertIsNone(
                    re.search(r"(?:requests|session)\.post\b", text, re.IGNORECASE),
                    f"POST HTTP inesperado en {py_file.relative_to(PANEL_ROOT)}",
                )

        # 1. Verificar que conectores Google Sheets (LPPT y Usuarios) usan estrictamente scope spreadsheets.readonly y cero escritura en disco
        for sheet_conn in ("lppt_readonly.py", "users_sheet_readonly.py"):
            sheet_txt = (PANEL_ROOT / "connectors" / sheet_conn).read_text(encoding="utf-8")
            self.assertIn("https://www.googleapis.com/auth/spreadsheets.readonly", sheet_txt)
            self.assertNotIn("auth/spreadsheets\"", sheet_txt)
            for disk_write_pat in (r"\.open\([^)]*['\"][wa]", r"\.write_bytes\b", r"\.write_text\b"):
                self.assertIsNone(
                    re.search(disk_write_pat, sheet_txt),
                    f"Escritura en disco detectada en {sheet_conn}: {disk_write_pat}",
                )

        # 2. Verificar que smuebleria_readonly solo declara operaciones SOAP de consulta de su lista blanca y bloquea escrituras
        from connectors.smuebleria_readonly import ALLOWED_SMUEBLERIA_READONLY_OPS, SMuebleriaReadOnlyClient

        self.assertEqual(
            ALLOWED_SMUEBLERIA_READONLY_OPS,
            frozenset(
                {
                    "ObtenerProductosInventariosSucursalesTodos",
                    "ObtenerReporteListaPrecios",
                    "ObtenerReporteProductosVentas",
                }
            ),
        )
        for op in ALLOWED_SMUEBLERIA_READONLY_OPS:
            self.assertTrue(op.startswith("Obtener"), f"Operación no readonly en lista blanca SMueblería: {op}")
        sm_txt = (PANEL_ROOT / "connectors" / "smuebleria_readonly.py").read_text(encoding="utf-8")
        soap_actions = re.findall(r"http://tempuri\.org/ISMuebleriaService/([A-Za-z0-9_]+)", sm_txt)
        for act in soap_actions:
            self.assertIn(act, ALLOWED_SMUEBLERIA_READONLY_OPS, f"Acción SOAP fuera de lista blanca: {act}")
        sm_ro = SMuebleriaReadOnlyClient()
        for forbidden_op in ("GuardarVenta", "ActualizarProducto", "EliminarProducto", "CrearOrdenCompra"):
            with self.assertRaises(PermissionError):
                sm_ro._call_readonly_op(forbidden_op, "")

        # 3. Verificar que odoo_readonly restringe métodos ORM y bloquea cualquier escritura con PermissionError
        from connectors.odoo_readonly import ALLOWED_READONLY_ORM_METHODS, OdooReadOnlyClient

        self.assertEqual(ALLOWED_READONLY_ORM_METHODS, frozenset({"search_read", "fields_get", "search_count"}))
        odoo_ro = OdooReadOnlyClient()
        for forbidden_method in ("create", "write", "unlink", "action_confirm"):
            with self.assertRaises(PermissionError):
                odoo_ro.execute_readonly("product.product", forbidden_method)

        # 4. Verificar que services/github_photos.py es 100% solo lectura (GitHub + Local + Google Drive drive.readonly)
        gh_txt = (PANEL_ROOT / "services" / "github_photos.py").read_text(encoding="utf-8")
        for gh_forb in (
            r"requests\.(post|put|patch|delete)",
            r"\.write_bytes\b",
            r"\.write_text\b",
            r"\.open\([^)]*['\"][wa]",
            r"auth/drive[\"']",
            r"auth/drive\.file",
            r"\.files\(\)\.(?:create|update|delete|copy|emptyTrash)",
        ):
            self.assertIsNone(re.search(gh_forb, gh_txt, re.IGNORECASE), f"Escritura prohibida en github_photos.py: {gh_forb}")
        self.assertIn("https://www.googleapis.com/auth/drive.readonly", gh_txt)
        ph_st = GitHubPhotoIndex().get_status()
        self.assertIn(ph_st["mode"], ("solo_lectura_drive_ram", "solo_lectura_local_ram"))
        self.assertEqual(ph_st["drive_folder_id"], "1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg")

        # 4b. Verificar que connectors/mcp_repositorio_readonly.py es 100% SOLO LECTURA en RAM (0 eval/exec, 0 copias)
        from connectors.mcp_repositorio_readonly import ALLOWED_MCP_READONLY

        self.assertTrue(ALLOWED_MCP_READONLY)
        mcp_txt = (PANEL_ROOT / "connectors" / "mcp_repositorio_readonly.py").read_text(encoding="utf-8")
        for mcp_forb in (
            r"\beval\s*\(",
            r"\bexec\s*\(",
            r"subprocess\.",
            r"os\.system",
            r"requests\.(post|put|patch|delete)",
            r"session\.(post|put|patch|delete)",
            r"\.write_bytes\b",
            r"\.write_text\b",
            r"\.open\([^)]*['\"][wa]",
            r"shutil\.copy",
        ):
            self.assertIsNone(
                re.search(mcp_forb, mcp_txt, re.IGNORECASE),
                f"Patrón prohibido '{mcp_forb}' en mcp_repositorio_readonly.py",
            )

        # Cero copias descargadas de archivos JS/JSON/HTML de MCP-REPOCITORIO dentro de panel_maestro/
        forbidden_mcp_copies = {
            "admin-data-1.js",
            "admin-data-2.js",
            "admin-sku-db-1.js",
            "admin-sku-db-2.js",
            "admin-salas.js",
            "creata-finishes.js",
            "inventario-data-1.js",
            "inventario-data-2.js",
            "inventario-data-3.js",
            "fotos-manifest.json",
            "inventario.html",
            "catalogo-cliente.html",
            "inventario-app.js",
            "app-creata.js",
            "seguimiento-app.js",
            "historial-app.js",
            "crear-catalogo-app.js",
            "fotos-productos-app.js",
        }
        copied_mcp = [
            p.relative_to(PANEL_ROOT).as_posix()
            for p in PANEL_ROOT.rglob("*")
            if p.is_file() and p.name.lower() in forbidden_mcp_copies
        ]
        self.assertEqual(copied_mcp, [], f"Prohibido copiar archivos de MCP-REPOCITORIO en disco: {copied_mcp}")

        # 5. Verificar .gitignore, .gitattributes, .devcontainer/start.sh (LF sin CRLF) y render.yaml (0 secretos, 0 BDs)
        gi_txt = (PANEL_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pat in (".env", "data/*.db", "__pycache__/"):
            self.assertIn(pat, gi_txt, f"Falta regla '{pat}' en panel_maestro/.gitignore")
        ga_path = PANEL_ROOT / ".gitattributes"
        self.assertTrue(ga_path.is_file(), "Falta panel_maestro/.gitattributes")
        self.assertIn("*.sh text eol=lf", ga_path.read_text(encoding="utf-8"))
        start_sh = PANEL_ROOT / ".devcontainer" / "start.sh"
        self.assertTrue(start_sh.is_file(), "Falta panel_maestro/.devcontainer/start.sh")
        self.assertEqual(start_sh.read_bytes().count(b"\r"), 0, "start.sh no debe contener CRLF (\\r)")
        ry_txt = (PANEL_ROOT / "render.yaml").read_text(encoding="utf-8")
        self.assertIn("gunicorn wsgi:app", ry_txt)
        self.assertIn("sync: false", ry_txt)
        for forbidden_secret in ("BEGIN PRIVATE KEY", "gserviceaccount.com", "ghp_", "github_pat_"):
            self.assertNotIn(forbidden_secret, ry_txt)

        # 6. Cero fotos de producto copiadas dentro de panel_maestro/ (solo se permite static/img/logo-creata.png)
        copied_images = _find_copied_product_images()
        self.assertEqual(copied_images, [], f"No deben copiarse fotos en panel_maestro/: {copied_images}")

    def test_readonly_sync_status_rbac_pagination_and_local_photos(self) -> None:
        """Valida exclusividad técnica en /api/sync/status y /api/sync/extract, paginación y /api/photos/*."""
        kevin_pwd = "KevinOwner#2026"
        self._ensure_kevin_owner(kevin_pwd)

        # 1. Exclusividad técnica: usuarios distintos a Kevin (incluso Dirección y otros administrador) -> 403
        for non_owner in ("direccion", "admin", "tienda_pc", "comercial", "almacen"):
            self._login(non_owner)
            self.assertEqual(
                self.client.get("/api/sync/status").status_code,
                403,
                f"{non_owner} no debería poder leer /api/sync/status",
            )
            self.assertEqual(
                self.client.get("/api/sandbox/odoo-log").status_code,
                403,
                f"{non_owner} no debería poder leer /api/sandbox/odoo-log",
            )
            self.assertEqual(
                self.client.post("/api/sync/extract", json={}).status_code,
                403,
                f"{non_owner} no debería poder ejecutar /api/sync/extract",
            )
            self.assertEqual(
                self.client.post("/api/photos/sync", json={}).status_code,
                403,
                f"{non_owner} no debería poder ejecutar /api/photos/sync",
            )

        # 2. Propietario técnico (Kevin — probando alias kevin.reyna@grupoanipaa.com): GET /api/sync/status 200 sin secretos
        r_kev = self._login("kevin.reyna@grupoanipaa.com", kevin_pwd)
        self.assertTrue(r_kev.get_json()["user"].get("is_system_owner"))
        self.assertTrue(r_kev.get_json()["user"].get("can_manage_accounts"))
        r_st = self.client.get("/api/sync/status")
        self.assertEqual(r_st.status_code, 200)
        st = r_st.get_json()
        self.assertTrue(st.get("readonly_external_extraction"))
        self.assertFalse(st.get("external_writes_allowed"))
        conns = st.get("connections", {})
        for key in ("smuebleria", "lppt_sheets", "drive_photos", "cotizacion_photos", "odoo19"):
            self.assertIn(key, conns)
            self.assertEqual(conns[key].get("mode"), "solo_lectura")
        self.assertIn("mcp_repositorio", conns)
        self.assertEqual(conns["mcp_repositorio"].get("mode"), "solo_lectura_ram")
        self.assertTrue(conns["mcp_repositorio"].get("readonly"))
        self.assertTrue(conns["mcp_repositorio"].get("zero_disk_copies"))
        self.assertTrue(conns["mcp_repositorio"].get("writes_blocked"))
        self.assertEqual(conns["drive_photos"].get("scope"), "https://www.googleapis.com/auth/drive.readonly")
        raw_st = r_st.get_data(as_text=True).lower()
        for secret_tok in ("private_key", "begin private key", "password_hash", "smuebleria_pass", "client_secret"):
            self.assertNotIn(secret_tok, raw_st)

        # 3. Paginación en GET /api/panel
        self._login("direccion")
        r_pg = self.client.get("/api/panel?page=1&page_size=15")
        self.assertEqual(r_pg.status_code, 200)
        pg = r_pg.get_json()
        self.assertEqual(pg.get("page"), 1)
        self.assertEqual(pg.get("page_size"), 15)
        self.assertEqual(pg.get("returned_count"), 15)
        self.assertEqual(len(pg.get("rows", [])), 15)
        self.assertGreater(pg.get("total_count", 0), 15)
        self.assertTrue(pg.get("has_more"))

        # 4. Path traversal y file_id inválido bloqueados en /api/photos/local y /api/photos/drive
        self.assertEqual(self.client.get("/api/photos/local/../../.env").status_code, 404)
        self.assertEqual(self.client.get("/api/photos/local/..%2F..%2F.env").status_code, 404)
        self.assertEqual(self.client.get("/api/photos/drive/short").status_code, 404)
        self.assertEqual(self.client.get("/api/photos/drive/bad!chars!id!12345").status_code, 404)
        self.assertEqual(self.client.get("/api/photos/drive/../../.env").status_code, 404)

        # 5. Streaming miniatura WebP/JPEG en RAM desde Cotizacipón (si la carpeta local está disponible)
        idx = get_photo_index()
        if idx.local_fallback_dir and idx.local_fallback_dir.exists():
            sample_img = next(
                (p for p in idx.local_fallback_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}),
                None,
            )
            if sample_img is not None:
                rel = sample_img.relative_to(idx.local_fallback_dir).as_posix()
                r_img = self.client.get(f"/api/photos/local/{rel}")
                self.assertEqual(r_img.status_code, 200)
                self.assertTrue(
                    r_img.content_type.startswith(("image/webp", "image/jpeg")),
                    f"Tipo de miniatura inesperado: {r_img.content_type}",
                )
                self.assertIn("max-age=", r_img.headers.get("Cache-Control", ""))
                self.assertGreater(len(r_img.data), 100)
                # Confirmar cero copias de fotos en disco dentro de panel_maestro/ tras servir miniatura
                self.assertEqual(_find_copied_product_images(), [])

    def test_live_extracted_db_4258_products_and_gerente_tienda_isolation(self) -> None:
        """Verifica en modo lectura (y sobre copia temporal) la BD real extraída (panel_maestro/data/panel_maestro.db)."""
        live_db = PANEL_ROOT / "data" / "panel_maestro.db"
        if not live_db.is_file():
            self.skipTest("BD live no presente")

        # 0. Verificación 100% SOLO LECTURA directa sobre la BD real (sin mutarla)
        conn_live = get_connection(live_db)
        try:
            self.assertEqual(conn_live.execute("SELECT COUNT(*) FROM products WHERE archived = 1").fetchone()[0], 0)
            self.assertGreaterEqual(
                conn_live.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0],
                7000,
            )
            self.assertEqual(
                conn_live.execute("SELECT COUNT(*) FROM sales_history WHERE source IN ('historico', 'odoo')").fetchone()[0],
                0,
            )
            self.assertGreater(
                conn_live.execute("SELECT COUNT(*) FROM sales_history WHERE source = 'smuebleria'").fetchone()[0],
                20000,
            )
            self.assertEqual(
                conn_live.execute(
                    "SELECT COUNT(*) FROM sales_peaks WHERE folio LIKE 'FAC-2026-900%' OR folio LIKE 'MES-ATIPICO-%'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn_live.execute(
                    "SELECT COUNT(*) FROM suppliers WHERE freight_days IS NOT NULL OR freight_pct IS NOT NULL OR measured_lead_time_days IS NOT NULL"
                ).fetchone()[0],
                0,
            )
            # Todos los 47 usuarios reales activos deben tener must_change_password = 1 y 7 roles en role_permissions
            real_active = conn_live.execute(
                "SELECT COUNT(*) FROM users WHERE active = 1 AND username LIKE '%@%'"
            ).fetchone()[0]
            real_must_change = conn_live.execute(
                "SELECT COUNT(*) FROM users WHERE active = 1 AND username LIKE '%@%' AND must_change_password = 1"
            ).fetchone()[0]
            self.assertEqual(real_active, 47)
            self.assertEqual(real_must_change, 47)
            self.assertEqual(conn_live.execute("SELECT COUNT(*) FROM role_permissions").fetchone()[0], 7)
            # Fotos en panel_cache servidas desde Google Drive Cotizacipón como fuente primaria
            drive_cached = conn_live.execute(
                "SELECT COUNT(*) FROM panel_cache WHERE metrics_json LIKE '%/api/photos/drive/%'"
            ).fetchone()[0]
            self.assertGreater(drive_cached, 2000)
        finally:
            conn_live.close()

        # Usar copia temporal en self.tmp_dir para flujos HTTP/login/cambio de contraseña (0 mutaciones en BD live)
        live_copy = Path(self.tmp_dir) / "panel_maestro_live_copy.db"
        shutil.copy2(live_db, live_copy)

        live_app = create_app(
            db_path=live_copy,
            seed=False,
            run_initial_pipeline=False,
            sync_photos_async=False,
            testing=True,
        )
        c = live_app.test_client()

        # 1. En BD real con usuarios reales: /api/auth/demo-users NO expone correos ni pistas
        r_demo = c.get("/api/auth/demo-users")
        self.assertEqual(r_demo.status_code, 200)
        demo_body = r_demo.get_json()
        self.assertEqual(demo_body.get("users"), [])
        self.assertTrue(demo_body.get("real_users_active"))

        # 2. Usuario demo desactivado -> 401; asesor_ventas real -> 403
        self.assertEqual(
            c.post("/api/auth/login", json={"username": "direccion", "password": CREDS["direccion"]}).status_code,
            401,
        )
        self.assertEqual(
            c.post("/api/auth/login", json={"username": "paula.bri@creatamuebles.com", "password": "1234"}).status_code,
            403,
        )

        # 3. Login real de Kevin con sus 3 alias (incluyendo kevin.reyna@grupoanipaa.com) + cambio obligatorio de clave
        for alias in (
            "kevin.reyna@creatamuebles.com",
            "kevin.reyna@grupoanipa.com",
            "kevin.reyna@grupoanipaa.com",
        ):
            c.post("/api/auth/logout")
            r_k = c.post("/api/auth/login", json={"username": alias, "password": "1234"})
            self.assertEqual(r_k.status_code, 200, f"Login falló para alias de Kevin: {alias}")
            kbody = r_k.get_json()
            self.assertTrue(kbody.get("must_change_password"))
            self.assertTrue(kbody["user"].get("is_system_owner"))
            self.assertTrue(kbody["user"].get("can_manage_accounts"))

        # Antes de cambiar clave temporal -> 403 password_change_required
        r_blocked = c.get("/api/sync/status")
        self.assertEqual(r_blocked.status_code, 403)
        self.assertEqual(r_blocked.get_json().get("code"), "password_change_required")

        # Cambiar contraseña personal de Kevin -> 200 y acceso técnico completo
        r_cp = c.post(
            "/api/auth/change-password",
            json={"current_password": "1234", "new_password": "KevinClave2026!", "confirm_password": "KevinClave2026!"},
        )
        self.assertEqual(r_cp.status_code, 200)
        self.assertFalse(r_cp.get_json().get("must_change_password"))

        r_st_live = c.get("/api/sync/status")
        self.assertEqual(r_st_live.status_code, 200)
        self.assertGreaterEqual(r_st_live.get_json().get("active_products_in_db", 0), 7000)
        self.assertEqual(c.get("/api/sandbox/odoo-log").status_code, 200)

        r_p = c.get("/api/panel?page=1&page_size=50")
        self.assertEqual(r_p.status_code, 200)
        pdata = r_p.get_json()
        self.assertGreater(pdata["total_count"], 7000)
        self.assertEqual(len(pdata["rows"]), 50)
        self.assertEqual(c.get("/api/inicio").status_code, 200, "Fallo en BD real GET /api/inicio")

        # 3b. Dirección real (Patricia, por alt_email case-insensitive): cambia clave -> can_manage_accounts=True, técnico=403 y sin campos sandbox
        c.post("/api/auth/logout")
        r_pat = c.post("/api/auth/login", json={"username": "PATRICIA.GUIZA@GRUPOANIPA.COM", "password": "1234"})
        self.assertEqual(r_pat.status_code, 200)
        pat_login = r_pat.get_json()
        self.assertFalse(pat_login["user"].get("is_system_owner"))
        self.assertTrue(pat_login["user"].get("can_manage_accounts"))
        for tech_k in ("sandbox_mode", "odoo_status", "photos_sync"):
            self.assertNotIn(tech_k, pat_login)
        self.assertNotIn("is_sandbox", pat_login["user"])
        self.assertEqual(
            c.post(
                "/api/auth/change-password",
                json={"current_password": "1234", "new_password": "PatriciaClave2026!"},
            ).status_code,
            200,
        )
        self.assertEqual(c.get("/api/config/users").status_code, 200)
        self.assertEqual(c.get("/api/config/roles").status_code, 200)
        self.assertEqual(c.get("/api/sync/status").status_code, 403)
        self.assertEqual(c.get("/api/sandbox/odoo-log").status_code, 403)

        # 3c. Otro administrador (Mariani): can_manage_accounts=False, cuentas=403, roles=403, técnico=403
        c.post("/api/auth/logout")
        r_mar = c.post("/api/auth/login", json={"username": "mariani.pavon@creatamuebles.com", "password": "1234"})
        self.assertEqual(r_mar.status_code, 200)
        self.assertFalse(r_mar.get_json()["user"].get("is_system_owner"))
        self.assertFalse(r_mar.get_json()["user"].get("can_manage_accounts"))
        self.assertEqual(
            c.post(
                "/api/auth/change-password",
                json={"current_password": "1234", "new_password": "MarianiClave2026!"},
            ).status_code,
            200,
        )
        self.assertEqual(c.get("/api/config/users").status_code, 403)
        self.assertEqual(c.get("/api/config/roles").status_code, 403)
        self.assertEqual(c.get("/api/sync/status").status_code, 403)
        self.assertEqual(c.get("/api/sandbox/odoo-log").status_code, 403)

        # 3d. Verificar que bootstrap_structural_data() (modo nube) no inventa productos, ventas ni usuarios demo
        from connectors.live_sync import bootstrap_structural_data
        from db import init_db

        cloud_db = os.path.join(self.tmp_dir, "cloud_bootstrap_check.db")
        init_db(cloud_db)
        conn_cloud = get_connection(cloud_db)
        try:
            bootstrap_structural_data(conn_cloud)
            conn_cloud.commit()
            self.assertEqual(conn_cloud.execute("SELECT COUNT(*) FROM stores").fetchone()[0], 4)
            self.assertEqual(conn_cloud.execute("SELECT COUNT(*) FROM products").fetchone()[0], 0)
            self.assertEqual(conn_cloud.execute("SELECT COUNT(*) FROM sales_history").fetchone()[0], 0)
            self.assertEqual(conn_cloud.execute("SELECT COUNT(*) FROM daily_snapshots").fetchone()[0], 0)
            self.assertEqual(conn_cloud.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
        finally:
            conn_cloud.close()

        # 4. Gerente de tienda real (Colosio, store_id=2) sobre copia de BD real: cambio de clave -> 403 en restringidos y 0 fugas
        c.post("/api/auth/logout")
        r_gt_login = c.post(
            "/api/auth/login",
            json={"username": "lupita.sanchez@creatamuebles.com", "password": "1234"},
        )
        self.assertEqual(r_gt_login.status_code, 200)
        self.assertTrue(r_gt_login.get_json().get("must_change_password"))
        self.assertEqual(c.get("/api/panel").status_code, 403)
        self.assertEqual(
            c.post(
                "/api/auth/change-password",
                json={"current_password": "1234", "new_password": "LupitaClave2026!"},
            ).status_code,
            200,
        )
        gt_store_id = int(r_gt_login.get_json()["user"]["store_id"])
        self.assertEqual(gt_store_id, 2)
        self.assertEqual(c.get("/api/budget").status_code, 403)
        self.assertEqual(c.post("/api/sync/extract", json={}).status_code, 403)
        self.assertEqual(c.get("/api/config/roles").status_code, 403)
        r_gt = c.get("/api/panel?page=1&page_size=50")
        self.assertEqual(r_gt.status_code, 200)
        gt_panel = r_gt.get_json()
        self.assertEqual(len(gt_panel["rows"]), 50)

        forbidden_key_tokens = ("costo", "cost_", "_cost", "costs_", "margen", "margin", "presupuesto", "budget", "markup", "gmroi")
        other_store_names = ("puerto cancún", "puerto cancun", "playa", "casa creata bonampak")
        other_store_codes = {"pc", "pla", "cc"}
        other_store_ids = {"1", "3", "4"}

        def assert_no_store_or_cost_leak(obj, path="$"):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    kl = str(k).lower()
                    for tok in forbidden_key_tokens:
                        self.assertNotIn(tok, kl, f"Clave financiera '{k}' filtrada en BD real en {path}")
                    if kl in ("cost", "margin", "budget", "supplier_cost", "landed_cost", "why_replenish"):
                        self.fail(f"Clave prohibida '{k}' filtrada en BD real en {path}")
                    if path.endswith(".exhibition_status_by_store") or path.endswith(".exhibition_status_by_store_id"):
                        self.assertNotIn(kl, other_store_codes, f"Otra tienda '{k}' filtrada en {path}")
                        self.assertNotIn(kl, other_store_ids, f"Otra tienda id '{k}' filtrada en {path}")
                    if path.endswith(".per_store_sales"):
                        self.assertNotIn(kl, other_store_ids, f"Ventas de otra tienda '{k}' filtradas en {path}")
                    assert_no_store_or_cost_leak(v, f"{path}.{k}")
            elif isinstance(obj, list):
                for idx_i, item in enumerate(obj):
                    if path.endswith(".inventory_by_location") and isinstance(item, dict):
                        sid = item.get("store_id")
                        if sid is not None:
                            self.assertEqual(int(sid), gt_store_id, f"Inventario de otra tienda en BD real: {item}")
                    if path.endswith(".columns") and isinstance(item, dict):
                        ckey = str(item.get("key", "")).lower()
                        clbl = str(item.get("label", "")).lower()
                        for tok in ("cost", "costo", "margin", "margen", "budget", "presupuesto", "markup"):
                            self.assertNotIn(tok, ckey, f"Columna prohibida {ckey}")
                            self.assertNotIn(tok, clbl, f"Columna prohibida {clbl}")
                    if path.endswith((".exhibition_stores_allowed", ".exhibition_stores_on_floor", ".missing_stores")) and isinstance(item, str):
                        for ostore in other_store_names:
                            self.assertNotIn(ostore, item.lower(), f"Otra tienda '{item}' en {path}")
                    assert_no_store_or_cost_leak(item, f"{path}[{idx_i}]")

        assert_no_store_or_cost_leak(gt_panel, path="/api/panel")

    def test_d6_github_photos_readonly_live_and_path_traversal(self) -> None:
        """D6: Indexador de fotos usa Google Drive Cotizacipón (1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg, drive.readonly) como fuente primaria."""
        idx = get_photo_index()
        st = idx.sync_now(timeout=15.0)
        self.assertEqual(st["drive_folder_id"], "1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg")
        self.assertIn(st["mode"], ("solo_lectura_drive_ram", "solo_lectura_local_ram"))
        if st.get("drive_configured") and st.get("drive_last_error") is None:
            self.assertEqual(st["primary_source"], "google_drive")
            self.assertGreater(st["drive_indexed_files"], 1000)
            self.assertGreater(st["drive_indexed_skus"], 1000)
            sample_sku = next(iter(idx._drive_sku_map.keys()))
            photos = idx.get_photos_for_product(sample_sku, auto_sync=False)
            self.assertEqual(photos["source"], "google_drive")
            self.assertTrue(photos["product_photo_url"].startswith("/api/photos/drive/"))

        # Protección estricta contra path traversal en fallback local
        self.assertIsNone(idx.resolve_local_readonly_path("../../.env"))
        self.assertIsNone(idx.resolve_local_readonly_path("../app.py"))

        # Probar prioridad SKU (incl. INV- y finish) sin red sobre índice en memoria
        local_idx = GitHubPhotoIndex()
        local_idx._index_paths([
            "fotos/testsku-hero-100.webp",
            "fotos/testsku-hero-200.webp",
            "fotos/testsku-finish-150.webp",
        ])
        res = local_idx.get_photos_for_product("TESTSKU", auto_sync=False)
        self.assertTrue(res["product_photo_url"].endswith("testsku-hero-200.webp"))
        self.assertTrue(res["finish_photo_url"].endswith("testsku-finish-150.webp"))

    def test_mcp_repositorio_readonly_dual_photos_and_smuebleria_outage_guard(self) -> None:
        """Valida #127/#131: MCP-REPOCITORIO solo lectura RAM, doble foto Drive+MCP sin copias y blindaje anti-pérdida SMueblería."""
        from unittest.mock import patch
        import requests as _requests
        from connectors.live_sync import bootstrap_structural_data, sync_all_sources
        from connectors.mcp_repositorio_readonly import ALLOWED_MCP_READONLY, get_mcp_repositorio_client
        from db import init_db, now_iso

        self.assertTrue(ALLOWED_MCP_READONLY)

        # 1. Doble foto independiente por slot: foto producto Drive P1 + 2ª foto tela/acabado MCP P2 (0 copias)
        from services.github_photos import DrivePhotoEntry

        dual_idx = GitHubPhotoIndex()
        dual_idx._drive_sku_map["CVVSALAARIOF"] = [
            DrivePhotoEntry(
                file_id="1cjXWVFRRtz7nYjMD7XUWK42yC5C5WjCv",
                stem="CVVSALAARIOF",
                file_size=50000,
                width=800,
                height=800,
                thumbnail_url="",
                is_finish=False,
            )
        ]
        dual_idx._drive_total_files = 1
        dual_idx._index_paths(["fotos/cvvsalaariof-finish.webp"])
        dual_idx._drive_configured_cached = True
        dual_idx._drive_configured_ts = time.time()
        dual_res = dual_idx.get_photos_for_product("CVVSALAARIOF", auto_sync=False)
        self.assertEqual(dual_res["product_photo_url"], "/api/photos/drive/1cjXWVFRRtz7nYjMD7XUWK42yC5C5WjCv")
        self.assertTrue(dual_res["finish_photo_url"].endswith("fotos/cvvsalaariof-finish.webp"))
        self.assertTrue(dual_res["has_product_photo"])
        self.assertTrue(dual_res["has_finish_photo"])
        self.assertEqual(_find_copied_product_images(), [])

        # 2. Lectura en RAM de MCP-REPOCITORIO (si hay conectividad HTTPS) sin crear archivos en disco
        mcp_client = get_mcp_repositorio_client()
        mcp_cat = mcp_client.fetch_mcp_catalog(force=False, timeout=15.0)
        self.assertTrue(mcp_cat.get("readonly"))
        self.assertTrue(mcp_cat.get("zero_disk_copies"))
        if not mcp_cat.get("errors"):
            mstats = mcp_cat.get("stats") or {}
            self.assertGreater(mstats.get("total_skus", 0), 4000)
            self.assertGreater(mstats.get("skus_with_dimensions", 0), 3000)
            self.assertGreater(mstats.get("skus_with_characteristics", 0), 2000)
            self.assertGreater(len(mcp_cat.get("salas") or {}), 5)
            self.assertGreater(
                mstats.get("skus_with_finish_photo_url", 0) + mstats.get("skus_with_finish_drive_id", 0),
                100,
            )
            self.assertEqual(_find_copied_product_images(), [])

        # 3. Blindaje anti-pérdida si SMueblería hace ReadTimeout (BD con >1,000 SKUs activos)
        #    + enriquecimiento no destructivo desde MCP respetando SMueblería y audit_log de usuario
        outage_db = os.path.join(self.tmp_dir, "outage_guard.db")
        init_db(outage_db)
        conn = get_connection(outage_db)
        try:
            loc_ids = bootstrap_structural_data(conn)
            ts = now_iso()
            cur_s = conn.execute(
                "INSERT INTO suppliers (code, name, origin, currency, active, created_at) VALUES ('SUP1', 'Proveedor Real', 'nacional', 'MXN', 1, ?)",
                (ts,),
            )
            sup_id = int(cur_s.lastrowid)
            cur_tc = conn.execute(
                "INSERT INTO top_subcategories (name, category, top_size, auto_proposed_size, updated_at) VALUES ('Sofás', 'Salas', 4, 4, ?)",
                (ts,),
            )
            tc_id = int(cur_tc.lastrowid)

            prod_rows = []
            for i in range(1, 1051):
                sku = f"SKU-REAL-{i:04d}"
                dims = "100 x 80 x 75 cm" if i == 2 else ""
                prod_rows.append(
                    (
                        sku,
                        f"Producto Real {i}",
                        dims,
                        "Salas",
                        "Sofá",
                        tc_id,
                        "MODELO" if i != 3 else "",
                        sup_id,
                        5000.0,
                        12000.0,
                        None,
                        None,
                        "Sin definir",
                        "[]",
                        '["Todas"]',
                        "[]",
                        ts,
                        0.0,
                        0,
                        "{}",
                        0,
                    )
                )
            conn.executemany(
                """
                INSERT INTO products (
                    sku, name, dimensions, category, catalog_subcategory, top_subcategory_id,
                    model_name, supplier_id, cost, list_price, cbm, production_days,
                    status, allowed_formats_json, allowed_cities_json, characteristics_json,
                    created_at, current_discount_pct, onboarding_approved, certified_fields_json, archived
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                prod_rows,
            )
            p1_id = conn.execute("SELECT id FROM products WHERE sku = 'SKU-REAL-0001'").fetchone()[0]
            p2_id = conn.execute("SELECT id FROM products WHERE sku = 'SKU-REAL-0002'").fetchone()[0]
            p3_id = conn.execute("SELECT id FROM products WHERE sku = 'SKU-REAL-0003'").fetchone()[0]
            cedis_loc = loc_ids["CEDIS"]
            conn.execute(
                "INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at) VALUES (?, ?, 12, 0, ?)",
                (p1_id, cedis_loc, ts),
            )
            # Edición real de usuario en audit_log sobre `dimensions` de SKU-REAL-0001 -> NO debe sobrescribirse
            conn.execute(
                """
                INSERT INTO audit_log (entity_type, entity_id, product_id, field_name, old_value, new_value, username, user_role, reason, created_at)
                VALUES ('product', ?, ?, 'dimensions', '', '', 'compras.real@creatamuebles.com', 'compras', 'Confirmado vacío por proveedor', ?)
                """,
                (p1_id, p1_id, ts),
            )
            conn.commit()
        finally:
            conn.close()

        stub_mcp = {
            "readonly": True,
            "zero_disk_copies": True,
            "repo": "ikerreyna3942-debug/MCP-REPOCITORIO",
            "branch": "main",
            "stats": {"total_skus": 4},
            "by_sku": {
                "SKU-REAL-0001": {"sku": "SKU-REAL-0001", "dimensions": "999 x 999 cm", "characteristics": ["Tela: Lino"]},
                "SKU-REAL-0002": {"sku": "SKU-REAL-0002", "dimensions": "888 x 888 cm", "cbm": 1.25},
                "SKU-REAL-0003": {
                    "sku": "SKU-REAL-0003",
                    "dimensions": "210 x 95 x 82 cm",
                    "cbm": 1.65,
                    "model_name": "ARIA",
                    "characteristics": ["Tela: Bouclé", "Color: Arena"],
                    "set_number": "SALA-ARIA",
                    "set_role": "Brazo izquierdo",
                    "set_qty_per_set": 1,
                    "is_modular": True,
                    "modular_typical_config": [{"sku": "SKU-REAL-0003", "role": "Brazo izquierdo", "qty": 1, "optional": False}],
                },
                "ORPHAN-NOT-IN-DB": {"sku": "ORPHAN-NOT-IN-DB", "dimensions": "50 x 50 cm"},
            },
            "compact_index": {},
        }

        class _FailingSM:
            def fetch_catalog_and_inventory(self):
                raise _requests.ReadTimeout("Simulated SMueblería WCF ReadTimeout")

            def fetch_price_list(self):
                raise _requests.ReadTimeout("Simulated SMueblería WCF ReadTimeout")

            def fetch_sales_history(self, **kwargs):
                raise _requests.ReadTimeout("Simulated SMueblería WCF ReadTimeout")

        class _StubLPPT:
            def fetch_all(self):
                return {"purchase_orders": {"orders": [], "rows_count": 0}, "price_list": {}, "csv_metadata": {}, "price_list_count": 0, "csv_metadata_count": 0, "elapsed_sec": 0.01}

        class _StubMCP:
            def fetch_mcp_catalog(self, **kwargs):
                return stub_mcp

        with (
            patch("connectors.live_sync.get_smuebleria_client", return_value=_FailingSM()),
            patch("connectors.live_sync.get_lppt_client", return_value=_StubLPPT()),
            patch("connectors.live_sync.get_mcp_repositorio_client", return_value=_StubMCP()),
        ):
            out_summary = sync_all_sources(
                db_path=outage_db,
                triggered_by="test_outage",
                include_drive_photos=False,
                include_local_photos=False,
                include_github_photos=False,
                include_mcp_catalog=True,
                include_sales_history=True,
            )

        self.assertEqual(out_summary["status"], "partial")
        self.assertTrue(out_summary.get("preserved_existing_smuebleria_snapshot"))
        self.assertEqual(out_summary.get("active_products_in_db"), 1050)

        c_chk = get_connection(outage_db)
        try:
            self.assertEqual(c_chk.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0], 1050)
            self.assertEqual(c_chk.execute("SELECT COUNT(*) FROM products WHERE archived = 1").fetchone()[0], 0)
            self.assertIsNone(c_chk.execute("SELECT id FROM products WHERE sku = 'ORPHAN-NOT-IN-DB'").fetchone())
            self.assertEqual(c_chk.execute("SELECT qty_physical FROM inventory_balances WHERE product_id = ?", (p1_id,)).fetchone()[0], 12.0)

            r1 = c_chk.execute("SELECT dimensions, characteristics_json FROM products WHERE id = ?", (p1_id,)).fetchone()
            self.assertEqual(r1["dimensions"], "")  # Protegido por edición real en audit_log
            self.assertIn("Tela: Lino", r1["characteristics_json"])

            r2 = c_chk.execute("SELECT dimensions, cbm FROM products WHERE id = ?", (p2_id,)).fetchone()
            self.assertEqual(r2["dimensions"], "100 x 80 x 75 cm")  # No sobrescribe dato real SMueblería
            self.assertAlmostEqual(r2["cbm"], 1.25)

            r3 = c_chk.execute(
                "SELECT dimensions, cbm, model_name, characteristics_json, set_number, is_modular FROM products WHERE id = ?",
                (p3_id,),
            ).fetchone()
            self.assertEqual(r3["dimensions"], "210 x 95 x 82 cm")
            self.assertAlmostEqual(r3["cbm"], 1.65)
            self.assertEqual(r3["model_name"], "ARIA")
            self.assertIn("Tela: Bouclé", r3["characteristics_json"])
            self.assertEqual(r3["set_number"], "SALA-ARIA")
            self.assertEqual(r3["is_modular"], 1)
            self.assertEqual(
                c_chk.execute("SELECT COUNT(*) FROM product_set_memberships WHERE set_number = 'SALA-ARIA' AND product_id = ?", (p3_id,)).fetchone()[0],
                1,
            )
        finally:
            c_chk.close()

    def test_mcp_repositorio_parser_ast_readonly_allowed_fields_and_b2b_exclusion(self) -> None:
        """Audita MCP-REPOCITORIO a nivel AST (0 eval/exec/escrituras), 0 copias en PROMOCION, parsing permitido y exclusión B2B."""
        import ast
        import base64
        import gzip
        import json
        from unittest.mock import patch
        import connectors.mcp_repositorio_readonly as mcp_mod
        from connectors.mcp_repositorio_readonly import (
            ALLOWED_MCP_READONLY,
            MCP_EXCLUDED_OUT_OF_SCOPE,
            MCP_INCLUDED_FILES,
            MCPRepositorioReadOnlyClient,
        )

        # 1. Verificación AST estricta: cero eval/exec/open/writes/subprocess/shutil/pathlib/HTTP mutaciones
        self.assertTrue(ALLOWED_MCP_READONLY)
        mcp_path = PANEL_ROOT / "connectors" / "mcp_repositorio_readonly.py"
        tree = ast.parse(mcp_path.read_text(encoding="utf-8"), filename=str(mcp_path))

        forbidden_imports = {"subprocess", "shutil", "pathlib", "tempfile"}
        forbidden_builtin_calls = {"eval", "exec", "compile", "__import__", "open"}
        forbidden_attr_calls = {
            "eval",
            "exec",
            "open",
            "post",
            "put",
            "patch",
            "delete",
            "write_text",
            "write_bytes",
            "copy",
            "copy2",
            "copyfile",
            "mkdir",
            "makedirs",
            "unlink",
            "remove",
            "rmtree",
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden_imports)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden_imports)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    self.assertNotIn(node.func.id, forbidden_builtin_calls, f"Llamada prohibida en MCP: {node.func.id}")
                elif isinstance(node.func, ast.Attribute):
                    self.assertNotIn(node.func.attr, forbidden_attr_calls, f"Método prohibido en MCP: .{node.func.attr}")

        # 2. Lista blanca de archivos y exclusión explícita B2B + cero copias en toda la raíz PROMOCION
        self.assertEqual(len(MCP_INCLUDED_FILES), 9)
        for fname in MCP_INCLUDED_FILES:
            self.assertTrue(fname.endswith(".js"), f"Archivo inesperado en MCP_INCLUDED_FILES: {fname}")
            self.assertFalse(fname.endswith(("-app.js", "-sw.js")), f"App/SW fuera de alcance: {fname}")
        excl_joined = " ".join(MCP_EXCLUDED_OUT_OF_SCOPE).lower()
        for expected_excl in ("cotizador b2b", "seguimiento", "apps script", "col[15]", "col[14]"):
            self.assertIn(expected_excl, excl_joined)

        forbidden_names = {
            "admin-data-1.js",
            "admin-data-2.js",
            "admin-sku-db-1.js",
            "admin-sku-db-2.js",
            "admin-salas.js",
            "creata-finishes.js",
            "inventario-data-1.js",
            "inventario-data-2.js",
            "inventario-data-3.js",
            "fotos-manifest.json",
            "inventario.html",
            "catalogo-cliente.html",
            "inventario-app.js",
            "app-creata.js",
            "seguimiento-app.js",
            "historial-app.js",
            "crear-catalogo-app.js",
            "fotos-productos-app.js",
        }
        leaked_anywhere = [
            p.relative_to(PROJECT_ROOT).as_posix()
            for p in PROJECT_ROOT.rglob("*")
            if p.is_file()
            and ".git" not in p.parts
            and "__pycache__" not in p.parts
            and p.name.lower() in forbidden_names
        ]
        self.assertEqual(leaked_anywhere, [], f"Archivos MCP-REPOCITORIO copiados en PROMOCION: {leaked_anywhere}")

        # 3. Guard ALLOWED_MCP_READONLY bloquea lectura si se intenta alterar
        client = MCPRepositorioReadOnlyClient()
        with patch.object(mcp_mod, "ALLOWED_MCP_READONLY", False):
            with self.assertRaises(PermissionError):
                client._fetch_raw_text("admin-data-1.js")

        # 4. Parsing determinista offline en RAM (ETag 304, campos permitidos, anti-ambigüedad precio/costo y exclusión B2B)
        inv_cols = [[] for _ in range(21)]
        inv_cols[0].append("SKU-INV-06")
        inv_cols[1].append("Cat")
        inv_cols[2].append("MONACO")
        inv_cols[3].append("Sub")
        inv_cols[4].append("Prov")
        inv_cols[5].append("https://drive.google.com/file/d/1ProdDriveId123456789/view")
        inv_cols[6].append("Tipo")
        inv_cols[7].append("LINO")
        inv_cols[8].append("BEIGE")
        inv_cols[9].append("PAROTA")
        inv_cols[10].append("MATE")
        inv_cols[11].append("DESC_GENERICA_EXCLUIDA_SENTINEL")
        inv_cols[12].append("180 x 90 x 78 cm")
        inv_cols[13].append("MXN")
        inv_cols[14].append("BUFFER_ENTREGA_37D_EXCLUIDO")
        inv_cols[15].append("STOCK_ESTATICO_9999")
        inv_cols[16].append("$17,400.00")
        inv_cols[17].append("FOLIO_COTIZACION_B2B_001")
        inv_cols[18].append("FECHA_COTIZACION_B2B")
        inv_cols[19].append("CLIENTE_COTIZACION_B2B")
        inv_cols[20].append("TIEMPO_BUFFER_B2B_7D")
        inv_b64 = base64.b64encode(gzip.compress(json.dumps(inv_cols).encode("utf-8"))).decode("ascii")
        c1, c2 = len(inv_b64) // 3, (2 * len(inv_b64)) // 3

        mock_files = {
            "admin-data-1.js": "window.ADMIN_RAW_P1 = " + json.dumps([
                {
                    "sku": "SKU-VALID-01",
                    "model_name": "ARIA",
                    "width": "210",
                    "depth": "95",
                    "height": "82",
                    "volume": "1.65",
                    "cost": "5000",
                    "price": "11600",
                    "variants": [
                        {
                            "sku": "SKU-VALID-01",
                            "color_label": "Bouclé Arena",
                            "hero_b64": "fotos/sku-valid-01-hero.webp",
                            "swatch_img": "fotos/sku-valid-01-finish.webp",
                            "gallery": {
                                "ambiente": "fotos/sku-valid-01-ambiente.webp",
                                "view1": "https://evil.example.com/inject.jpg",
                                "view2": "fotos/../secret.js",
                            },
                        }
                    ],
                },
                {
                    "sku": "SKU-ARCHIVED-99",
                    "archived": True,
                    "model_name": "NO_DEBE_ENTRAR",
                    "width": "100",
                    "depth": "100",
                    "height": "100",
                },
                {
                    "sku": "SKU-AMBIG-02",
                    "model_name": "DESC-OBSOLETO",
                    "cost": "4000",
                    "price": "4000",
                    "volume": "99.5",
                },
            ]) + ";",
            "admin-data-2.js": "window.ADMIN_RAW_P2 = [];",
            "admin-sku-db-1.js": "window.ADMIN_SKU_DB_P1 = " + json.dumps({
                "SKU-COSTONLY-03": {
                    "sku": "SKU-COSTONLY-03",
                    "price": "3500",
                    "finish_name": "Nogal",
                    "swatch_img": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrSt/view",
                }
            }) + ";",
            "admin-sku-db-2.js": "window.ADMIN_SKU_DB_P2 = {};",
            "creata-finishes.js": "window.CREATA_FINISH_BY_KEY = " + json.dumps({
                "SKU-FIN-04": {
                    "label": "Terciopelo Gris",
                    "img": "https://drive.google.com/uc?id=1ZyXwVuTsRqPoNmLkJiHg",
                }
            }) + ";",
            "admin-salas.js": "const KNOWN_SALA_MODULES = " + json.dumps({
                "SALA-ARIA": [
                    {"sku": "SKU-VALID-01", "name": "Brazo izquierdo", "qty": 1, "optional": False, "width": 100, "depth": 95, "height": 82},
                    {"sku": "SKU-MOD-05", "name": "Esquinero", "qty": 2, "optional": True, "width": 95, "depth": 95, "height": 82},
                ]
            }) + ";",
            "inventario-data-1.js": f'window.CREATA_INV_GZ = ["{inv_b64[:c1]}"];',
            "inventario-data-2.js": f'window.CREATA_INV_GZ.push("{inv_b64[c1:c2]}");',
            "inventario-data-3.js": f'window.CREATA_INV_GZ.push("{inv_b64[c2:]}");',
        }

        calls_seen: list[tuple[str, dict]] = []

        class _MockResp:
            def __init__(self, status_code: int, text: str = "", etag: str = ""):
                self.status_code = status_code
                self.text = text
                self.headers = {"ETag": etag} if etag else {}

        def _fake_get(url: str, headers: dict | None = None, timeout: float = 20.0):
            rel = url.split(f"/{client.branch}/", 1)[1]
            hdrs = dict(headers or {})
            calls_seen.append((rel, hdrs))
            etag = f'"etag-{rel}"'
            if hdrs.get("If-None-Match") == etag:
                return _MockResp(304, "", etag)
            return _MockResp(200, mock_files[rel], etag)

        with patch.object(client._session, "get", side_effect=_fake_get):
            cat = client.fetch_mcp_catalog(force=True)
            self.assertEqual(cat["errors"], [])
            by_sku = cat["by_sku"]

            # Archivado excluido
            self.assertNotIn("SKU-ARCHIVED-99", by_sku)

            # SKU válido: medidas, CBM, modelo, precio/costo válidos, modular y URLs solo de allowlist
            e1 = by_sku["SKU-VALID-01"]
            self.assertEqual(e1["dimensions"], "210 x 95 x 82 cm")
            self.assertAlmostEqual(e1["cbm"], 1.65)
            self.assertEqual(e1["model_name"], "ARIA")
            self.assertAlmostEqual(e1["cost_with_iva"], 5000.0)
            self.assertAlmostEqual(e1["list_price_with_iva"], 11600.0)
            self.assertEqual(e1["set_number"], "SALA-ARIA")
            self.assertEqual(e1["set_role"], "Brazo izquierdo")
            self.assertTrue(e1["is_modular"])
            self.assertEqual(len(e1["modular_typical_config"]), 2)
            self.assertTrue(e1["product_photo_url"].endswith("/fotos/sku-valid-01-hero.webp"))
            self.assertTrue(e1["finish_photo_url"].endswith("/fotos/sku-valid-01-finish.webp"))
            for gurl in e1["gallery_urls"]:
                self.assertTrue(gurl.startswith(client.allowed_photos_prefix))
                self.assertNotIn("evil.example.com", gurl)
                self.assertNotIn("..", gurl)

            # SKU ambiguo: DESC-* rechazado, price == cost no se guarda como list_price, CBM > 30 rechazado
            e2 = by_sku["SKU-AMBIG-02"]
            self.assertEqual(e2["model_name"], "")
            self.assertAlmostEqual(e2["cost_with_iva"], 4000.0)
            self.assertIsNone(e2["list_price_with_iva"])
            self.assertIsNone(e2["cbm"])

            # SKU solo con `price` (sin `cost` explícito) en admin-sku-db: no confunde costo con precio de lista
            e3 = by_sku["SKU-COSTONLY-03"]
            self.assertIsNone(e3["cost_with_iva"])
            self.assertIsNone(e3["list_price_with_iva"])
            self.assertEqual(e3["finish_drive_file_id"], "1AbCdEfGhIjKlMnOpQrSt")
            self.assertIn("Acabado: Nogal", e3["characteristics"])

            # creata-finishes.js: swatch Drive + característica limpia
            e4 = by_sku["SKU-FIN-04"]
            self.assertEqual(e4["finish_drive_file_id"], "1ZyXwVuTsRqPoNmLkJiHg")
            self.assertIn("Acabado: Terciopelo Gris", e4["characteristics"])

            # inventario-data-1..3.js: campos permitidos presentes y columnas B2B/snapshot 100% excluidas
            e6 = by_sku["SKU-INV-06"]
            self.assertEqual(e6["model_name"], "MONACO")
            self.assertEqual(e6["dimensions"], "180 x 90 x 78 cm")
            self.assertEqual(e6["product_drive_file_id"], "1ProdDriveId123456789")
            self.assertAlmostEqual(e6["list_price_with_iva"], 17400.0)
            self.assertEqual(
                e6["characteristics"],
                ["Tela: Lino", "Color: Beige", "Madera: Parota", "Acabado: Mate"],
            )
            e6_blob = json.dumps(e6, ensure_ascii=False)
            for excluded_sentinel in (
                "DESC_GENERICA_EXCLUIDA_SENTINEL",
                "BUFFER_ENTREGA_37D_EXCLUIDO",
                "STOCK_ESTATICO_9999",
                "FOLIO_COTIZACION_B2B_001",
                "FECHA_COTIZACION_B2B",
                "CLIENTE_COTIZACION_B2B",
                "TIEMPO_BUFFER_B2B_7D",
            ):
                self.assertNotIn(excluded_sentinel, e6_blob)

            # Segunda lectura con force=True reutiliza ETag HTTP 304 estrictamente en RAM
            cat_304 = client.fetch_mcp_catalog(force=True)
            self.assertEqual(cat_304["errors"], [])
            self.assertEqual(cat_304["stats"]["total_skus"], cat["stats"]["total_skus"])
            second_round_headers = [hdr for _, hdr in calls_seen[9:]]
            self.assertEqual(len(second_round_headers), 9)
            self.assertTrue(all("If-None-Match" in h for h in second_round_headers))
            self.assertEqual(_find_copied_product_images(), [])

    def test_dual_photo_independent_slots_priority_drive_mcp_and_zero_copies(self) -> None:
        """Verifica prioridad Drive Cotizacipón -> MCP-REPOCITORIO independiente por slot (producto y acabado) sin copias."""
        from unittest.mock import patch
        from services.github_photos import DrivePhotoEntry

        idx = GitHubPhotoIndex()
        idx._drive_sku_map = {
            "SKU-BOTH-DRIVE": [
                DrivePhotoEntry("1DriveProdBoth12345", "SKU-BOTH-DRIVE", 40000, 800, 800, "", False),
                DrivePhotoEntry("1DriveFinBoth123456", "SKU-BOTH-DRIVE - tela", 20000, 400, 400, "", True),
            ],
            "SKU-MIX-GH": [
                DrivePhotoEntry("1DriveProdMixGh1234", "SKU-MIX-GH", 45000, 800, 800, "", False),
            ],
            "SKU-MIX-SWATCH": [
                DrivePhotoEntry("1DriveProdMixSw1234", "SKU-MIX-SWATCH", 45000, 800, 800, "", False),
            ],
        }
        idx._drive_total_files = 4
        idx._index_paths([
            "fotos/sku-both-drive-hero.webp",
            "fotos/sku-both-drive-finish.webp",
            "fotos/sku-mix-gh-finish.webp",
            "fotos/sku-mcp-only-finish.webp",
        ])
        idx.load_mcp_photo_references({
            "by_sku": {
                "SKU-MIX-SWATCH": {
                    "finish_drive_file_id": "1McpSwatchDrive12345",
                },
                "SKU-MCP-ONLY": {
                    "product_drive_file_id": "1McpProdDrive1234567",
                },
            }
        })

        with patch.object(idx, "is_drive_configured", return_value=True):
            # Caso 1: Drive tiene ambos slots -> Drive gana ambos (MCP no sobrescribe)
            r_both = idx.get_photos_for_product("SKU-BOTH-DRIVE", auto_sync=False)
            self.assertEqual(r_both["product_photo_url"], "/api/photos/drive/1DriveProdBoth12345")
            self.assertEqual(r_both["finish_photo_url"], "/api/photos/drive/1DriveFinBoth123456")
            self.assertEqual(r_both["product_source"], "google_drive")
            self.assertEqual(r_both["finish_source"], "google_drive")

            # Caso 2: Drive producto + MCP fotos/*-finish.webp independiente
            r_gh = idx.get_photos_for_product("SKU-MIX-GH", auto_sync=False)
            self.assertEqual(r_gh["product_photo_url"], "/api/photos/drive/1DriveProdMixGh1234")
            self.assertTrue(r_gh["finish_photo_url"].endswith("fotos/sku-mix-gh-finish.webp"))
            self.assertEqual(r_gh["product_source"], "google_drive")
            self.assertEqual(r_gh["finish_source"], "mcp_repositorio")

            # Caso 3: Drive producto + MCP creata-finishes.js Drive swatch independiente
            r_sw = idx.get_photos_for_product("SKU-MIX-SWATCH", auto_sync=False)
            self.assertEqual(r_sw["product_photo_url"], "/api/photos/drive/1DriveProdMixSw1234")
            self.assertEqual(r_sw["finish_photo_url"], "/api/photos/drive/1McpSwatchDrive12345")
            self.assertEqual(r_sw["product_source"], "google_drive")
            self.assertEqual(r_sw["finish_source"], "mcp_repositorio_drive")

            # Caso 4: Sin foto en Drive Cotizacipón -> producto Drive ID de MCP + finish de MCP fotos/
            r_mcp = idx.get_photos_for_product("SKU-MCP-ONLY", auto_sync=False)
            self.assertEqual(r_mcp["product_photo_url"], "/api/photos/drive/1McpProdDrive1234567")
            self.assertTrue(r_mcp["finish_photo_url"].endswith("fotos/sku-mcp-only-finish.webp"))
            self.assertEqual(r_mcp["product_source"], "mcp_repositorio_drive")
            self.assertEqual(r_mcp["finish_source"], "mcp_repositorio")

        # Caso 5: Sin credenciales Drive configuradas, no emite rutas /api/photos/drive/* desde MCP
        with patch.object(idx, "is_drive_configured", return_value=False):
            r_nodrive = idx.get_photos_for_product("SKU-MCP-ONLY", auto_sync=False)
            self.assertIsNone(r_nodrive["product_photo_url"])
            self.assertTrue(r_nodrive["finish_photo_url"].endswith("fotos/sku-mcp-only-finish.webp"))

        self.assertEqual(_find_copied_product_images(), [])

    def test_cloud_codespace_auto_enrichment_nondestructive_and_kevin_only_mcp_status(self) -> None:
        """Verifica auto-enriquecimiento no destructivo de Codespaces en app.py y exclusividad Kevin para mcp_repositorio."""
        import json
        from unittest.mock import patch
        import app as app_mod
        from connectors.live_sync import bootstrap_structural_data
        from db import init_db, now_iso

        # 1. Simular BD de Codespace existente (sin sync_runs mcp_repositorio, sin características/medidas en 2 SKUs)
        cs_db = os.path.join(self.tmp_dir, "codespace_existing.db")
        init_db(cs_db)
        conn = get_connection(cs_db)
        try:
            bootstrap_structural_data(conn)
            ts = now_iso()
            sup_id = int(
                conn.execute(
                    "INSERT INTO suppliers (code, name, origin, currency, active, created_at) VALUES ('SUPCS', 'Prov CS', 'nacional', 'MXN', 1, ?)",
                    (ts,),
                ).lastrowid
            )
            tc_id = int(
                conn.execute(
                    "INSERT INTO top_subcategories (name, category, top_size, auto_proposed_size, updated_at) VALUES ('Sofás', 'Salas', 4, 4, ?)",
                    (ts,),
                ).lastrowid
            )
            for sku, dims, cost, lprice in (
                ("CS-SKU-1", "", 0.0, 0.0),
                ("CS-SKU-2", "150 x 80 x 75 cm", 4000.0, 9000.0),
                ("CS-SKU-3", "", 3000.0, 7000.0),
            ):
                conn.execute(
                    """
                    INSERT INTO products (
                        sku, name, dimensions, category, catalog_subcategory, top_subcategory_id,
                        model_name, supplier_id, cost, list_price, cbm, production_days,
                        status, allowed_formats_json, allowed_cities_json, characteristics_json,
                        created_at, current_discount_pct, onboarding_approved, certified_fields_json, archived
                    ) VALUES (?, ?, ?, 'Salas', 'Sofá', ?, '', ?, ?, ?, NULL, NULL, 'Maestra', '["Creata"]', '["Todas"]', '[]', ?, 0.0, 1, '{}', 0)
                    """,
                    (sku, f"Sofá {sku}", dims, tc_id, sup_id, cost, lprice, ts),
                )
            p1_id = conn.execute("SELECT id FROM products WHERE sku = 'CS-SKU-1'").fetchone()[0]
            p2_id = conn.execute("SELECT id FROM products WHERE sku = 'CS-SKU-2'").fetchone()[0]
            p3_id = conn.execute("SELECT id FROM products WHERE sku = 'CS-SKU-3'").fetchone()[0]
            # Edición real en audit_log sobre `dimensions` de CS-SKU-3 -> protegida
            conn.execute(
                """
                INSERT INTO audit_log (entity_type, entity_id, product_id, field_name, old_value, new_value, username, user_role, reason, created_at)
                VALUES ('product', ?, ?, 'dimensions', '', '', 'compras@creatamuebles.com', 'compras', 'Medida pendiente de fábrica', ?)
                """,
                (p3_id, p3_id, ts),
            )
            conn.commit()
        finally:
            conn.close()

        stub_mcp_data = {
            "readonly": True,
            "zero_disk_copies": True,
            "repo": "ikerreyna3942-debug/MCP-REPOCITORIO",
            "branch": "main",
            "stats": {"total_skus": 3},
            "by_sku": {
                "CS-SKU-1": {
                    "sku": "CS-SKU-1",
                    "dimensions": "220 x 95 x 80 cm",
                    "cbm": 1.75,
                    "model_name": "SOLARIS",
                    "characteristics": ["Tela: Lino", "Color: Arena"],
                    "set_number": "SALA-SOLARIS",
                    "set_role": "Módulo izquierdo",
                    "set_qty_per_set": 1,
                    "is_modular": True,
                    "modular_typical_config": [{"sku": "CS-SKU-1", "role": "Módulo izquierdo", "qty": 1, "optional": False}],
                    "cost_with_iva": 5800.0,
                    "list_price_with_iva": 11600.0,
                },
                "CS-SKU-2": {
                    "sku": "CS-SKU-2",
                    "dimensions": "999 x 999 cm",
                    "cbm": 1.1,
                },
                "CS-SKU-3": {
                    "sku": "CS-SKU-3",
                    "dimensions": "777 x 777 cm",
                    "characteristics": ["Madera: Parota"],
                },
            },
            "compact_index": {},
        }

        class _StubMcpClient:
            def fetch_mcp_catalog(self, force: bool = False):
                return stub_mcp_data

        class _StubPhotoIdx:
            def is_drive_configured(self) -> bool:
                return False

            def sync_drive_index(self, force: bool = False):
                return {}

            def sync_local_index(self, force: bool = False):
                return {}

            def sync_github_and_mcp_index(self, force: bool = False, mcp_catalog=None):
                return None

            def get_photos_for_product(self, *args, **kwargs):
                return {
                    "matched_key": None,
                    "source": "none",
                    "product_photo_url": None,
                    "finish_photo_url": None,
                    "has_product_photo": False,
                    "has_finish_photo": False,
                    "gallery": [],
                }

        def _forbid_smuebleria():
            raise AssertionError("El auto-enriquecimiento de Codespace NUNCA debe llamar a SMueblería")

        stub_idx = _StubPhotoIdx()
        with (
            patch.object(app_mod, "get_photo_index", return_value=stub_idx),
            patch("services.github_photos.get_photo_index", return_value=stub_idx),
            patch("connectors.mcp_repositorio_readonly.get_mcp_repositorio_client", return_value=_StubMcpClient()),
            patch("connectors.smuebleria_readonly.get_smuebleria_client", side_effect=_forbid_smuebleria),
            patch.object(app_mod, "warm_caches", return_value=None),
        ):
            t1 = app_mod._start_cloud_drive_photo_refresh_or_warmup(cs_db, cache_exists=True, warm_when_clean=False)
            t1.join(timeout=15)
            self.assertFalse(t1.is_alive())

        chk = get_connection(cs_db)
        try:
            self.assertEqual(chk.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0], 3)
            self.assertEqual(chk.execute("SELECT COUNT(*) FROM products WHERE archived = 1").fetchone()[0], 0)
            r1 = chk.execute(
                "SELECT dimensions, cbm, model_name, cost, list_price, characteristics_json, set_number, is_modular FROM products WHERE id = ?",
                (p1_id,),
            ).fetchone()
            self.assertEqual(r1["dimensions"], "220 x 95 x 80 cm")
            self.assertAlmostEqual(r1["cbm"], 1.75)
            self.assertEqual(r1["model_name"], "SOLARIS")
            self.assertAlmostEqual(r1["cost"], 5000.0)
            self.assertAlmostEqual(r1["list_price"], 10000.0)
            self.assertIn("Tela: Lino", r1["characteristics_json"])
            self.assertEqual(r1["set_number"], "SALA-SOLARIS")
            self.assertEqual(r1["is_modular"], 1)

            r2 = chk.execute("SELECT dimensions, cbm FROM products WHERE id = ?", (p2_id,)).fetchone()
            self.assertEqual(r2["dimensions"], "150 x 80 x 75 cm")
            self.assertAlmostEqual(r2["cbm"], 1.1)

            r3 = chk.execute("SELECT dimensions, characteristics_json FROM products WHERE id = ?", (p3_id,)).fetchone()
            self.assertEqual(r3["dimensions"], "")
            self.assertIn("Madera: Parota", r3["characteristics_json"])

            sr = chk.execute(
                "SELECT triggered_by, summary_json FROM sync_runs WHERE triggered_by = 'cloud_mcp_enrichment' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(sr)
            sr_summary = json.loads(sr["summary_json"])
            self.assertTrue(sr_summary.get("preserved_existing_smuebleria_snapshot"))
            self.assertTrue(sr_summary["sources"]["mcp_repositorio"]["readonly"])
            self.assertTrue(sr_summary["sources"]["mcp_repositorio"]["zero_disk_copies"])
            self.assertEqual(chk.execute("SELECT COUNT(*) FROM panel_cache").fetchone()[0], 3)
        finally:
            chk.close()

        # 2. Segundo reinicio: idempotente (no vuelve a invocar enrich_existing_products_from_mcp)
        with (
            patch.object(app_mod, "get_photo_index", return_value=stub_idx),
            patch("services.github_photos.get_photo_index", return_value=stub_idx),
            patch(
                "connectors.live_sync.enrich_existing_products_from_mcp",
                side_effect=AssertionError("Segundo reinicio no debe recalcular enriquecimiento MCP"),
            ),
            patch.object(app_mod, "warm_caches", return_value=None),
        ):
            t2 = app_mod._start_cloud_drive_photo_refresh_or_warmup(cs_db, cache_exists=True, warm_when_clean=False)
            t2.join(timeout=10)
            self.assertFalse(t2.is_alive())

        # 3. Exclusividad Kevin: todos los roles no-propietario reciben 403 y cero fugas de `mcp_repositorio`
        kevin_pwd = "KevinOwner#2026"
        self._ensure_kevin_owner(kevin_pwd)
        for non_owner in ("direccion", "admin", "compras", "comercial", "almacen", "tienda_pc"):
            self._login(non_owner)
            self.assertEqual(self.client.get("/api/sync/status").status_code, 403)
            self.assertEqual(self.client.get("/api/sandbox/odoo-log").status_code, 403)
            self.assertEqual(self.client.post("/api/sync/extract", json={}).status_code, 403)
            self.assertEqual(self.client.post("/api/photos/sync", json={}).status_code, 403)
            me_txt = self.client.get("/api/me").get_data(as_text=True).lower()
            self.assertNotIn("mcp_repositorio", me_txt)
            self.assertNotIn("mcp-repocitorio", me_txt)

        self._login("kevin.reyna@creatamuebles.com", kevin_pwd)
        r_kev_st = self.client.get("/api/sync/status")
        self.assertEqual(r_kev_st.status_code, 200)
        mcp_st = r_kev_st.get_json()["connections"]["mcp_repositorio"]
        self.assertEqual(mcp_st["mode"], "solo_lectura_ram")
        self.assertTrue(mcp_st["readonly"])
        self.assertTrue(mcp_st["zero_disk_copies"])
        self.assertTrue(mcp_st["writes_blocked"])
        self.assertEqual(len(mcp_st["included_files"]), 9)
        self.assertGreaterEqual(len(mcp_st["excluded_out_of_scope"]), 5)

    def test_all_seven_spaces_and_e2e_workflows(self) -> None:
        """Flujos E2E completos de los 7 espacios en modo sandbox."""
        # 1. Dirección consulta los 7 espacios (sección técnica exclusiva de Kevin devuelve 403)
        kevin_pwd = "KevinOwner#2026"
        self._ensure_kevin_owner(kevin_pwd)
        self._login("direccion")
        for url in (
            "/api/me",
            "/api/inicio",
            "/api/panel",
            "/api/products/1",
            "/api/budget",
            "/api/promotions",
            "/api/stores",
            "/api/stores/compare",
            "/api/analytics",
            "/api/peaks",
            "/api/config/parameters",
            "/api/config/users",
            "/api/config/roles",
            "/api/config/delegates",
            "/api/config/audit-log",
            "/api/config/certifications",
        ):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, f"GET {url} devolvió {r.status_code}")
        self.assertEqual(self.client.get("/api/sandbox/odoo-log").status_code, 403)
        self.assertEqual(self.client.get("/api/sync/status").status_code, 403)

        # 2. Flujo Pedido de compra (Compras edita -> deshace -> edita -> envía -> Dirección aprueba -> RFQ sandbox)
        self._login("compras")
        r_edit = self.client.post("/api/panel/edit", json={"product_id": 1, "field": "order_qty", "value": 15})
        self.assertEqual(r_edit.status_code, 200)
        undo_token = r_edit.get_json().get("undo_token")
        r_undo = self.client.post("/api/panel/undo", json={"undo_token": undo_token})
        self.assertEqual(r_undo.status_code, 200)

        self.assertEqual(
            self.client.post("/api/panel/edit", json={"product_id": 1, "field": "order_qty", "value": 8}).status_code,
            200,
        )
        r_sub = self.client.post("/api/proposals/submit", json={"product_ids": [1], "notes": "Pedido de prueba"})
        self.assertIn(r_sub.status_code, (200, 201))
        prop_id = r_sub.get_json()["proposal"]["id"]

        self._login("direccion")
        self.assertEqual(self.client.get(f"/api/proposals/preview?proposal_id={prop_id}").status_code, 200)
        r_dec = self.client.post(
            f"/api/proposals/{prop_id}/decide",
            json={
                "decision": "aprobar",
                "password": CREDS["direccion"],
                "reason": "Aprobado dentro de prueba E2E",
            },
        )
        self.assertEqual(r_dec.status_code, 200)
        self.assertGreater(len(r_dec.get_json().get("sandbox_docs", [])), 0)

        # 3. Flujo Promociones (Comercial programa -> imprimible con 2 fotos -> cancela antes de inicio)
        self._login("comercial")
        start_dt = (date.today() + timedelta(days=5)).isoformat()
        end_dt = (date.today() + timedelta(days=35)).isoformat()
        r_sched = self.client.post(
            "/api/promotions/schedule",
            json={
                "name": "Promoción prueba",
                "start_date": start_dt,
                "end_date": end_dt,
                "items": [{"product_id": 1, "discount_pct": 25}],
                "password": CREDS["comercial"],
                "reason": "Programación de ciclo de prueba",
            },
        )
        self.assertIn(r_sched.status_code, (200, 201))
        batch_id = r_sched.get_json()["batch"]["id"]

        r_print = self.client.get(f"/api/promotions/batches/{batch_id}/printable")
        self.assertEqual(r_print.status_code, 200)
        self.assertIn("text/html", r_print.content_type)

        r_cancel = self.client.post(
            f"/api/promotions/batches/{batch_id}/cancel",
            json={"password": CREDS["comercial"], "reason": "Cancelación de prueba antes de vigencia"},
        )
        self.assertEqual(r_cancel.status_code, 200)

        # 4. Flujo Tiendas (gerente_tienda notifica sin stock + envía intercambio -> Comercial aprueba -> traslado sandbox)
        self._login("tienda_pc")
        self.assertIn(
            self.client.post(
                "/api/stores/stockout-notice",
                json={"product_id": 1, "store_id": 1, "note": "Cliente preguntó en piso"},
            ).status_code,
            (200, 201),
        )
        r_ex = self.client.post(
            "/api/exchanges/submit",
            json={"store_id": 1, "out_product_id": 1, "in_product_id": 2, "reason": "Rotación semanal"},
        )
        self.assertIn(r_ex.status_code, (200, 201))
        ex_body = r_ex.get_json()
        ex_id = ex_body.get("id") or ex_body["exchange"]["id"]

        self._login("comercial")
        r_ex_ok = self.client.post(
            f"/api/exchanges/{ex_id}/approve",
            json={"decision": "aprobar", "password": CREDS["comercial"], "reason": "Aprobado en corte semanal"},
        )
        self.assertEqual(r_ex_ok.status_code, 200)

        # 5. Verificar documentos sandbox registrados (exclusivo Kevin) y exportación Excel válida
        self._login("kevin.reyna@creatamuebles.com", kevin_pwd)
        r_sbox = self.client.get("/api/sandbox/odoo-log")
        self.assertEqual(r_sbox.status_code, 200)
        sbox = r_sbox.get_json()
        self.assertTrue(sbox["sandbox_mode"])
        self.assertEqual(sbox["photos_sync"].get("drive_folder_id"), "1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg")
        doc_types = {d["doc_type"] for d in sbox["docs"]}
        self.assertIn("rfq_draft", doc_types)
        self.assertIn("pricelist_rule", doc_types)
        self.assertIn("internal_transfer", doc_types)

        self._login("direccion")
        exp = self.client.get("/api/export/excel")
        self.assertEqual(exp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(exp.data))
        self.assertGreater(wb.active.max_row, 10)

    def test_owner_exclusivity_accounts_roles_and_forced_password_change(self) -> None:
        """Valida #105/#109/#111: exclusividad técnica de Kevin, gestión de cuentas/roles y cambio obligatorio de clave."""
        kevin_pwd = "KevinOwner#2026"
        kevin_id = self._ensure_kevin_owner(kevin_pwd)

        # 1. Cualquier rol distinto de Kevin o Dirección NO puede ver ni gestionar cuentas/roles (403)
        #    y NINGÚN no-propietario recibe metadatos técnicos/sandbox en /api/me o endpoints operativos
        for non_mgr in ("admin", "compras", "comercial", "almacen", "tienda_pc"):
            r_lg = self._login(non_mgr)
            lg_body = r_lg.get_json()
            self.assertFalse(lg_body["user"]["is_system_owner"])
            self.assertFalse(lg_body["user"]["can_manage_accounts"])
            for tech_key in ("sandbox_mode", "odoo_status", "photos_sync"):
                self.assertNotIn(tech_key, lg_body, f"{non_mgr} no debe recibir '{tech_key}' en login")
            self.assertNotIn("is_sandbox", lg_body["user"])
            r_me_nm = self.client.get("/api/me").get_json()
            for tech_key in ("sandbox_mode", "odoo_status", "photos_sync"):
                self.assertNotIn(tech_key, r_me_nm, f"{non_mgr} no debe recibir '{tech_key}' en /api/me")
            self.assertEqual(self.client.get("/api/config/users").status_code, 403, f"{non_mgr} no debe ver /api/config/users")
            self.assertEqual(self.client.get("/api/config/roles").status_code, 403, f"{non_mgr} no debe ver /api/config/roles")
            self.assertEqual(
                self.client.post(
                    "/api/config/users",
                    json={
                        "username": "ilegal@creatamuebles.com",
                        "full_name": "Ilegal",
                        "role": "compras",
                        "new_password": "1234",
                        "password": CREDS[non_mgr],
                        "reason": "intento no autorizado",
                    },
                ).status_code,
                403,
            )

        # Dirección tampoco recibe metadatos técnicos/sandbox en /api/me, /api/inicio, /api/panel, /api/budget, /api/promotions
        self._login("direccion")
        for op_url in ("/api/me", "/api/inicio", "/api/panel?page=1&page_size=5", "/api/budget", "/api/promotions"):
            op_data = self.client.get(op_url).get_json()
            for tech_key in ("sandbox_mode", "is_sandbox", "odoo_status", "photos_sync"):
                self.assertNotIn(tech_key, op_data, f"Dirección no debe recibir '{tech_key}' en {op_url}")

        # 2. Dirección SÍ puede gestionar cuentas y roles, pero NO puede desactivar ni restablecer clave de Kevin
        self._login("direccion")
        r_roles = self.client.get("/api/config/roles")
        self.assertEqual(r_roles.status_code, 200)
        self.assertEqual(len(r_roles.get_json()["roles"]), 7)
        self.assertEqual(
            self.client.post(
                "/api/config/users",
                json={
                    "id": kevin_id,
                    "active": False,
                    "password": CREDS["direccion"],
                    "reason": "intento desactivar propietario técnico",
                },
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/config/users/{kevin_id}/reset-password",
                json={
                    "temp_password": "9999",
                    "password": CREDS["direccion"],
                    "reason": "intento reset propietario técnico",
                },
            ).status_code,
            403,
        )

        # 3. Alta de usuario con contraseña temporal obligatoria -> bloqueo 403 hasta cambiar clave
        r_new = self.client.post(
            "/api/config/users",
            json={
                "username": "nuevo.almacen@creatamuebles.com",
                "full_name": "Nuevo Almacén",
                "role": "almacen",
                "new_password": "1234",
                "must_change_password": True,
                "password": CREDS["direccion"],
                "reason": "Alta de prueba E2E",
            },
        )
        self.assertEqual(r_new.status_code, 201)
        new_uid = int(r_new.get_json()["id"])

        r_nlogin = self._login("nuevo.almacen@creatamuebles.com", "1234")
        self.assertTrue(r_nlogin.get_json()["must_change_password"])
        self.assertEqual(self.client.get("/api/me").status_code, 200)
        r_blk = self.client.get("/api/panel")
        self.assertEqual(r_blk.status_code, 403)
        self.assertEqual(r_blk.get_json().get("code"), "password_change_required")

        # Validaciones de POST /api/auth/change-password: actual errónea (401), corta (400), igual (400), confirm distinta (400)
        r_wrong = self.client.post(
            "/api/auth/change-password",
            json={"current_password": "0000", "new_password": "ClaveValida2026"},
        )
        self.assertEqual(r_wrong.status_code, 401)
        self.assertEqual(r_wrong.get_json().get("code"), "invalid_password")
        self.assertEqual(
            self.client.post(
                "/api/auth/change-password",
                json={"current_password": "1234", "new_password": "123"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/change-password",
                json={"current_password": "1234", "new_password": "1234"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/change-password",
                json={"current_password": "1234", "new_password": "ClaveValida2026", "confirm_password": "OtraClave2026"},
            ).status_code,
            400,
        )

        # Cambio válido -> 200, desbloquea /api/panel y NO guarda contraseña en texto plano en audit_log
        secret_new_pwd = "ClavePersonal2026!"
        r_ok_cp = self.client.post(
            "/api/auth/change-password",
            json={"current_password": "1234", "new_password": secret_new_pwd, "confirm_password": secret_new_pwd},
        )
        self.assertEqual(r_ok_cp.status_code, 200)
        self.assertFalse(r_ok_cp.get_json()["must_change_password"])
        self.assertEqual(self.client.get("/api/panel").status_code, 200)

        conn = get_connection(self.db_path)
        try:
            leaked_pwd = conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE old_value LIKE ? OR new_value LIKE ? OR reason LIKE ?",
                (f"%{secret_new_pwd}%", f"%{secret_new_pwd}%", f"%{secret_new_pwd}%"),
            ).fetchone()[0]
            self.assertEqual(leaked_pwd, 0, "Jamás guardar contraseñas en texto plano en audit_log")
        finally:
            conn.close()

        # 4. Permisos dinámicos por rol (`role_permissions`) + overrides por usuario (`custom_permissions_json`)
        #    y protección de invariantes (LOCKED_FIELDS y D3 gerente_tienda)
        self._login("kevin.reyna@creatamuebles.com", kevin_pwd)
        r_upd_role = self.client.post(
            "/api/config/roles",
            json={
                "role": "almacen",
                "spaces": ["inicio", "panel_maestro", "tiendas"],
                "capabilities": {
                    "fields": ["comments", "available_today"],  # available_today es LOCKED y debe ignorarse
                    "actions": ["store_move_floor", "admin_manage_users"],  # admin_manage_users debe ignorarse
                    "can_access_panel": True,
                },
                "password": kevin_pwd,
                "reason": "Restringir análisis para rol almacén en prueba E2E",
            },
        )
        self.assertEqual(r_upd_role.status_code, 200)
        alm_saved = r_upd_role.get_json()["roles_by_key"]["almacen"]
        self.assertNotIn("analisis", alm_saved["spaces"])
        self.assertNotIn("available_today", alm_saved["capabilities"]["fields"])
        self.assertNotIn("admin_manage_users", alm_saved["capabilities"]["actions"])

        # Nuevo usuario almacén ahora recibe 403 en /api/analytics
        self._login("nuevo.almacen@creatamuebles.com", secret_new_pwd)
        self.assertEqual(self.client.get("/api/analytics").status_code, 403)

        # Kevin otorga override `spaces_add: ["analisis"]` a ese usuario específico -> vuelve a tener 200 en /api/analytics
        self._login("kevin.reyna@creatamuebles.com", kevin_pwd)
        r_ov = self.client.post(
            "/api/config/users",
            json={
                "id": new_uid,
                "custom_permissions": {"spaces_add": ["analisis"], "fields_add": ["available_today"]},
                "password": kevin_pwd,
                "reason": "Override específico de análisis para usuario almacén",
            },
        )
        self.assertEqual(r_ov.status_code, 200)

        # Intentar quitar hide_financials / own_store_only de gerente_tienda -> invariantes D3 permanecen en True
        r_gt_role = self.client.post(
            "/api/config/roles",
            json={
                "role": "gerente_tienda",
                "spaces": ["inicio", "panel_maestro", "promociones", "tiendas"],
                "capabilities": {"hide_financials": False, "own_store_only": False},
                "password": kevin_pwd,
                "reason": "Verificar invariantes D3 gerente_tienda",
            },
        )
        self.assertEqual(r_gt_role.status_code, 200)
        gt_saved = r_gt_role.get_json()["roles_by_key"]["gerente_tienda"]["capabilities"]
        self.assertTrue(gt_saved["hide_financials"])
        self.assertTrue(gt_saved["own_store_only"])

        self._login("nuevo.almacen@creatamuebles.com", secret_new_pwd)
        self.assertEqual(self.client.get("/api/analytics").status_code, 200)
        # Campo bloqueado `available_today` sigue bloqueado (403)
        self.assertEqual(
            self.client.post(
                "/api/panel/edit",
                json={"product_id": 1, "field": "available_today", "value": 999},
            ).status_code,
            403,
        )

        # 5. Migración idempotente init_db(): usuarios reales con clave temporal "1234" y must_change_password=0 pasan a 1;
        #    usuarios con clave personalizada permanecen en must_change_password=0 (compatibilidad Codespace existente)
        from db import init_db, now_iso
        from security import hash_password

        mig_db = os.path.join(self.tmp_dir, "codespace_mig_check.db")
        init_db(mig_db)
        cm = get_connection(mig_db)
        try:
            ts = now_iso()
            cm.execute(
                """
                INSERT INTO users (username, full_name, email, role, password_hash, active, must_change_password, created_at)
                VALUES (?, ?, ?, 'compras', ?, 1, 0, ?),
                       (?, ?, ?, 'direccion', ?, 1, 0, ?)
                """,
                (
                    "temp.user@creatamuebles.com",
                    "Temp User",
                    "temp.user@creatamuebles.com",
                    hash_password("1234"),
                    ts,
                    "custom.user@creatamuebles.com",
                    "Custom User",
                    "custom.user@creatamuebles.com",
                    hash_password("ClavePersonal99!"),
                    ts,
                ),
            )
            cm.commit()
        finally:
            cm.close()

        init_db(mig_db)
        cm2 = get_connection(mig_db)
        try:
            mcp_temp = cm2.execute(
                "SELECT must_change_password FROM users WHERE username = 'temp.user@creatamuebles.com'"
            ).fetchone()[0]
            mcp_custom = cm2.execute(
                "SELECT must_change_password FROM users WHERE username = 'custom.user@creatamuebles.com'"
            ).fetchone()[0]
            self.assertEqual(mcp_temp, 1)
            self.assertEqual(mcp_custom, 0)
        finally:
            cm2.close()

        # 6. Edición completa de cuenta (full_name, username, alt_email, role, store_id, active, new_password) + reset clave
        self._login("kevin.reyna@creatamuebles.com", kevin_pwd)
        r_me_kev = self.client.get("/api/me").get_json()
        self.assertIn("sandbox_mode", r_me_kev)
        self.assertIn("photos_sync", r_me_kev)
        full_edit_pwd = "ClaveEditada2026!"
        r_full_edit = self.client.post(
            "/api/config/users",
            json={
                "id": new_uid,
                "username": "nuevo.almacen.editado@creatamuebles.com",
                "full_name": "Nuevo Almacén Editado",
                "alt_email": "nuevo.almacen@grupoanipa.com",
                "role": "compras",
                "store_id": None,
                "active": True,
                "new_password": full_edit_pwd,
                "must_change_password": False,
                "password": kevin_pwd,
                "reason": "Edición completa de cuenta en prueba E2E",
            },
        )
        self.assertEqual(r_full_edit.status_code, 200)
        edited_u = r_full_edit.get_json()["user"]
        self.assertEqual(edited_u["username"], "nuevo.almacen.editado@creatamuebles.com")
        self.assertEqual(edited_u["full_name"], "Nuevo Almacén Editado")
        self.assertEqual(edited_u["alt_email"], "nuevo.almacen@grupoanipa.com")
        self.assertEqual(edited_u["role"], "compras")
        self.assertFalse(edited_u["must_change_password"])
        conn = get_connection(self.db_path)
        try:
            leaked_edit_pwd = conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE old_value LIKE ? OR new_value LIKE ?",
                (f"%{full_edit_pwd}%", f"%{full_edit_pwd}%"),
            ).fetchone()[0]
            self.assertEqual(leaked_edit_pwd, 0, "No registrar contraseñas en texto plano al editar usuario")
        finally:
            conn.close()

        # Restablecer clave temporal desde Kevin vuelve a activar must_change_password = 1
        r_rst = self.client.post(
            f"/api/config/users/{new_uid}/reset-password",
            json={
                "temp_password": "5678",
                "must_change_password": True,
                "password": kevin_pwd,
                "reason": "Reset de prueba E2E",
            },
        )
        self.assertEqual(r_rst.status_code, 200)
        self.assertTrue(r_rst.get_json()["must_change_password"])
        r_relogin = self._login("nuevo.almacen@grupoanipa.com", "5678")
        self.assertTrue(r_relogin.get_json()["must_change_password"])
        self.assertEqual(self.client.get("/api/panel").status_code, 403)

    def test_live_http_smoke_and_js_syntax_and_gemini_rules(self) -> None:
        """Arranca Flask en puerto local real, valida '/' y '/api/health', sintaxis JS y reglas GEMINI.md."""
        # Puerto efímero libre
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        server = make_server("127.0.0.1", port, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            opener = build_opener(ProxyHandler({}))  # Bypass proxy corporativo para localhost
            with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b'"sandbox_mode":true', resp.read().replace(b" ", b""))

            with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                for space_label in ("Inicio", "Panel maestro", "Presupuesto", "Promociones", "Tiendas", "Análisis", "Configuración"):
                    self.assertIn(space_label, html)
                self.assertIn("sin IVA", html)
                self.assertIn("Raleway", html)
                self.assertIn("/static/img/logo-creata.png", html)
                self.assertIn("change-password-screen", html)
                self.assertIn("Guardar contraseña", html)
                # Req 3 (#114): TODOS los <input type="password"> estáticos envueltos con botón de ojo
                html_pwds = re.findall(r'<input[^>]*type=["\']password["\'][^>]*>', html, re.I)
                html_toggles = re.findall(r'class=["\'][^"\']*password-toggle-btn[^"\']*["\']', html, re.I)
                self.assertEqual(len(html_pwds), 4)
                self.assertEqual(len(html_toggles), 4)
                self.assertIn('aria-label="Mostrar contraseña"', html)

            with opener.open(f"http://127.0.0.1:{port}/static/img/logo-creata.png", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertGreater(len(resp.read()), 1000)
        finally:
            server.shutdown()
            thread.join(timeout=3)

        # Verificar sintaxis JS con node --check en los 10 archivos
        node_path = shutil.which("node")
        self.assertIsNotNone(node_path, "node debe estar disponible para validar sintaxis JS")
        js_files = sorted((PANEL_ROOT / "static" / "js").rglob("*.js"))
        self.assertEqual(len(js_files), 10)
        for js_file in js_files:
            proc = subprocess.run([node_path, "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"Error JS en {js_file.name}: {proc.stderr}")

        # Regla GEMINI.md / PM Sec. 4 y 16: sin siglas EMC/EMCL/BUA/ABC en UI + Req 3/4 (#114)
        for ui_file in [PANEL_ROOT / "templates" / "index.html", *js_files]:
            text = ui_file.read_text(encoding="utf-8")
            for acronym in (r"\bEMC\b", r"\bEMCL\b", r"\bBUA\b", r"\bABC\b"):
                self.assertIsNone(
                    re.search(acronym, text),
                    f"Sigla prohibida {acronym} encontrada en {ui_file.name}",
                )
        for js_file in js_files:
            jtxt = js_file.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"font-size\s*:", jtxt, re.I),
                f"font-size inline prohibido en {js_file.name}",
            )
            if js_file.name != "api.js":
                self.assertIsNone(
                    re.search(r'<input[^>]*type=["\']password["\']', jtxt, re.I),
                    f"Input password sin UI.passwordInput en {js_file.name}",
                )

        # Req 4 (#114): Escala tipográfica fluida de 3 niveles (--fs-title, --fs-subtitle, --fs-body) y adaptación responsiva en app.css
        css_txt = (PANEL_ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
        for var_name in ("--fs-title:", "--fs-subtitle:", "--fs-body:"):
            self.assertIn(var_name, css_txt)
        self.assertIn("clamp(", css_txt)
        self.assertEqual(re.findall(r"font-size\s*:\s*[^;]*px", css_txt, re.I), [])
        self.assertIn("overflow-wrap: anywhere", css_txt)
        self.assertIn("word-break: break-word", css_txt)
        self.assertIn(".password-field", css_txt)
        self.assertIn(".password-toggle-btn", css_txt)

    def test_https_proxy_fix_wsgi_and_sqlite_delete_mode(self) -> None:
        """Verifica #43 (SQLite DELETE sin WAL para DriveFS) y #44 (ProxyFix HTTPS, wsgi.py, Procfile)."""
        from werkzeug.middleware.proxy_fix import ProxyFix

        # 1. SQLite DELETE mode (sin WAL en db.py / get_connection), busy_timeout >= 30000 y triggers audit_log inalterables
        db_txt = (PANEL_ROOT / "db.py").read_text(encoding="utf-8")
        self.assertNotIn("journal_mode = WAL", db_txt)
        self.assertNotIn("WAL", inspect.getsource(get_connection).upper())
        conn = get_connection(self.db_path)
        try:
            jm = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            bt = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            self.assertEqual(jm, "delete")
            self.assertGreaterEqual(bt, 30000)
            self.assertEqual(fk, 1)

            triggers = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'audit_log'"
                ).fetchall()
            }
            self.assertIn("trg_audit_log_no_update", triggers)
            self.assertIn("trg_audit_log_no_delete", triggers)
            conn.execute(
                """
                INSERT INTO audit_log (entity_type, field_name, old_value, new_value, username, user_role, reason, created_at)
                VALUES ('test', 'check', '0', '1', 'verifier', 'administrador', 'prueba trigger', '2026-12-11T00:00:00+00:00')
                """
            )
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError) as ctx_upd:
                conn.execute("UPDATE audit_log SET reason = 'alterado'")
            self.assertIn("inalterable", str(ctx_upd.exception).lower())
            with self.assertRaises(sqlite3.IntegrityError) as ctx_del:
                conn.execute("DELETE FROM audit_log")
            self.assertIn("inalterable", str(ctx_del.exception).lower())
        finally:
            conn.close()

        # 2. ProxyFix + cookies dinámicas HTTP local vs X-Forwarded-Proto: https
        self.assertIsInstance(self.app.wsgi_app, ProxyFix)
        r_http = self.client.post(
            "/api/auth/login",
            json={"username": "direccion", "password": CREDS["direccion"]},
        )
        self.assertEqual(r_http.status_code, 200)
        cookie_http = r_http.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie_http)
        self.assertIn("SameSite=Lax", cookie_http)
        self.assertNotIn("Secure", cookie_http)

        r_https = self.client.post(
            "/api/auth/login",
            json={"username": "direccion", "password": CREDS["direccion"]},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "panel.ejemplo.com"},
        )
        self.assertEqual(r_https.status_code, 200)
        cookie_https = r_https.headers.get("Set-Cookie", "")
        self.assertIn("Secure", cookie_https)
        self.assertIn("HttpOnly", cookie_https)
        self.assertIn("SameSite=Lax", cookie_https)

        # 3. Archivos wsgi.py y Procfile dentro de panel_maestro/ + wsgi.py importable sin errores
        wsgi_path = PANEL_ROOT / "wsgi.py"
        procfile_path = PANEL_ROOT / "Procfile"
        self.assertTrue(wsgi_path.is_file())
        self.assertTrue(procfile_path.is_file())
        self.assertIn("create_app", wsgi_path.read_text(encoding="utf-8"))
        self.assertIn("gunicorn", procfile_path.read_text(encoding="utf-8"))

        wsgi_env = os.environ.copy()
        wsgi_env["PANEL_MAESTRO_DB_PATH"] = self.db_path
        wsgi_proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import wsgi; assert wsgi.app is wsgi.application; print(type(wsgi.app.wsgi_app).__name__)",
            ],
            cwd=str(PANEL_ROOT),
            env=wsgi_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(wsgi_proc.returncode, 0, f"Error importando wsgi.py: {wsgi_proc.stderr}")
        self.assertIn("ProxyFix", wsgi_proc.stdout)

    def test_pythonanywhere_wsgi_sync_cli_dotenv_and_deploy_guide(self) -> None:
        """Verifica #140/#141: despliegue PythonAnywhere (dotenv override=False, pythonanywhere_wsgi, sync_cli y guía sin secretos)."""
        import json
        from unittest.mock import patch
        import sync_cli

        # 1. Archivos nuevos existen en LF limpio (CR=0) y sin secretos literales
        pa_wsgi = PANEL_ROOT / "pythonanywhere_wsgi.py"
        pa_cli = PANEL_ROOT / "sync_cli.py"
        pa_guide = PANEL_ROOT / "DEPLOY_PYTHONANYWHERE.md"
        for p in (pa_wsgi, pa_cli, pa_guide):
            self.assertTrue(p.is_file(), f"Falta archivo PythonAnywhere: {p.name}")
            self.assertEqual(p.read_bytes().count(b"\r"), 0, f"{p.name} debe usar LF limpio (sin CRLF)")
            txt = p.read_text(encoding="utf-8")
            for secret_pat in ("BEGIN PRIVATE KEY", "gserviceaccount.com", "ghp_", "github_pat_", "client_secret"):
                self.assertNotIn(secret_pat, txt, f"Patrón sensible '{secret_pat}' en {p.name}")

        guide_txt = pa_guide.read_text(encoding="utf-8")
        self.assertIn("https://github.com/kevinreyna-rgb/panel-maestro-creata.git", guide_txt)
        self.assertIn("SMUEBLERIA_URL=https://sistema.smuebleria.com/Login.aspx", guide_txt)
        self.assertNotIn("SMUEBLERIA_URL=https://sistema.smuebleria.com/smuebleriaservice.svc", guide_txt)
        self.assertIn("pythonanywhere_wsgi", guide_txt)
        self.assertIn("sync_cli.py", guide_txt)
        self.assertIn("GOOGLE_SERVICE_ACCOUNT_PATH=", guide_txt)

        # 2. load_project_dotenv: override=False y expansión de ~ en variables de ruta
        dotenv_path = Path(self.tmp_dir) / "pa_test.env"
        dotenv_path.write_text(
            "PA_UNIT_LOADED=valor_dotenv\n"
            "PA_UNIT_PRIORITY=no_sobrescribir\n"
            "GOOGLE_SERVICE_ACCOUNT_PATH=~/panel-maestro-creata/service_account.json\n",
            encoding="utf-8",
        )
        dotenv_env = os.environ.copy()
        dotenv_env["PA_UNIT_PRIORITY"] = "valor_entorno"
        dotenv_env.pop("PA_UNIT_LOADED", None)
        dotenv_env.pop("GOOGLE_SERVICE_ACCOUNT_PATH", None)
        dotenv_proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import os; from app import load_project_dotenv; "
                    f"assert load_project_dotenv(r'{dotenv_path}') is True; "
                    "assert os.environ['PA_UNIT_LOADED'] == 'valor_dotenv'; "
                    "assert os.environ['PA_UNIT_PRIORITY'] == 'valor_entorno'; "
                    "assert not os.environ['GOOGLE_SERVICE_ACCOUNT_PATH'].startswith('~'); "
                    "assert os.environ['GOOGLE_SERVICE_ACCOUNT_PATH'].endswith('service_account.json'); "
                    "print('DOTENV_OK')"
                ),
            ],
            cwd=str(PANEL_ROOT),
            env=dotenv_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(dotenv_proc.returncode, 0, f"Fallo load_project_dotenv: {dotenv_proc.stderr}")
        self.assertIn("DOTENV_OK", dotenv_proc.stdout)

        # 3. pythonanywhere_wsgi.py: ProxyFix, /api/health 200, 0 seed demo en BD nueva y AUTO_CLOUD_SYNC=0
        pa_db = os.path.join(self.tmp_dir, "pa_wsgi_fresh.db")
        pa_env = os.environ.copy()
        pa_env["PANEL_MAESTRO_DB_PATH"] = pa_db
        pa_env.pop("PANEL_MAESTRO_AUTO_CLOUD_SYNC", None)
        pa_proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import os, sqlite3; import pythonanywhere_wsgi as pw; "
                    "from werkzeug.middleware.proxy_fix import ProxyFix; "
                    "assert pw.application is pw.app; "
                    "assert os.environ.get('PANEL_MAESTRO_AUTO_CLOUD_SYNC') == '0'; "
                    "assert isinstance(pw.application.wsgi_app, ProxyFix); "
                    "c = pw.application.test_client(); "
                    "r = c.get('/api/health'); "
                    "assert r.status_code == 200 and r.get_json().get('ok') is True; "
                    f"conn = sqlite3.connect(r'{pa_db}'); "
                    "assert conn.execute('SELECT COUNT(*) FROM products').fetchone()[0] == 0; "
                    "assert conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 0; "
                    "conn.close(); print('PA_WSGI_OK')"
                ),
            ],
            cwd=str(PANEL_ROOT),
            env=pa_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(pa_proc.returncode, 0, f"Fallo pythonanywhere_wsgi.py: {pa_proc.stderr}")
        self.assertIn("PA_WSGI_OK", pa_proc.stdout)

        # 4. sync_cli.py: flags, exit 2 sin argumentos, --recompute --no-photos --json y manejo proxy Beginner sin pérdida
        h_proc = subprocess.run([sys.executable, str(pa_cli), "--help"], capture_output=True, text=True, timeout=15)
        self.assertEqual(h_proc.returncode, 0)
        for fl in ("--users", "--sources", "--mcp-only", "--photos", "--recompute", "--all"):
            self.assertIn(fl, h_proc.stdout)

        noargs_proc = subprocess.run([sys.executable, str(pa_cli)], capture_output=True, text=True, timeout=15)
        self.assertEqual(noargs_proc.returncode, 2)

        cli_db = os.path.join(self.tmp_dir, "pa_cli_recompute.db")
        rec_proc = subprocess.run(
            [sys.executable, str(pa_cli), "--db", cli_db, "--recompute", "--no-photos", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(rec_proc.returncode, 0, f"Fallo sync_cli --recompute: {rec_proc.stderr}")
        rec_data = json.loads(rec_proc.stdout)
        self.assertTrue(rec_data["ok"])
        self.assertTrue(rec_data["readonly_external_extraction"])
        self.assertFalse(rec_data["external_writes_allowed"])

        self.assertTrue(
            sync_cli._looks_like_smuebleria_proxy_or_timeout(
                [{"source": "smuebleria_inventory", "error": "ProxyError: Tunnel connection failed: 403 Forbidden"}]
            )
        )
        self.assertTrue(
            sync_cli._looks_like_smuebleria_proxy_or_timeout(
                [{"source": "smuebleria_inventory", "error": "ReadTimeout: timed out"}]
            )
        )
        self.assertFalse(
            sync_cli._looks_like_smuebleria_proxy_or_timeout(
                [{"source": "lppt", "error": "ProxyError: 403 Forbidden"}]
            )
        )

        buf = io.StringIO()
        stub_partial_summary = {
            "status": "partial",
            "active_products_in_db": 7154,
            "preserved_existing_smuebleria_snapshot": True,
            "sources": {"smuebleria": {"connected": False}, "mcp_repositorio": {"connected": True}},
            "errors": [{"source": "smuebleria_inventory", "error": "ProxyError: Tunnel connection failed: 403 Forbidden"}],
        }
        with (
            patch("connectors.live_sync.sync_all_sources", return_value=stub_partial_summary),
            patch("sys.stdout", buf),
        ):
            rc = sync_cli.main(["--db", cli_db, "--sources", "--json"])
        self.assertEqual(rc, 0)
        proxy_rep = json.loads(buf.getvalue())
        self.assertTrue(proxy_rep["ok"])
        self.assertTrue(proxy_rep["steps"]["sources"]["preserved_existing_smuebleria_snapshot"])
        self.assertTrue(proxy_rep["steps"]["sources"]["smuebleria_proxy_or_timeout"])
        self.assertEqual(len(proxy_rep["warnings"]), 1)
        self.assertIn("Beginner", proxy_rep["warnings"][0])


if __name__ == "__main__":
    unittest.main()
