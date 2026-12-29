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
        # Verificar archivos legados únicamente cuando el repo vive dentro de la carpeta padre Windows PROMOCION
        if (PROJECT_ROOT / "services" / "smuebleria.py").exists():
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
            self.assertEqual(
                conn_live.execute("SELECT COUNT(*) FROM sales_history WHERE source = 'paso2_ventas'").fetchone()[0],
                33659,
            )
            self.assertEqual(conn_live.execute("PRAGMA foreign_key_check").fetchall(), [])
            sh_cols_lower = {r[1].lower() for r in conn_live.execute("PRAGMA table_info(sales_history)").fetchall()}
            for pii_col in ("nombrecliente", "nombre_cliente", "correo", "customer_email", "customer_name"):
                self.assertNotIn(pii_col, sh_cols_lower)
            self.assertEqual(
                conn_live.execute(
                    "SELECT COUNT(*) FROM sales_peaks WHERE folio LIKE 'FAC-2026-900%' OR folio LIKE 'MES-ATIPICO-%'"
                ).fetchone()[0],
                0,
            )
            # 69 proveedores oficiales Paso 2 (64 OK, 5 Pendiente con NULL, 3 Importado sin moneda, 3 Servicio sin flete, 0 datos bancarios)
            sup_cols_lower = {r[1].lower() for r in conn_live.execute("PRAGMA table_info(suppliers)").fetchall()}
            for bank_col in ("clabe", "banco", "cuenta_bancaria", "bank_account", "swift", "iban"):
                self.assertNotIn(bank_col, sup_cols_lower)
            self.assertEqual(conn_live.execute("SELECT COUNT(*) FROM suppliers WHERE active = 1").fetchone()[0], 69)
            self.assertEqual(
                conn_live.execute("SELECT COUNT(*) FROM suppliers WHERE active = 1 AND conditions_status = 'OK'").fetchone()[0],
                64,
            )
            self.assertEqual(
                conn_live.execute("SELECT COUNT(*) FROM suppliers WHERE active = 1 AND conditions_status = 'Pendiente'").fetchone()[0],
                5,
            )
            self.assertEqual(
                conn_live.execute(
                    """
                    SELECT COUNT(*) FROM suppliers
                    WHERE active = 1 AND conditions_status = 'Pendiente'
                      AND (origin IS NOT NULL OR currency IS NOT NULL OR payment_advance_pct IS NOT NULL
                           OR payment_delivery_pct IS NOT NULL OR payment_credit_pct IS NOT NULL
                           OR credit_days IS NOT NULL OR freight_pct IS NOT NULL OR freight_days IS NOT NULL)
                    """
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn_live.execute(
                    "SELECT COUNT(*) FROM suppliers WHERE active = 1 AND origin = 'importado' AND currency IS NULL"
                ).fetchone()[0],
                3,
            )
            self.assertEqual(
                conn_live.execute("SELECT COUNT(*) FROM suppliers WHERE freight_certified = 1 OR measured_lead_time_days IS NOT NULL").fetchone()[0],
                0,
            )
            # 48 usuarios reales activos (Kevin con clave personal y must_change=0; los otros 47 con must_change=1)
            real_active = conn_live.execute(
                "SELECT COUNT(*) FROM users WHERE active = 1 AND username LIKE '%@%'"
            ).fetchone()[0]
            real_must_change = conn_live.execute(
                "SELECT COUNT(*) FROM users WHERE active = 1 AND username LIKE '%@%' AND must_change_password = 1"
            ).fetchone()[0]
            self.assertEqual(real_active, 48)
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

        # 3. Login real de Kevin con sus 3 alias (clave actual preservada con must_change_password=0)
        for alias in (
            "kevin.reyna@creatamuebles.com",
            "kevin.reyna@grupoanipa.com",
            "kevin.reyna@grupoanipaa.com",
        ):
            c.post("/api/auth/logout")
            r_k = c.post("/api/auth/login", json={"username": alias, "password": "3942"})
            self.assertEqual(r_k.status_code, 200, f"Login falló para alias de Kevin: {alias}")
            kbody = r_k.get_json()
            self.assertFalse(kbody.get("must_change_password"))
            self.assertTrue(kbody["user"].get("is_system_owner"))
            self.assertTrue(kbody["user"].get("can_manage_accounts"))

        r_st_live = c.get("/api/sync/status")
        self.assertEqual(r_st_live.status_code, 200)
        self.assertGreaterEqual(r_st_live.get_json().get("active_products_in_db", 0), 7000)
        self.assertEqual(c.get("/api/sandbox/odoo-log").status_code, 200)
        r_sup_kev = c.get("/api/config/suppliers")
        self.assertEqual(r_sup_kev.status_code, 200)
        self.assertEqual(r_sup_kev.get_json().get("total"), 69)
        self.assertTrue(r_sup_kev.get_json().get("can_edit"))

        r_p = c.get("/api/panel?page=1&page_size=50")
        self.assertEqual(r_p.status_code, 200)
        pdata = r_p.get_json()
        self.assertGreater(pdata["total_count"], 7000)
        self.assertEqual(len(pdata["rows"]), 50)
        self.assertEqual(c.get("/api/inicio").status_code, 200, "Fallo en BD real GET /api/inicio")
        self.assertEqual(c.get("/api/home").status_code, 200, "Fallo en BD real GET /api/home")

        # 3a. Santiago (Dirección real, clave temporal 1234 con must_change_password=1 -> 403 hasta cambiar clave)
        c.post("/api/auth/logout")
        r_santi = c.post("/api/auth/login", json={"username": "santiago.torres@creatamuebles.com", "password": "1234"})
        self.assertEqual(r_santi.status_code, 200)
        self.assertTrue(r_santi.get_json().get("must_change_password"))
        r_santi_blk = c.get("/api/config/suppliers")
        self.assertEqual(r_santi_blk.status_code, 403)
        self.assertEqual(r_santi_blk.get_json().get("code"), "password_change_required")
        self.assertEqual(
            c.post(
                "/api/auth/change-password",
                json={"current_password": "1234", "new_password": "SantiagoClave2026!"},
            ).status_code,
            200,
        )
        r_sup_santi = c.get("/api/config/suppliers")
        self.assertEqual(r_sup_santi.status_code, 200)
        self.assertTrue(r_sup_santi.get_json().get("can_edit"))
        self.assertEqual(c.get("/api/sync/status").status_code, 403)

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

        forbidden_key_tokens = (
            "costo",
            "cost_",
            "_cost",
            "costs_",
            "margen",
            "margin",
            "presupuesto",
            "budget",
            "markup",
            "gmroi",
            "money_stopped",
            "dinero detenido",
            "below_cost",
        )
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

    def test_github_photos_bearer_host_guard_and_download_cap(self) -> None:
        """Verifica hardening de github_photos: Bearer solo a hosts Google HTTPS y límite MAX_DOWNLOAD_BYTES."""
        from unittest.mock import patch
        from services.github_photos import (
            MAX_DOWNLOAD_BYTES,
            _read_response_bounded,
            is_trusted_google_drive_url,
        )

        self.assertEqual(MAX_DOWNLOAD_BYTES, 15 * 1024 * 1024)
        for ok_url in (
            "https://www.googleapis.com/drive/v3/files/abc?alt=media",
            "https://lh3.googleusercontent.com/d/abc=s800",
            "https://drive.google.com/uc?id=abc",
        ):
            self.assertTrue(is_trusted_google_drive_url(ok_url), f"Debió aceptar host Google: {ok_url}")
        for bad_url in (
            "http://www.googleapis.com/drive/v3/files/abc",
            "https://evil.example.com/steal",
            "https://googleapis.com.evil.com/steal",
            "https://user:pass@www.googleapis.com/drive/v3/files/abc",
            "file:///etc/passwd",
        ):
            self.assertFalse(is_trusted_google_drive_url(bad_url), f"Debió rechazar URL: {bad_url}")

        # Bloqueo de fuga de Bearer directo y vía redirección 302 hacia host externo
        idx = GitHubPhotoIndex()
        seen_calls = []

        class _FakeResp:
            def __init__(self, status_code: int, headers: dict, chunks: list[bytes]):
                self.status_code = status_code
                self.headers = headers
                self._chunks = chunks
                self.content = b"".join(chunks)

            def iter_content(self, chunk_size: int = 65536):
                for ch in self._chunks:
                    yield ch

            def close(self) -> None:
                pass

        def _fake_get(url, **kwargs):
            seen_calls.append((url, kwargs))
            if "redirect-evil" in url:
                return _FakeResp(302, {"Location": "https://evil.example.com/leak"}, [])
            if "oversized" in url:
                return _FakeResp(200, {"Content-Type": "image/jpeg"}, [b"x" * 1024, b"y" * 1024])
            return _FakeResp(200, {"Content-Type": "image/jpeg"}, [b"ok-bytes"])

        with patch.object(idx._http_session, "get", side_effect=_fake_get):
            # 1. Host externo directo: nunca hace request ni adjunta Bearer
            st0, b0, _ = idx._fetch_drive_url_bounded("https://evil.example.com/photo", token="SECRET_TOKEN")
            self.assertEqual((st0, b0), (0, None))
            self.assertEqual(seen_calls, [])

            # 2. Redirect 302 desde host Google hacia host externo: se detiene antes de contactar evil.example.com
            st1, b1, _ = idx._fetch_drive_url_bounded("https://www.googleapis.com/redirect-evil", token="SECRET_TOKEN")
            self.assertEqual((st1, b1), (0, None))
            self.assertEqual(len(seen_calls), 1)
            self.assertTrue(seen_calls[0][0].startswith("https://www.googleapis.com/"))
            self.assertEqual(seen_calls[0][1]["headers"].get("Authorization"), "Bearer SECRET_TOKEN")
            self.assertFalse(seen_calls[0][1].get("allow_redirects", True))

            # 3. Exceso de bytes acotado (max_bytes=1500 con payload de 2048 bytes -> None)
            st2, b2, _ = idx._fetch_drive_url_bounded(
                "https://lh3.googleusercontent.com/oversized",
                token="SECRET_TOKEN",
                max_bytes=1500,
            )
            self.assertEqual(st2, 200)
            self.assertIsNone(b2)

        # Content-Length superior a límite -> None inmediato
        self.assertIsNone(_read_response_bounded(_FakeResp(200, {"Content-Length": str(MAX_DOWNLOAD_BYTES + 1)}, [b"a"])))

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
                        "new_password": "Temp1234",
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
                    "temp_password": "Temp9999",
                    "password": CREDS["direccion"],
                    "reason": "intento reset propietario técnico",
                },
            ).status_code,
            403,
        )

        # 3. Alta de usuario con contraseña temporal obligatoria (>=6 chars) -> bloqueo 403 hasta cambiar clave
        r_new = self.client.post(
            "/api/config/users",
            json={
                "username": "nuevo.almacen@creatamuebles.com",
                "full_name": "Nuevo Almacén",
                "role": "almacen",
                "new_password": "Temp1234",
                "must_change_password": True,
                "password": CREDS["direccion"],
                "reason": "Alta de prueba E2E",
            },
        )
        self.assertEqual(r_new.status_code, 201)
        new_uid = int(r_new.get_json()["id"])

        r_nlogin = self._login("nuevo.almacen@creatamuebles.com", "Temp1234")
        self.assertTrue(r_nlogin.get_json()["must_change_password"])
        self.assertEqual(self.client.get("/api/me").status_code, 200)
        r_blk = self.client.get("/api/panel")
        self.assertEqual(r_blk.status_code, 403)
        self.assertEqual(r_blk.get_json().get("code"), "password_change_required")

        # Validaciones de POST /api/auth/change-password: actual errónea (401), corta (400), igual (400), confirm distinta (400)
        r_wrong = self.client.post(
            "/api/auth/change-password",
            json={"current_password": "Wrong000", "new_password": "ClaveValida2026"},
        )
        self.assertEqual(r_wrong.status_code, 401)
        self.assertEqual(r_wrong.get_json().get("code"), "invalid_password")
        self.assertEqual(
            self.client.post(
                "/api/auth/change-password",
                json={"current_password": "Temp1234", "new_password": "123"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/change-password",
                json={"current_password": "Temp1234", "new_password": "Temp1234"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/change-password",
                json={"current_password": "Temp1234", "new_password": "ClaveValida2026", "confirm_password": "OtraClave2026"},
            ).status_code,
            400,
        )

        # Cambio válido -> 200, desbloquea /api/panel y NO guarda contraseña en texto plano en audit_log
        secret_new_pwd = "ClavePersonal2026!"
        r_ok_cp = self.client.post(
            "/api/auth/change-password",
            json={"current_password": "Temp1234", "new_password": secret_new_pwd, "confirm_password": secret_new_pwd},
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
                "temp_password": "Temp5678",
                "must_change_password": True,
                "password": kevin_pwd,
                "reason": "Reset de prueba E2E",
            },
        )
        self.assertEqual(r_rst.status_code, 200)
        self.assertTrue(r_rst.get_json()["must_change_password"])
        r_relogin = self._login("nuevo.almacen@grupoanipa.com", "Temp5678")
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

        # Verificar sintaxis JS con node --check en los 13 archivos (10 base + tour.js + analisis_inventario.js + sesion_compra.js)
        node_path = shutil.which("node")
        self.assertIsNotNone(node_path, "node debe estar disponible para validar sintaxis JS")
        js_files = sorted((PANEL_ROOT / "static" / "js").rglob("*.js"))
        self.assertEqual(len(js_files), 13)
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
        self.assertIn("overflow-wrap: break-word", css_txt)
        self.assertIn("word-break: normal", css_txt)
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

    def test_paso2_complemento_11dic_eight_cases_api_contracts_and_rbac_d3(self) -> None:
        """Valida los 8 casos de Complemento 11 dic.pdf Sec. 5, contratos API/UI Paso 2 y sanitización D3 JSON + Excel."""
        from connectors.live_sync import bootstrap_structural_data
        from connectors.paso2_readonly import (
            ALLOWED_PASO2_READONLY,
            compute_paso2_sale_line_metrics,
            load_sales_from_paso2,
        )
        from db import init_db, now_iso, today_iso
        from engines.pipeline import recompute_all
        from security import hash_password

        self.assertTrue(ALLOWED_PASO2_READONLY)

        # ------------------------------------------------------------------
        # Caso 6: Vendidos=3.3, Precio=2,064.10, Desceunto=1,459.53 -> list_price_unit=2,085.01 y descuento 70%
        # ------------------------------------------------------------------
        m6 = compute_paso2_sale_line_metrics(3.3, 2064.10, 900.0, 1459.53, 0.70)
        self.assertAlmostEqual(round(m6["list_price_unit"], 2), 2085.01, places=2)
        self.assertAlmostEqual(m6["discount_pct"], 70.0, places=2)
        self.assertEqual(m6["discount_valid"], 1)
        self.assertEqual(m6["margin_valid"], 1)

        # Caso 7 (unit): Porcentaje negativo y > 90% -> discount_valid = 0; Costo <= 1 -> margin_valid = 0
        m7_neg = compute_paso2_sale_line_metrics(1, 5000.0, 2000.0, -500.0, -0.15)
        self.assertEqual(m7_neg["discount_valid"], 0)
        self.assertEqual(m7_neg["discount_pct"], 0.0)
        m7_hi = compute_paso2_sale_line_metrics(1, 5000.0, 0.5, 4800.0, 0.95)
        self.assertEqual(m7_hi["discount_valid"], 0)
        self.assertEqual(m7_hi["margin_valid"], 0)

        # ------------------------------------------------------------------
        # BD aislada para Casos 1, 2, 3, 4, 5, 7 (E2E en motores + API + Excel + RBAC D3)
        # ------------------------------------------------------------------
        p2_db = os.path.join(self.tmp_dir, "paso2_cases.db")
        init_db(p2_db)
        today_dt = date.fromisoformat(today_iso())
        d_45 = (today_dt - timedelta(days=45)).isoformat()
        d_70 = (today_dt - timedelta(days=70)).isoformat()
        d_80 = (today_dt - timedelta(days=80)).isoformat()
        d_20 = (today_dt - timedelta(days=20)).isoformat()
        ts = now_iso()

        conn = get_connection(p2_db)
        try:
            loc_ids = bootstrap_structural_data(conn)
            # Usuarios de prueba: Kevin (owner), direccion, compras, comercial, almacen, gerente_tienda (PC), asesor_ventas
            for uname, fname, role, sid in (
                ("kevin.reyna@creatamuebles.com", "Kevin Reyna", "administrador", None),
                ("direccion", "Dirección", "direccion", None),
                ("compras", "Compras", "compras", None),
                ("comercial", "Comercial", "gerente_comercial", None),
                ("almacen", "Almacén", "almacen", None),
                ("tienda_pc", "Gerente PC", "gerente_tienda", 1),
                ("asesor", "Asesor", "asesor_ventas", 1),
            ):
                conn.execute(
                    """
                    INSERT INTO users (username, full_name, email, role, store_id, password_hash, active, must_change_password, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?)
                    """,
                    (uname, fname, uname, role, sid, hash_password("Pass#2026"), ts),
                )

            # Proveedor OK y Proveedor Pendiente (NULL-safe)
            sup_ok_id = int(
                conn.execute(
                    """
                    INSERT INTO suppliers (
                        code, name, supplier_type, origin, currency,
                        payment_advance_pct, payment_delivery_pct, payment_credit_pct,
                        credit_days, payment_trigger_event, credit_event_label,
                        freight_pct, freight_days, freight_certified, conditions_status, active, created_at
                    ) VALUES ('SUP_OK', 'Proveedor OK', 'Producto', 'nacional', 'MXN', 50, 50, 0, 0, 'recepcion', 'Recibida en CEDIS', 13.0, 10, 0, 'OK', 1, ?)
                    """,
                    (ts,),
                ).lastrowid
            )
            sup_pend_id = int(
                conn.execute(
                    """
                    INSERT INTO suppliers (
                        code, name, supplier_type, origin, currency, conditions_status, active, created_at
                    ) VALUES ('SUP_PEND', 'KUDU TEST', 'Producto', NULL, NULL, 'Pendiente', 1, ?)
                    """,
                    (ts,),
                ).lastrowid
            )
            tc_id = int(
                conn.execute(
                    "INSERT INTO top_subcategories (name, category, top_size, auto_proposed_size, updated_at) VALUES ('Sofás', 'Salas', 4, 4, ?)",
                    (ts,),
                ).lastrowid
            )
            # Capacidad holgada en PC (store_id=1) para Salas
            conn.execute(
                "UPDATE store_capacities SET capacity_pieces = 30 WHERE store_id = 1 AND category = 'Salas'"
            )

            def _ins_prod(sku, name, status, sup_id, *, is_top_manual=None, last_exit=None, first_recv=None, cost=5000.0, lp=15000.0):
                return int(
                    conn.execute(
                        """
                        INSERT INTO products (
                            sku, name, dimensions, category, catalog_subcategory, top_subcategory_id,
                            model_name, supplier_id, cost, list_price, cbm, production_days,
                            status, allowed_formats_json, allowed_cities_json, is_top_manual,
                            characteristics_json, created_at, current_discount_pct, onboarding_approved,
                            certified_fields_json, archived, first_received_date, last_floor_exit_date
                        ) VALUES (?, ?, '200 x 90 x 80 cm', 'Salas', 'Sofá', ?, ?, ?, ?, ?, 1.5, 20, ?, '["Creata"]', '["Todas"]', ?, '[]', ?, 0.0, 1, '{"cost":true,"list_price":true,"cbm":true,"production_days":true,"status":true}', 0, ?, ?)
                        """,
                        (sku, name, tc_id, sku, sup_id, cost, lp, status, is_top_manual, ts, first_recv, last_exit),
                    ).lastrowid
                )

            # Caso 1 & 2: 10 pzas CEDIS, 0 piso, última salida hace 45d (y 1 pza en bodega PC para probar move-floor)
            pid_c1 = _ins_prod("CASO1-45D", "Sofá Caso 1 (45d)", "Complemento", sup_ok_id, last_exit=d_45)
            # Caso 3: Recibido hace 70d, nunca en piso (Rojo, Nunca exhibido, botón Exhibir)
            pid_c3 = _ins_prod("CASO3-70D", "Sofá Caso 3 (70d)", "Complemento", sup_ok_id, first_recv=d_70)
            # Caso 4: Bajo pedido sin piezas en piso (no muestra contador)
            pid_c4 = _ins_prod("CASO4-BP", "Sofá Bajo Pedido", "Bajo pedido", sup_ok_id, first_recv=d_80)
            # Caso 5: Top obligatoria, Maestra obligatoria, Permitido 80d, Permitido 20d
            pid_top = _ins_prod("CASO5-TOP", "Sofá Top Obligatorio", "Maestra", sup_ok_id, is_top_manual=1, first_recv=d_20)
            pid_mae = _ins_prod("CASO5-MAE", "Sofá Maestra Obligatoria", "Maestra", sup_ok_id, first_recv=d_20)
            pid_p80 = _ins_prod("CASO5-P80", "Sofá Permitido 80d", "Complemento", sup_ok_id, first_recv=d_80)
            pid_p20 = _ins_prod("CASO5-P20", "Sofá Permitido 20d", "Complemento", sup_ok_id, first_recv=d_20)
            # Producto en piso (para poder enviar solicitud de intercambio Sale->Entra)
            pid_floor = _ins_prod("FLOOR-OUT", "Sofá En Piso PC", "Complemento", sup_pend_id, cost=5000.0, lp=15000.0)

            cedis_loc = loc_ids["CEDIS"]
            pc_floor = loc_ids["PC_PISO"]
            pc_bod = loc_ids["PC_BOD"]
            rep_loc = loc_ids["REPARACIONES"]

            # Producto solo en Reparaciones (no debe contar en sin exhibir)
            pid_rep = _ins_prod("CASO4-REP", "Sofá Solo Reparaciones", "Complemento", sup_ok_id, first_recv=d_80)

            for pid, loc, qty in (
                (pid_c1, cedis_loc, 10.0),
                (pid_c1, pc_bod, 1.0),
                (pid_c3, cedis_loc, 6.0),
                (pid_c4, cedis_loc, 5.0),
                (pid_top, cedis_loc, 4.0),
                (pid_mae, cedis_loc, 4.0),
                (pid_p80, cedis_loc, 4.0),
                (pid_p20, cedis_loc, 4.0),
                (pid_floor, pc_floor, 1.0),
                (pid_rep, rep_loc, 3.0),
            ):
                conn.execute(
                    "INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at) VALUES (?, ?, ?, 0, ?)",
                    (pid, loc, qty, ts),
                )

            # Evento de piso para historial en Ficha
            conn.execute(
                """
                INSERT INTO floor_display_events (product_id, store_id, event_type, event_date, qty_after, notes, source, created_at)
                VALUES (?, 1, 'salida_piso', ?, 0, 'Retirado hace 45 días', 'test', ?)
                """,
                (pid_c1, d_45, ts),
            )

            # Caso 7: ventas en sales_history con descuento válido (20% y 40%), un Porcentaje negativo (discount_valid=0) y una venta bajo costo
            m1_dt = (today_dt - timedelta(days=90)).isoformat()
            m2_dt = (today_dt - timedelta(days=30)).isoformat()
            sales_seed = [
                # Válida 20% hace 3 meses
                (m1_dt, "F-VAL-1", pid_c1, "CASO1-45D", 1, 2.0, 12000.0, 15000.0, 20.0, 0, 3000.0, 1, 1, 0, 5000.0, 24000.0, 10000.0, "Entregado", "Venta", "CREATA PUERTO CANCUN", m1_dt, 1, "Tienda", 0, 0, None, "paso2_ventas"),
                # Válida 40% hace 1 mes (cambio precio de lista a 16000 para historical_list_prices)
                (m2_dt, "F-VAL-2", pid_c1, "CASO1-45D", 1, 4.0, 9600.0, 16000.0, 40.0, 0, 6400.0, 1, 1, 0, 5000.0, 38400.0, 20000.0, "Entregado", "Venta", "CREATA PUERTO CANCUN", m2_dt, 1, "Tienda", 0, 0, None, "paso2_ventas"),
                # Caso 7: Porcentaje negativo -> discount_valid = 0 (NO debe distorsionar promedio ni distribución)
                (m2_dt, "F-NEG-3", pid_c1, "CASO1-45D", 1, 5.0, 18000.0, 15000.0, 0.0, 0, -3000.0, 0, 1, 0, 5000.0, 90000.0, 25000.0, "Entregado", "Venta", "CREATA PUERTO CANCUN", m2_dt, 1, "Tienda", 0, 0, None, "paso2_ventas"),
                # Partida vendida bajo costo (sold_below_cost = 1, margin_valid = 1)
                (m2_dt, "F-BC-4", pid_c3, "CASO3-70D", 1, 1.0, 4000.0, 15000.0, 73.33, 0, 11000.0, 1, 1, 1, 5000.0, 4000.0, 5000.0, "Entregado", "Venta", "CREATA PUERTO CANCUN", m2_dt, 1, "Tienda", 0, 0, None, "paso2_ventas"),
            ]
            conn.executemany(
                """
                INSERT INTO sales_history (
                    sale_date, folio, product_id, sku, store_id, units,
                    net_price_unit, list_price_unit, discount_pct, discount_estimated,
                    discount_amount_unit, discount_valid, margin_valid, sold_below_cost,
                    unit_cost, line_total_price, line_total_cost, order_status, order_type,
                    branch_name, delivery_date, price_includes_iva, channel, is_special_order,
                    is_return, peak_id, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                sales_seed,
            )
            # Paso 2 Complemento 11 dic asume bodega PC confiable para distinguir bodega de piso en CASO1-45D
            from db import set_param_value
            from engines import ensure_engine_parameters
            ensure_engine_parameters(conn)
            set_param_value(conn, "store_warehouse_reliable_by_store", {"PC": True, "COL": False, "PLA": False, "CC": False}, updated_by="test")
            conn.commit()
            recompute_all(conn, write_cache=True, include_heavy_detail=False)
        finally:
            conn.close()

        p2_app = create_app(
            db_path=p2_db,
            seed=False,
            run_initial_pipeline=False,
            sync_photos_async=False,
            testing=True,
        )
        pc = p2_app.test_client()

        def _p2_login(u: str):
            pc.post("/api/auth/logout")
            r = pc.post("/api/auth/login", json={"username": u, "password": "Pass#2026"})
            self.assertEqual(r.status_code, 200, f"Login falló para {u}: {r.get_data(as_text=True)}")

        # Asesor de ventas bloqueado 403
        self.assertEqual(pc.post("/api/auth/login", json={"username": "asesor", "password": "Pass#2026"}).status_code, 403)

        _p2_login("direccion")

        # Verificar Casos 1, 3, 4 y vista "Sin exhibir" (unexhibited_only=1 + orden DESC con None al final)
        r_all = pc.get("/api/panel?sort_by=days_without_display&sort_dir=desc")
        self.assertEqual(r_all.status_code, 200)
        rows_all = r_all.get_json()["rows"]
        by_sku = {r["sku"]: r for r in rows_all}

        # Caso 1: 45 días, ámbar, "Dejó de exhibirse"
        r_c1 = by_sku["CASO1-45D"]
        self.assertEqual(r_c1["days_without_display"], 45)
        self.assertEqual(r_c1["unexhibited_color"], "ámbar")
        self.assertEqual(r_c1["unexhibited_variant"], "Dejó de exhibirse")
        self.assertTrue(r_c1.get("unexhibited_applies"))

        # Caso 7: descuento promedio de CASO1-45D solo usa las 2 partidas válidas (2u@20% + 4u@40% -> 33.3%), ignorando la negativa (5u@0%)
        self.assertAlmostEqual(r_c1["avg_discount_6m"], 33.3, delta=0.2)

        # Caso 3: 70 días, rojo, "Nunca exhibido", acción "Exhibir"
        r_c3 = by_sku["CASO3-70D"]
        self.assertEqual(r_c3["days_without_display"], 70)
        self.assertEqual(r_c3["unexhibited_color"], "rojo")
        self.assertEqual(r_c3["unexhibited_variant"], "Nunca exhibido")
        self.assertEqual(r_c3["unexhibited_action"], "Exhibir")
        self.assertTrue(r_c3.get("unexhibited_applies"))

        # Caso 4: Bajo pedido y solo Reparaciones -> None (no muestran contador)
        self.assertIsNone(by_sku["CASO4-BP"]["days_without_display"])
        self.assertIsNone(by_sku["CASO4-REP"]["days_without_display"])
        # Producto en piso -> contador en 0 y unexhibited_applies == False
        self.assertEqual(by_sku["FLOOR-OUT"]["days_without_display"], 0)
        self.assertFalse(by_sku["FLOOR-OUT"].get("unexhibited_applies"))

        # Orden DESC con None al final
        non_null_vals = [r["days_without_display"] for r in rows_all if r["days_without_display"] is not None]
        self.assertEqual(non_null_vals, sorted(non_null_vals, reverse=True))
        self.assertIsNone(rows_all[-1]["days_without_display"])

        # Vista "Sin exhibir" incluye Caso 1 y Caso 3, y EXCLUYE Bajo pedido, Reparaciones Y producto EN PISO
        r_unex = pc.get("/api/panel?unexhibited_only=1&sort_by=days_without_display&sort_dir=desc")
        self.assertEqual(r_unex.status_code, 200)
        unex_skus = [r["sku"] for r in r_unex.get_json()["rows"]]
        self.assertIn("CASO1-45D", unex_skus)
        self.assertIn("CASO3-70D", unex_skus)
        self.assertNotIn("CASO4-BP", unex_skus)
        self.assertNotIn("CASO4-REP", unex_skus)
        self.assertNotIn("FLOOR-OUT", unex_skus)

        # Botón "Exhibir": GET /api/products/<id>/exhibir-options
        r_exh_opt = pc.get(f"/api/products/{pid_c3}/exhibir-options")
        self.assertEqual(r_exh_opt.status_code, 200)
        exh_opt = r_exh_opt.get_json()
        self.assertEqual(exh_opt["days_without_display"], 70)
        self.assertEqual(exh_opt["unexhibited_variant"], "Nunca exhibido")
        self.assertGreater(len(exh_opt["eligible_stores"]), 0)
        self.assertIn("obligation", exh_opt["eligible_stores"][0])
        self.assertIn("free_slots", exh_opt["eligible_stores"][0])

        # GET /api/inicio y alias GET /api/home
        for home_url in ("/api/inicio", "/api/home"):
            r_hm = pc.get(home_url)
            self.assertEqual(r_hm.status_code, 200)
            hm = r_hm.get_json()
            self.assertGreaterEqual(hm["unexhibited_60d_count"], 2)  # CASO3-70D y CASO5-P80
            self.assertGreater(hm["unexhibited_60d_cost_mxn"], 0)
            self.assertEqual(hm["unexhibited_red_days"], 60)

        # Ficha de producto: floor_display_events, historical_list_prices.series, márgenes reales y estimación
        r_det = pc.get(f"/api/products/{pid_c1}")
        self.assertEqual(r_det.status_code, 200)
        det = r_det.get_json()
        self.assertGreaterEqual(len(det["floor_display_events"]), 1)
        self.assertIsInstance(det["historical_list_prices"], dict)
        self.assertGreaterEqual(len(det["historical_list_prices"]["series"]), 2)
        self.assertTrue(det["historical_list_prices"]["changed"])
        self.assertIn("real_margin_after_discount_pct", det["product"])
        self.assertIn("real_margin_landed_pct", det["product"])
        self.assertTrue(det["product"]["price_sensitivity_is_estimate"])

        # Análisis: contrato exacto de discount_distribution, below_cost_sales y sensibilidad estimación
        r_an = pc.get("/api/analytics")
        self.assertEqual(r_an.status_code, 200)
        an_reps = r_an.get_json()["reports"]
        dist = an_reps["efecto_descuento"]["discount_distribution"]
        self.assertIn("weighted_avg_discount_pct", dist)
        for ov_k in ("sin_descuento_pct", "hasta_25_pct", "entre_25_y_35_pct", "desde_35_pct"):
            self.assertIn(ov_k, dist["overall"])
        bc_sales = an_reps["rentabilidad_gmroi"]["below_cost_sales"]
        self.assertGreaterEqual(bc_sales["total_lines"], 1)
        self.assertIn("lines_12m", bc_sales["items"][0])
        self.assertIn("units_12m", bc_sales["items"][0])
        self.assertIn("loss_mxn_12m", bc_sales["items"][0])
        self.assertTrue(an_reps["sensibilidad_precio"]["has_estimated_sensitivity"])

        # Caso 5: Lista "Entra" en GET /api/stores -> Top obligatoria > Maestra obligatoria > Permitido 80d > Permitido 20d
        r_st = pc.get("/api/stores?store_id=1")
        self.assertEqual(r_st.status_code, 200)
        st_data = r_st.get_json()
        sug_in_skus = [x["sku"] for x in st_data["suggested_in"]]
        self.assertIn("CASO5-TOP", sug_in_skus)
        self.assertIn("CASO5-MAE", sug_in_skus)
        self.assertIn("CASO5-P80", sug_in_skus)
        self.assertIn("CASO5-P20", sug_in_skus)
        self.assertLess(sug_in_skus.index("CASO5-TOP"), sug_in_skus.index("CASO5-MAE"))
        self.assertLess(sug_in_skus.index("CASO5-MAE"), sug_in_skus.index("CASO5-P80"))
        self.assertLess(sug_in_skus.index("CASO5-P80"), sug_in_skus.index("CASO5-P20"))
        self.assertGreaterEqual(st_data["unattended_red_unexhibited_count"], 2)
        self.assertGreaterEqual(len(st_data["store_bodega_unexhibited"]), 1)

        # Solicitud de intercambio (gerente_tienda envía, comercial aprueba) devuelve unattended_red_unexhibited_count
        _p2_login("tienda_pc")
        r_sub_ex = pc.post(
            "/api/exchanges/submit",
            json={"store_id": 1, "out_product_id": pid_floor, "in_product_id": pid_p20, "reason": "Rotación Caso 5"},
        )
        self.assertEqual(r_sub_ex.status_code, 201)
        self.assertGreaterEqual(r_sub_ex.get_json()["unattended_red_unexhibited_count"], 2)
        ex_id = r_sub_ex.get_json()["id"]
        _p2_login("comercial")
        r_app_ex = pc.post(
            f"/api/exchanges/{ex_id}/approve",
            json={"decision": "aprobar", "password": "Pass#2026", "reason": "Aprobado prueba Paso 2"},
        )
        self.assertEqual(r_app_ex.status_code, 200)
        self.assertGreaterEqual(r_app_ex.get_json()["unattended_red_unexhibited_count"], 2)

        # Caso 2: El mismo producto (CASO1-45D) entra a piso en PC (gerente_tienda) -> contador en 0 y FUERA de vista "Sin exhibir"
        _p2_login("tienda_pc")
        r_mv = pc.post(
            "/api/stores/move-floor",
            json={"product_id": pid_c1, "store_id": 1, "action": "poner_en_piso", "qty": 1, "reason": "Entrada a piso Caso 2"},
        )
        self.assertEqual(r_mv.status_code, 200)
        _p2_login("direccion")
        r_after = pc.get("/api/panel")
        by_sku_after = {r["sku"]: r for r in r_after.get_json()["rows"]}
        self.assertEqual(by_sku_after["CASO1-45D"]["days_without_display"], 0)
        self.assertFalse(by_sku_after["CASO1-45D"].get("unexhibited_applies"))
        unex_skus_after = [r["sku"] for r in pc.get("/api/panel?unexhibited_only=1").get_json()["rows"]]
        self.assertNotIn("CASO1-45D", unex_skus_after)

        # Proveedores /api/config/suppliers: direccion, compras y Kevin (is_system_owner) pueden editar; almacen/comercial/tienda -> 403
        for editor in ("direccion", "compras", "kevin.reyna@creatamuebles.com"):
            _p2_login(editor)
            rg = pc.get("/api/config/suppliers")
            self.assertEqual(rg.status_code, 200)
            self.assertTrue(rg.get_json()["can_edit"], f"{editor} debe poder editar proveedores")
            rp = pc.post(
                "/api/config/suppliers",
                json={
                    "id": sup_pend_id,
                    "conditions_status": "Pendiente",
                    "notes": f"Editado por {editor}",
                    "password": "Pass#2026",
                    "reason": "Revisión proveedor pendiente",
                },
            )
            self.assertEqual(rp.status_code, 200, f"{editor} falló POST /api/config/suppliers: {rp.get_data(as_text=True)}")
            self.assertIsNone(rp.get_json()["supplier"]["payment_advance_pct"])

        for non_editor in ("comercial", "almacen"):
            _p2_login(non_editor)
            self.assertEqual(
                pc.post(
                    "/api/config/suppliers",
                    json={"id": sup_pend_id, "conditions_status": "Pendiente", "password": "Pass#2026", "reason": "No autorizado"},
                ).status_code,
                403,
            )

        # Sanitización estricta D3 para gerente_tienda (JSON + Excel: 0 costos, márgenes ni dinero detenido)
        _p2_login("tienda_pc")
        gt_forbidden = ("cost", "costo", "margin", "margen", "budget", "presupuesto", "money_stopped", "dinero detenido", "below_cost")

        def _assert_gt_clean(obj, loc="$"):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    kl = str(k).lower()
                    for tok in gt_forbidden:
                        self.assertNotIn(tok, kl, f"Fuga D3 '{k}' en {loc}")
                    _assert_gt_clean(v, f"{loc}.{k}")
            elif isinstance(obj, list):
                for idx_i, it in enumerate(obj):
                    _assert_gt_clean(it, f"{loc}[{idx_i}]")

        for gt_url in (
            "/api/inicio",
            "/api/home",
            "/api/panel",
            f"/api/products/{pid_c3}",
            f"/api/products/{pid_c3}/exhibir-options",
            "/api/stores?store_id=1",
        ):
            r_gt = pc.get(gt_url)
            self.assertEqual(r_gt.status_code, 200, f"gerente_tienda falló GET {gt_url}")
            _assert_gt_clean(r_gt.get_json(), gt_url)

        r_xlsx = pc.get("/api/export/excel?include_photos=0")
        self.assertEqual(r_xlsx.status_code, 200)
        wb_gt = openpyxl.load_workbook(io.BytesIO(r_xlsx.data))
        headers_gt = [str(cell.value or "") for cell in wb_gt.active[1]]
        self.assertIn("Días en almacén sin exhibirse", headers_gt)
        for h in headers_gt:
            hl = h.lower()
            for tok in ("dinero detenido", "costo", "margen", "markup"):
                self.assertNotIn(tok, hl, f"Columna prohibida '{h}' en Excel de gerente_tienda")

        _p2_login("direccion")
        r_xlsx_dir = pc.get("/api/export/excel?include_photos=0")
        self.assertEqual(r_xlsx_dir.status_code, 200)
        wb_dir = openpyxl.load_workbook(io.BytesIO(r_xlsx_dir.data))
        headers_dir = [str(cell.value or "") for cell in wb_dir.active[1]]
        self.assertIn("Días en almacén sin exhibirse", headers_dir)
        self.assertIn("Dinero detenido sin exhibir (sin IVA)", headers_dir)

        # ------------------------------------------------------------------
        # Caso 8: Exclusión de bodegas administrativas y suma de Precio ($420.6M -> $391.1M)
        # ------------------------------------------------------------------
        # 8a. Prueba determinista con XLSX temporal que cubre "TRANSITO TIENDAS " (con espacio), sin clave y PII
        tmp_sales_xlsx = Path(self.tmp_dir) / "paso2_sales_case8.xlsx"
        wb_s = openpyxl.Workbook()
        ws_s = wb_s.active
        ws_s.append([
            "Clave", "Nombre", "Categoria", "Modelo", "Proveedor", "Vendidos",
            "Precio", "Costo", "Desceunto", "Porcentaje", "Estatus", "TipoOrden",
            "Sucursal", "Fecha", "FechaEntrega", "FolioVenta", "SKU", "NombreCliente", "Correo",
        ])
        ws_s.append(["CASO8-TELA", "Tela Lino", "Telas", "LINO", "Proveedor OK", 3.3, 2064.10, 900.0, 1459.53, 0.70, "Entregado", "Venta", "CREATA PUERTO CANCUN", "2026-06-10", "2026-06-15", "FOL-801", "", "Cliente Secreto", "secreto@ejemplo.com"])
        ws_s.append(["CASO8-NEG", "Silla Neg", "Comedores", "SILLA", "Proveedor OK", 1, 5000.0, 2000.0, -500.0, -0.10, "Entregado", "Venta", "CREATA LIVING COLOSIO", "2026-06-11", "2026-06-16", "FOL-802", "", "Otro Cliente", "otro@ejemplo.com"])
        ws_s.append(["CASO8-ADM", "Tránsito", "Salas", "TR", "Proveedor OK", 1, 10000.0, 4000.0, 0.0, 0.0, "Entregado", "Venta", "TRANSITO TIENDAS ", "2026-06-12", "2026-06-16", "FOL-803", "", "", ""])
        ws_s.append(["", "Sin Clave", "Salas", "", "Proveedor OK", 1, 1500.0, 500.0, 0.0, 0.0, "Entregado", "Venta", "CREATA PUERTO CANCUN", "2026-06-12", "2026-06-16", "FOL-804", "", "", ""])
        wb_s.save(tmp_sales_xlsx)

        c8_db = os.path.join(self.tmp_dir, "paso2_case8.db")
        init_db(c8_db)
        c8_conn = get_connection(c8_db)
        try:
            bootstrap_structural_data(c8_conn)
            c8_conn.commit()
            s8_res = load_sales_from_paso2(c8_conn, source_path=tmp_sales_xlsx)
            self.assertEqual(s8_res["raw_rows"], 4)
            self.assertEqual(s8_res["excluded_admin_rows"], 1)
            self.assertEqual(s8_res["excluded_no_clave"], 1)
            self.assertEqual(s8_res["loaded_rows"], 2)
            self.assertAlmostEqual(s8_res["raw_sum_precio"], 18564.10, places=2)
            self.assertAlmostEqual(s8_res["loaded_sum_precio"], 7064.10, places=2)
            self.assertEqual(s8_res["invalid_discount_rows"], 1)
            # Confirmar 0 PII almacenado en SQLite
            raw_db_bytes = Path(c8_db).read_bytes()
            self.assertNotIn(b"Cliente Secreto", raw_db_bytes)
            self.assertNotIn(b"secreto@ejemplo.com", raw_db_bytes)
        finally:
            c8_conn.close()

        # 8b. Auditoría directa sobre el archivo oficial de 38,226 partidas (si está presente en scratch)
        scratch_xlsx = Path(
            r"C:\Users\kevin\.gemini\antigravity\brain\262ba22d-6d0c-438c-9393-28d11adefe12\scratch\producto_precio_lista_descuento_creata.xlsx"
        )
        if scratch_xlsx.is_file():
            from connectors.paso2_readonly import EXCLUDED_ADMIN_BRANCHES, _norm_upper

            wb_real = openpyxl.load_workbook(scratch_xlsx, read_only=True, data_only=True)
            try:
                ws_real = wb_real.active
                hdr = [str(v or "").strip() for v in next(ws_real.iter_rows(min_row=1, max_row=1, values_only=True))]
                col_i = {h.lower(): idx for idx, h in enumerate(hdr)}
                i_clave = col_i["clave"]
                i_suc = col_i["sucursal"]
                i_precio = col_i["precio"]
                raw_cnt = excl_adm = excl_nocl = 0
                raw_sum = net_excl_adm_sum = loaded_sum = 0.0
                for row in ws_real.iter_rows(min_row=2, values_only=True):
                    if not any(x is not None and str(x).strip() != "" for x in row):
                        continue
                    raw_cnt += 1
                    pr = float(row[i_precio] or 0.0)
                    raw_sum += pr
                    suc_norm = _norm_upper(row[i_suc])
                    if suc_norm in EXCLUDED_ADMIN_BRANCHES:
                        excl_adm += 1
                        continue
                    net_excl_adm_sum += pr
                    if not str(row[i_clave] or "").strip():
                        excl_nocl += 1
                        continue
                    loaded_sum += pr
            finally:
                wb_real.close()
            self.assertEqual(raw_cnt, 38226)
            self.assertAlmostEqual(raw_sum, 420646565.91, delta=1.0)
            self.assertEqual(excl_adm, 4563)
            self.assertEqual(raw_cnt - excl_adm, 33663)
            self.assertAlmostEqual(net_excl_adm_sum, 391122888.19, delta=1.0)
            self.assertEqual(excl_nocl, 4)
            self.assertEqual(raw_cnt - excl_adm - excl_nocl, 33659)
            self.assertAlmostEqual(loaded_sum, 391118682.01, delta=1.0)


class TestCaptureFunctionsApi(unittest.TestCase):
    """Etapa 5: importar PEDIDO DE STOCK, validar capacidad, set modular y conteos de proveedores (BD temporal)."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="creata_capture_test_")
        self.db_path = os.path.join(self.tmp_dir, "test_capture.db")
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

    def _login(self, username: str) -> None:
        self.client.post("/api/auth/logout")
        resp = self.client.post("/api/auth/login", json={"username": username, "password": CREDS[username]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

    def _db(self):
        return get_connection(self.db_path)

    def _insert_product(self, sku: str, status: str = "Sin definir") -> int:
        from db import now_iso

        conn = self._db()
        try:
            sup_id = conn.execute("SELECT id FROM suppliers ORDER BY id LIMIT 1").fetchone()[0]
            cur = conn.execute(
                """
                INSERT INTO products (sku, name, category, model_name, supplier_id, status, created_at)
                VALUES (?, ?, 'Salas', ?, ?, ?, ?)
                """,
                (sku, f"Producto {sku}", f"Modelo {sku}", sup_id, status, now_iso()),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    @staticmethod
    def _xlsx_bytes(rows: list[list]) -> bytes:
        wb = openpyxl.Workbook()
        ws = wb.active
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def _post_import(self, content: bytes, filename: str, **fields):
        data = {"file": (io.BytesIO(content), filename)}
        data.update({k: v for k, v in fields.items() if v is not None})
        return self.client.post("/api/config/import-stock-order", data=data, content_type="multipart/form-data")

    # ------------------------------------------------------------------
    def test_import_stock_order_dry_run_apply_rbac_and_protections(self) -> None:
        from security import record_audit

        pid_emc = self._insert_product("ZZ-EMC")
        pid_t1 = self._insert_product("ZZ-T1")
        pid_nosigla = self._insert_product("ZZ-XXX")
        pid_edited = self._insert_product("ZZ-EDIT")
        pid_done = self._insert_product("ZZ-DONE", status="Maestra")
        conn = self._db()
        try:
            record_audit(
                conn,
                user={"id": None, "username": "maria.real", "role": "compras"},
                entity_type="product",
                entity_id=pid_edited,
                product_id=pid_edited,
                field_name="status",
                old_value="Sin definir",
                new_value="Sin definir",
                reason="Edición real previa",
            )
            conn.commit()
        finally:
            conn.close()

        content = self._xlsx_bytes(
            [
                ["PEDIDO DE STOCK"],
                ["Clave", "Descripción", "Modelo"],
                ["ZZ-EMC", "x", "EMC Alba"],
                ["zz-t1", "x", "T1 BUC Alba"],
                ["ZZ-XXX", "x", "Alba sin sigla"],
                ["ZZ-EDIT", "x", "EMA Beta"],
                ["ZZ-DONE", "x", "EMC Gamma"],
                ["ZZ-NOPE", "x", "EMC Nada"],
            ]
        )

        # 403 por rol (gerente comercial, almacén, gerente de tienda)
        for blocked in ("comercial", "almacen", "tienda_pc"):
            self._login(blocked)
            r = self._post_import(content, "pedido.xlsx", dry_run="1")
            self.assertEqual(r.status_code, 403, f"{blocked}: {r.get_data(as_text=True)}")

        # dry_run: compras puede, no escribe
        self._login("compras")
        r = self._post_import(content, "pedido.xlsx", dry_run="1")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["matched"], 5)
        self.assertEqual(body["would_update"], 2)
        self.assertEqual(body["unmatched_skus"], ["ZZ-NOPE"])
        self.assertEqual(body["by_status"], {"Maestra": 1, "Complemento": 1})
        self.assertEqual(body["unrecognized_count"], 1)
        self.assertEqual(body["unrecognized"][0]["sku"], "ZZ-XXX")
        self.assertEqual(body["skipped_user_edited"], 1)
        self.assertEqual(body["skipped_not_sin_definir"], 1)
        self.assertEqual({s["sku"] for s in body["sample"]}, {"ZZ-EMC", "ZZ-T1"})
        conn = self._db()
        try:
            n_audit_before = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            st = {r["sku"]: r["status"] for r in conn.execute("SELECT sku, status FROM products WHERE sku LIKE 'ZZ-%'")}
        finally:
            conn.close()
        self.assertEqual(st["ZZ-EMC"], "Sin definir")
        self.assertEqual(st["ZZ-T1"], "Sin definir")

        # apply sin contraseña correcta / sin motivo: no escribe
        r = self._post_import(content, "pedido.xlsx", dry_run="0", password="incorrecta", reason="Carga inicial")
        self.assertEqual(r.status_code, 401)
        r = self._post_import(content, "pedido.xlsx", dry_run="0", password=CREDS["compras"], reason="")
        self.assertEqual(r.status_code, 400)
        conn = self._db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], n_audit_before)
        finally:
            conn.close()

        # apply real
        r = self._post_import(content, "pedido.xlsx", dry_run="0", password=CREDS["compras"], reason="Carga inicial")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["updated"], 2)
        conn = self._db()
        try:
            rows = {r["sku"]: dict(r) for r in conn.execute("SELECT * FROM products WHERE sku LIKE 'ZZ-%'")}
            self.assertEqual(rows["ZZ-EMC"]["status"], "Maestra")
            self.assertEqual(rows["ZZ-EMC"]["allowed_formats_json"], '["Creata"]')
            self.assertEqual(rows["ZZ-T1"]["status"], "Complemento")
            self.assertEqual(rows["ZZ-T1"]["is_top_manual"], 1)
            self.assertEqual(rows["ZZ-XXX"]["status"], "Sin definir")
            self.assertEqual(rows["ZZ-EDIT"]["status"], "Sin definir")
            self.assertEqual(rows["ZZ-DONE"]["status"], "Maestra")
            audit = conn.execute(
                "SELECT field_name, username, reason, batch_group_id FROM audit_log WHERE product_id = ? ORDER BY id",
                (pid_emc,),
            ).fetchall()
            self.assertTrue(any(a["field_name"] == "status" and a["username"] == "compras" for a in audit))
            self.assertTrue(all("Carga inicial" in a["reason"] and a["batch_group_id"] for a in audit))
            in_cache = conn.execute("SELECT COUNT(*) FROM panel_cache WHERE product_id = ?", (pid_emc,)).fetchone()[0]
            self.assertEqual(in_cache, 1)
        finally:
            conn.close()

        # CSV con ; : ya no hay nada que cambiar
        csv_bytes = "Clave;Modelo\nZZ-EMC;EMC Alba\nZZ-T1;T1 BUC Alba\n".encode("utf-8")
        self._login("direccion")
        r = self._post_import(csv_bytes, "pedido.csv", dry_run="1")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["would_update"], 0)
        self.assertEqual(r.get_json()["matched"], 2)

        # extensión inválida / sin columnas
        r = self._post_import(b"abc", "pedido.txt", dry_run="1")
        self.assertEqual(r.status_code, 400)
        r = self._post_import(self._xlsx_bytes([["A", "B"], [1, 2]]), "pedido.xlsx", dry_run="1")
        self.assertEqual(r.status_code, 400)
        _ = (pid_t1, pid_nosigla, pid_done)

    # ------------------------------------------------------------------
    def test_store_capacity_validation_rbac_audit_and_migration(self) -> None:
        conn = self._db()
        try:
            store_ids = {r["code"]: int(r["id"]) for r in conn.execute("SELECT id, code FROM stores")}
            cap = conn.execute(
                "SELECT category, capacity_pieces FROM store_capacities WHERE store_id = ? ORDER BY category LIMIT 1",
                (store_ids["PC"],),
            ).fetchone()
            cap_col = conn.execute(
                "SELECT category FROM store_capacities WHERE store_id = ? ORDER BY category LIMIT 1",
                (store_ids["COL"],),
            ).fetchone()
            cols = {r[1] for r in conn.execute("PRAGMA table_info(store_capacities)").fetchall()}
        finally:
            conn.close()
        self.assertTrue({"validated_by", "validated_at"} <= cols)
        category, old_cap = cap["category"], int(cap["capacity_pieces"])

        # GET /api/stores incluye capacidades con validated_by / validated_at (sin validar al inicio)
        self._login("direccion")
        stores = self.client.get(f"/api/stores?store_id={store_ids['PC']}").get_json()
        sel = next(s for s in stores["stores"] if s["id"] == store_ids["PC"])
        item = next(c for c in sel["capacities"] if c["category"] == category)
        self.assertIsNone(item["validated_by"])
        self.assertIsNone(item["validated_at"])
        self.assertGreaterEqual(sel["capacities_pending"], 1)

        # gerente_tienda de OTRA tienda -> 403; roles sin permiso -> 403
        self._login("tienda_col")
        r = self.client.post(
            "/api/stores/capacity/validate", json={"store_id": store_ids["PC"], "category": category}
        )
        self.assertEqual(r.status_code, 403, r.get_data(as_text=True))
        for blocked in ("compras", "almacen"):
            self._login(blocked)
            r = self.client.post(
                "/api/stores/capacity/validate", json={"store_id": store_ids["PC"], "category": category}
            )
            self.assertEqual(r.status_code, 403, f"{blocked}: {r.get_data(as_text=True)}")

        # gerente_tienda en su tienda, sin cambiar el número: valida sin contraseña
        self._login("tienda_pc")
        r = self.client.post(
            "/api/stores/capacity/validate", json={"store_id": store_ids["PC"], "category": category}
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertFalse(r.get_json()["changed"])
        self.assertEqual(r.get_json()["validated_by"], "tienda_pc")
        # cambiar el número sin contraseña/motivo -> rechazado
        r = self.client.post(
            "/api/stores/capacity/validate",
            json={"store_id": store_ids["PC"], "category": category, "capacity_pieces": old_cap + 5},
        )
        self.assertEqual(r.status_code, 401)
        r = self.client.post(
            "/api/stores/capacity/validate",
            json={
                "store_id": store_ids["PC"],
                "category": category,
                "capacity_pieces": old_cap + 5,
                "password": CREDS["tienda_pc"],
                "reason": "",
            },
        )
        self.assertEqual(r.status_code, 400)
        r = self.client.post(
            "/api/stores/capacity/validate",
            json={
                "store_id": store_ids["PC"],
                "category": category,
                "capacity_pieces": old_cap + 5,
                "password": CREDS["tienda_pc"],
                "reason": "Medición en piso",
            },
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()["changed"])
        self.assertEqual(r.get_json()["capacity_pieces"], old_cap + 5)
        conn = self._db()
        try:
            audit = conn.execute(
                "SELECT field_name, old_value, new_value, reason, username FROM audit_log "
                "WHERE entity_type = 'store_capacity' AND field_name = 'capacity_pieces'"
            ).fetchall()
            row = conn.execute(
                "SELECT capacity_pieces, validated_by, validated_at FROM store_capacities WHERE store_id = ? AND category = ?",
                (store_ids["PC"], category),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(len(audit), 1)
        self.assertEqual((audit[0]["old_value"], audit[0]["new_value"]), (str(old_cap), str(old_cap + 5)))
        self.assertIn("Medición en piso", audit[0]["reason"])
        self.assertEqual(row["capacity_pieces"], old_cap + 5)
        self.assertEqual(row["validated_by"], "tienda_pc")
        self.assertTrue(row["validated_at"])

        # gerente_tienda ve la capacidad validada en /api/stores (solo su tienda)
        stores = self.client.get("/api/stores").get_json()
        self.assertEqual([s["id"] for s in stores["stores"]], [store_ids["PC"]])
        item = next(c for c in stores["stores"][0]["capacities"] if c["category"] == category)
        self.assertEqual(item["validated_by"], "tienda_pc")
        self.assertEqual(item["capacity_pieces"], old_cap + 5)

        # gerente_comercial y direccion pueden en cualquier tienda
        for uname in ("comercial", "direccion"):
            self._login(uname)
            r = self.client.post(
                "/api/stores/capacity/validate", json={"store_id": store_ids["COL"], "category": cap_col["category"]}
            )
            self.assertEqual(r.status_code, 200, f"{uname}: {r.get_data(as_text=True)}")

        # categoría inexistente -> 404
        r = self.client.post("/api/stores/capacity/validate", json={"store_id": store_ids["COL"], "category": "No existe"})
        self.assertEqual(r.status_code, 404)

    def test_store_capacities_migration_is_idempotent_and_keeps_rows(self) -> None:
        from db import _migrate_store_capacities_validation

        old_db = os.path.join(self.tmp_dir, "old_caps.db")
        raw = sqlite3.connect(old_db)
        raw.execute(
            "CREATE TABLE store_capacities (id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL, "
            "category TEXT NOT NULL, capacity_pieces INTEGER NOT NULL DEFAULT 0, updated_by TEXT, "
            "updated_at TEXT NOT NULL, UNIQUE(store_id, category))"
        )
        raw.execute("INSERT INTO store_capacities (store_id, category, capacity_pieces, updated_at) VALUES (1, 'Salas', 12, 'x')")
        raw.commit()
        for _ in range(2):
            _migrate_store_capacities_validation(raw)
        cols = [r[1] for r in raw.execute("PRAGMA table_info(store_capacities)").fetchall()]
        self.assertEqual(cols.count("validated_by"), 1)
        self.assertEqual(cols.count("validated_at"), 1)
        row = raw.execute("SELECT capacity_pieces, validated_by, validated_at FROM store_capacities").fetchone()
        self.assertEqual(tuple(row), (12, None, None))
        raw.close()

    # ------------------------------------------------------------------
    def test_modular_set_rbac_validation_audit_and_detail(self) -> None:
        conn = self._db()
        try:
            pids = [int(r[0]) for r in conn.execute("SELECT id FROM products WHERE archived = 0 ORDER BY id LIMIT 2")]
            conn.execute("UPDATE products SET is_modular = 0, set_number = NULL, set_role = NULL, set_qty_per_set = 1 WHERE id = ?", (pids[0],))
            conn.commit()
        finally:
            conn.close()
        pid, pid2 = pids
        payload = {
            "set_number": "SET-TEST-01",
            "set_role": "Sofá 3 plazas",
            "set_qty_per_set": 2,
            "is_modular": True,
            "password": CREDS["compras"],
            "reason": "Alta de set",
        }

        for blocked in ("comercial", "almacen", "tienda_pc"):
            self._login(blocked)
            r = self.client.post(f"/api/products/{pid}/set", json=payload)
            self.assertEqual(r.status_code, 403, f"{blocked}: {r.get_data(as_text=True)}")

        self._login("compras")
        bad = dict(payload, password="incorrecta")
        self.assertEqual(self.client.post(f"/api/products/{pid}/set", json=bad).status_code, 401)
        self.assertEqual(self.client.post(f"/api/products/{pid}/set", json=dict(payload, reason="")).status_code, 400)
        for bad_qty in (0, -1, 1.5, "abc", True):
            r = self.client.post(f"/api/products/{pid}/set", json=dict(payload, set_qty_per_set=bad_qty))
            self.assertEqual(r.status_code, 400, f"qty={bad_qty!r}")
        r = self.client.post(f"/api/products/{pid}/set", json=dict(payload, set_number="S" * 41))
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f"/api/products/{pid}/set", json=dict(payload, set_number="SET\nX"))
        self.assertEqual(r.status_code, 400)

        r = self.client.post(f"/api/products/{pid}/set", json=payload)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertEqual(
            sorted(body["changed"]), ["is_modular", "set_number", "set_qty_per_set", "set_role"]
        )
        self.assertEqual(body["set_number"], "SET-TEST-01")
        self.assertEqual(body["set_qty_per_set"], 2)
        self.assertTrue(body["is_modular"])

        conn = self._db()
        try:
            audit = {
                a["field_name"]: dict(a)
                for a in conn.execute(
                    "SELECT field_name, old_value, new_value, reason, username FROM audit_log "
                    "WHERE product_id = ? AND field_name IN ('set_number','set_role','set_qty_per_set','is_modular')",
                    (pid,),
                )
            }
            mem = conn.execute(
                "SELECT role, qty_per_set FROM product_set_memberships WHERE set_number = 'SET-TEST-01' AND product_id = ?",
                (pid,),
            ).fetchone()
            conn.execute("UPDATE products SET set_number = 'SET-TEST-01', set_role = 'Sillón' WHERE id = ?", (pid2,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(set(audit), {"set_number", "set_role", "set_qty_per_set", "is_modular"})
        self.assertEqual(audit["set_qty_per_set"]["new_value"], "2")
        self.assertEqual(audit["set_number"]["username"], "compras")
        self.assertEqual(audit["set_number"]["reason"], "Alta de set")
        self.assertEqual((mem["role"], mem["qty_per_set"]), ("Sofá 3 plazas", 2))

        # GET /api/products/<id> expone los campos y las piezas hermanas
        self._login("direccion")
        det = self.client.get(f"/api/products/{pid}").get_json()
        prod = det["product"]
        self.assertEqual(prod["set_number"], "SET-TEST-01")
        self.assertEqual(prod["set_role"], "Sofá 3 plazas")
        self.assertEqual(prod["set_qty_per_set"], 2)
        self.assertTrue(prod["is_modular"])
        self.assertEqual([s["id"] for s in det["set_siblings"]], [pid2])

        # sin cambios: 200 y sin nuevos renglones de bitácora
        self._login("compras")
        r = self.client.post(f"/api/products/{pid}/set", json=payload)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["changed"], [])

        # direccion también puede; gerente_tienda recibe la ficha sin costos
        self._login("direccion")
        r = self.client.post(
            f"/api/products/{pid}/set",
            json={"set_qty_per_set": 3, "password": CREDS["direccion"], "reason": "Ajuste"},
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["set_qty_per_set"], 3)
        self._login("tienda_pc")
        r = self.client.get(f"/api/products/{pid}")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("\"cost\"", r.get_data(as_text=True).replace("unit_cost", ""))

    # ------------------------------------------------------------------
    def test_suppliers_counts_and_boolean_flags(self) -> None:
        conn = self._db()
        try:
            ids = [int(r[0]) for r in conn.execute("SELECT id FROM suppliers WHERE active = 1 ORDER BY id")]
            self.assertGreaterEqual(len(ids), 3)
            conn.execute("UPDATE suppliers SET conditions_status = 'OK', origin = 'nacional', currency = 'MXN', freight_certified = 1")
            conn.execute("UPDATE suppliers SET conditions_status = 'Pendiente' WHERE id = ?", (ids[0],))
            conn.execute("UPDATE suppliers SET origin = 'importado', currency = NULL WHERE id IN (?, ?)", (ids[1], ids[2]))
            conn.execute("UPDATE suppliers SET freight_certified = 0 WHERE id = ?", (ids[2],))
            conn.commit()
            before = [tuple(r) for r in conn.execute("SELECT * FROM suppliers ORDER BY id").fetchall()]
        finally:
            conn.close()

        self._login("compras")
        body = self.client.get("/api/config/suppliers").get_json()
        total = len(body["suppliers"])
        self.assertEqual(
            body["counts"],
            {"pending": 1, "imported_without_currency": 2, "freight_not_certified": 1, "total": total},
        )
        by_id = {s["id"]: s for s in body["suppliers"]}
        self.assertTrue(by_id[ids[0]]["is_pending"])
        self.assertFalse(by_id[ids[1]]["is_pending"])
        self.assertTrue(by_id[ids[1]]["is_imported_without_currency"])
        self.assertFalse(by_id[ids[0]]["is_imported_without_currency"])
        self.assertTrue(by_id[ids[2]]["freight_not_certified"])
        self.assertFalse(by_id[ids[1]]["freight_not_certified"])

        conn = self._db()
        try:
            after = [tuple(r) for r in conn.execute("SELECT * FROM suppliers ORDER BY id").fetchall()]
        finally:
            conn.close()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
