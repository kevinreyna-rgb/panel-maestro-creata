"""Pruebas de regresión de seguridad para endurecimiento P0/P1/P2 (Fase 1 y Wave 2C)."""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import openpyxl

PANEL_ROOT = Path(__file__).resolve().parent.parent
if str(PANEL_ROOT) not in sys.path:
    sys.path.insert(0, str(PANEL_ROOT))

from app import _resolve_secret_key, create_app
from db import get_connection, now_iso
from seed_data import DEMO_USERS_CREDENTIALS
import security
from services.excel_service import (
    _fetch_thumbnail_png,
    _is_safe_public_http_url,
    export_audit_log_to_csv,
)

CREDS = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
FULL_CHECKLIST = {
    "estructura": "OK",
    "tapiz_acabado": "OK",
    "esquinas_bordes": "OK",
    "limpieza": "OK",
    "herrajes_patas": "OK",
    "accesorios_cojines": "OK",
    "empaque_etiqueta": "OK",
    "funcionamiento": "OK",
}


class TestSecurityFixes(unittest.TestCase):
    def setUp(self) -> None:
        security.clear_auth_rate_limits()
        self.tmp_dir = tempfile.mkdtemp(prefix="creata_sec_fixes_")
        self.db_path = os.path.join(self.tmp_dir, "test_sec.db")
        self.app = create_app(
            db_path=self.db_path,
            seed=True,
            run_initial_pipeline=True,
            sync_photos_async=False,
            testing=True,
        )
        self.client = self.app.test_client()
        self.kevin_pwd = "KevinSecTest2026!"
        self.dir2_pwd = "DirDosSec2026!"

        conn = get_connection(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO users (username, full_name, email, role, password_hash, active, must_change_password, created_at)
                VALUES (?, 'Kevin Reyna', ?, 'administrador', ?, 1, 0, ?),
                       (?, 'Dirección Dos', ?, 'direccion', ?, 1, 0, ?)
                """,
                (
                    "kevin.reyna@creatamuebles.com",
                    "kevin.reyna@creatamuebles.com",
                    security.hash_password(self.kevin_pwd),
                    now_iso(),
                    "dir2@creatamuebles.com",
                    "dir2@creatamuebles.com",
                    security.hash_password(self.dir2_pwd),
                    now_iso(),
                ),
            )
            conn.commit()
            self.uids = {
                r["username"]: int(r["id"])
                for r in conn.execute("SELECT id, username FROM users").fetchall()
            }
            self.p1_sku = conn.execute("SELECT sku FROM products WHERE id = 1").fetchone()["sku"]
        finally:
            conn.close()

    def tearDown(self) -> None:
        security.clear_auth_rate_limits()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _login(self, username: str, password: str | None = None, client=None):
        cli = client or self.client
        cli.post("/api/auth/logout")
        return cli.post(
            "/api/auth/login",
            json={"username": username, "password": password if password is not None else CREDS[username]},
        )

    @staticmethod
    def _make_xlsx(headers: list[str], rows: list[list[object]]) -> io.BytesIO:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(headers)
        for row in rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf

    def test_p0_approval_delegates_blocks_privilege_escalation(self) -> None:
        """P0: administrador no puede crear/desactivar suplencias de direccion/comercial; delegator.role == scope_role."""
        today = date.today().isoformat()
        next_wk = (date.today() + timedelta(days=7)).isoformat()

        # Administrador sin privilegios de aprobación NO puede crear suplencias de direccion ni gerente_comercial
        self.assertEqual(self._login("admin").status_code, 200)
        for delegator, scope in (("direccion", "direccion"), ("comercial", "gerente_comercial")):
            r = self.client.post(
                "/api/auth/delegates",
                json={
                    "delegator_user_id": self.uids[delegator],
                    "delegate_user_id": self.uids["admin"],
                    "scope_role": scope,
                    "start_date": today,
                    "end_date": next_wk,
                    "password": CREDS["admin"],
                    "reason": "intento escalada",
                },
            )
            self.assertEqual(r.status_code, 403, f"admin no debe delegar {scope}")

        # Dirección no puede mezclar delegator.role != scope_role (400) ni delegar por otra Dirección (403)
        self.assertEqual(self._login("direccion").status_code, 200)
        r_mismatch = self.client.post(
            "/api/auth/delegates",
            json={
                "delegator_user_id": self.uids["compras"],
                "delegate_user_id": self.uids["almacen"],
                "scope_role": "direccion",
                "start_date": today,
                "end_date": next_wk,
                "password": CREDS["direccion"],
                "reason": "role mismatch",
            },
        )
        self.assertEqual(r_mismatch.status_code, 400)

        r_cross_dir = self.client.post(
            "/api/auth/delegates",
            json={
                "delegator_user_id": self.uids["dir2@creatamuebles.com"],
                "delegate_user_id": self.uids["compras"],
                "scope_role": "direccion",
                "start_date": today,
                "end_date": next_wk,
                "password": CREDS["direccion"],
                "reason": "cross direccion",
            },
        )
        self.assertEqual(r_cross_dir.status_code, 403)

        # Titular Dirección SÍ puede crear su propia suplencia y la de subordinado gerente_comercial
        r_self = self.client.post(
            "/api/auth/delegates",
            json={
                "delegator_user_id": self.uids["direccion"],
                "delegate_user_id": self.uids["compras"],
                "scope_role": "direccion",
                "start_date": today,
                "end_date": next_wk,
                "password": CREDS["direccion"],
                "reason": "suplencia direccion valida",
            },
        )
        self.assertEqual(r_self.status_code, 201)
        del_dir_id = int(r_self.get_json()["delegate"]["id"])

        r_sub = self.client.post(
            "/api/auth/delegates",
            json={
                "delegator_user_id": self.uids["comercial"],
                "delegate_user_id": self.uids["compras"],
                "scope_role": "gerente_comercial",
                "start_date": today,
                "end_date": next_wk,
                "password": CREDS["direccion"],
                "reason": "suplencia comercial subordinada",
            },
        )
        self.assertEqual(r_sub.status_code, 201)

        # Ni admin ni otra Dirección pueden desactivar la suplencia de Dirección
        self.assertEqual(self._login("admin").status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/auth/delegates",
                json={"id": del_dir_id, "action": "deactivate", "password": CREDS["admin"], "reason": "deact admin"},
            ).status_code,
            403,
        )
        self.assertEqual(self._login("dir2@creatamuebles.com", self.dir2_pwd).status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/auth/delegates",
                json={"id": del_dir_id, "action": "deactivate", "password": self.dir2_pwd, "reason": "deact dir2"},
            ).status_code,
            403,
        )

        # El titular sí puede desactivarla
        self.assertEqual(self._login("direccion").status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/auth/delegates",
                json={"id": del_dir_id, "action": "deactivate", "password": CREDS["direccion"], "reason": "regreso"},
            ).status_code,
            200,
        )

    def test_p0_save_user_blocks_system_owner_escalation_and_short_temp_password(self) -> None:
        """P0/P1: Dirección no puede asignar correos SYSTEM_OWNER_EMAILS en alta/edición ni crear claves <6 chars."""
        self.assertEqual(self._login("direccion").status_code, 200)
        for payload in (
            {"username": "kevin.reyna@grupoanipa.com", "full_name": "Fake", "role": "compras", "new_password": "TempPass2026"},
            {"username": "fake1@creata.mx", "email": "kevin.reyna@grupoanipaa.com", "full_name": "Fake", "role": "compras", "new_password": "TempPass2026"},
            {"username": "fake2@creata.mx", "alt_email": "kevin.reyna@grupoanipa.com", "full_name": "Fake", "role": "compras", "new_password": "TempPass2026"},
            {"id": self.uids["compras"], "alt_email": "kevin.reyna@grupoanipa.com"},
            {"id": self.uids["compras"], "email": "kevin.reyna@creatamuebles.com"},
            {"id": self.uids["kevin.reyna@creatamuebles.com"], "email": "hijack@evil.com"},
        ):
            payload.update({"password": CREDS["direccion"], "reason": "prueba escalada owner"})
            r = self.client.post("/api/config/users", json=payload)
            self.assertEqual(r.status_code, 403, f"Debió bloquear {payload}")

        # Contraseña temporal <6 caracteres rechazada en alta y reset (400)
        r_short_create = self.client.post(
            "/api/config/users",
            json={
                "username": "corto@creata.mx",
                "full_name": "Corto",
                "role": "compras",
                "new_password": "1234",
                "password": CREDS["direccion"],
                "reason": "clave corta",
            },
        )
        self.assertEqual(r_short_create.status_code, 400)

        r_short_reset = self.client.post(
            f"/api/config/users/{self.uids['compras']}/reset-password",
            json={"temp_password": "5678", "password": CREDS["direccion"], "reason": "reset corto"},
        )
        self.assertEqual(r_short_reset.status_code, 400)

    def test_p0_secret_key_cors_headers_and_start_sh(self) -> None:
        """P0: SECRET_KEY obligatoria en producción, CORS exacto, headers HTTP y start.sh sin :public."""
        old_env = {k: os.environ.get(k) for k in ("PANEL_MAESTRO_SECRET_KEY", "RENDER", "DYNO", "PANEL_MAESTRO_ENV")}
        try:
            for k in old_env:
                os.environ.pop(k, None)
            ephemeral_a = _resolve_secret_key(testing=False)
            ephemeral_b = _resolve_secret_key(testing=False)
            self.assertEqual(len(ephemeral_a), 64)
            self.assertNotEqual(ephemeral_a, ephemeral_b)

            os.environ["RENDER"] = "true"
            with self.assertRaises(RuntimeError):
                _resolve_secret_key(testing=False)
            os.environ.pop("RENDER", None)

            os.environ["PANEL_MAESTRO_ENV"] = "production"
            with self.assertRaises(RuntimeError):
                _resolve_secret_key(testing=False)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(self.app.config["MAX_CONTENT_LENGTH"], 64 * 1024 * 1024)
        r_good = self.client.get("/api/health", headers={"Origin": "http://localhost:5050"})
        self.assertEqual(r_good.headers.get("Access-Control-Allow-Origin"), "http://localhost:5050")
        self.assertEqual(r_good.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(r_good.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertEqual(r_good.headers.get("X-Content-Type-Options"), "nosniff")

        r_evil = self.client.get("/api/health", headers={"Origin": "http://localhost.evil.com"})
        self.assertNotIn("Access-Control-Allow-Origin", r_evil.headers)

        start_sh = (PANEL_ROOT / ".devcontainer" / "start.sh").read_bytes()
        self.assertNotIn(b"\r", start_sh)
        self.assertNotIn(b"ports visibility", start_sh)

    def test_p0_inventory_analysis_discount_apply_now_and_inspection_validation(self) -> None:
        """P0: add-to-discount-batch apply_now=True no falla por updated_at; inspect-store valida JSON/qty/max 20 fotos."""
        self.assertEqual(self._login("direccion").status_code, 200)
        r_batch = self.client.post(
            "/api/inventory-analysis/actions/add-to-discount-batch",
            json={
                "items": [{"product_id": 1, "suggested_discount_pct": 25}],
                "apply_now": True,
                "password": CREDS["direccion"],
                "reason": "aplicación inmediata sin columna updated_at",
            },
        )
        self.assertEqual(r_batch.status_code, 201, r_batch.get_data(as_text=True))

        r_bad_json = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            data={"payload": "{not-valid-json"},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_bad_json.status_code, 400)

        r_over_20 = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": 1,
                "origin_store_id": 1,
                "checklist": FULL_CHECKLIST,
                "photos": [{"filename": f"p{i}.png", "content_base64": TINY_PNG_B64} for i in range(21)],
            },
        )
        self.assertEqual(r_over_20.status_code, 400)

        r_bad_qty = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": 1,
                "origin_store_id": 1,
                "qty": -2,
                "checklist": FULL_CHECKLIST,
                "photos": [
                    {"filename": "a.png", "content_base64": TINY_PNG_B64},
                    {"filename": "b.png", "content_base64": TINY_PNG_B64},
                ],
            },
        )
        self.assertEqual(r_bad_qty.status_code, 400)

    def test_p1_rate_limiting_login_and_protected_password_429(self) -> None:
        """P1: 10 fallos en /api/auth/login o contraseña protegida devuelven 429 en el intento 11."""
        for _ in range(10):
            r = self.client.post("/api/auth/login", json={"username": "brute_target", "password": "wrong"})
            self.assertEqual(r.status_code, 401)
        r11 = self.client.post("/api/auth/login", json={"username": "brute_target", "password": "wrong"})
        self.assertEqual(r11.status_code, 429)

        security.clear_auth_rate_limits()
        self.assertEqual(self._login("comercial").status_code, 200)
        for _ in range(10):
            r_p = self.client.post(
                "/api/panel/edit",
                json={"product_id": 1, "field": "status", "value": "Maestra", "password": "wrong", "reason": "x"},
            )
            self.assertEqual(r_p.status_code, 401)
        r_p11 = self.client.post(
            "/api/panel/edit",
            json={"product_id": 1, "field": "status", "value": "Maestra", "password": "wrong", "reason": "x"},
        )
        self.assertEqual(r_p11.status_code, 429)

    def test_p1_dynamic_hide_financials_own_store_only_and_session_version(self) -> None:
        """P1: hide_financials y own_store_only aplican en roles dinámicos y session_version invalida sesiones viejas."""
        self.assertEqual(self._login("direccion").status_code, 200)
        r_rp = self.client.post(
            "/api/config/roles",
            json={
                "role": "almacen",
                "capabilities": {"hide_financials": True, "own_store_only": True},
                "password": CREDS["direccion"],
                "reason": "restringir finanzas y tienda para almacen",
            },
        )
        self.assertEqual(r_rp.status_code, 200)

        self.assertEqual(self._login("almacen").status_code, 200)
        row0 = self.client.get("/api/panel?page=1&page_size=2").get_json()["rows"][0]
        self.assertNotIn("cost", row0)
        self.assertNotIn("margin_pct", row0)
        self.assertEqual(
            self.client.post(
                "/api/stores/move-floor",
                json={"product_id": 1, "store_id": 1, "action": "poner_en_piso", "qty": 1},
            ).status_code,
            403,
        )

        # Invalidación de sesión en otro cliente al cambiar contraseña (session_version)
        c1 = self.app.test_client()
        c2 = self.app.test_client()
        self.assertEqual(self._login("compras", client=c1).status_code, 200)
        self.assertEqual(self._login("compras", client=c2).status_code, 200)
        self.assertEqual(
            c1.post(
                "/api/auth/change-password",
                json={"current_password": CREDS["compras"], "new_password": "ComprasNueva2026!"},
            ).status_code,
            200,
        )
        self.assertEqual(c1.get("/api/me").status_code, 200)
        self.assertEqual(c2.get("/api/me").status_code, 401)

    def test_p1_admin_import_excel_certify_and_audit_like_escape(self) -> None:
        """P1: import_excel valida FIELD_PERMISSIONS y VALID_STATUSES; certify valida rangos; audit_log escapa LIKE."""
        self.assertEqual(self._login("compras").status_code, 200)
        # Compras no puede editar `status` por Excel -> 403
        r_403 = self.client.post(
            "/api/config/import-excel",
            data={
                "file": (self._make_xlsx(["Clave", "Estatus"], [[self.p1_sku, "Outlet"]]), "st.xlsx"),
                "password": CREDS["compras"],
                "reason": "intento estatus",
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(r_403.status_code, 403)

        # certify_product rechaza costo negativo, días decimales y estatus inválido -> 400
        for bad_fields in ({"cost": -5}, {"production_days": 10.5}, {"status": "Invalido"}):
            r_c = self.client.post(
                "/api/config/certifications/certify",
                json={"product_id": 1, "fields": bad_fields, "password": CREDS["compras"], "reason": "bad"},
            )
            self.assertEqual(r_c.status_code, 400)

        # LIKE escape en /api/config/audit-log
        r_like = self.client.get("/api/config/audit-log?username=%%%")
        self.assertEqual(r_like.status_code, 200)
        self.assertEqual(r_like.get_json()["total"], 0)

    def test_p1_workflows_atomic_exchange_qty_validation_and_ladder(self) -> None:
        """P1: approve_exchange atómico (400 en doble aprobación), qty>0, producto existente y enforce_ladder=True."""
        self.assertEqual(self._login("comercial").status_code, 200)
        today = date.today().isoformat()
        next_wk = (date.today() + timedelta(days=7)).isoformat()

        # Descuento fuera de múltiplos de 5 rechazado (400) sin allow_off_ladder; item sin product_id -> 400
        self.assertEqual(
            self.client.post(
                "/api/promotions/schedule",
                json={
                    "name": "Off",
                    "start_date": today,
                    "end_date": next_wk,
                    "items": [{"product_id": 1, "discount_pct": 23}],
                    "password": CREDS["comercial"],
                    "reason": "test",
                },
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/promotions/apply-dynamic",
                json={"items": [{"new_discount_pct": 25}], "password": CREDS["comercial"], "reason": "bad"},
            ).status_code,
            400,
        )

        # qty <= 0 y producto inexistente -> 400
        self.assertEqual(
            self.client.post(
                "/api/stores/move-floor",
                json={"product_id": 1, "store_id": 1, "action": "poner_en_piso", "qty": 0},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/stores/stockout-notice",
                json={"product_id": 999999, "store_id": 1, "qty_requested": 1},
            ).status_code,
            400,
        )

        # Intercambio: segunda aprobación rechazada con 400
        r_sub = self.client.post(
            "/api/exchanges/submit",
            json={"store_id": 1, "out_product_id": 1, "in_product_id": 2, "reason": "rotacion"},
        )
        self.assertEqual(r_sub.status_code, 201)
        ex_id = int(r_sub.get_json()["id"])
        self.assertEqual(
            self.client.post(
                f"/api/exchanges/{ex_id}/approve",
                json={"decision": "aprobar", "password": CREDS["comercial"], "reason": "ok 1"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/exchanges/{ex_id}/approve",
                json={"decision": "aprobar", "password": CREDS["comercial"], "reason": "ok 2"},
            ).status_code,
            400,
        )

    def test_p2_excel_csv_formula_injection_and_ssrf_block(self) -> None:
        """P2: CSV neutraliza =/+/-/@/\\t/\\r y descarga de imagen bloquea esquemas e IPs privadas."""
        csv_text = export_audit_log_to_csv(
            [
                {
                    "id": 1,
                    "reason": "=CMD|' /C calc'!A0",
                    "old_value": "+1+1",
                    "new_value": "@SUM(A1)",
                    "username": "\t=evil",
                    "sku": "-10",
                }
            ]
        )
        for token in ("'=CMD", "'+1+1", "'@SUM", "'\t=evil", "'-10"):
            self.assertIn(token, csv_text)

        for bad_url in (
            "file:///etc/passwd",
            "ftp://example.com/a.jpg",
            "http://127.0.0.1:5050/api/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/img.png",
            "http://localhost/img.png",
            "http://[::1]/img.png",
        ):
            self.assertFalse(_is_safe_public_http_url(bad_url))
            self.assertIsNone(_fetch_thumbnail_png(bad_url))


if __name__ == "__main__":
    unittest.main()
