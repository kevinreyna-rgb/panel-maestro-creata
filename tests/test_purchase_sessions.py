"""Pruebas integrales del Complemento: Sesión de Compra por Categoría con Selección de Líneas.

Valida:
- Blindaje F0: C1 (bloqueo de doble aprobación), C3 (OC draft contada en comprometido/en camino),
  C5 (calendario HANGKAI 50/50 vs importado 30/70), C7 (folios seguros).
- Criterio (a): Ninguna OC se crea con líneas no seleccionadas (0 preselección).
- Criterio (b): Una línea con OC en borrador o en aprobación no se puede volver a seleccionar.
- Criterio (c): Al exceder el tope duro de la categoría, el envío se bloquea hasta autorización
  de Dirección con contraseña personal y registro en bitácora.
- Criterio (d): Dos categorías del mismo proveedor dentro de la ventana de corte generan una sola OC.
- Criterio (e): Cada decisión (seleccionar, cambiar cantidad, posponer, descartar, devolver, aprobar)
  queda en bitácora inalterable.
- Criterio (f): Proveedores de importación (HANGKAI, G&C, ADS) acumulan en canasta entre sesiones
  y categorías y no generan OC hasta cerrar la canasta.
- Cierre de sesión con resumen, tablero 'Pendientes de decisión', aprendizaje histórico calibrando
  'Por qué', devolución con comentario, confirmación de OC borrador y RBAC (gerente_comercial ve
  estados y motivos; gerente_tienda nunca recibe financieros).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app
from db import get_connection, init_db, set_param_value
from engines import load_param_resolver
from engines.budget_engine import compute_payment_calendar
from engines.pipeline import recompute_all
from seed_data import DEMO_USERS_CREDENTIALS, seed_all

CREDS = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}


class TestPurchaseSessionsComplemento(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_ps.db"
        init_db(self.db_path)
        seed_all(self.db_path)

        # Ajustar datos deterministas para probar todos los escenarios (a-f)
        conn = get_connection(self.db_path, reuse=False)
        try:
            # Asegurar proveedores nacionales e importados claros y al menos 2 categorías con mismo proveedor
            sup_nac = conn.execute("SELECT id, name FROM suppliers WHERE origin = 'nacional' ORDER BY id LIMIT 1").fetchone()
            self.sup_nac_id = int(sup_nac["id"])
            self.sup_nac_name = sup_nac["name"]

            # Garantizar proveedor importado ADS con 30/70 a 60d post-producción y HANGKAI con 50/50 recepción
            ads = conn.execute("SELECT id FROM suppliers WHERE LOWER(name) LIKE '%ads%' LIMIT 1").fetchone()
            if not ads:
                cur = conn.execute(
                    """
                    INSERT INTO suppliers (
                        code, name, origin, currency, freight_days, freight_pct, freight_certified,
                        payment_advance_pct, payment_delivery_pct, payment_credit_pct, credit_days,
                        payment_trigger_event, production_days_backup, container_cbm_capacity,
                        conditions_status, active, created_at
                    ) VALUES (
                        'ADS_T', 'ADS', 'importado', 'USD', 45, 55.0, 1,
                        30.0, 0.0, 70.0, 60, 'produccion_terminada', 40, 68.0,
                        'OK', 1, '2026-01-01T00:00:00+00:00'
                    )
                    """
                )
                self.sup_imp_id = int(cur.lastrowid)
            else:
                self.sup_imp_id = int(ads["id"])
                conn.execute(
                    """
                    UPDATE suppliers SET origin='importado', freight_pct=55.0,
                        payment_advance_pct=30.0, payment_delivery_pct=0.0, payment_credit_pct=70.0,
                        credit_days=60, payment_trigger_event='produccion_terminada'
                    WHERE id = ?
                    """,
                    (self.sup_imp_id,),
                )

            hk = conn.execute("SELECT id FROM suppliers WHERE LOWER(name) LIKE '%hangkai%' LIMIT 1").fetchone()
            if not hk:
                cur = conn.execute(
                    """
                    INSERT INTO suppliers (
                        code, name, origin, currency, freight_days, freight_pct, freight_certified,
                        payment_advance_pct, payment_delivery_pct, payment_credit_pct, credit_days,
                        payment_trigger_event, production_days_backup, container_cbm_capacity,
                        conditions_status, active, created_at
                    ) VALUES (
                        'HK_T', 'HANGKAI', 'importado', 'USD', 45, NULL, 0,
                        50.0, 50.0, 0.0, 0, 'recepcion', 40, 68.0,
                        'OK', 1, '2026-01-01T00:00:00+00:00'
                    )
                    """
                )
                self.sup_hk_id = int(cur.lastrowid)
            else:
                self.sup_hk_id = int(hk["id"])

            # Asegurar productos con mismo proveedor nacional en 2 categorías (Recámaras y Comedores) + 1 importado
            rec_prods = conn.execute(
                "SELECT id, sku FROM products WHERE archived = 0 AND category = 'Recámaras' ORDER BY id LIMIT 3"
            ).fetchall()
            com_prods = conn.execute(
                "SELECT id, sku FROM products WHERE archived = 0 AND category = 'Comedores' ORDER BY id LIMIT 3"
            ).fetchall()
            self.assertGreaterEqual(len(rec_prods), 2, "Debe haber al menos 2 productos en Recámaras")
            self.assertGreaterEqual(len(com_prods), 2, "Debe haber al menos 2 productos en Comedores")

            self.rec_p1 = int(rec_prods[0]["id"])
            self.rec_p2 = int(rec_prods[1]["id"])
            self.com_p1 = int(com_prods[0]["id"])
            self.com_p2 = int(com_prods[1]["id"])

            # Asignar mismo proveedor nacional a rec_p1 y com_p1 (para probar criterio d: fusión ventana)
            conn.execute("UPDATE products SET supplier_id = ?, cost = 5000.0, list_price = 18000.0, cbm = 1.2, min_order_qty = 1, order_multiple = 1, onboarding_approved = 1, status = 'Maestra' WHERE id IN (?, ?)", (self.sup_nac_id, self.rec_p1, self.com_p1))
            # Asignar proveedor importado ADS a rec_p2 y com_p2 (para probar criterio f: canasta entre categorías)
            conn.execute("UPDATE products SET supplier_id = ?, cost = 8000.0, list_price = 26000.0, cbm = 2.5, min_order_qty = 1, order_multiple = 1, onboarding_approved = 1, status = 'Maestra' WHERE id IN (?, ?)", (self.sup_imp_id, self.rec_p2, self.com_p2))

            # Configurar días de revisión por categoría (Recámaras=lunes, Comedores=miércoles)
            load_param_resolver(conn)  # asegura parámetros auxiliares
            set_param_value(conn, "purchase_review_weekday", "lunes", scope_type="category", scope_value="Recámaras")
            set_param_value(conn, "purchase_review_weekday", "miércoles", scope_type="category", scope_value="Comedores")
            set_param_value(conn, "supplier_po_merge_window_days", 7, scope_type="global", scope_value="*")

            # Limpiar OC abiertas previas sobre nuestros 4 productos de prueba para aislar escenario
            conn.execute(
                "UPDATE purchase_order_lines SET line_status = 'received', qty_received = qty_ordered WHERE product_id IN (?, ?, ?, ?)",
                (self.rec_p1, self.rec_p2, self.com_p1, self.com_p2),
            )
            conn.commit()
            recompute_all(conn, write_cache=True)
            conn.commit()
        finally:
            conn.close()

        self.app = create_app(
            db_path=self.db_path,
            seed=False,
            run_initial_pipeline=False,
            sync_photos_async=False,
            testing=True,
        )

    def tearDown(self) -> None:
        try:
            self._tmp.cleanup()
        except Exception:
            pass

    def _login(self, username: str):
        client = self.app.test_client()
        r = client.post("/api/auth/login", json={"username": username, "password": CREDS[username]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return client

    def test_01_criteria_a_b_c_e_and_double_approval_guard(self) -> None:
        """Valida criterios a, b, c, e, concurrencia optimista, devolución con comentario y bloqueo C1."""
        c_compras = self._login("compras")
        c_dir = self._login("direccion")
        c_com = self._login("comercial")
        c_tienda = self._login("tienda_pc")

        # 1. Calendario de categorías
        r_sched = c_compras.get("/api/purchase-sessions/schedule")
        self.assertEqual(r_sched.status_code, 200)
        sched = r_sched.get_json()
        rec_sched = next(x for x in sched["categories"] if x["category"] == "Recámaras")
        self.assertEqual(rec_sched["review_weekday"], "lunes")

        # 2. Abrir sesión de Recámaras — NINGUNA línea llega preseleccionada (Criterio a)
        r_open = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"})
        self.assertEqual(r_open.status_code, 201, r_open.get_data(as_text=True))
        sdata = r_open.get_json()
        sid = sdata["session"]["id"]
        self.assertEqual(sdata["totals"]["selected_count"], 0)
        self.assertFalse(sdata["totals"]["can_send_to_preview"])
        for ln in sdata["lines"]:
            self.assertNotEqual(ln["state"], "seleccionado", "Ninguna línea puede llegar preseleccionada")

        # Intentar enviar con 0 seleccionadas -> debe fallar (Criterio a)
        r_empty = c_compras.post(f"/api/purchase-sessions/{sid}/preview", json={})
        self.assertEqual(r_empty.status_code, 400)

        # Buscar línea nacional rec_p1
        ln_p1 = next(x for x in sdata["lines"] if x["product_id"] == self.rec_p1)
        self.assertGreater(ln_p1["unit_cost_with_iva"], ln_p1["unit_cost_no_iva"])

        # 3. Seleccionar con cantidad enorme que excede el tope duro de Recámaras (Criterio c)
        r_sel = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{ln_p1['id']}",
            json={"state": "seleccionado", "qty": 5000, "version": ln_p1["version"]},
        )
        self.assertEqual(r_sel.status_code, 200, r_sel.get_data(as_text=True))
        sel_body = r_sel.get_json()
        self.assertEqual(sel_body["line"]["qty_edited"], 1)
        self.assertEqual(sel_body["line"]["qty_edited_by"], "compras")
        self.assertTrue(sel_body["totals"]["exceeds_hard_cap"])
        self.assertFalse(sel_body["totals"]["can_send_to_preview"])

        # Concurrencia optimista: reenviar versión vieja -> 409
        r_stale = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{ln_p1['id']}",
            json={"qty": 10, "version": ln_p1["version"]},
        )
        self.assertEqual(r_stale.status_code, 409)

        # Enviar a previsualización sin autorización de Dirección -> bloqueado 403 (Criterio c)
        r_block = c_compras.post(f"/api/purchase-sessions/{sid}/preview", json={})
        self.assertEqual(r_block.status_code, 403)

        # Compras NO puede autorizar override de presupuesto
        r_ov_fail = c_compras.post(
            f"/api/purchase-sessions/{sid}/budget-override",
            json={"password": CREDS["compras"], "reason": "Intento no autorizado"},
        )
        self.assertEqual(r_ov_fail.status_code, 403)

        # Dirección autoriza exceso con contraseña personal + motivo
        r_ov_ok = c_dir.post(
            f"/api/purchase-sessions/{sid}/budget-override",
            json={"password": CREDS["direccion"], "reason": "Aprobado por temporada alta"},
        )
        self.assertEqual(r_ov_ok.status_code, 200, r_ov_ok.get_data(as_text=True))
        self.assertTrue(r_ov_ok.get_json()["totals"]["override_authorized"])
        self.assertTrue(r_ov_ok.get_json()["totals"]["can_send_to_preview"])

        # Ajustar cantidad a 4 piezas y enviar a previsualización
        cur_ver = sel_body["line"]["version"]
        r_adj = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{ln_p1['id']}",
            json={"qty": 4, "version": cur_ver},
        )
        self.assertEqual(r_adj.status_code, 200)

        r_prev = c_compras.post(f"/api/purchase-sessions/{sid}/preview", json={"notes": "Sesión lunes"})
        self.assertEqual(r_prev.status_code, 201, r_prev.get_data(as_text=True))
        prop_id = r_prev.get_json()["proposal_id"]
        preview = r_prev.get_json()["preview"]
        self.assertEqual(len(preview["lines"]), 1, "Solo se envía la línea explícitamente seleccionada (Criterio a)")
        self.assertEqual(preview["lines"][0]["product_id"], self.rec_p1)
        self.assertEqual(len(preview["suppliers"]), 1)

        # 4. Dirección devuelve con comentario -> regresa línea a 'seleccionado'
        r_ret = c_dir.post(
            f"/api/proposals/{prop_id}/return",
            json={"password": CREDS["direccion"], "comment": "Ajustar a 3 piezas"},
        )
        self.assertEqual(r_ret.status_code, 200, r_ret.get_data(as_text=True))
        self.assertEqual(r_ret.get_json()["proposal"]["status"], "devuelto")

        # Verificar que regresó a 'seleccionado' y Compras ajusta a 3 y reenvía
        s_after_ret = c_compras.get(f"/api/purchase-sessions/{sid}").get_json()
        ln_p1_ret = next(x for x in s_after_ret["lines"] if x["product_id"] == self.rec_p1)
        self.assertEqual(ln_p1_ret["state"], "seleccionado")
        c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{ln_p1_ret['id']}",
            json={"qty": 3, "version": ln_p1_ret["version"]},
        )
        r_prev2 = c_compras.post(f"/api/purchase-sessions/{sid}/preview", json={"notes": "Ajustado a 3"})
        self.assertEqual(r_prev2.status_code, 201)
        prop_id2 = r_prev2.get_json()["proposal_id"]

        # 5. Dirección aprueba -> crea OC en borrador ('draft') y guarda po_id/odoo_ref en línea
        r_dec = c_dir.post(
            f"/api/proposals/{prop_id2}/decide",
            json={"decision": "aprobar", "password": CREDS["direccion"], "reason": "Aprobado lunes"},
        )
        self.assertEqual(r_dec.status_code, 200, r_dec.get_data(as_text=True))
        dec_body = r_dec.get_json()
        self.assertEqual(len(dec_body["sandbox_docs"]), 1)
        po_id_created = dec_body["sandbox_docs"][0]["po_id"]
        rfq_ref = dec_body["sandbox_docs"][0]["external_ref"]

        # C1: intentar aprobar de nuevo la misma propuesta -> 409
        r_double = c_dir.post(
            f"/api/proposals/{prop_id2}/decide",
            json={"decision": "aprobar", "password": CREDS["direccion"], "reason": "Doble clic"},
        )
        self.assertEqual(r_double.status_code, 409)

        # Verificar estado en sesión: 'oc_borrador' con po_id y odoo_ref guardados
        s_after_app = c_compras.get(f"/api/purchase-sessions/{sid}").get_json()
        ln_p1_app = next(x for x in s_after_app["lines"] if x["product_id"] == self.rec_p1)
        self.assertEqual(ln_p1_app["state"], "oc_borrador")
        self.assertEqual(ln_p1_app["po_id"], po_id_created)
        self.assertEqual(ln_p1_app["odoo_ref"], rfq_ref)

        # Criterio (b): una línea con OC en borrador NO se puede volver a seleccionar
        r_resel = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{ln_p1_app['id']}",
            json={"state": "seleccionado", "qty": 2, "version": ln_p1_app["version"]},
        )
        self.assertEqual(r_resel.status_code, 409)

        # Gerente comercial puede ver estados y motivos (Sec. 9), pero no editar
        r_com_view = c_com.get(f"/api/purchase-sessions/{sid}")
        self.assertEqual(r_com_view.status_code, 200)
        r_com_edit = c_com.patch(
            f"/api/purchase-sessions/{sid}/lines/{ln_p1_app['id']}",
            json={"state": "descartado", "reason_code": "esperar"},
        )
        self.assertEqual(r_com_edit.status_code, 403)

        # Gerente de tienda no tiene acceso a sesiones de compra (403 D3 — cero fuga financiera)
        r_tienda_view = c_tienda.get(f"/api/purchase-sessions/{sid}")
        self.assertEqual(r_tienda_view.status_code, 403)
        self.assertEqual(c_tienda.get("/api/import-baskets").status_code, 403)
        self.assertEqual(c_tienda.get("/api/purchase-pending-decisions").status_code, 403)

        # Criterio (e): verificar bitácora inalterable con eventos registrados
        conn = get_connection(self.db_path, reuse=False)
        try:
            fields_logged = {
                r[0]
                for r in conn.execute("SELECT DISTINCT field_name FROM audit_log").fetchall()
            }
            for req_f in ("session_open", "session_line_state", "session_line_qty", "budget_override", "proposal_decision"):
                self.assertIn(req_f, fields_logged, f"Falta evento de bitácora: {req_f}")
        finally:
            conn.close()

    def test_02_criterion_d_merge_two_categories_single_po_and_confirm(self) -> None:
        """Criterio (d): dos categorías del mismo proveedor dentro de la ventana de corte generan una sola OC."""
        c_compras = self._login("compras")
        c_dir = self._login("direccion")

        # 1. Sesión 1 (Recámaras) -> aprueba rec_p1 -> crea OC borrador para sup_nac_id
        s1 = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"}).get_json()
        sid1 = s1["session"]["id"]
        ln1 = next(x for x in s1["lines"] if x["product_id"] == self.rec_p1)
        c_compras.patch(f"/api/purchase-sessions/{sid1}/lines/{ln1['id']}", json={"state": "seleccionado", "qty": 2, "version": ln1["version"]})
        if c_compras.get(f"/api/purchase-sessions/{sid1}/totals").get_json()["totals"]["exceeds_hard_cap"]:
            c_dir.post(f"/api/purchase-sessions/{sid1}/budget-override", json={"password": CREDS["direccion"], "reason": "Autorizado test"})
        p1 = c_compras.post(f"/api/purchase-sessions/{sid1}/preview", json={}).get_json()["proposal_id"]
        d1 = c_dir.post(f"/api/proposals/{p1}/decide", json={"decision": "aprobar", "password": CREDS["direccion"], "reason": "OC Recámaras"}).get_json()
        po1_id = d1["sandbox_docs"][0]["po_id"]
        po1_ref = d1["sandbox_docs"][0]["external_ref"]

        # 2. Sesión 2 (Comedores, mismo proveedor nacional dentro de 7 días) -> ofrece fusionar
        s2 = c_compras.post("/api/purchase-sessions/open", json={"category": "Comedores"}).get_json()
        sid2 = s2["session"]["id"]
        ln2 = next(x for x in s2["lines"] if x["product_id"] == self.com_p1)
        c_compras.patch(f"/api/purchase-sessions/{sid2}/lines/{ln2['id']}", json={"state": "seleccionado", "qty": 2, "version": ln2["version"]})
        if c_compras.get(f"/api/purchase-sessions/{sid2}/totals").get_json()["totals"]["exceeds_hard_cap"]:
            c_dir.post(f"/api/purchase-sessions/{sid2}/budget-override", json={"password": CREDS["direccion"], "reason": "Autorizado test"})
        p2_res = c_compras.post(f"/api/purchase-sessions/{sid2}/preview", json={}).get_json()
        p2_id = p2_res["proposal_id"]

        # Verificar que la previsualización ofrece la OC borrador existente de Recámaras
        sup_group = next(x for x in p2_res["preview"]["suppliers"] if x["supplier_id"] == self.sup_nac_id)
        self.assertIsNotNone(sup_group["mergeable_draft_po"])
        self.assertEqual(sup_group["mergeable_draft_po"]["po_id"], po1_id)

        # Dirección aprueba eligiendo sumar a la OC existente (po1_id)
        d2 = c_dir.post(
            f"/api/proposals/{p2_id}/decide",
            json={
                "decision": "aprobar",
                "password": CREDS["direccion"],
                "reason": "Sumar Comedores a OC borrador",
                "merge_decisions": {str(self.sup_nac_id): po1_id},
            },
        ).get_json()
        self.assertEqual(len(d2["sandbox_docs"]), 1)
        self.assertTrue(d2["sandbox_docs"][0]["merged"])
        self.assertEqual(d2["sandbox_docs"][0]["po_id"], po1_id)
        self.assertEqual(d2["sandbox_docs"][0]["external_ref"], po1_ref)

        # Verificar en BD: 1 sola OC con 2 líneas y 2 registros en purchase_order_sources
        conn = get_connection(self.db_path, reuse=False)
        try:
            pol_cnt = conn.execute("SELECT COUNT(*) FROM purchase_order_lines WHERE po_id = ?", (po1_id,)).fetchone()[0]
            src_cnt = conn.execute("SELECT COUNT(*) FROM purchase_order_sources WHERE po_id = ?", (po1_id,)).fetchone()[0]
            self.assertEqual(pol_cnt, 2)
            self.assertEqual(src_cnt, 2)
        finally:
            conn.close()

        # Confirmar OC borrador -> líneas pasan a 'oc_confirmada'
        r_cnf = c_compras.post(
            f"/api/purchase-orders/{po1_id}/confirm",
            json={"password": CREDS["compras"], "reason": "Confirmada con proveedor"},
        )
        self.assertEqual(r_cnf.status_code, 200, r_cnf.get_data(as_text=True))
        s2_after = c_compras.get(f"/api/purchase-sessions/{sid2}").get_json()
        ln2_after = next(x for x in s2_after["lines"] if x["product_id"] == self.com_p1)
        self.assertEqual(ln2_after["state"], "oc_confirmada")

    def test_03_criterion_f_import_basket_and_session_close_learning_pending(self) -> None:
        """Criterio (f): importación acumula en canasta entre categorías sin generar OC semanal + cierre y aprendizaje."""
        c_compras = self._login("compras")
        c_dir = self._login("direccion")

        # 1. Abrir sesión Recámaras y seleccionar producto importado rec_p2 (ADS) -> va a canasta, NO a sesión semanal
        s1 = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"}).get_json()
        sid1 = s1["session"]["id"]
        ln_imp1 = next(x for x in s1["lines"] if x["product_id"] == self.rec_p2)
        r_imp1 = c_compras.patch(
            f"/api/purchase-sessions/{sid1}/lines/{ln_imp1['id']}",
            json={"state": "seleccionado", "qty": 5, "version": ln_imp1["version"]},
        )
        self.assertEqual(r_imp1.status_code, 200, r_imp1.get_data(as_text=True))
        self.assertIsNotNone(r_imp1.get_json()["routed_to_basket"])
        # No debe quedar como 'seleccionado' en la sesión semanal (0 OC semanal para importados)
        self.assertEqual(r_imp1.get_json()["totals"]["selected_count"], 0)

        # Marcar otra línea de Recámaras como descartada con motivo y otra como pospuesta
        other_ln = next(x for x in s1["lines"] if x["product_id"] == self.rec_p1)
        c_compras.patch(
            f"/api/purchase-sessions/{sid1}/lines/{other_ln['id']}",
            json={"state": "descartado", "reason_code": "negociar", "version": other_ln["version"]},
        )

        # Forzar una línea roja sin decisión para validar tablero 'Pendientes de decisión'
        conn = get_connection(self.db_path, reuse=False)
        try:
            red_candidate = conn.execute(
                "SELECT id FROM purchase_session_lines WHERE session_id = ? AND state = 'sugerido' LIMIT 1",
                (sid1,),
            ).fetchone()
            if red_candidate:
                conn.execute("UPDATE purchase_session_lines SET is_red_line = 1 WHERE id = ?", (red_candidate["id"],))
                conn.commit()
        finally:
            conn.close()

        # Cerrar sesión Recámaras -> resumen + aprendizaje + tablero de pendientes
        r_close = c_compras.post(f"/api/purchase-sessions/{sid1}/close", json={})
        self.assertEqual(r_close.status_code, 200, r_close.get_data(as_text=True))
        close_sum = r_close.get_json()["summary"]
        self.assertEqual(close_sum["lines_import_basket"], 1)
        self.assertEqual(close_sum["lines_discarded"], 1)

        # Verificar tablero 'Pendientes de decisión' y aprendizaje registrado
        r_pend = c_compras.get("/api/purchase-pending-decisions")
        self.assertEqual(r_pend.status_code, 200)
        if red_candidate:
            self.assertGreaterEqual(r_pend.get_json()["count"], 1)

        r_learn = c_compras.get("/api/purchase-learning")
        self.assertEqual(r_learn.status_code, 200)
        self.assertGreaterEqual(len(r_learn.get_json()["items"]), 1)

        # 2. Abrir sesión Comedores y seleccionar producto importado com_p2 (ADS) -> acumula en la MISMA canasta
        s2 = c_compras.post("/api/purchase-sessions/open", json={"category": "Comedores"}).get_json()
        sid2 = s2["session"]["id"]
        ln_imp2 = next(x for x in s2["lines"] if x["product_id"] == self.com_p2)
        c_compras.patch(
            f"/api/purchase-sessions/{sid2}/lines/{ln_imp2['id']}",
            json={"state": "seleccionado", "qty": 4, "version": ln_imp2["version"]},
        )

        # Consultar canastas: ADS tiene 2 líneas de 2 categorías, CBM acumulado, anticipo 30% y saldo 70%
        baskets = c_compras.get("/api/import-baskets").get_json()["baskets"]
        ads_b = next(x for x in baskets if x["supplier_id"] == self.sup_imp_id)
        self.assertEqual(ads_b["lines_count"], 2)
        self.assertEqual(sorted(ads_b["categories"]), ["Comedores", "Recámaras"])
        self.assertGreater(ads_b["total_cbm"], 0)
        self.assertEqual(ads_b["cashflow"]["advance_pct"], 30.0)
        self.assertEqual(ads_b["cashflow"]["credit_pct"], 70.0)
        self.assertEqual(ads_b["cashflow"]["credit_days"], 60)

        # Cerrar canasta -> envía a previsualización y solo entonces genera OC al aprobar Dirección
        r_bclose = c_compras.post(
            f"/api/import-baskets/{self.sup_imp_id}/close",
            json={"password": CREDS["compras"], "reason": "Embarque contenedor Q4"},
        )
        self.assertEqual(r_bclose.status_code, 201, r_bclose.get_data(as_text=True))
        b_prop_id = r_bclose.get_json()["proposal_id"]
        self.assertEqual(len(r_bclose.get_json()["preview"]["lines"]), 2)

        r_bdec = c_dir.post(
            f"/api/proposals/{b_prop_id}/decide",
            json={"decision": "aprobar", "password": CREDS["direccion"], "reason": "Aprobar embarque ADS"},
        )
        self.assertEqual(r_bdec.status_code, 200, r_bdec.get_data(as_text=True))
        self.assertEqual(len(r_bdec.get_json()["sandbox_docs"]), 1)

    def test_04_hangkai_payment_calendar_respects_reception_trigger(self) -> None:
        """F0/C5: HANGKAI (50/50 contra recepción) programa liquidación a llegada y no a producción+60d."""
        conn = get_connection(self.db_path, reuse=False)
        try:
            conn.execute(
                """
                UPDATE suppliers
                SET payment_advance_pct = 50.0, payment_delivery_pct = 50.0,
                    payment_credit_pct = 0.0, credit_days = 0, payment_trigger_event = 'recepcion'
                WHERE id = ?
                """,
                (self.sup_hk_id,),
            )
            conn.commit()
            params = load_param_resolver(conn)
            sup = dict(conn.execute("SELECT * FROM suppliers WHERE id = ?", (self.sup_hk_id,)).fetchone())
            from engines.purchase_session_engine import _compute_supplier_cashflow
            from datetime import date

            cf = _compute_supplier_cashflow(
                sup,
                subtotal_no_iva=100000.0,
                freight_amount=35000.0,
                max_prod_days=40,
                as_of=date(2026, 12, 18),
                params=params,
            )
            self.assertEqual(cf["advance_pct"], 50.0)
            self.assertEqual(cf["delivery_pct"], 50.0)
            liq = next(e for e in cf["events"] if e["kind"] == "liquidacion")
            self.assertEqual(liq["date"], cf["arrival_est"])
        finally:
            conn.close()

    def test_05_audit_hardening_claude_and_chatgpt(self) -> None:
        """Regresión auditoría Claude+ChatGPT: C1/C2 override único y multi-lote, C3 ventana vencida 409,
        C6 liberar bloqueo al cancelar OC borrador, C7 validar pendiente real, C8 devolución en sesión cerrada,
        C9 devolución de canasta con otra abierta."""
        c_compras = self._login("compras")
        c_dir = self._login("direccion")

        # 1. C1/C2: Override presupuestal se consume al enviar y lote 1 cuenta en comprometido para lote 2
        s1 = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"}).get_json()
        sid1 = s1["session"]["id"]
        nac_lines = [x for x in s1["lines"] if not x["is_import_supplier"] and not x["locked"]]
        self.assertGreaterEqual(len(nac_lines), 1)
        l1 = nac_lines[0]
        c_compras.patch(f"/api/purchase-sessions/{sid1}/lines/{l1['id']}", json={"state": "seleccionado", "qty": 5000, "version": l1["version"]})
        c_dir.post(f"/api/purchase-sessions/{sid1}/budget-override", json={"password": CREDS["direccion"], "reason": "Autorizado lote 1"})
        r_p1 = c_compras.post(f"/api/purchase-sessions/{sid1}/preview", json={})
        self.assertEqual(r_p1.status_code, 201)
        p1_id = r_p1.get_json()["proposal_id"]

        # Verificar que el override fue consumido y comprometido incluye el lote 1
        t_after = c_compras.get(f"/api/purchase-sessions/{sid1}/totals").get_json()["totals"]
        self.assertFalse(t_after["override_authorized"])
        self.assertGreater(t_after["committed_cost"], 0)

        # C7: resolve_pending_red_decision rechaza línea que NO es pendiente de sesión cerrada (409)
        r_bad_pend = c_compras.post(
            f"/api/purchase-pending-decisions/{l1['id']}/resolve",
            json={"decision": "descartado", "reason_code": "esperar"},
        )
        self.assertEqual(r_bad_pend.status_code, 409)

        # C8: Cerrar sesión con lote 1 en previsualización y luego Dirección devuelve -> pasa a 'sugerido' sin huérfanos
        r_cl = c_compras.post(f"/api/purchase-sessions/{sid1}/close", json={})
        self.assertEqual(r_cl.status_code, 200)
        r_ret = c_dir.post(f"/api/proposals/{p1_id}/return", json={"password": CREDS["direccion"], "comment": "Revisar siguiente semana"})
        self.assertEqual(r_ret.status_code, 200)
        s1_after = c_compras.get(f"/api/purchase-sessions/{sid1}").get_json()
        l1_after = next(x for x in s1_after["lines"] if x["id"] == l1["id"])
        self.assertEqual(l1_after["state"], "sugerido")

        # 2. C3 + C6: Crear OC borrador, vencer su ventana -> fusión debe responder 409; cancelar OC -> libera producto
        s2 = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"}).get_json()
        sid2 = s2["session"]["id"]
        ln_rec = next(x for x in s2["lines"] if x["product_id"] == self.rec_p1)
        c_compras.patch(f"/api/purchase-sessions/{sid2}/lines/{ln_rec['id']}", json={"state": "seleccionado", "qty": 2, "version": ln_rec["version"]})
        if c_compras.get(f"/api/purchase-sessions/{sid2}/totals").get_json()["totals"]["exceeds_hard_cap"]:
            c_dir.post(f"/api/purchase-sessions/{sid2}/budget-override", json={"password": CREDS["direccion"], "reason": "Test"})
        p2 = c_compras.post(f"/api/purchase-sessions/{sid2}/preview", json={}).get_json()["proposal_id"]
        d2 = c_dir.post(f"/api/proposals/{p2}/decide", json={"decision": "aprobar", "password": CREDS["direccion"], "reason": "OC borrador"}).get_json()
        po_draft_id = d2["sandbox_docs"][0]["po_id"]

        # Vencer ventana de corte manualmente en BD
        conn = get_connection(self.db_path, reuse=False)
        try:
            conn.execute("UPDATE purchase_orders SET cut_window_until = '2020-01-01' WHERE id = ?", (po_draft_id,))
            conn.commit()
        finally:
            conn.close()

        s_com = c_compras.post("/api/purchase-sessions/open", json={"category": "Comedores"}).get_json()
        sid_com = s_com["session"]["id"]
        ln_com = next(x for x in s_com["lines"] if x["product_id"] == self.com_p1)
        c_compras.patch(f"/api/purchase-sessions/{sid_com}/lines/{ln_com['id']}", json={"state": "seleccionado", "qty": 2, "version": ln_com["version"]})
        if c_compras.get(f"/api/purchase-sessions/{sid_com}/totals").get_json()["totals"]["exceeds_hard_cap"]:
            c_dir.post(f"/api/purchase-sessions/{sid_com}/budget-override", json={"password": CREDS["direccion"], "reason": "Test"})
        p_com = c_compras.post(f"/api/purchase-sessions/{sid_com}/preview", json={}).get_json()["proposal_id"]
        r_exp_merge = c_dir.post(
            f"/api/proposals/{p_com}/decide",
            json={
                "decision": "aprobar",
                "password": CREDS["direccion"],
                "reason": "Intento fusión vencida",
                "merge_decisions": {str(self.sup_nac_id): po_draft_id},
            },
        )
        self.assertEqual(r_exp_merge.status_code, 409)

        # C6: Cancelar OC borrador libera rec_p1 para volver a seleccionarlo
        r_can = c_compras.post(
            f"/api/orders/{po_draft_id}/cancel",
            json={"password": CREDS["compras"], "reason": "Cancelada por prueba"},
        )
        self.assertEqual(r_can.status_code, 200, r_can.get_data(as_text=True))
        c_compras.post(f"/api/purchase-sessions/{sid2}/close", json={})
        s3 = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"}).get_json()
        ln_rec3 = next(x for x in s3["lines"] if x["product_id"] == self.rec_p1)
        r_resel_ok = c_compras.patch(
            f"/api/purchase-sessions/{s3['session']['id']}/lines/{ln_rec3['id']}",
            json={"state": "seleccionado", "qty": 2, "version": ln_rec3["version"]},
        )
        self.assertEqual(r_resel_ok.status_code, 200, r_resel_ok.get_data(as_text=True))

        # 3. C9: Cerrar canasta 1, acumular nuevo producto en canasta 2, devolver propuesta de canasta 1 -> fusiona sin 500
        ln_imp_a = next(x for x in s3["lines"] if x["product_id"] == self.rec_p2)
        c_compras.patch(f"/api/purchase-sessions/{s3['session']['id']}/lines/{ln_imp_a['id']}", json={"state": "seleccionado", "qty": 3, "version": ln_imp_a["version"]})
        r_bc1 = c_compras.post(f"/api/import-baskets/{self.sup_imp_id}/close", json={"password": CREDS["compras"], "reason": "Cierre canasta 1"})
        self.assertEqual(r_bc1.status_code, 201)
        b_prop1 = r_bc1.get_json()["proposal_id"]

        # Seleccionar otro importado del mismo proveedor -> abre canasta 2
        ln_imp_b = next(x for x in s_com["lines"] if x["product_id"] == self.com_p2)
        c_compras.patch(f"/api/purchase-sessions/{sid_com}/lines/{ln_imp_b['id']}", json={"state": "seleccionado", "qty": 2, "version": ln_imp_b["version"]})

        # Devolver canasta 1 -> mueve línea a canasta 2 sin colisión ux_ps_open_import_basket
        r_bret = c_dir.post(f"/api/proposals/{b_prop1}/return", json={"password": CREDS["direccion"], "comment": "Unir al embarque activo"})
        self.assertEqual(r_bret.status_code, 200, r_bret.get_data(as_text=True))
        ads_b = next(x for x in c_compras.get("/api/import-baskets").get_json()["baskets"] if x["supplier_id"] == self.sup_imp_id)
        self.assertEqual(ads_b["lines_count"], 2)

    def test_06_smuebleria_backfill_and_onboarding_approve(self) -> None:
        """Llenado temporal desde SMueblería (estatus sin certificar, formatos y alta) + botón Aprobar alta."""
        from connectors.live_sync import backfill_commercial_defaults_from_smuebleria

        conn = get_connection(self.db_path, reuse=False)
        try:
            # Simular producto real tipo TORINO con ventas/inventario pero Sin definir / [] / onboarding=0
            conn.execute(
                """
                UPDATE products
                SET status = 'Sin definir', allowed_formats_json = '[]', onboarding_approved = 0
                WHERE id = ?
                """,
                (self.rec_p1,),
            )
            # Asegurar inventario en una tienda para que infiera su formato
            loc = conn.execute("SELECT id FROM locations WHERE location_type = 'store_floor' LIMIT 1").fetchone()
            if loc:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at)
                    VALUES (?, ?, 1, 0, '2026-12-18T00:00:00+00:00')
                    """,
                    (self.rec_p1, loc["id"]),
                )
            conn.commit()
            res = backfill_commercial_defaults_from_smuebleria(conn)
            conn.commit()
            self.assertGreaterEqual(res["total_products_updated"], 1)

            row = conn.execute(
                "SELECT status, allowed_formats_json, onboarding_approved, certified_fields_json FROM products WHERE id = ?",
                (self.rec_p1,),
            ).fetchone()
            self.assertEqual(row["status"], "Maestra")
            self.assertEqual(int(row["onboarding_approved"]), 1)
            self.assertNotEqual(row["allowed_formats_json"], "[]")
            self.assertIn('"status": false', row["certified_fields_json"].lower())

            # Probar endpoint /api/config/products/approve-onboarding (Dirección sí, Compras 403)
            conn.execute("UPDATE products SET onboarding_approved = 0 WHERE id = ?", (self.com_p1,))
            conn.commit()
        finally:
            conn.close()

        c_compras = self._login("compras")
        c_dir = self._login("direccion")
        r_forbid = c_compras.post(
            "/api/config/products/approve-onboarding",
            json={"product_id": self.com_p1, "password": CREDS["compras"], "reason": "Intento compras"},
        )
        self.assertEqual(r_forbid.status_code, 403)

        r_ok = c_dir.post(
            "/api/config/products/approve-onboarding",
            json={"product_id": self.com_p1, "password": CREDS["direccion"], "reason": "Alta aprobada Dirección"},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
        self.assertEqual(r_ok.get_json()["count"], 1)

    def test_07_telas_out_of_panel_and_inside_product_with_d3(self) -> None:
        """Telas excluidas por defecto del Panel y Sesión de compra, accesibles con filtro y vinculadas en la Ficha con D3 estricto."""
        from engines.pipeline import recompute_all
        from routes import invalidate_caches

        conn = get_connection(self.db_path, reuse=False)
        try:
            # Insertar 2 telas en catálogo Telas y asignar Tela: Distraction Natural a rec_p1
            cur1 = conn.execute(
                """
                INSERT INTO products (
                    sku, name, model_name, category, supplier_id, cost, list_price, cbm,
                    production_days, min_order_qty, order_multiple, status,
                    allowed_formats_json, allowed_cities_json, onboarding_approved, archived, created_at
                ) VALUES ('TELA-DIS-NAT', 'TELA DISTRACTION NATURAL', 'DISTRACTION', 'Telas', ?, 420.0, 990.0, 0.05, 10, 1, 1, 'Maestra', '["Creata"]', '["Cancún"]', 1, 0, '2026-12-18T00:00:00+00:00')
                """,
                (self.sup_nac_id,),
            )
            tela_match_id = int(cur1.lastrowid)
            cur2 = conn.execute(
                """
                INSERT INTO products (
                    sku, name, model_name, category, supplier_id, cost, list_price, cbm,
                    production_days, min_order_qty, order_multiple, status,
                    allowed_formats_json, allowed_cities_json, onboarding_approved, archived, created_at
                ) VALUES ('TELA-OTRA-AZUL', 'MAQ-ARTELL ARUBA AZUL OSCURO', 'ARUBA', 'Telas', ?, 310.0, 750.0, 0.05, 10, 1, 1, 'Maestra', '["Creata"]', '["Cancún"]', 1, 0, '2026-12-18T00:00:00+00:00')
                """,
                (self.sup_nac_id,),
            )
            tela_other_id = int(cur2.lastrowid)
            # Existencia en tienda propia del gerente_tienda (4) y en otra tienda/CEDIS (10)
            store_user_info = next(u for u in DEMO_USERS_CREDENTIALS if u["role"] == "gerente_tienda")
            u_row = conn.execute("SELECT store_id FROM users WHERE username = ?", (store_user_info["username"],)).fetchone()
            own_sid = int(u_row["store_id"])
            own_loc = conn.execute(
                "SELECT id FROM locations WHERE store_id = ? AND is_sellable = 1 LIMIT 1", (own_sid,)
            ).fetchone()
            other_loc = conn.execute(
                "SELECT id FROM locations WHERE (store_id IS NULL OR store_id <> ?) AND is_sellable = 1 LIMIT 1",
                (own_sid,),
            ).fetchone()
            if own_loc:
                conn.execute(
                    "INSERT OR REPLACE INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at) VALUES (?, ?, 4, 0, '2026-12-18T00:00:00+00:00')",
                    (tela_match_id, own_loc["id"]),
                )
            if other_loc:
                conn.execute(
                    "INSERT OR REPLACE INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at) VALUES (?, ?, 10, 0, '2026-12-18T00:00:00+00:00')",
                    (tela_match_id, other_loc["id"]),
                )
            conn.execute(
                "UPDATE products SET characteristics_json = ? WHERE id = ?",
                ('["Tela: Distraction Natural", "Color: Arena"]', self.rec_p1),
            )
            # Trampa de coincidencia parcial: "Aruba Azul" NO debe empatar con "MAQ-ARTELL ARUBA AZUL OSCURO"
            conn.execute(
                "UPDATE products SET characteristics_json = ? WHERE id = ?",
                ('["Tela: Aruba Azul"]', self.com_p1),
            )
            conn.commit()
            recompute_all(conn)
            conn.commit()
        finally:
            conn.close()
        invalidate_caches(self.db_path)

        c_compras = self._login("compras")
        store_user = next(u["username"] for u in DEMO_USERS_CREDENTIALS if u["role"] == "gerente_tienda")
        c_tienda = self._login(store_user)

        # 1. GET /api/panel sin filtro excluye Telas
        r_panel = c_compras.get("/api/panel")
        self.assertEqual(r_panel.status_code, 200)
        p_data = r_panel.get_json()
        cats_default = {r["category"] for r in p_data["rows"]}
        self.assertNotIn("Telas", cats_default)
        row_ids = {r["id"] for r in p_data["rows"]}
        self.assertNotIn(tela_match_id, row_ids)
        self.assertNotIn(tela_other_id, row_ids)

        # 2. GET /api/panel?category=Telas SÍ devuelve Telas
        r_telas = c_compras.get("/api/panel?category=Telas")
        self.assertEqual(r_telas.status_code, 200)
        t_rows = r_telas.get_json()["rows"]
        self.assertEqual(len(t_rows), 2)
        self.assertTrue(all(r["category"] == "Telas" for r in t_rows))

        # 3. Sesión de compra: calendario excluye Telas y /open con Telas da 400
        r_sched = c_compras.get("/api/purchase-sessions/schedule")
        self.assertEqual(r_sched.status_code, 200)
        sched_cats = {c["category"] for c in r_sched.get_json()["categories"]}
        self.assertNotIn("Telas", sched_cats)

        r_open_telas = c_compras.post("/api/purchase-sessions/open", json={"category": "Telas"})
        self.assertEqual(r_open_telas.status_code, 400)

        # 4. Ficha del producto con Tela: Distraction Natural devuelve empate exacto (y costo para Compras)
        r_det_c = c_compras.get(f"/api/products/{self.rec_p1}")
        self.assertEqual(r_det_c.status_code, 200)
        det_c = r_det_c.get_json()
        self.assertEqual(det_c["product_fabrics_meta"], ["Distraction Natural"])
        self.assertEqual(len(det_c["related_fabrics"]), 1)
        self.assertEqual(det_c["related_fabrics"][0]["sku"], "TELA-DIS-NAT")
        self.assertEqual(det_c["related_fabrics"][0]["supplier_cost"], 420.0)
        # prev_id / next_id no apuntan a productos de Telas
        self.assertNotIn(det_c["prev_id"], (tela_match_id, tela_other_id))
        self.assertNotIn(det_c["next_id"], (tela_match_id, tela_other_id))

        # 5. Producto con característica parcial ("Tela: Aruba Azul") NO empata con "MAQ-ARTELL ARUBA AZUL OSCURO" (cero falsos positivos)
        r_det_gen = c_compras.get(f"/api/products/{self.com_p1}")
        self.assertEqual(r_det_gen.status_code, 200)
        self.assertEqual(r_det_gen.get_json()["related_fabrics"], [])

        # 6. D3 estricto: gerente_tienda NO ve costo ni stock_available_total de otras tiendas en related_fabrics
        r_det_t = c_tienda.get(f"/api/products/{self.rec_p1}")
        self.assertEqual(r_det_t.status_code, 200)
        det_t = r_det_t.get_json()
        self.assertEqual(len(det_t["related_fabrics"]), 1)
        rf_t = det_t["related_fabrics"][0]
        self.assertNotIn("cost", json.dumps(rf_t).lower())
        self.assertNotIn("stock_available_total", rf_t)
        self.assertEqual(rf_t.get("own_store_stock"), 4.0)

    def test_08_version_lock_draft_pos_and_odoo_readiness(self) -> None:
        """Bloqueo optimista 409 en postpone/discard, draft_pos en /api/budget y estado honesto/outbox de Odoo 19."""
        from connectors.odoo_adapter import get_odoo_adapter

        c_compras = self._login("compras")
        c_dir = self._login("direccion")

        # 1. Bloqueo optimista en rama else (pospuesto/descartado/cantidad sin seleccionar)
        r_open = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"})
        self.assertIn(r_open.status_code, (200, 201))
        sd = r_open.get_json()
        sid = sd["session"]["id"]
        l1 = next(l for l in sd["lines"] if l["product_id"] == self.rec_p1)
        stale_v = l1["version"]

        r_ok = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{l1['id']}",
            json={"state": "pospuesto", "reason_code": "esperar", "review_date": "2026-12-30", "version": stale_v},
        )
        self.assertEqual(r_ok.status_code, 200)
        r_conflict = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{l1['id']}",
            json={"state": "descartado", "reason_code": "negociar", "version": stale_v},
        )
        self.assertEqual(r_conflict.status_code, 409)
        self.assertEqual(r_conflict.get_json()["code"], "version_conflict")

        # 2. Aprobar propuesta genera OC borrador visible en GET /api/budget -> draft_pos y registra odoo_outbox
        cur_v = r_ok.get_json()["line"]["version"]
        r_sel = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{l1['id']}",
            json={"state": "seleccionado", "qty": 2, "version": cur_v},
        )
        self.assertEqual(r_sel.status_code, 200)
        r_send = c_compras.post(f"/api/purchase-sessions/{sid}/preview", json={"idempotency_key": "t08-k1"})
        self.assertEqual(r_send.status_code, 201)
        prop_id = r_send.get_json()["proposal_id"]

        r_app = c_dir.post(
            f"/api/proposals/{prop_id}/decide",
            json={"decision": "aprobar", "password": CREDS["direccion"], "reason": "Aprobar borrador"},
        )
        self.assertEqual(r_app.status_code, 200)
        app_json = r_app.get_json()
        rfq_docs = app_json.get("sandbox_docs") or app_json.get("odoo_documents") or []
        self.assertTrue(rfq_docs, app_json)
        po_id = rfq_docs[0]["po_id"]

        r_bud = c_dir.get("/api/budget")
        self.assertEqual(r_bud.status_code, 200)
        draft_pos = r_bud.get_json().get("draft_pos") or []
        self.assertTrue(any(d["id"] == po_id for d in draft_pos))

        # 3. Confirmar OC borrador quita de draft_pos y agrega evento en odoo_outbox
        r_conf = c_dir.post(
            f"/api/purchase-orders/{po_id}/confirm",
            json={"password": CREDS["direccion"], "reason": "Confirmación desde UI"},
        )
        self.assertEqual(r_conf.status_code, 200)
        r_bud2 = c_dir.get("/api/budget")
        draft_pos2 = r_bud2.get_json().get("draft_pos") or []
        self.assertFalse(any(d["id"] == po_id for d in draft_pos2))

        # 4. Estado honesto de OdooAdapter (incluso instanciado con mode='odoo19') + odoo_outbox + dry_run sin credenciales
        from connectors.odoo_adapter import OdooAdapter

        conn = get_connection(self.db_path, reuse=False)
        try:
            adapter = get_odoo_adapter()
            st = adapter.get_status(conn)
            self.assertEqual(st["mode"], "sandbox")
            self.assertFalse(st["connected_to_live_odoo"])
            self.assertFalse(st["live_writer_implemented"])
            self.assertGreaterEqual(st["outbox_count"], 2)

            st_forced = OdooAdapter(mode="odoo19").get_status(conn)
            self.assertEqual(st_forced["mode"], "sandbox")
            self.assertFalse(st_forced["connected_to_live_odoo"])
            self.assertFalse(st_forced["write_enabled"])

            dry = adapter.odoo_dry_run_match(conn, product_ids=[self.rec_p1])
            self.assertFalse(dry["ok"])
            self.assertFalse(dry["configured"])

            # Simular OdooReadOnlyClient configurado: verifica res.partner remoto y rechaza SKU vacío
            from unittest.mock import patch

            rec_row = conn.execute("SELECT sku, supplier_id FROM products WHERE id = ?", (self.rec_p1,)).fetchone()
            conn.execute("UPDATE suppliers SET odoo_partner_id = 999 WHERE id = ?", (rec_row["supplier_id"],))
            conn.commit()
            with patch("connectors.odoo_readonly.OdooReadOnlyClient.is_configured", return_value=True), patch(
                "connectors.odoo_readonly.OdooReadOnlyClient.search_read",
                side_effect=lambda model, **kw: (
                    [{"id": 10, "default_code": rec_row["sku"], "name": "Prod"}]
                    if model == "product.product"
                    else []  # res.partner NO existe en Odoo -> debe fallar ok=False
                ),
            ):
                dry_missing_partner = adapter.odoo_dry_run_match(conn, product_ids=[self.rec_p1])
                self.assertFalse(dry_missing_partner["ok"])
                self.assertEqual(len(dry_missing_partner["unverified_remote_suppliers"]), 1)

            with patch("connectors.odoo_readonly.OdooReadOnlyClient.is_configured", return_value=True), patch(
                "connectors.odoo_readonly.OdooReadOnlyClient.search_read",
                side_effect=lambda model, **kw: (
                    [{"id": 10, "default_code": rec_row["sku"], "name": "Prod"}]
                    if model == "product.product"
                    else [{"id": 999, "name": "Proveedor OK"}]
                ),
            ):
                dry_ok = adapter.odoo_dry_run_match(conn, product_ids=[self.rec_p1])
                self.assertTrue(dry_ok["ok"], dry_ok)

                # SKU vacío y proveedor faltante deben fallar ok=False
                cur_nosku = conn.execute(
                    """
                    INSERT INTO products (
                        sku, name, model_name, category, supplier_id, cost, list_price, cbm,
                        production_days, min_order_qty, order_multiple, status,
                        allowed_formats_json, allowed_cities_json, onboarding_approved, archived, created_at
                    ) VALUES ('', 'SIN SKU', 'M', 'Salas', ?, 100.0, 200.0, 0.1, 10, 1, 1, 'Maestra', '["Creata"]', '["Cancún"]', 1, 0, '2026-12-19T00:00:00+00:00')
                    """,
                    (rec_row["supplier_id"],),
                )
                nosku_id = int(cur_nosku.lastrowid)
                dry_nosku = adapter.odoo_dry_run_match(conn, product_ids=[self.rec_p1, nosku_id])
                self.assertFalse(dry_nosku["ok"])
                self.assertIn(nosku_id, dry_nosku["products_without_sku"])

                # Producto con supplier_id huérfano (no existe en suppliers) debe fallar ok=False
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF;")
                cur_nosup = conn.execute(
                    """
                    INSERT INTO products (
                        sku, name, model_name, category, supplier_id, cost, list_price, cbm,
                        production_days, min_order_qty, order_multiple, status,
                        allowed_formats_json, allowed_cities_json, onboarding_approved, archived, created_at
                    ) VALUES (?, 'SIN PROV', 'M', 'Salas', 999999, 100.0, 200.0, 0.1, 10, 1, 1, 'Maestra', '["Creata"]', '["Cancún"]', 1, 0, '2026-12-19T00:00:00+00:00')
                    """,
                    (rec_row["sku"] + "-X",),
                )
                nosup_id = int(cur_nosup.lastrowid)
                conn.commit()
                conn.execute("PRAGMA foreign_keys = ON;")
                dry_nosup = adapter.odoo_dry_run_match(conn, product_ids=[nosup_id])
                self.assertFalse(dry_nosup["ok"])
                self.assertTrue(
                    any(m.get("reason") == "supplier_not_found_in_local_db" for m in dry_nosup["missing_suppliers"]),
                    dry_nosup,
                )

                # ID de producto inexistente en product_ids debe fallar ok=False
                dry_missing_pid = adapter.odoo_dry_run_match(conn, product_ids=[self.rec_p1, 9999999])
                self.assertFalse(dry_missing_pid["ok"])
                self.assertIn(9999999, dry_missing_pid["missing_product_ids"])
        finally:
            conn.close()

    def test_09_import_basket_hard_cap_requires_override_for_all_roles(self) -> None:
        """Brecha 1.2 / Criterio (c): canasta de importación excedida bloquea 403 incluso para Dirección hasta budget-override con contraseña."""
        c_compras = self._login("compras")
        c_dir = self._login("direccion")

        # Abrir sesión de Recámaras y seleccionar producto de importación (se enruta a canasta de ADS)
        r_open = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"})
        self.assertIn(r_open.status_code, (200, 201))
        sd = r_open.get_json()
        sid = sd["session"]["id"]
        imp_line = next(l for l in sd["lines"] if l["supplier_id"] == self.sup_imp_id)
        r_sel = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{imp_line['id']}",
            json={"state": "seleccionado", "qty": 5, "version": imp_line["version"]},
        )
        self.assertEqual(r_sel.status_code, 200)
        baskets = c_compras.get("/api/import-baskets").get_json()["baskets"]
        ads_b = next(x for x in baskets if x["supplier_id"] == self.sup_imp_id)
        basket_id = ads_b["basket_id"]
        self.assertIsNotNone(basket_id)

        # Fijar tope duro bajo para Recámaras en budget_cache (ej. $1,000) -> la canasta lo excede
        conn = get_connection(self.db_path, reuse=False)
        try:
            row_bc = conn.execute("SELECT data_json FROM budget_cache WHERE category = 'Recámaras'").fetchone()
            cb = json.loads(row_bc["data_json"]) if row_bc else {}
            cb["gross_cap"] = 1000.0
            cb["committed"] = 0.0
            conn.execute(
                "UPDATE budget_cache SET data_json = ? WHERE category = 'Recámaras'",
                (json.dumps(cb),),
            )
            conn.commit()
        finally:
            conn.close()

        # 1. Compras intenta cerrar canasta -> 403 budget_cap_exceeded
        r_c_blk = c_compras.post(
            f"/api/import-baskets/{self.sup_imp_id}/close",
            json={"password": CREDS["compras"], "reason": "Intento compras sobre tope"},
        )
        self.assertEqual(r_c_blk.status_code, 403)
        self.assertEqual(r_c_blk.get_json()["code"], "budget_cap_exceeded")

        # 2. Dirección SIN budget-override explícito también recibe 403 budget_cap_exceeded
        r_d_blk = c_dir.post(
            f"/api/import-baskets/{self.sup_imp_id}/close",
            json={"password": CREDS["direccion"], "reason": "Intento dirección sin override"},
        )
        self.assertEqual(r_d_blk.status_code, 403)
        self.assertEqual(r_d_blk.get_json()["code"], "budget_cap_exceeded")

        # 3. Dirección autoriza explícitamente el override presupuestal en la canasta (con contraseña y bitácora)
        r_ov = c_dir.post(
            f"/api/purchase-sessions/{basket_id}/budget-override",
            json={"password": CREDS["direccion"], "reason": "Autorización embarque importación"},
        )
        self.assertEqual(r_ov.status_code, 200, r_ov.get_data(as_text=True))

        # 4. Ahora sí el cierre de canasta crea la propuesta (201)
        r_ok = c_compras.post(
            f"/api/import-baskets/{self.sup_imp_id}/close",
            json={"password": CREDS["compras"], "reason": "Cierre autorizado de canasta"},
        )
        self.assertEqual(r_ok.status_code, 201, r_ok.get_data(as_text=True))
        self.assertTrue(r_ok.get_json().get("proposal_id"))

    def test_08_budget_override_rejects_limit_below_selected_cost(self) -> None:
        """authorize_session_budget_override debe rechazar (400) cuando authorized_limit < selected_landed_cost."""
        c_compras = self._login("compras")
        c_dir = self._login("direccion")

        r_open = c_compras.post("/api/purchase-sessions/open", json={"category": "Recámaras"})
        self.assertIn(r_open.status_code, (200, 201))
        sd = r_open.get_json()
        sid = sd["session"]["id"]
        ln = next(x for x in sd["lines"] if x["product_id"] == self.rec_p1)

        r_sel = c_compras.patch(
            f"/api/purchase-sessions/{sid}/lines/{ln['id']}",
            json={"state": "seleccionado", "qty": 5000, "version": ln["version"]},
        )
        self.assertEqual(r_sel.status_code, 200, r_sel.get_data(as_text=True))
        selected_cost = float(r_sel.get_json()["totals"]["selected_landed_cost"])
        self.assertGreater(selected_cost, 100.0)

        # Intentar autorizar un límite inferior al costo seleccionado -> debe rechazar con 400
        r_low = c_dir.post(
            f"/api/purchase-sessions/{sid}/budget-override",
            json={
                "authorized_limit": round(selected_cost / 2.0, 2),
                "password": CREDS["direccion"],
                "reason": "Límite insuficiente de prueba",
            },
        )
        self.assertEqual(r_low.status_code, 400, r_low.get_data(as_text=True))

        # Con límite >= selected_landed_cost sí autoriza (200)
        r_valid = c_dir.post(
            f"/api/purchase-sessions/{sid}/budget-override",
            json={
                "authorized_limit": round(selected_cost + 100.0, 2),
                "password": CREDS["direccion"],
                "reason": "Límite suficiente de prueba",
            },
        )
        self.assertEqual(r_valid.status_code, 200, r_valid.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
