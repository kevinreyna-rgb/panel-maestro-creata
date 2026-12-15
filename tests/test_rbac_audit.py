"""Pruebas estrictas de RBAC en servidor, sanitización gerente_tienda, contraseñas, suplentes y bitácora inalterable (D3)."""

from __future__ import annotations

import io
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import openpyxl

PANEL_ROOT = Path(__file__).resolve().parent.parent
if str(PANEL_ROOT) not in sys.path:
    sys.path.insert(0, str(PANEL_ROOT))

from app import create_app
from db import get_connection
from seed_data import DEMO_USERS_CREDENTIALS

CREDS = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}


class TestRBACAndAuditImmutability(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="creata_rbac_test_")
        self.db_path = os.path.join(self.tmp_dir, "test_rbac.db")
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

    def _login(self, username: str):
        self.client.post("/api/auth/logout")
        return self.client.post(
            "/api/auth/login",
            json={"username": username, "password": CREDS[username]},
        )

    def test_asesor_ventas_blocked_403(self) -> None:
        """D3: Asesor de ventas recibe 403 al intentar entrar al Panel Maestro."""
        r = self._login("asesor")
        self.assertEqual(r.status_code, 403)
        # Sin sesión válida tampoco puede acceder a endpoints del panel
        for url in ("/api/inicio", "/api/panel", "/api/budget", "/api/promotions", "/api/stores"):
            resp = self.client.get(url)
            self.assertIn(resp.status_code, (401, 403))

    def test_gerente_tienda_strict_server_sanitization(self) -> None:
        """D3: gerente_tienda (Puerto Cancún) NUNCA recibe costos, márgenes, presupuesto ni datos de otras tiendas."""
        r = self._login("tienda_pc")
        self.assertEqual(r.status_code, 200)

        # Espacios prohibidos para gerente_tienda
        for url in (
            "/api/budget",
            "/api/analytics",
            "/api/config/parameters",
            "/api/config/audit-log",
            "/api/stores/compare",
        ):
            self.assertEqual(self.client.get(url).status_code, 403, f"Debió bloquear {url}")

        # No puede consultar ni operar sobre otra tienda (store_id=2 Colosio):
        # GET /api/stores?store_id=2 o bien bloquea (403) o fuerza su propia tienda (id=1) sin exponer tienda 2
        r_st2 = self.client.get("/api/stores?store_id=2")
        if r_st2.status_code == 200:
            self.assertEqual(r_st2.get_json()["selected_store"]["id"], 1)
            self.assertEqual([s["id"] for s in r_st2.get_json().get("stores", [])], [1])
        else:
            self.assertEqual(r_st2.status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/stores/stockout-notice",
                json={"product_id": 1, "store_id": 2, "note": "intento ilegal"},
            ).status_code,
            403,
        )

        # Inspección profunda de JSON en todos los espacios permitidos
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
            "best_store_name",
        )
        other_store_names = ("colosio", "playa del carmen", "casa creata bonampak")
        other_store_codes = {"col", "pla", "cc"}

        def assert_clean_tree(obj, path="$"):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    kl = str(k).lower()
                    for tok in forbidden_key_tokens:
                        self.assertNotIn(tok, kl, f"Clave prohibida '{k}' en {path}")
                    if kl in ("cost", "margin", "budget", "supplier_cost", "landed_cost"):
                        self.fail(f"Clave financiera '{k}' filtrada en {path}")
                    if path.endswith(".exhibition_status_by_store") or path.endswith(".exhibition_status_by_store_id"):
                        self.assertNotIn(kl, other_store_codes, f"Otra tienda '{k}' en {path}")
                        self.assertNotIn(kl, {"2", "3", "4"}, f"Otra tienda id '{k}' en {path}")
                    if path.endswith(".per_store_sales"):
                        self.assertNotIn(kl, {"2", "3", "4"}, f"Ventas de otra tienda '{k}' en {path}")
                    assert_clean_tree(v, f"{path}.{k}")
            elif isinstance(obj, list):
                for idx, item in enumerate(obj):
                    if path.endswith(".inventory_by_location") and isinstance(item, dict):
                        sid = item.get("store_id")
                        if sid is not None:
                            self.assertEqual(int(sid), 1, f"Inventario de otra tienda en {path}[{idx}]: {item}")
                    if path.endswith(".columns") and isinstance(item, dict):
                        ckey = str(item.get("key", "")).lower()
                        clbl = str(item.get("label", "")).lower()
                        for tok in ("cost", "costo", "margin", "margen", "budget", "presupuesto", "markup"):
                            self.assertNotIn(tok, ckey, f"Columna prohibida {ckey}")
                            self.assertNotIn(tok, clbl, f"Columna prohibida {clbl}")
                    if path.endswith((".exhibition_stores_allowed", ".exhibition_stores_on_floor", ".missing_stores")) and isinstance(item, str):
                        for ostore in other_store_names:
                            self.assertNotIn(ostore, item.lower(), f"Otra tienda '{item}' en {path}")
                    assert_clean_tree(item, f"{path}[{idx}]")
            elif isinstance(obj, str):
                sl = obj.lower()
                if path.endswith(".why_discount"):
                    import re as _re
                    self.assertIsNone(
                        _re.search(r"margen\s*\d|\d+(?:\.\d+)?%?\s*de\s*margen|sobre\s+costo|costo\s*(?:proveedor|puesto|\$)", sl),
                        f"Dato financiero de margen/costo filtrado en {path}: {obj}",
                    )
                if path.endswith((".reason", ".analysis_short", ".short_text", ".full_text")):
                    for ostore in other_store_names:
                        self.assertNotIn(ostore, sl, f"Otra tienda filtrada en {path}: {obj}")

        for url in ("/api/inicio", "/api/panel", "/api/products/1", "/api/promotions", "/api/stores"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Fallo GET {url}")
            assert_clean_tree(resp.get_json(), path=url)

        # Exportación Excel como gerente_tienda tampoco incluye costos/márgenes/presupuesto
        exp = self.client.get("/api/export/excel")
        self.assertEqual(exp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(exp.data))
        ws = wb.active
        headers = [str(ws.cell(1, c).value or "").lower() for c in range(1, ws.max_column + 1)]
        for h in headers:
            for tok in ("costo", "margen", "markup", "presupuesto"):
                self.assertNotIn(tok, h, f"Columna Excel prohibida para gerente_tienda: {h}")

    def test_role_segregation_direccion_compras_comercial_almacen(self) -> None:
        """D3: Segregación estricta de edición entre Dirección, Compras, Gerente Comercial y Almacén."""
        # Dirección SÍ puede editar descuentos (con validación), pero NO exhibición maestra ni campos protegidos comerciales
        self._login("direccion")
        r_disc_ok = self.client.post(
            "/api/panel/edit",
            json={
                "product_id": 1,
                "field": "next_discount_pct",
                "value": 25,
            },
        )
        self.assertEqual(r_disc_ok.status_code, 200, "Dirección debe poder editar next_discount_pct válido")

        for field, val in (
            ("status", "Rezagado"),
            ("format", "Creata"),
            ("city", "Cancún"),
            ("is_top_manual", True),
            ("replaces_product_id", 2),
        ):
            r = self.client.post(
                "/api/panel/edit",
                json={
                    "product_id": 1,
                    "field": field,
                    "value": val,
                    "password": CREDS["direccion"],
                    "reason": "prueba segregación",
                },
            )
            self.assertEqual(r.status_code, 403, f"Dirección no debería editar {field}")

        # Compras NO puede editar descuentos ni parámetros
        self._login("compras")
        self.assertEqual(
            self.client.post(
                "/api/panel/edit",
                json={"product_id": 1, "field": "next_discount_pct", "value": 25},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/config/parameters/update",
                json={
                    "key": "overstock_days",
                    "new_value": 110,
                    "password": CREDS["compras"],
                    "reason": "intento no autorizado",
                },
            ).status_code,
            403,
        )

        # Almacén es solo lectura en panel
        self._login("almacen")
        self.assertEqual(
            self.client.post(
                "/api/panel/edit",
                json={"product_id": 1, "field": "order_qty", "value": 5},
            ).status_code,
            403,
        )

        # Campos bloqueados (de Odoo) no son editables por nadie
        self._login("direccion")
        self.assertEqual(
            self.client.post(
                "/api/panel/edit",
                json={
                    "product_id": 1,
                    "field": "available_today",
                    "value": 999,
                    "password": CREDS["direccion"],
                    "reason": "intento bloqueado",
                },
            ).status_code,
            403,
        )

    def test_protected_cell_password_reason_and_bulk_audit(self) -> None:
        """D3: Celdas protegidas exigen contraseña personal válida + motivo; edición en bloque guarda N renglones."""
        self._login("comercial")

        # Contraseña incorrecta -> 401
        r_bad_pwd = self.client.post(
            "/api/panel/edit",
            json={
                "edits": [{"product_id": 1, "field": "status", "value": "Maestra"}],
                "password": "WrongPassword!",
                "reason": "motivo válido",
            },
        )
        self.assertEqual(r_bad_pwd.status_code, 401)

        # Motivo vacío -> 400
        r_empty_reason = self.client.post(
            "/api/panel/edit",
            json={
                "edits": [{"product_id": 1, "field": "status", "value": "Maestra"}],
                "password": CREDS["comercial"],
                "reason": "   ",
            },
        )
        self.assertEqual(r_empty_reason.status_code, 400)

        # Edición en bloque de 2 productos con 1 contraseña + 1 motivo -> 2 renglones en audit_log
        r_ok = self.client.post(
            "/api/panel/edit",
            json={
                "edits": [
                    {"product_id": 1, "field": "is_top_manual", "value": True},
                    {"product_id": 2, "field": "is_top_manual", "value": True},
                ],
                "password": CREDS["comercial"],
                "reason": "Fijación de Top en bloque para campaña",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.get_json()
        self.assertEqual(len(body["audit_ids"]), 2)

        conn = get_connection(self.db_path)
        try:
            rows = conn.execute(
                "SELECT product_id, username, reason, batch_group_id FROM audit_log WHERE id IN (?, ?)",
                tuple(body["audit_ids"]),
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["batch_group_id"], rows[1]["batch_group_id"])
            self.assertTrue(rows[0]["batch_group_id"])
            self.assertEqual({r["product_id"] for r in rows}, {1, 2})
            self.assertEqual(rows[0]["username"], "comercial")
        finally:
            conn.close()

    def test_audit_log_immutability_triggers(self) -> None:
        """D3: Triggers SQLite bloquean UPDATE y DELETE sobre audit_log incluso directo en BD."""
        self._login("compras")
        self.client.post("/api/panel/edit", json={"product_id": 1, "field": "order_qty", "value": 9})

        conn = get_connection(self.db_path)
        try:
            with self.assertRaises(sqlite3.IntegrityError) as ctx_upd:
                conn.execute("UPDATE audit_log SET reason = 'alterado'")
            self.assertIn("inalterable", str(ctx_upd.exception).lower())

            with self.assertRaises(sqlite3.IntegrityError) as ctx_del:
                conn.execute("DELETE FROM audit_log")
            self.assertIn("inalterable", str(ctx_del.exception).lower())
        finally:
            conn.close()

    def test_delegate_approval_recorded_under_delegate_name(self) -> None:
        """D3 / PM Sec. 5: Suplente vigente puede aprobar con su propia contraseña y queda registrado a su nombre."""
        self._login("direccion")
        today = date.today()
        conn = get_connection(self.db_path)
        try:
            compras_id = conn.execute("SELECT id FROM users WHERE username = 'compras'").fetchone()[0]
        finally:
            conn.close()

        # Dirección nombra a Compras como suplente vigente
        r_del = self.client.post(
            "/api/config/delegates",
            json={
                "delegate_user_id": compras_id,
                "scope_role": "direccion",
                "start_date": (today - timedelta(days=1)).isoformat(),
                "end_date": (today + timedelta(days=5)).isoformat(),
                "password": CREDS["direccion"],
                "reason": "Suplencia por viaje de Dirección",
            },
        )
        self.assertIn(r_del.status_code, (200, 201))

        # Compras ahora puede actualizar un parámetro de Dirección usando SU propia contraseña
        self._login("compras")
        r_upd = self.client.post(
            "/api/config/parameters/update",
            json={
                "key": "overstock_days",
                "scope_type": "global",
                "scope_value": "*",
                "new_value": 115,
                "password": CREDS["compras"],
                "reason": "Ajuste aprobado como suplente",
            },
        )
        self.assertEqual(r_upd.status_code, 200)

        # Verificar en audit_log que quedó a nombre de 'compras' con on_behalf_of='direccion'
        conn = get_connection(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT username, on_behalf_of, field_name, new_value
                FROM audit_log
                WHERE entity_type = 'parameter' AND field_name LIKE 'overstock_days%'
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["username"], "compras")
            self.assertEqual(row["on_behalf_of"], "direccion")
            self.assertEqual(row["new_value"], "115")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
