"""Pruebas exhaustivas del 8.º espacio Análisis de inventario (Complemento 15 dic / Complemento 2 — Secciones 1 a 14).

Cubre operación 100% local sin Odoo:
- Múltiplos de 5 en descuentos, validación estricta, override protegido y migración idempotente.
- Parámetro `Bodega de tienda confiable` (No por defecto vs Sí por tienda).
- Valuación por renglón (`inventory_lots`) vs respaldo a `products.cost` y Fuera del análisis.
- Pasos 2 a 8 (No descontar, Revisar precio, Prueba <60d, tienda nueva <100d, 70% ref, apuestas, corte rotación).
- Sección 14: 6 prioridades, Regresa a CEDIS sin remate, sets completos y aproximados, regla global modelo saliente,
  revisión en 2 momentos (checklist 8 puntos + mínimo 2 fotos -> CEDIS Revisión -> dictamen Almacén),
  marca "estuvo en exhibición" en ficha de producto y cooldowns 90d / 60d.
- Cortes guardados inmutables, seguimiento, traslados locales, comunicado HTML/Excel, RBAC estricto y determinismo.
"""

from __future__ import annotations

import base64
import io
import json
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
from db import get_connection, now_iso, set_param_value
from engines import load_param_resolver, round_discount_to_multiple_of_5
from engines.inventory_analysis_engine import INSPECTION_CHECKLIST_KEYS, compute_inventory_analysis
from engines.pipeline import recompute_all
from seed_data import DEMO_USERS_CREDENTIALS

CREDS = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}

# PNG 1x1 válido en base64 para pruebas de fotos obligatorias
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
TINY_PNG_BYTES = base64.b64decode(TINY_PNG_B64)

FORBIDDEN_FINANCIAL_KEYS = {
    "cost",
    "unit_cost",
    "cost_value",
    "total_cost",
    "incoming_cost",
    "margin",
    "margin_pct",
    "margin_after_pct",
    "budget",
    "gross_cap",
    "available_budget",
    "inventory_total_cost",
    "slow_in_stores_cost",
    "cedis_unexhibited_cost",
    "incoherent_orders_cost",
}


