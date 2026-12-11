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


if __name__ == "__main__":
    unittest.main()
