"""Pruebas integrales de DOC 5 (Complemento 28 dic 2026): motor determinista, API REST y exportaciones Excel."""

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

from app import create_app
from db import get_connection, now_iso
from engines import load_param_resolver
from engines.doc5_redistribution_engine import (
    compute_adjusted_sales_metrics,
    compute_doc5_full_bundle,
    compute_doc5_slow_cycle_discount,
)
from seed_data import DEMO_USERS_CREDENTIALS
import security

CREDS = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}


class TestDoc5RedistributionAndExports(unittest.TestCase):
    def setUp(self) -> None:
        security.clear_auth_rate_limits()
        self.tmp_dir = tempfile.mkdtemp(prefix="creata_doc5_test_")
        self.db_path = os.path.join(self.tmp_dir, "doc5.db")
        self.app = create_app(
            db_path=self.db_path,
            seed=True,
            run_initial_pipeline=True,
            sync_photos_async=False,
            testing=True,
        )
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        security.clear_auth_rate_limits()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _login(self, username: str):
        self.client.post("/api/auth/logout")
        return self.client.post(
            "/api/auth/login",
            json={"username": username, "password": CREDS[username]},
        )

    def test_01_doc5_sec12_math_cases_and_cycles(self) -> None:
        """Verifica todos los casos matemáticos clave de DOC 5 Sec. 4 y Sec. 12."""
        conn = get_connection(self.db_path)
        try:
            params = load_param_resolver(conn)
        finally:
            conn.close()

        as_of = date(2026, 12, 28)

        # Caso Parma: 60 días disponible, 14 pzas -> 7.1/mes, ya NO es nuevo
        parma = compute_adjusted_sales_metrics(
            clean_units_12m=14.0,
            first_receipt_date=(as_of - timedelta(days=60)).isoformat(),
            first_sale_date=None,
            as_of=as_of,
            params=params,
        )
        self.assertFalse(parma["is_new"])
        self.assertAlmostEqual(parma["adjusted_monthly_sales_1d"], 7.1, places=1)

        # Caso Lumina: 47 días disponible, 20 pzas -> 13.0/mes, SÍ es nuevo (<60d)
        lumina = compute_adjusted_sales_metrics(
            clean_units_12m=20.0,
            first_receipt_date=(as_of - timedelta(days=47)).isoformat(),
            first_sale_date=None,
            as_of=as_of,
            params=params,
        )
        self.assertTrue(lumina["is_new"])
        self.assertAlmostEqual(lumina["adjusted_monthly_sales_1d"], 13.0, places=1)

        # Caso Noah: 146 días disponible, 37 pzas -> 7.7/mes
        noah = compute_adjusted_sales_metrics(
            clean_units_12m=37.0,
            first_receipt_date=(as_of - timedelta(days=146)).isoformat(),
            first_sale_date=None,
            as_of=as_of,
            params=params,
        )
        self.assertFalse(noah["is_new"])
        self.assertAlmostEqual(noah["adjusted_monthly_sales_1d"], 7.7, places=1)

        # Ciclos lentos DOC 5 Sec. 4
        self.assertEqual(compute_doc5_slow_cycle_discount(70, "accessories", params)["discount_pct"], 20.0)
        self.assertEqual(compute_doc5_slow_cycle_discount(95, "accessories", params)["discount_pct"], 30.0)
        self.assertEqual(compute_doc5_slow_cycle_discount(175, "furniture", params)["discount_pct"], 30.0)
        self.assertEqual(compute_doc5_slow_cycle_discount(184, "furniture", params)["discount_pct"], 35.0)
        c226 = compute_doc5_slow_cycle_discount(226, "furniture", params)
        self.assertEqual(c226["discount_pct"], 50.0)
        self.assertFalse(c226["suggest_outlet"])
        c240 = compute_doc5_slow_cycle_discount(240, "furniture", params)
        self.assertEqual(c240["discount_pct"], 50.0)
        self.assertTrue(c240["suggest_outlet"])

    def test_02_doc5_kit_fixed_display_and_discounts_rules_end_to_end(self) -> None:
        """Valida kit de camas, lámpara colgante display fijo en tienda, EXMAE 35%, sin piso margen y validación solo lectura."""
        as_of = date(2026, 12, 28)
        conn = get_connection(self.db_path)
        try:
            sup_id = int(conn.execute("SELECT id FROM suppliers LIMIT 1").fetchone()["id"])
            cedis_loc = int(conn.execute("SELECT id FROM locations WHERE location_type = 'cedis' LIMIT 1").fetchone()["id"])
            pc_floor = int(conn.execute("SELECT id FROM locations WHERE store_id = 1 AND location_type = 'store_floor' LIMIT 1").fetchone()["id"])
            pla_floor = int(conn.execute("SELECT id FROM locations WHERE store_id = 3 AND location_type = 'store_floor' LIMIT 1").fetchone()["id"])
            ts = now_iso()

            # Insertar: cama king en PC y Playa, sábanas king con excedente en PC y faltante en Playa,
            # lámpara colgante en PC (protegida) y CEDIS (evaluable), EXMAE con exceso >12m (topado 35%),
            # y producto bajo costo con formula-like name `=SUM(A1)` para verificar sanitización Excel.
            def _ins_prod(sku, name, cat, creata_cat, cost, lp, first_rcpt, kit_comp=None, kit_sz=None):
                cur = conn.execute(
                    """
                    INSERT INTO products (
                        sku, name, model_name, category, supplier_id, cost, list_price, cbm,
                        production_days, min_order_qty, order_multiple, status, creata_category,
                        allowed_formats_json, allowed_cities_json, archived,
                        first_received_date, kit_component, kit_size, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.5, 30, 1, 1, 'Maestra', ?, '["Creata","Casa Creata"]', '["Cancún","Playa del Carmen"]', 0, ?, ?, ?, ?)
                    """,
                    (sku, name, sku, cat, sup_id, cost, lp, creata_cat, first_rcpt, kit_comp, kit_sz, ts),
                )
                return int(cur.lastrowid)

            old_dt = (as_of - timedelta(days=400)).isoformat()
            pid_bed = _ins_prod("D5-CAMA-K", "Cama King Test", "Recámaras", "LINE", 8000, 20000, old_dt)
            pid_sab = _ins_prod("D5-SAB-K", "Juego Sábanas King", "Blancos", "LINE", 1000, 3000, old_dt, "sabanas", "king")
            pid_lamp = _ins_prod("D5-LAMP-COLG", "Lámpara Colgante Test", "Lámparas", "LINE", 1500, 4500, old_dt)
            pid_exmae = _ins_prod("D5-EXMAE-COV", "=CMD|' /C calc'!A0 Sofá EXMAE", "Salas", "EXMAE", 10000, 22000, old_dt)
            pid_below = _ins_prod("D5-BELOW-COST", "Silla Descontinuada Bajo Costo", "Comedores", "DESCON", 9000, 14000, old_dt)

            # Inventarios: PC ya tiene camas King seed + nuestra cama (3 total), así que 5 sábanas en PC
            # dejan 3 protegidas y 2 de excedente -> se traslada excedente a Playa antes de comprar.
            for pid, lid, q in (
                (pid_bed, pc_floor, 1),
                (pid_bed, pla_floor, 1),
                (pid_sab, pc_floor, 5),
                (pid_lamp, pc_floor, 1),
                (pid_lamp, cedis_loc, 2),
                (pid_exmae, cedis_loc, 20),
                (pid_below, cedis_loc, 2),
            ):
                conn.execute(
                    "INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at) VALUES (?, ?, ?, 0, ?)",
                    (pid, lid, q, ts),
                )

            # Venta mínima para EXMAE (12 pzas/12m -> 1/mes -> cobertura 20m > 12m -> regla 11 topada 35%)
            conn.execute(
                """
                INSERT INTO sales_history (
                    sale_date, folio, product_id, sku, store_id, units, net_price_unit, list_price_unit,
                    discount_pct, discount_valid, is_return, channel, order_status, source
                ) VALUES (?, 'F-D5-EXMAE', ?, 'D5-EXMAE-COV', 1, 12, 17600, 22000, 20.0, 1, 0, 'Tienda', 'Entregado', 'test')
                """,
                ((as_of - timedelta(days=40)).isoformat(), pid_exmae),
            )
            conn.commit()

            bundle = compute_doc5_full_bundle(conn, as_of=as_of)
            # Kit: Playa faltante sábanas king se cubre trasladando excedente desde PC antes de comprar
            transfers = bundle["kit_transfer_suggestions"]
            self.assertTrue(
                any(
                    t["action"] == "traslado_tienda"
                    and t["sku"] == "D5-SAB-K"
                    and t["from_store_id"] == 1
                    and t["to_store_id"] == 3
                    for t in transfers
                ),
                f"Se esperaba traslado_tienda de D5-SAB-K de PC->Playa: {transfers}",
            )
            # Lámpara colgante en tienda es display_fijo, pero sus 2 pzas en CEDIS sí son evaluables
            dp_rows = bundle["display_protected"]
            self.assertTrue(any(r["sku"] == "D5-LAMP-COLG" and r["protected_type"] == "display_fijo" for r in dp_rows))
            lamp_disc = bundle["doc5_discounts"]["by_product"][pid_lamp]
            self.assertEqual(lamp_disc["evaluatable_pieces"], 2)

            # EXMAE con >12m cobertura queda topado a 35%
            exmae_disc = bundle["doc5_discounts"]["by_product"][pid_exmae]
            self.assertEqual(exmae_disc["suggested_discount_pct"], 35.0)
            self.assertTrue(exmae_disc["exmae_capped"])

            # DESCON sin venta 12m -> 55% liquidación SIN piso de margen y marca below_cost=True
            below_disc = bundle["doc5_discounts"]["by_product"][pid_below]
            self.assertEqual(below_disc["suggested_discount_pct"], 55.0)
            self.assertTrue(below_disc["below_cost"])
            self.assertTrue(below_disc["suggest_outlet"])

            # Validación trimestral es 100% solo lectura
            self.assertTrue(bundle["quarterly_threshold_validation"]["readonly"])
        finally:
            conn.close()

    def test_03_doc5_api_summary_and_excel_exports_with_rbac_d3_and_formula_safety(self) -> None:
        """Verifica /doc5-summary, /export-doc5-plan y /export-doc5-discounts: hojas exactas Sec. 9, D3 y anti-fórmulas."""
        # Inyectar un producto con nombre malicioso `=CMD|...` para validar neutralización en Excel
        conn = get_connection(self.db_path)
        try:
            conn.execute("UPDATE products SET name = ? WHERE id = 1", ("=CMD|' /C calc'!A0 Sofá Prueba",))
            conn.commit()
        finally:
            conn.close()

        # 1. Dirección consulta /api/inventory-analysis/doc5-summary -> 200 con todas las secciones
        self.assertEqual(self._login("direccion").status_code, 200)
        r_bad_dt = self.client.get("/api/inventory-analysis/doc5-summary?as_of=fecha-invalida")
        self.assertEqual(r_bad_dt.status_code, 400)

        r_sum = self.client.get("/api/inventory-analysis/doc5-summary?as_of=2026-12-28")
        self.assertEqual(r_sum.status_code, 200, r_sum.get_data(as_text=True))
        body = r_sum.get_json()
        for key in (
            "as_of",
            "stores",
            "protected_display",
            "bed_kit_board",
            "kit_transfer_suggestions",
            "display_protected",
            "doc5_discounts",
            "doc5_redistribution",
            "winners_by_store",
            "quarterly_threshold_validation",
        ):
            self.assertIn(key, body)
        self.assertGreaterEqual(len(body["stores"]), 3)

        # 2. Dirección descarga Plan de redistribución Excel -> hojas exactas DOC 5 Sec. 9
        r_plan = self.client.get("/api/inventory-analysis/export-doc5-plan?as_of=2026-12-28")
        self.assertEqual(r_plan.status_code, 200)
        self.assertIn("spreadsheetml", r_plan.content_type)
        wb_plan = openpyxl.load_workbook(io.BytesIO(r_plan.data))
        plan_sheets = wb_plan.sheetnames
        for req_sheet in (
            "Resumen",
            "Almacén sin exhibir",
            "Órdenes sin coherencia",
            "Ganadores por tienda",
            "Fuera del análisis",
            "Kit de camas",
            "Display protegido",
        ):
            self.assertIn(req_sheet, plan_sheets, f"Falta hoja obligatoria '{req_sheet}' en {plan_sheets}")
        # Debe haber además una hoja por cada tienda activa
        self.assertGreaterEqual(len(plan_sheets), 7 + len(body["stores"]))
        wb_plan.close()

        # 3. Dirección descarga Descuentos sugeridos Excel -> 5 hojas exactas DOC 5 Sec. 9 y anti-fórmulas
        r_disc = self.client.get("/api/inventory-analysis/export-doc5-discounts?as_of=2026-12-28")
        self.assertEqual(r_disc.status_code, 200)
        wb_disc = openpyxl.load_workbook(io.BytesIO(r_disc.data))
        self.assertEqual(
            wb_disc.sheetnames,
            ["Resumen", "Descuentos por producto", "Nuevos en evaluación", "No descontar", "TOP con exceso"],
        )
        # Verificar que ninguna celda empieza con fórmula viva `=CMD`
        for ws in wb_disc.worksheets:
            for row in ws.iter_rows(values_only=True):
                for cell_val in row:
                    if isinstance(cell_val, str):
                        self.assertFalse(cell_val.startswith("=CMD"), f"Fórmula sin neutralizar en {ws.title}: {cell_val}")
        wb_disc.close()

        # 4. RBAC D3 para gerente_tienda (tienda_pc, store_id=1):
        #    - Bloquea consulta/export de otra tienda (403)
        #    - /doc5-summary solo incluye su tienda y 0 claves financieras
        #    - Excel Plan solo tiene 1 hoja de tienda y 0 columnas de costo/margen
        #    - Excel Descuentos tiene 0 columnas de costo/margen/bajo costo
        self.assertEqual(self._login("tienda_pc").status_code, 200)
        self.assertEqual(self.client.get("/api/inventory-analysis/doc5-summary?store_id=2").status_code, 403)
        self.assertEqual(self.client.get("/api/inventory-analysis/export-doc5-plan?store_id=2").status_code, 403)

        r_gt_sum = self.client.get("/api/inventory-analysis/doc5-summary?as_of=2026-12-28")
        self.assertEqual(r_gt_sum.status_code, 200)
        gt_body = r_gt_sum.get_json()
        self.assertEqual(len(gt_body["stores"]), 1)
        self.assertEqual(gt_body["stores"][0]["id"], 1)
        gt_raw = r_gt_sum.get_data(as_text=True).lower()
        for forbidden in ('"unit_cost"', '"cost_value"', '"margin_after_pct"', '"open_po_cost"', '"cedis_cost_value"'):
            self.assertNotIn(forbidden, gt_raw)

        r_gt_plan = self.client.get("/api/inventory-analysis/export-doc5-plan?as_of=2026-12-28")
        self.assertEqual(r_gt_plan.status_code, 200)
        wb_gt_plan = openpyxl.load_workbook(io.BytesIO(r_gt_plan.data))
        # Exactamente 7 hojas globales + 1 sola hoja de su tienda = 8 hojas
        self.assertEqual(len(wb_gt_plan.sheetnames), 8, f"Gerente tienda vio demasiadas hojas: {wb_gt_plan.sheetnames}")
        for ws in wb_gt_plan.worksheets:
            for row in ws.iter_rows(values_only=True):
                for cell_val in row:
                    if isinstance(cell_val, str):
                        low = cell_val.lower()
                        self.assertNotIn("costo", low, f"Fuga de costo en hoja {ws.title}: {cell_val}")
                        self.assertNotIn("margen", low, f"Fuga de margen en hoja {ws.title}: {cell_val}")
        wb_gt_plan.close()

        r_gt_disc = self.client.get("/api/inventory-analysis/export-doc5-discounts?as_of=2026-12-28")
        self.assertEqual(r_gt_disc.status_code, 200)
        wb_gt_disc = openpyxl.load_workbook(io.BytesIO(r_gt_disc.data))
        for ws in wb_gt_disc.worksheets:
            for row in ws.iter_rows(values_only=True):
                for cell_val in row:
                    if isinstance(cell_val, str):
                        low = cell_val.lower()
                        self.assertNotIn("costo", low, f"Fuga de costo en hoja {ws.title}: {cell_val}")
                        self.assertNotIn("margen", low, f"Fuga de margen en hoja {ws.title}: {cell_val}")
        wb_gt_disc.close()


if __name__ == "__main__":
    unittest.main()
