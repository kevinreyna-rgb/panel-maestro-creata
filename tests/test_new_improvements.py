"""Pruebas unitarias e integración para las 4 mejoras:
1. Kárdex 2024 (importación idempotente, reingresos sin inflar antigüedad, tabla floor_tenure).
2. Descuentos (permisos Dirección, validación tope/escalera/margen Maestra, recálculo next_net_price, bitácora con valor anterior real).
3. Persistencia de tutorial interactivo (/api/auth/ui-state) y archivos locales de Driver.js.
"""

from __future__ import annotations

import csv
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

PANEL_ROOT = Path(__file__).resolve().parent.parent
if str(PANEL_ROOT) not in sys.path:
    sys.path.insert(0, str(PANEL_ROOT))

from app import create_app
from connectors.kardex_import import import_kardex_file
from db import get_connection
from engines.exhibition_engine import compute_floor_tenure_intervals
from seed_data import DEMO_USERS_CREDENTIALS

CREDS = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}


class TestNewImprovements(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="creata_improvements_test_")
        self.db_path = os.path.join(self.tmp_dir, "test_imp.db")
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

    def test_discount_validation_audit_old_value_and_direccion_permission(self) -> None:
        """Dirección puede asignar descuento válido, rechaza >100%/fuera escalera/Maestra >35% y registra descuento anterior real."""
        self._login("direccion")

        # Buscar un producto en estatus Maestra
        conn = get_connection(self.db_path)
        try:
            maestra = conn.execute(
                "SELECT id, sku, current_discount_pct, list_price, cost FROM products WHERE status = 'Maestra' AND archived = 0 LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(maestra)
            pid = int(maestra["id"])
            old_curr = float(maestra["current_discount_pct"])
            list_p = float(maestra["list_price"])
        finally:
            conn.close()

        # 1. >100% rechazado (400)
        r_over = self.client.post("/api/panel/edit", json={"product_id": pid, "field": "next_discount_pct", "value": 150})
        self.assertEqual(r_over.status_code, 400)

        # 2. Fuera de escalera (23%) rechazado (400)
        r_off = self.client.post("/api/panel/edit", json={"product_id": pid, "field": "next_discount_pct", "value": 23})
        self.assertEqual(r_off.status_code, 400)

        # 3. >35% en Maestra (40%) rechazado (400)
        r_cap = self.client.post("/api/panel/edit", json={"product_id": pid, "field": "next_discount_pct", "value": 40})
        self.assertEqual(r_cap.status_code, 400)

        # 4. Válido (20%) aceptado (200), devuelve next_net_price y registra old_value real en audit_log
        r_ok = self.client.post("/api/panel/edit", json={"product_id": pid, "field": "next_discount_pct", "value": 20})
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.get_json()
        row_out = body["rows"][0]
        self.assertAlmostEqual(float(row_out["next_net_price"]), round(list_p * 0.80, 2), places=2)

        conn = get_connection(self.db_path)
        try:
            aud = conn.execute(
                "SELECT old_value, new_value, username FROM audit_log WHERE id = ?",
                (body["audit_ids"][0],),
            ).fetchone()
            self.assertIsNotNone(aud)
            self.assertEqual(aud["username"], "direccion")
            self.assertIsNotNone(aud["old_value"])
            self.assertAlmostEqual(float(aud["old_value"]), old_curr, places=1)
            self.assertAlmostEqual(float(aud["new_value"]), 20.0, places=1)
        finally:
            conn.close()

        # 5. /api/promotions entrega discount_rules y campos de precio para recálculo live + hover
        r_promos = self.client.get("/api/promotions")
        self.assertEqual(r_promos.status_code, 200)
        pdata = r_promos.get_json()
        self.assertIn("discount_rules", pdata)
        self.assertIn("ladder", pdata["discount_rules"])
        self.assertGreater(len(pdata["next_promotion"]), 0)
        self.assertIn("list_price", pdata["next_promotion"][0])

    def test_floor_tenure_reentry_does_not_inflate_and_kardex_import_idempotent(self) -> None:
        """Kárdex 2024: reingresos tras >7d reinician racha sin inflar días acumulados; reimportar no duplica."""
        events = [
            {"event_type": "entrada_piso", "event_date": "2024-02-01"},
            {"event_type": "salida_piso", "event_date": "2024-05-01"},  # 90 días
            {"event_type": "entrada_piso", "event_date": "2024-07-01"},  # 61 días fuera -> reinicia racha
        ]
        res = compute_floor_tenure_intervals(events, date(2024, 8, 1), on_floor_today=True, brief_exit_grace_days=7)
        self.assertEqual(res["first_exhibition_date"], "2024-02-01")
        self.assertEqual(res["current_streak_start_date"], "2024-07-01")
        self.assertEqual(res["accumulated_floor_days"], 90 + 31)
        self.assertEqual(res["reentry_count"], 1)

        # Salida breve (<= 7 días) NO reinicia la racha, pero excluye días fuera
        events_brief = [
            {"event_type": "entrada_piso", "event_date": "2024-02-01"},
            {"event_type": "salida_piso", "event_date": "2024-03-01"},  # 29 días
            {"event_type": "entrada_piso", "event_date": "2024-03-05"},  # 4 días fuera <= 7
        ]
        res_b = compute_floor_tenure_intervals(events_brief, date(2024, 3, 15), on_floor_today=True, brief_exit_grace_days=7)
        self.assertEqual(res_b["current_streak_start_date"], "2024-02-01")
        self.assertEqual(res_b["accumulated_floor_days"], 29 + 10)
        self.assertEqual(res_b["reentry_count"], 0)

        # Importación CSV de kárdex + verificación de idempotencia
        conn = get_connection(self.db_path)
        try:
            sku = conn.execute("SELECT sku FROM products WHERE archived = 0 LIMIT 1").fetchone()["sku"]
            csv_path = Path(self.tmp_dir) / "kardex_2024_sample.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["Clave", "Sucursal", "Fecha", "Tipo", "Cantidad", "Existencia Final", "Folio"])
                w.writerow([sku, "CREATA PUERTO CANCUN", "2024-01-15", "Entrada a piso", "1", "1", "K-001"])
                w.writerow([sku, "CREATA PUERTO CANCUN", "2024-04-15", "Salida de piso", "1", "0", "K-002"])
                w.writerow([sku, "CREATA PUERTO CANCUN", "2024-06-01", "Entrada a piso", "1", "1", "K-003"])

            r1 = import_kardex_file(conn, csv_path, as_of=date(2024, 7, 1))
            self.assertEqual(r1["events_inserted"], 3)
            self.assertEqual(r1["events_skipped_duplicate"], 0)
            self.assertEqual(r1["tenure_rows_updated"], 1)

            # Reimportar el mismo archivo -> 0 duplicados nuevos
            r2 = import_kardex_file(conn, csv_path, as_of=date(2024, 7, 1))
            self.assertEqual(r2["events_inserted"], 0)
            self.assertEqual(r2["events_skipped_duplicate"], 3)
        finally:
            conn.close()

    def test_tour_ui_state_and_vendored_driver_assets(self) -> None:
        """El tutorial persiste por usuario en /api/auth/ui-state y Driver.js está alojado localmente."""
        self.assertTrue((PANEL_ROOT / "static" / "vendor" / "driver" / "driver.js.iife.js").is_file())
        self.assertTrue((PANEL_ROOT / "static" / "vendor" / "driver" / "driver.css").is_file())
        self.assertTrue((PANEL_ROOT / "static" / "js" / "tour.js").is_file())

        self._login("direccion")
        r_save = self.client.post("/api/auth/ui-state", json={"seen_space": "panel_maestro"})
        self.assertEqual(r_save.status_code, 200)
        self.assertTrue(r_save.get_json()["tour_state"]["seen"]["panel_maestro"])

        r_me = self.client.get("/api/me")
        self.assertEqual(r_me.status_code, 200)
        self.assertTrue(r_me.get_json()["user"]["tour_state"]["seen"]["panel_maestro"])

    def test_santiago_corporate_full_permissions_without_breaking_demo_segregation(self) -> None:
        """Las cuentas corporativas de Santiago reciben todos los permisos operativos sin alterar al usuario demo `direccion`."""
        from werkzeug.security import generate_password_hash
        from db import ensure_santiago_full_permissions, now_iso
        from security import get_role_capabilities_matrix, get_user_by_username

        conn = get_connection(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO users (username, full_name, email, role, store_id, password_hash, active, must_change_password, created_at)
                VALUES ('santiago.torres@creatamuebles.com', 'Santiago Torres', 'santiago.torres@creatamuebles.com', 'direccion', NULL, ?, 1, 0, ?)
                """,
                (generate_password_hash("Santi2026!"), now_iso()),
            )
            updated = ensure_santiago_full_permissions(conn)
            conn.commit()
            self.assertEqual(updated, 1)

            santi = get_user_by_username(conn, "santiago.torres@creatamuebles.com")
            perms = get_role_capabilities_matrix(conn, santi)
            for req_field in ("manual_discount_pct", "manual_order_qty", "status", "cost", "peak_classification", "parameters"):
                self.assertTrue(perms["fields"][req_field]["editable"], f"Santiago debe poder editar {req_field}")
            for req_action in ("discount_batch_schedule", "exchange_approve", "proposal_decide", "admin_manage_users"):
                self.assertTrue(perms["actions"][req_action]["allowed"], f"Santiago debe tener acción {req_action}")

            # Usuario demo 'direccion' conserva su segregación (no edita status)
            demo_dir = get_user_by_username(conn, "direccion")
            demo_perms = get_role_capabilities_matrix(conn, demo_dir)
            self.assertFalse(demo_perms["fields"]["status"]["editable"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