def _find_forbidden_keys(obj, path=""):
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in FORBIDDEN_FINANCIAL_KEYS:
                found.append(f"{path}.{k}")
            found.extend(_find_forbidden_keys(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            found.extend(_find_forbidden_keys(item, f"{path}[{i}]"))
    return found


class TestInventoryAnalysisLocalSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="pm_inv_analysis_")
        self.db_path = os.path.join(self.tmpdir, "panel_test.db")
        self.app = create_app(
            db_path=self.db_path,
            seed=True,
            run_initial_pipeline=True,
            sync_photos_async=False,
            testing=True,
        )
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _login(self, username: str, password: str | None = None) -> dict:
        self.client.post("/api/auth/logout")
        pwd = password if password is not None else CREDS.get(username, "Pass#2026")
        resp = self.client.post("/api/auth/login", json={"username": username, "password": pwd})
        self.assertEqual(resp.status_code, 200, f"Falló login de {username}: {resp.get_data(as_text=True)}")
        return resp.get_json()

    def _conn(self) -> sqlite3.Connection:
        return get_connection(self.db_path)

    def _add_product(
        self,
        conn: sqlite3.Connection,
        *,
        sku: str,
        name: str,
        category: str = "Salas",
        model: str = "MODTEST",
        fabric: str = "LINO BEIGE",
        status: str = "Maestra",
        cost: float = 5000.0,
        list_price: float = 15000.0,
        current_discount_pct: float = 20.0,
        set_number: str | None = None,
        set_role: str | None = None,
        is_modular: int = 0,
        created_at: str = "2024-01-10T00:00:00",
        first_received_date: str = "2024-01-15",
    ) -> int:
        sup_id = conn.execute("SELECT id FROM suppliers ORDER BY id LIMIT 1").fetchone()["id"]
        full_name = f"{name} {fabric}".strip() if fabric and fabric.lower() not in name.lower() else name
        cur = conn.execute(
            """
            INSERT INTO products (
                sku, name, category, catalog_subcategory, model_name, status,
                allowed_formats_json, allowed_cities_json,
                supplier_id, cost, list_price, current_discount_pct, cbm, production_days,
                min_order_qty, order_multiple, set_number, set_role, is_modular,
                first_received_date, archived, onboarding_approved, created_at
            ) VALUES (?, ?, ?, '', ?, ?, '["Creata","Living","Casa"]', '["Todas"]', ?, ?, ?, ?, 1.0, 30, 1, 1, ?, ?, ?, ?, 0, 1, ?)
            """,
            (
                sku,
                full_name,
                category,
                model,
                status,
                int(sup_id),
                cost,
                list_price,
                current_discount_pct,
                set_number,
                set_role,
                is_modular,
                first_received_date,
                created_at,
            ),
        )
        return int(cur.lastrowid)

    def _loc_id(self, conn: sqlite3.Connection, loc_type: str, store_code: str | None = None) -> int:
        if store_code:
            row = conn.execute(
                """
                SELECT l.id FROM locations l
                JOIN stores s ON s.id = l.store_id
                WHERE l.location_type = ? AND s.code = ?
                LIMIT 1
                """,
                (loc_type, store_code),
            ).fetchone()
        else:
            row = conn.execute("SELECT id FROM locations WHERE location_type = ? LIMIT 1", (loc_type,)).fetchone()
        self.assertIsNotNone(row, f"Ubicación no encontrada: {loc_type} / {store_code}")
        return int(row["id"])

    def _store_id(self, conn: sqlite3.Connection, code: str) -> int:
        row = conn.execute("SELECT id FROM stores WHERE code = ?", (code,)).fetchone()
        self.assertIsNotNone(row, f"Tienda no encontrada: {code}")
        return int(row["id"])

    def _set_balance(self, conn: sqlite3.Connection, pid: int, loc_id: int, qty: float, reserved: float = 0.0) -> None:
        conn.execute(
            """
            INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(product_id, location_id) DO UPDATE SET qty_physical = excluded.qty_physical, qty_reserved = excluded.qty_reserved
            """,
            (pid, loc_id, qty, reserved, now_iso()),
        )

    def _add_sale(self, conn: sqlite3.Connection, pid: int, store_id: int, sale_date: str, units: float = 1.0, price: float = 12000.0) -> None:
        sku = conn.execute("SELECT sku FROM products WHERE id = ?", (pid,)).fetchone()["sku"]
        folio = f"F-{pid}-{store_id}-{sale_date}-{id(units)}"
        conn.execute(
            """
            INSERT INTO sales_history (
                sale_date, folio, product_id, sku, store_id, units, net_price_unit, list_price_unit,
                discount_pct, channel, is_return, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 20.0, 'Tienda', 0, 'test')
            """,
            (sale_date, folio, pid, sku, store_id, units, price, price * 1.25),
        )

    def test_01_discount_multiples_of_5_validation_override_and_migration(self) -> None:
        """Sec. 6: Redondeo exacto a múltiplos de 5, bloqueo en edición inline sin autorización y migración idempotente."""
        self.assertEqual(round_discount_to_multiple_of_5(22), 20.0)
        self.assertEqual(round_discount_to_multiple_of_5(23), 25.0)
        self.assertEqual(round_discount_to_multiple_of_5(22.5), 25.0)
        self.assertEqual(round_discount_to_multiple_of_5(68), 60.0)
        self.assertEqual(round_discount_to_multiple_of_5(0), 0.0)
        self.assertEqual(round_discount_to_multiple_of_5(3), 0.0)
        self.assertEqual(round_discount_to_multiple_of_5(7), 10.0)

        conn = self._conn()
        try:
            pid = self._add_product(conn, sku="DISC-M5-01", name="Sofá Múltiplo 5", cost=4000, list_price=15000, current_discount_pct=22.0)
            pid2 = self._add_product(conn, sku="DISC-M5-02", name="Silla Múltiplo 5", cost=1000, list_price=4000, current_discount_pct=23.0)
            conn.commit()
        finally:
            conn.close()

        self._login("comercial")
        # Sin contraseña ni motivo: 22% (fuera de múltiplos de 5) debe ser rechazado
        r_bad = self.client.post(
            "/api/panel/edit",
            json={"product_id": pid, "field": "manual_discount_pct", "value": 22},
        )
        self.assertEqual(r_bad.status_code, 400)

        # Con contraseña + motivo: override autorizado de descuento fuera de escalera
        r_ovr = self.client.post(
            "/api/panel/edit",
            json={
                "product_id": pid,
                "field": "manual_discount_pct",
                "value": 22,
                "password": CREDS["comercial"],
                "reason": "Excepción puntual de exhibición",
            },
        )
        self.assertEqual(r_ovr.status_code, 200)

        # Migración única a múltiplos de 5 por Dirección
        self._login("direccion")
        r_mig = self.client.post(
            "/api/inventory-analysis/migrate-discounts-5",
            json={"password": CREDS["direccion"], "reason": "Migración inicial a múltiplos de 5"},
        )
        self.assertEqual(r_mig.status_code, 200)
        rep = r_mig.get_json()
        by_sku = {m["sku"]: m for m in rep["items"]}
        self.assertIn("DISC-M5-01", by_sku)
        self.assertEqual(by_sku["DISC-M5-01"]["new_discount_pct"], 20.0)
        self.assertIn("DISC-M5-02", by_sku)
        self.assertEqual(by_sku["DISC-M5-02"]["new_discount_pct"], 25.0)

        # Idempotente en segunda ejecución
        r_mig2 = self.client.post(
            "/api/inventory-analysis/migrate-discounts-5",
            json={"password": CREDS["direccion"], "reason": "Verificación idempotencia"},
        )
        self.assertEqual(r_mig2.status_code, 200)
        self.assertEqual(r_mig2.get_json()["migrated_count"], 0)

        r_rep = self.client.get("/api/inventory-analysis/discount-migration-report")
        self.assertEqual(r_rep.status_code, 200)
        self.assertGreaterEqual(r_rep.get_json()["count"], 2)

    def test_02_store_warehouse_reliable_toggle_and_preview_no_mutation(self) -> None:
        """Sec. 2 y 9: Bodega de tienda confiable = No por defecto; vista previa no guarda; confirmar sí guarda."""
        conn = self._conn()
        try:
            pid = self._add_product(conn, sku="WH-REL-SALA", name="Sala Confiable Test", category="Salas", cost=8000, list_price=24000)
            cedis_loc = self._loc_id(conn, "cedis")
            pc_floor = self._loc_id(conn, "store_floor", "PC")
            pc_wh = self._loc_id(conn, "store_warehouse", "PC")
            self._set_balance(conn, pid, cedis_loc, 3)
            self._set_balance(conn, pid, pc_floor, 1)
            self._set_balance(conn, pid, pc_wh, 2)
            conn.commit()

            # Con reliable = No (default), Salas solo cuenta CEDIS en available_today
            res_default = recompute_all(conn, write_cache=True)
            row_def = res_default["panel_by_product"][pid]
            self.assertAlmostEqual(row_def["available_today"], 3.0, places=2)
        finally:
            conn.close()

        self._login("direccion")
        # Preview con PC=True NO debe mutar BD
        r_prev = self.client.post(
            "/api/inventory-analysis/preview",
            json={"param_overrides": {"store_warehouse_reliable_by_store": {"PC": True, "COL": False, "PLA": False, "CC": False}}},
        )
        self.assertEqual(r_prev.status_code, 200)
        prev_data = r_prev.get_json()
        self.assertTrue(prev_data["is_preview"])
        self.assertTrue(prev_data["params"]["store_warehouse_reliable_by_store"]["PC"])

        # Verificar que en BD sigue False
        r_live = self.client.get("/api/inventory-analysis")
        self.assertFalse(r_live.get_json()["params"]["store_warehouse_reliable_by_store"]["PC"])

        # Confirmar con contraseña y motivo de Dirección sí persiste y actualiza available_today de Salas
        r_conf = self.client.post(
            "/api/inventory-analysis/confirm-params",
            json={
                "param_overrides": {"store_warehouse_reliable_by_store": {"PC": True, "COL": False, "PLA": False, "CC": False}},
                "password": CREDS["direccion"],
                "reason": "Bodega PC auditada y confiable",
            },
        )
        self.assertEqual(r_conf.status_code, 200)

        conn = self._conn()
        try:
            res_after = recompute_all(conn, write_cache=True)
            row_after = res_after["panel_by_product"][pid]
            self.assertAlmostEqual(row_after["available_today"], 5.0, places=2)  # 3 CEDIS + 2 PC bodega
        finally:
            conn.close()

    def test_03_valuation_per_line_vs_sku_and_out_of_analysis(self) -> None:
        """Complemento 2 pág. 8 vs Complemento 15 dic: valuación por renglón (`inventory_lots`) y Fuera del análisis."""
        conn = self._conn()
        try:
            cedis_loc = self._loc_id(conn, "cedis")
            outlet_loc = self._loc_id(conn, "outlet")
            p_ok = self._add_product(conn, sku="VAL-LOT-01", name="Mesa Valuación", category="Comedores", cost=2000, list_price=8000)
            p_tela = self._add_product(conn, sku="VAL-TELA-01", name="Tela Lino Por Metro", category="Telas", cost=300, list_price=900)
            p_dec = self._add_product(conn, sku="VAL-DEC-01", name="Revestimiento Decimal", category="Auxiliares", cost=500, list_price=1500)
            self._set_balance(conn, p_ok, cedis_loc, 4, reserved=1)  # 3 disponibles
            self._set_balance(conn, p_ok, outlet_loc, 1, reserved=0)
            self._set_balance(conn, p_tela, cedis_loc, 10)
            self._set_balance(conn, p_dec, cedis_loc, 2.5)
            conn.commit()

            r1 = compute_inventory_analysis(conn)
            self.assertEqual(r1["valuation_mode"], "costo_clave")
            out_skus = {x["sku"] for x in r1["blocks"]["where_is_inventory"]["out_of_analysis"]}
            self.assertIn("VAL-TELA-01", out_skus)
            self.assertIn("VAL-DEC-01", out_skus)
            self.assertNotIn("VAL-LOT-01", out_skus)

            # Cargar renglón de costo específico en inventory_lots (Complemento 2)
            conn.execute(
                """
                INSERT INTO inventory_lots (product_id, location_id, qty, unit_cost, line_total_cost, updated_at)
                VALUES (?, ?, 3, 1500.0, 4500.0, ?)
                """,
                (p_ok, cedis_loc, now_iso()),
            )
            conn.commit()
            r2 = compute_inventory_analysis(conn)
            self.assertIn(r2["valuation_mode"], ("por_renglon", "mixto"))
            # Verificar Outlet Colosio separado en Bloque 1
            loc_keys = {l["key"] for l in r2["blocks"]["where_is_inventory"]["locations"]}
            self.assertIn("OUTLET", loc_keys)
        finally:
            conn.close()

    def test_04_steps_2_to_8_rules_po_bet_and_rotation_cut(self) -> None:
        """Pasos 2-8: No descontar, Revisar precio, Prueba <60d, tienda nueva <100d, PO bet, PO action y corte rotación."""
        conn = self._conn()
        try:
            as_of = date(2026, 12, 15)
            cedis_loc = self._loc_id(conn, "cedis")
            pc_sid = self._store_id(conn, "PC")
            pc_floor = self._loc_id(conn, "store_floor", "PC")

            # Tienda nueva CC con apertura hace 30 días (<100d -> 0 lentos)
            cc_sid = self._store_id(conn, "CC")
            cc_floor = self._loc_id(conn, "store_floor", "CC")
            conn.execute("UPDATE stores SET opened_date = ? WHERE id = ?", ((as_of - timedelta(days=30)).isoformat(), cc_sid))

            # 1) No descontar: >=6 ventas 12m, cobertura <2m (1 pza / 12 ventas = 1.0 mes)
            p_nodisc = self._add_product(conn, sku="RULE-NODISC", name="Silla Alta Rotación", category="Comedores", cost=1000, list_price=4000, status="Maestra")
            self._set_balance(conn, p_nodisc, cedis_loc, 1)
            for i in range(12):
                self._add_sale(conn, p_nodisc, pc_sid, (as_of - timedelta(days=10 + i * 20)).isoformat(), units=1)

            # 2) Revisar precio: list_price < 1.2 * cost
            p_badp = self._add_product(conn, sku="RULE-BADPRICE", name="Mesa Error Precio", category="Comedores", cost=5000, list_price=5500, status="Complemento")
            self._set_balance(conn, p_badp, cedis_loc, 2)

            # 3) Prueba <60 días: excluido de lentos en tienda
            p_prueba = self._add_product(
                conn,
                sku="RULE-PRUEBA",
                name="Sillón Prueba Nuevo",
                category="Auxiliares",
                cost=2000,
                list_price=7000,
                status="Prueba",
                first_received_date=(as_of - timedelta(days=25)).isoformat(),
                created_at=(as_of - timedelta(days=25)).isoformat(),
            )
            self._set_balance(conn, p_prueba, pc_floor, 1)

            # 4) Producto en tienda nueva CC -> nunca debe marcarse lento
            p_cc = self._add_product(conn, sku="RULE-CC-NEW", name="Bufetera En CC", category="Comedores", cost=3000, list_price=10000)
            self._set_balance(conn, p_cc, cc_floor, 1)

            # 5) Orden sin coherencia (>12m cobertura) para probar PO action y PO bet
            p_po = self._add_product(conn, sku="RULE-PO-INC", name="Mesa Sobrepedida", category="Comedores", cost=4000, list_price=14000)
            self._set_balance(conn, p_po, cedis_loc, 10)
            self._add_sale(conn, p_po, pc_sid, (as_of - timedelta(days=40)).isoformat(), units=2)
            sup_id = conn.execute("SELECT id FROM suppliers ORDER BY id LIMIT 1").fetchone()["id"]
            po_cur = conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_number, supplier_id, order_date, original_promised_date, current_promised_date,
                    status, notes, created_at
                ) VALUES ('PO-TEST-INC-99', ?, ?, ?, ?, 'open', '', ?)
                """,
                (
                    int(sup_id),
                    (as_of - timedelta(days=15)).isoformat(),
                    (as_of + timedelta(days=30)).isoformat(),
                    (as_of + timedelta(days=30)).isoformat(),
                    now_iso(),
                ),
            )
            po_id = int(po_cur.lastrowid)
            conn.execute(
                """
                INSERT INTO purchase_order_lines (po_id, product_id, qty_ordered, qty_received, unit_cost)
                VALUES (?, ?, 15, 0, 4000.0)
                """,
                (po_id, p_po),
            )
            conn.commit()

            res = compute_inventory_analysis(conn, as_of=as_of)
            no_disc_skus = {x["sku"] for x in res["blocks"]["suggested_discounts"]["no_discount_rows"]}
            self.assertIn("RULE-NODISC", no_disc_skus)

            disc_by_sku = {x["sku"]: x for x in res["blocks"]["suggested_discounts"]["rows"]}
            self.assertIn("RULE-BADPRICE", disc_by_sku)
            self.assertTrue(disc_by_sku["RULE-BADPRICE"]["price_review_flag"])
            self.assertIsNone(disc_by_sku["RULE-BADPRICE"]["discounted_price"])

            slow_skus = {x["sku"] for x in res["blocks"]["slow_in_stores"]["rows"]}
            self.assertNotIn("RULE-PRUEBA", slow_skus)
            self.assertNotIn("RULE-CC-NEW", slow_skus)
            self.assertEqual([x for x in res["blocks"]["slow_in_stores"]["rows"] if x["store_code"] == "CC"], [])

            po_skus = {x["sku"] for x in res["blocks"]["incoherent_orders"]["rows"]}
            self.assertIn("RULE-PO-INC", po_skus)
        finally:
            conn.close()

        # PO Action (Pausar por Compras): agrega nota + tarea, NO modifica qty_ordered ni status de la orden
        self._login("compras")
        r_pa = self.client.post(
            "/api/inventory-analysis/actions/po-action",
            json={"po_id": po_id, "product_id": p_po, "action": "pausar", "reason": "Sobrestock detectado en corte"},
        )
        self.assertEqual(r_pa.status_code, 201)
        self.assertFalse(r_pa.get_json()["po_modified_automatically"])

        # Compras NO puede cancelar ni marcar apuesta ni guardar corte de rotación
        r_cancel_403 = self.client.post(
            "/api/inventory-analysis/actions/po-action",
            json={"po_id": po_id, "product_id": p_po, "action": "cancelar", "password": CREDS["compras"], "reason": "Intento compras"},
        )
        self.assertEqual(r_cancel_403.status_code, 403)
        r_bet_403 = self.client.post(
            "/api/inventory-analysis/actions/po-bet",
            json={"po_id": po_id, "product_id": p_po, "review_date": "2027-06-01", "password": CREDS["compras"], "reason": "Intento compras"},
        )
        self.assertEqual(r_bet_403.status_code, 403)

        # Dirección marca apuesta -> sale de Bloque 5, pero las piezas siguen intactas en PO
        self._login("direccion")
        r_bet = self.client.post(
            "/api/inventory-analysis/actions/po-bet",
            json={"po_id": po_id, "product_id": p_po, "review_date": "2027-06-01", "password": CREDS["direccion"], "reason": "Apuesta comercial nueva línea"},
        )
        self.assertEqual(r_bet.status_code, 201)

        conn = self._conn()
        try:
            po_after = conn.execute("SELECT status, notes FROM purchase_orders WHERE id = ?", (po_id,)).fetchone()
            self.assertEqual(po_after["status"], "open")
            self.assertIn("PAUSAR", po_after["notes"])
            line_qty = conn.execute("SELECT qty_ordered FROM purchase_order_lines WHERE po_id = ?", (po_id,)).fetchone()["qty_ordered"]
            self.assertEqual(float(line_qty), 15.0)

            res_after_bet = compute_inventory_analysis(conn, as_of=date(2026, 12, 15))
            po_skus_after = {x["sku"] for x in res_after_bet["blocks"]["incoherent_orders"]["rows"]}
            self.assertNotIn("RULE-PO-INC", po_skus_after)
        finally:
            conn.close()

        # Corte de rotación sin piso de margen exige contraseña de Dirección
        r_rot_bad = self.client.post(
            "/api/inventory-analysis/cuts",
            json={"cut_type": "manual", "is_rotation_cut": True, "password": "wrong", "reason": "Corte rotación"},
        )
        self.assertEqual(r_rot_bad.status_code, 401)
        r_rot_ok = self.client.post(
            "/api/inventory-analysis/cuts",
            json={"cut_type": "manual", "is_rotation_cut": True, "password": CREDS["direccion"], "reason": "Corte rotación autorizado"},
        )
        self.assertEqual(r_rot_ok.status_code, 201)
        self.assertTrue(r_rot_ok.get_json()["is_rotation_cut"])

    def test_05_section_14_return_cedis_sets_and_two_stage_inspection(self) -> None:
        """Sec. 14 completa: Regresa a CEDIS sin remate, desarme de sets, revisión 2 momentos (2+ fotos), marca exhibición y cooldowns."""
        conn = self._conn()
        try:
            as_of = date(2026, 12, 15)
            pc_sid = self._store_id(conn, "PC")
            col_sid = self._store_id(conn, "COL")
            pla_sid = self._store_id(conn, "PLA")
            pc_floor = self._loc_id(conn, "store_floor", "PC")
            col_floor = self._loc_id(conn, "store_floor", "COL")
            pla_floor = self._loc_id(conn, "store_floor", "PLA")

            # A) Producto categoría CEDIS (Salas) lento en PLA (>=150d), con 7 ventas en red (2+2+2+1, ninguna tienda >=3) -> Regresa a CEDIS sin remate
            p_ret = self._add_product(conn, sku="SEC14-RET-01", name="Sofá Regreso CEDIS", category="Salas", model="MODRET", cost=6000, list_price=20000, status="Complemento")
            self._set_balance(conn, p_ret, pla_floor, 1)
            conn.execute(
                "INSERT INTO floor_tenure (product_id, store_id, first_exhibition_date, current_streak_start_date, accumulated_floor_days, source, updated_at) VALUES (?, ?, '2025-06-01', '2025-06-01', 200, 'test', ?)",
                (p_ret, pla_sid, now_iso()),
            )
            for idx, sid in enumerate([pc_sid, pc_sid, col_sid, col_sid, pc_sid, col_sid]):
                # 2 ventas en PC, 2 en COL, 2 en PLA? No, PLA debe tener 0 ventas recientes (>150d) -> 2 PC, 2 COL y 2 en otra fecha vieja?
                # Para lograr >=6 en red sin ninguna tienda >=3: 2 PC + 2 COL + 2 CC = 6 ventas!
                pass
            cc_sid = self._store_id(conn, "CC")
            for sid in (pc_sid, col_sid, cc_sid):
                self._add_sale(conn, p_ret, sid, (as_of - timedelta(days=30)).isoformat(), units=1)
                self._add_sale(conn, p_ret, sid, (as_of - timedelta(days=90)).isoformat(), units=1)

            # B) Set modular completo en PC (2 piezas, set_number='SET-14A'): pieza 1 lenta y falta en COL donde pieza 2 ya está exhibida y vende más -> Completa set + acompañante regresa a CEDIS
            p_set1 = self._add_product(
                conn, sku="SEC14-SET-1", name="Sala Set Brazo Izq", category="Salas", model="MODSET14", fabric="TERCIOPELO GRIS",
                cost=5000, list_price=18000, set_number="SET-14A", set_role="brazo_izq", is_modular=1
            )
            p_set2 = self._add_product(
                conn, sku="SEC14-SET-2", name="Sala Set Brazo Der", category="Salas", model="MODSET14", fabric="TERCIOPELO GRIS",
                cost=5000, list_price=18000, set_number="SET-14A", set_role="brazo_der", is_modular=1
            )
            self._set_balance(conn, p_set1, pc_floor, 1)
            self._set_balance(conn, p_set2, pc_floor, 1)
            self._set_balance(conn, p_set2, col_floor, 1)  # Set incompleto en COL (le falta p_set1)
            for p_s in (p_set1, p_set2):
                conn.execute(
                    "INSERT INTO floor_tenure (product_id, store_id, first_exhibition_date, current_streak_start_date, accumulated_floor_days, source, updated_at) VALUES (?, ?, '2025-05-01', '2025-05-01', 220, 'test', ?)",
                    (p_s, pc_sid, now_iso()),
                )
            # COL vende más el modelo MODSET14 que PC
            for d_off in (20, 50, 80, 110):
                self._add_sale(conn, p_set2, col_sid, (as_of - timedelta(days=d_off)).isoformat(), units=1)
            conn.commit()

            res = compute_inventory_analysis(conn, as_of=as_of)
            slow_by_pair = {(r["sku"], r["store_code"]): r for r in res["blocks"]["slow_in_stores"]["rows"]}

            # Verificar A: Regresa a CEDIS (paso 4) sin descuento de remate 45%/50%
            self.assertIn(("SEC14-RET-01", "PLA"), slow_by_pair)
            ret_row = slow_by_pair[("SEC14-RET-01", "PLA")]
            self.assertEqual(ret_row["movement_short"], "Regresa a CEDIS")
            self.assertLess(ret_row["suggested_discount_pct"], 45.0)

            # Verificar B: p_set1 Completa set en COL, y p_set2 acompañante regresa a CEDIS (no queda set incompleto en PC)
            self.assertIn(("SEC14-SET-1", "PC"), slow_by_pair)
            self.assertEqual(slow_by_pair[("SEC14-SET-1", "PC")]["movement_short"], "Completa set en otra tienda")
            self.assertIn(("SEC14-SET-2", "PC"), slow_by_pair)
            self.assertEqual(slow_by_pair[("SEC14-SET-2", "PC")]["movement_short"], "Regresa a CEDIS")
        finally:
            conn.close()

        # Momento 1 (Tienda): rechaza <2 fotos y checklist incompleto
        self._login("direccion")
        full_checklist = {k: "OK" for k, _ in INSPECTION_CHECKLIST_KEYS}
        r_one_photo = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": p_ret,
                "origin_store_id": pla_sid,
                "qty": 1,
                "floor_days_at_return": 200,
                "checklist": full_checklist,
                "photos": [{"filename": "solo_una.png", "content_base64": TINY_PNG_B64}],
            },
        )
        self.assertEqual(r_one_photo.status_code, 400)

        r_bad_chk = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": p_ret,
                "origin_store_id": pla_sid,
                "qty": 1,
                "checklist": {"estructura": "OK"},
                "photos": [
                    {"filename": "f1.png", "content_base64": TINY_PNG_B64},
                    {"filename": "f2.png", "content_base64": TINY_PNG_B64},
                ],
            },
        )
        self.assertEqual(r_bad_chk.status_code, 400)

        # Momento 1 válido (multipart con 2 fotos): mueve localmente PLA -> CEDIS_REVISION (no vendible)
        r_st_ok = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            data={
                "payload": json.dumps({
                    "product_id": p_ret,
                    "origin_store_id": pla_sid,
                    "qty": 1,
                    "floor_days_at_return": 200,
                    "checklist": full_checklist,
                    "notes": "Sale limpia y completa",
                }),
                "photos": [
                    (io.BytesIO(TINY_PNG_BYTES), "frente.png"),
                    (io.BytesIO(TINY_PNG_BYTES), "detalle.png"),
                ],
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(r_st_ok.status_code, 201, r_st_ok.get_data(as_text=True))
        st_insp_data = r_st_ok.get_json()
        insp_id = st_insp_data["inspection_id"]
        self.assertEqual(st_insp_data["photos_count"], 2)

        # Foto accesible por endpoint seguro
        r_photo = self.client.get(f"/api/inventory-analysis/returns/photos/{st_insp_data['photo_ids'][0]}")
        self.assertEqual(r_photo.status_code, 200)
        self.assertEqual(r_photo.data, TINY_PNG_BYTES)

        # Verificar pieza en CEDIS_REVISION y 0 en PLA
        conn = self._conn()
        try:
            rev_loc = self._loc_id(conn, "cedis_revision")
            rev_qty = conn.execute(
                "SELECT qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                (p_ret, rev_loc),
            ).fetchone()["qty_physical"]
            self.assertEqual(float(rev_qty), 1.0)
            pla_qty = conn.execute(
                "SELECT qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                (p_ret, pla_floor),
            ).fetchone()["qty_physical"]
            self.assertEqual(float(pla_qty), 0.0)
        finally:
            conn.close()

        # Momento 2 (Almacén CEDIS): dictamen buen_estado -> CEDIS vendible + marca "estuvo en exhibición" + cooldowns 90d & 60d
        self._login("almacen")
        r_cedis = self.client.post(
            "/api/inventory-analysis/returns/inspect-cedis",
            json={
                "store_inspection_id": insp_id,
                "matches_store_declaration": True,
                "verdict": "buen_estado",
                "notes": "Recibida impecable en CEDIS",
            },
        )
        self.assertEqual(r_cedis.status_code, 201, r_cedis.get_data(as_text=True))
        cedis_out = r_cedis.get_json()
        self.assertEqual(cedis_out["destination_location_type"], "cedis")
        self.assertIsNotNone(cedis_out["exhibition_flag_id"])
        self.assertEqual(len(cedis_out["cooldown_ids"]), 2)

        # Verificar marca "estuvo en exhibición" en GET /api/products/<id>
        r_prod = self.client.get(f"/api/products/{p_ret}")
        self.assertEqual(r_prod.status_code, 200)
        flags = r_prod.get_json().get("exhibition_return_flags") or []
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["flag_label"], "estuvo en exhibición")
        self.assertEqual(flags[0]["floor_days"], 200)

        # Verificar cooldown 60d: aunque está solo en CEDIS, NO entra a "Almacén sin exhibir"
        conn = self._conn()
        try:
            res_cd = compute_inventory_analysis(conn)
            unex_skus = {u["sku"] for u in res_cd["blocks"]["unexhibited_warehouse"]["rows"]}
            self.assertNotIn("SEC14-RET-01", unex_skus)
        finally:
            conn.close()

    def test_06_immutable_cuts_local_exchange_and_comunicado_exports(self) -> None:
        """Sec. 5, 10, 12: Cortes inmutables (triggers), seguimiento, traslado local y comunicado HTML/Excel sin costos."""
        self._login("direccion")
        r_cut = self.client.post("/api/inventory-analysis/cuts", json={"cut_type": "manual"})
        self.assertEqual(r_cut.status_code, 201)
        cut_id = r_cut.get_json()["cut"]["cut_id"]

        # Triggers SQLite prohíben UPDATE y DELETE en inventory_analysis_cuts
        conn = self._conn()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE inventory_analysis_cuts SET summary_text = 'hack' WHERE id = ?", (cut_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM inventory_analysis_cuts WHERE id = ?", (cut_id,))
            pc_sid = self._store_id(conn, "PC")
            p_ex = self._add_product(conn, sku="EXCH-LOC-01", name="Consola Intercambio Local", category="Auxiliares", cost=2000, list_price=6000)
            cedis_loc = self._loc_id(conn, "cedis")
            self._set_balance(conn, p_ex, cedis_loc, 3)
            conn.commit()
        finally:
            conn.close()

        # Aceptar movimiento local y completarlo sin Odoo
        r_acc = self.client.post(
            "/api/inventory-analysis/actions/accept-store-movements",
            json={
                "store_id": pc_sid,
                "cut_id": cut_id,
                "items": [{"product_id": p_ex, "movement": "Entra de CEDIS", "pieces": 1, "movement_explanation": "Prueba local"}],
            },
        )
        self.assertEqual(r_acc.status_code, 201)
        req_id = r_acc.get_json()["exchange_request_id"]
        self.assertTrue(r_acc.get_json()["odoo_sync_pending"])

        r_comp = self.client.post(f"/api/inventory-analysis/exchanges/{req_id}/complete")
        self.assertEqual(r_comp.status_code, 200)
        self.assertEqual(r_comp.get_json()["status"], "realizada")

        # Verificar movimiento efectivo en inventory_balances (CEDIS 3 -> 2, PC floor 0 -> 1)
        conn = self._conn()
        try:
            cedis_loc = self._loc_id(conn, "cedis")
            pc_floor = self._loc_id(conn, "store_floor", "PC")
            self.assertEqual(
                float(conn.execute("SELECT qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?", (p_ex, cedis_loc)).fetchone()["qty_physical"]),
                2.0,
            )
            self.assertEqual(
                float(conn.execute("SELECT qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?", (p_ex, pc_floor)).fetchone()["qty_physical"]),
                1.0,
            )
        finally:
            conn.close()

        # Comunicado imprimible HTML y Excel sin costos ni márgenes
        r_html = self.client.get(f"/api/inventory-analysis/store-comunicado/{pc_sid}")
        self.assertEqual(r_html.status_code, 200)
        html_txt = r_html.get_data(as_text=True)
        self.assertIn("Comunicado de movimientos y etiquetas", html_txt)
        self.assertNotIn("margen", html_txt.lower())

        r_xlsx = self.client.get(f"/api/inventory-analysis/store-comunicado/{pc_sid}?format=xlsx")
        self.assertEqual(r_xlsx.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.data))
        headers = [cell.value for cell in wb.active[1]]
        self.assertIn("Descuento (%)", headers)
        self.assertIn("Precio con descuento", headers)
        for h in headers:
            self.assertNotIn("costo", str(h).lower())
            self.assertNotIn("margen", str(h).lower())

    def test_07_rbac_gerente_tienda_sanitization_determinism_and_no_odoo(self) -> None:
        """RBAC estricto para gerente_tienda (cero financieros, permite comparativo), determinismo y cero Odoo."""
        # 1. Cero referencias a odoo_adapter / odoo_readonly en motor y API nueva
        api_src = (PANEL_ROOT / "routes" / "inventory_analysis_api.py").read_text(encoding="utf-8")
        eng_src = (PANEL_ROOT / "engines" / "inventory_analysis_engine.py").read_text(encoding="utf-8")
        self.assertNotIn("odoo_adapter", api_src)
        self.assertNotIn("odoo_readonly", api_src)
        self.assertNotIn("odoo_adapter", eng_src)
        self.assertNotIn("odoo_readonly", eng_src)

        # 2. Determinismo: dos corridas consecutivas dan JSON idéntico byte a byte
        conn = self._conn()
        try:
            run1 = json.dumps(compute_inventory_analysis(conn), sort_keys=True, ensure_ascii=False)
            run2 = json.dumps(compute_inventory_analysis(conn), sort_keys=True, ensure_ascii=False)
            self.assertEqual(run1, run2)
            col_sid = self._store_id(conn, "COL")
        finally:
            conn.close()

        # 3. gerente_tienda (tienda_pc) solo ve su tienda, cero claves financieras
        self._login("tienda_pc")
        r_gt = self.client.get("/api/inventory-analysis")
        self.assertEqual(r_gt.status_code, 200)
        gt_json = r_gt.get_json()
        self.assertEqual(gt_json["role_view"], "gerente_tienda")
        self.assertEqual(len(gt_json["stores"]), 1)
        self.assertEqual(gt_json["stores"][0]["code"], "PC")
        leaked = _find_forbidden_keys(gt_json)
        self.assertEqual(leaked, [], f"Claves financieras filtradas a gerente_tienda: {leaked}")

        # gerente_tienda recibe 403 si pide otra tienda
        r_other = self.client.get(f"/api/inventory-analysis?store_id={col_sid}")
        self.assertEqual(r_other.status_code, 403)

        # gerente_tienda recibe 403 en comunicado de otra tienda
        r_com_403 = self.client.get(f"/api/inventory-analysis/store-comunicado/{col_sid}")
        self.assertEqual(r_com_403.status_code, 403)

    def test_08_audit_hardening_xss_conservation_rbac_and_idempotency(self) -> None:
        """Regresión de auditoría Claude+ChatGPT: anti-XSS fotos, conservación de stock/apartados, RBAC ejecución, auto-vínculo Sec. 14 e idempotencia."""
        conn = self._conn()
        try:
            pc_sid = self._store_id(conn, "PC")
            col_sid = self._store_id(conn, "COL")
            pc_floor = self._loc_id(conn, "store_floor", "PC")
            cedis_loc = self._loc_id(conn, "cedis")
            p_sec = self._add_product(conn, sku="AUDIT-SEC-01", name="Sofá Auditoría", category="Salas", cost=5000, list_price=18000, current_discount_pct=20.0)
            p_res = self._add_product(conn, sku="AUDIT-RES-01", name="Sofá Apartado", category="Salas", cost=5000, list_price=18000)
            self._set_balance(conn, p_sec, pc_floor, 1, reserved=0)
            self._set_balance(conn, p_sec, cedis_loc, 2, reserved=0)
            self._set_balance(conn, p_res, pc_floor, 1, reserved=1)  # 0 disponibles (todo apartado)
            conn.commit()
        finally:
            conn.close()

        full_checklist = {k: "OK" for k, _ in INSPECTION_CHECKLIST_KEYS}

        # 1. Anti-XSS: HTML camuflado como foto con mime_type text/html es rechazado (400)
        self._login("tienda_pc")
        html_b64 = base64.b64encode(b"<html><script>alert(1)</script></html>").decode("ascii")
        r_xss = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": p_sec,
                "origin_store_id": pc_sid,
                "qty": 1,
                "checklist": full_checklist,
                "photos": [
                    {"filename": "x1.html", "mime_type": "text/html", "content_base64": html_b64},
                    {"filename": "x2.html", "mime_type": "text/html", "content_base64": html_b64},
                ],
            },
        )
        self.assertEqual(r_xss.status_code, 400)

        # 2. Conservación de stock y apartados: pieza apartada (disponible=0) es rechazada (400)
        r_resv = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": p_res,
                "origin_store_id": pc_sid,
                "qty": 1,
                "checklist": full_checklist,
                "photos": [
                    {"filename": "f1.png", "content_base64": TINY_PNG_B64},
                    {"filename": "f2.png", "content_base64": TINY_PNG_B64},
                ],
            },
        )
        self.assertEqual(r_resv.status_code, 400)

        # 3. Movimiento inválido rechazado (400) y extracción desde otra tienda prohibida a gerente_tienda (403)
        r_unk = self.client.post(
            "/api/inventory-analysis/actions/accept-store-movements",
            json={"store_id": pc_sid, "items": [{"product_id": p_sec, "movement": "Inventado", "pieces": 1}]},
        )
        self.assertEqual(r_unk.status_code, 400)
        r_pull = self.client.post(
            "/api/inventory-analysis/actions/accept-store-movements",
            json={"store_id": pc_sid, "items": [{"product_id": p_sec, "movement": "Llega de otra tienda", "origin_store_id": col_sid, "pieces": 1}]},
        )
        self.assertEqual(r_pull.status_code, 403)

        # 4. Aceptar Regresa a CEDIS -> gerente_tienda NO puede auto-ejecutarlo (403) -> auto-vincula al hacer inspect-store
        r_acc = self.client.post(
            "/api/inventory-analysis/actions/accept-store-movements",
            json={"store_id": pc_sid, "items": [{"product_id": p_sec, "movement": "Regresa a CEDIS", "pieces": 1}]},
        )
        self.assertEqual(r_acc.status_code, 201)
        req_id = r_acc.get_json()["exchange_request_id"]

        r_self_exec = self.client.post(f"/api/inventory-analysis/exchanges/{req_id}/complete")
        self.assertEqual(r_self_exec.status_code, 403)

        r_insp_st = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": p_sec,
                "origin_store_id": pc_sid,
                "qty": 1,
                "checklist": full_checklist,
                "photos": [
                    {"filename": "p1.png", "content_base64": TINY_PNG_B64},
                    {"filename": "p2.png", "content_base64": TINY_PNG_B64},
                ],
            },
        )
        self.assertEqual(r_insp_st.status_code, 201)
        insp_id = r_insp_st.get_json()["inspection_id"]
        pid_photo = r_insp_st.get_json()["photo_ids"][0]

        # Cabeceras anti-XSS al servir la foto
        r_ph = self.client.get(f"/api/inventory-analysis/returns/photos/{pid_photo}")
        self.assertEqual(r_ph.status_code, 200)
        self.assertEqual(r_ph.mimetype, "image/png")
        self.assertEqual(r_ph.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'none'", r_ph.headers.get("Content-Security-Policy") or "")

        # Repetir inspect-store sin stock disponible restante falla (400)
        r_dup_st = self.client.post(
            "/api/inventory-analysis/returns/inspect-store",
            json={
                "product_id": p_sec,
                "origin_store_id": pc_sid,
                "qty": 1,
                "checklist": full_checklist,
                "photos": [
                    {"filename": "p1.png", "content_base64": TINY_PNG_B64},
                    {"filename": "p2.png", "content_base64": TINY_PNG_B64},
                ],
            },
        )
        self.assertEqual(r_dup_st.status_code, 400)

        # 5. Dictamen CEDIS no_apta: marca unidad sin alterar descuento global de unidades sanas + completa exchange_request auto-vinculado
        self._login("almacen")
        r_no_apta = self.client.post(
            "/api/inventory-analysis/returns/inspect-cedis",
            json={"store_inspection_id": insp_id, "matches_store_declaration": True, "verdict": "no_apta", "notes": "Daño estructural"},
        )
        self.assertEqual(r_no_apta.status_code, 201)

        # Repetir dictamen sobre la misma inspección falla (400) por reclamo atómico
        r_dup_cedis = self.client.post(
            "/api/inventory-analysis/returns/inspect-cedis",
            json={"store_inspection_id": insp_id, "matches_store_declaration": True, "verdict": "no_apta"},
        )
        self.assertEqual(r_dup_cedis.status_code, 400)

        conn = self._conn()
        try:
            # El descuento global del producto sano en CEDIS sigue en 20.0% (no se sobrescribió a 55%)
            disc_global = float(conn.execute("SELECT current_discount_pct FROM products WHERE id = ?", (p_sec,)).fetchone()["current_discount_pct"])
            self.assertEqual(disc_global, 20.0)
            # La solicitud auto-vinculada quedó 'realizada'
            ex_st = conn.execute("SELECT status FROM exchange_requests WHERE id = ?", (req_id,)).fetchone()["status"]
            self.assertEqual(ex_st, "realizada")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
