"""Pruebas automatizadas de motores deterministas, D2 (>90d) y D5 (sin LLM / parámetros en BD)."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PANEL_ROOT = Path(__file__).resolve().parent.parent
if str(PANEL_ROOT) not in sys.path:
    sys.path.insert(0, str(PANEL_ROOT))

from db import get_connection, init_db, set_param_value
from engines import load_param_resolver
from engines.budget_engine import simulate_budget
from engines.narrative_engine import NarrativeAdapter
from engines.pipeline import preview_parameter_change, recompute_all
from engines.sales_engine import compute_sales_engine
from seed_data import seed_all


class TestEnginesAndRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_dir = tempfile.mkdtemp(prefix="creata_engines_test_")
        cls.db_path = os.path.join(cls.tmp_dir, "test_engines.db")
        init_db(cls.db_path)
        seed_all(cls.db_path)
        conn = get_connection(cls.db_path)
        try:
            cls.base_result = recompute_all(conn, write_cache=True, auto_sync_photos=False)
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def _fresh_conn(self):
        return get_connection(self.db_path)

    def test_pipeline_populates_all_products_and_caches(self) -> None:
        rows = self.base_result["panel_rows"]
        self.assertGreaterEqual(len(rows), 35)
        self.assertGreaterEqual(len(self.base_result["budgets"]["categories"]), 5)

        conn = self._fresh_conn()
        try:
            cached = conn.execute("SELECT COUNT(*) FROM panel_cache").fetchone()[0]
            self.assertEqual(cached, len(rows))
        finally:
            conn.close()

    def test_d2_overdue_po_over_90_days_excluded_and_param_driven(self) -> None:
        """D2: OC vencidas >90 días se excluyen de Por llegar y Total para vender, gobernado por parámetro."""
        over90_rows = [r for r in self.base_result["panel_rows"] if r.get("has_overdue_90")]
        self.assertGreater(len(over90_rows), 0, "Debe existir al menos un producto con OC vencida >90 días")

        for r in over90_rows:
            self.assertGreater(r["overdue_90_qty"], 0)
            self.assertIn("Orden vencida más de 90 días", r["alert_names"])
            self.assertEqual(r["total_to_sell"], r["available_today"] + r["incoming_qty"])

        # Probar desactivando el parámetro en BD (PM Sec. 21.5: cero constantes fijas)
        tmp_db = os.path.join(self.tmp_dir, "test_d2_toggle.db")
        shutil.copy2(self.db_path, tmp_db)
        conn = get_connection(tmp_db)
        try:
            set_param_value(conn, "exclude_po_overdue_enabled", False)
            conn.commit()
            res_included = recompute_all(conn, write_cache=False, auto_sync_photos=False)
            by_sku_excl = {r["sku"]: r for r in over90_rows}
            by_sku_incl = {r["sku"]: r for r in res_included["panel_rows"] if r["sku"] in by_sku_excl}
            for sku, r_excl in by_sku_excl.items():
                r_incl = by_sku_incl[sku]
                self.assertAlmostEqual(
                    r_incl["incoming_qty"],
                    r_excl["incoming_qty"] + r_excl["overdue_90_qty"],
                    places=2,
                )
                self.assertAlmostEqual(
                    r_incl["total_to_sell"],
                    r_excl["total_to_sell"] + r_excl["overdue_90_qty"],
                    places=2,
                )
        finally:
            conn.close()

    def test_d5_deterministic_narrative_without_llm(self) -> None:
        """D5 / Regla 17.10: Narrativas deterministas en español MX funcionan sin API LLM."""
        adapter = NarrativeAdapter(llm_callable=None)
        conn = self._fresh_conn()
        try:
            res = recompute_all(conn, write_cache=False, narrative_adapter=adapter, auto_sync_photos=False)
        finally:
            conn.close()

        for row in res["panel_rows"][:15]:
            self.assertTrue(row.get("why_replenish"), f"Falta why_replenish en {row['sku']}")
            self.assertTrue(row.get("why_discount"), f"Falta why_discount en {row['sku']}")
            short_txt = row.get("analysis_short") or ""
            self.assertTrue(short_txt, f"Falta analysis_short en {row['sku']}")
            self.assertLessEqual(len(short_txt.split()), 24, f"Frase corta excesiva en {row['sku']}: {short_txt}")

        findings = res["analytics"]["monthly_summary"]["findings"]
        self.assertEqual(len(findings), 5, "El resumen mensual debe contener 5 hallazgos")
        for f in findings:
            self.assertTrue(f.get("title") or f.get("summary") or f.get("text"))

    def test_sales_clean_monthly_only_and_peaks(self) -> None:
        """PM Sec. 16: 6 meses + promedio mensual (sin venta diaria visible), picos y Top por subcategoría."""
        for row in self.base_result["panel_rows"]:
            self.assertEqual(len(row.get("sales_6m", [])), 6)
            self.assertNotIn("daily_sales", row)
            self.assertNotIn("venta_diaria", row)
            self.assertIn(
                row.get("rotation_label"),
                {"Ganador", "Rota con descuento", "Lento", "Sin exhibir", "Normal"},
            )
            self.assertIn(
                row.get("performance_label"),
                {"Estrella", "Vaca", "Joya", "Lastre", "Promesa", "Sin clasificar"},
            )

        # Ningún producto "Rota con descuento" puede entrar al Top automático (salvo fijado manual)
        for row in self.base_result["panel_rows"]:
            if row.get("rotation_label") == "Rota con descuento" and not row.get("is_top_manual"):
                self.assertFalse(row.get("is_top"), f"{row['sku']} rota con descuento y entró a Top auto")

    def test_sell_from_store_rule_and_reference_cases(self) -> None:
        """PM Sec. 16 p. 25 y Sec. 19: Regla 'se vende desde tienda' y casos Galardi / Kassia / Live."""
        by_name = {r["name"].lower(): r for r in self.base_result["panel_rows"]}

        # Buscar Galardi, Kassia y Live
        galardi = next((r for k, r in by_name.items() if "galardi" in k), None)
        kassia = next((r for k, r in by_name.items() if "kassia" in k), None)
        live = next((r for k, r in by_name.items() if "silla" in k and "live" in k), None)

        self.assertIsNotNone(galardi, "Debe existir Sala modular Galardi en seed")
        self.assertIsNotNone(kassia, "Debe existir Sala modular Kassia en seed")
        self.assertIsNotNone(live, "Debe existir Silla Live en seed")

        # En Salas (sell_from_store=False), el piso de tienda NO suma a available_today
        floor_qty = sum(
            loc["qty_available"]
            for loc in galardi["inventory_by_location"]
            if loc.get("location_type") == "store_floor"
        )
        cedis_and_wh = sum(
            loc["qty_available"]
            for loc in galardi["inventory_by_location"]
            if loc.get("location_type") in ("cedis", "store_warehouse")
        )
        if floor_qty > 0:
            self.assertAlmostEqual(galardi["available_today"], cedis_and_wh, places=2)

        # Kassia debe mostrar sobrestock / alerta de pausar orden
        self.assertTrue(
            "Sobrestock" in kassia["alert_names"]
            or "Pausar o cancelar orden abierta" in kassia["alert_names"]
            or (kassia.get("coverage_months") or 0) > 4.0
        )

    def test_discount_maestra_caps_and_rezagado_clock(self) -> None:
        """PM Sec. 9.5 y Regla 17.7: Tope 35% y margen mínimo 35% en Maestra; Reloj de rezagados."""
        for row in self.base_result["panel_rows"]:
            if row.get("status") == "Maestra":
                self.assertLessEqual(
                    row["suggested_discount_pct"],
                    35.0,
                    f"Maestra {row['sku']} superó tope 35%: {row['suggested_discount_pct']}",
                )

        clock = self.base_result["discounts"]["rezagado_clock"]
        self.assertGreater(len(clock), 0, "Debe haber al menos un producto en Reloj de rezagados")
        for item in clock:
            self.assertIn(int(item.get("clock_discount_pct") or 0), {30, 35, 40, 45, 50, 55, 60})

    def test_budget_simulator_and_parameter_preview_do_not_mutate_db(self) -> None:
        """PM Sec. 7.3 y 7.7: Simulador y vista previa de parámetros corren en memoria sin alterar BD."""
        conn = self._fresh_conn()
        try:
            params = load_param_resolver(conn)
            sales_res = compute_sales_engine(conn, params)
            sim_cons = simulate_budget(conn, params, sales_res, scenario="conservador")
            sim_opt = simulate_budget(conn, params, sales_res, scenario="optimista")
            self.assertIsInstance(sim_cons, dict)
            self.assertIsInstance(sim_opt, dict)

            before_val = conn.execute(
                "SELECT value_text FROM parameters WHERE param_key = 'overstock_days' AND scope_type = 'global'"
            ).fetchone()[0]
            preview = preview_parameter_change(conn, "overstock_days", 90)
            after_val = conn.execute(
                "SELECT value_text FROM parameters WHERE param_key = 'overstock_days' AND scope_type = 'global'"
            ).fetchone()[0]
            self.assertEqual(before_val, after_val, "preview_parameter_change no debe modificar BD")
            self.assertIn("total_products_impacted", preview)
        finally:
            conn.close()

    def test_all_11_analytics_reports_and_9_semaphores(self) -> None:
        """PM Sec. 7.6 y Sec. 8: 11 reportes de Análisis y 9 indicadores de semáforo."""
        reports = self.base_result["analytics"]["reports"]
        expected_reports = {
            "patrones_tienda",
            "sensibilidad_precio",
            "efecto_descuento",
            "picos_proyectos",
            "nuevo_contra_viejo",
            "antiguedad_inventario",
            "rentabilidad_gmroi",
            "venta_perdida_top",
            "desempeno_proveedores",
            "calidad_sugerido",
            "productos_juntos",
        }
        self.assertEqual(set(reports.keys()), expected_reports)

        sample_row = self.base_result["panel_rows"][0]
        self.assertEqual(len(sample_row["indicators"]), 9)
        self.assertIn(sample_row["semaphore"]["color"], {"rojo", "ambar", "verde", "gris"})
        self.assertTrue(sample_row["semaphore"]["label"])
        self.assertTrue(sample_row["semaphore"]["icon"])


if __name__ == "__main__":
    unittest.main()
